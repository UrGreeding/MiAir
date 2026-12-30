"""每个音箱对应的 AirPlay 接收器

为每个小爱音箱创建一个独立的 AirPlay 接收服务，
手机连接后音频直接转发到对应音箱播放。
"""

import asyncio
import logging
import time

from zeroconf import Zeroconf, IPVersion

from miair.airplay.ports import alloc_port_slot, release_port_slot
from miair.airplay.server import AirPlayServer
from miair.airplay.shairport import ShairportAirPlayServer, shairport_available
from miair.speaker import SpeakerController

log = logging.getLogger("miair")

# play_url 偶尔返回 101（ubus server or device returned invalid result），多半是音箱还在处理上一条指令
PLAY_RETRIES = 3
PLAY_RETRY_WAIT = 1.5
# 控制中心拖音量条一秒能发来十来次：同一时间只发一个设音量请求，没发完时来的只留最新的，
# 两次之间至少隔 VOLUME_MIN_GAP 秒；失败（101 远程控制超时）且没有更新的音量时再试一次
VOLUME_MIN_GAP = 0.3
# 开了“跟随设备当前音量”时，开始播放 / 切歌后这么久内 iPhone 发来的音量不管：
# 那是 iPhone 记着的上次 AirPlay 音量，不是你刚调的；照着设会把音箱从 44 拉到 19（2026-12-23 23:16 实测）
START_VOLUME_IGNORE_SEC = 3.0
VOLUME_RETRY_WAIT = 1.0


def resolve_airplay_mode(config) -> str:
    """ap2 = shairport-sync（AirPlay 2，也兼容 AirPlay 1 的发送端）；ap1 = 内置的 AirPlay 1 接收。
    auto：镜像里有 shairport-sync 就用 ap2。"""
    mode = (getattr(config, "airplay_mode", "auto") or "auto").lower() if config else "auto"
    if mode == "ap1":
        return "ap1"
    if shairport_available():
        return "ap2"
    if mode == "ap2":
        log.warning("设置了 AirPlay 2，但镜像里没有 shairport-sync，退回内置 AirPlay 1")
    return "ap1"


# 跟随音箱音量第一次读失败后，隔多少秒再读一次（12-30 三次开播读音量都碰上小米接口 101）
FOLLOW_VOLUME_RETRY_DELAY = 2.0

class SpeakerAirPlay:
    """单个音箱的 AirPlay 接收器包装"""

    def __init__(self, hostname: str, controller: SpeakerController,
                 shared_zeroconf: Zeroconf | None = None, config=None):
        self.hostname = hostname
        self.controller = controller
        self.speaker = controller.speaker
        # 使用音箱名称作为 AirPlay 设备名
        self.device_name = self.speaker.get_dlna_name()
        # 端口按 did 分（改名不挪端口）
        self._port_key = f"did:{self.speaker.did}"
        self.shared_zeroconf = shared_zeroconf
        self.config = config
        self.airplay_server: AirPlayServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None  # 保存事件循环引用
        # AirPlay 状态轮询（打断续播）
        self._stream_url: str = ""  # 当前播放的 HTTP 流 URL
        self._airplay_active: bool = False  # AirPlay 是否活跃
        self._poll_task: asyncio.Task | None = None  # 状态轮询任务
        self._play_grace_until: float = 0.0  # play 后宽限期
        # 每次开始播放加 1；停止指令带着发出时的号，号变了（后面又开始了）就不再执行，
        # 免得慢一步的「停止」把新开始的播放停掉
        self._gen = 0
        self._cmd_lock: asyncio.Lock | None = None   # 播放 / 停止指令一条一条发
        self._vol_pending: int | None = None          # 还没发出去的最新音量
        self._vol_task: asyncio.Task | None = None
        # 放歌时的音量（最后设成功的 / 开始时跟随读到的）；叫了小爱后续播，音箱会停在小爱自己的音量，续播后设回这个
        self._music_volume: int | None = None
        # stop() 之后旧连接（AirPlay 1 的 RTSP 线程收尾）还会调回调，一律不理
        self._stopped = False

    async def start(self):
        """启动该音箱的 AirPlay 服务"""
        try:
            # 保存当前事件循环，以便在 RTSP 线程中安全调用异步函数
            self._loop = asyncio.get_running_loop()
            self._stopped = False

            # 同名的音箱（都叫“小米AI音箱”）：管理器给后面那几台一个“名字#did”算设备号，
            # 不然两台广播同一个设备号，手机当成一台
            did = str(self.speaker.did)
            id_seed = getattr(self, "id_seed", "")
            if resolve_airplay_mode(self.config) == "ap2":
                offset = float(getattr(self.config, "airplay2_latency_offset", 0.0) or 0.0)
                hw = self.speaker.hardware or ""
                self.airplay_server = ShairportAirPlayServer(
                    self.hostname, self.device_name,
                    port=alloc_port_slot(self._port_key) or 0,
                    latency_offset=offset,
                    model=f"Xiaomi {hw}" if hw else "",
                    id_seed=id_seed, key=did,
                )
            else:
                self.airplay_server = AirPlayServer(
                    self.hostname, self.device_name, self.shared_zeroconf,
                    speaker_hardware=self.speaker.hardware,
                    port_key=self._port_key, id_seed=id_seed,
                )

            # 设置回调：直接播放到这个音箱
            self.airplay_server.on_play_start = self._on_play_start
            self.airplay_server.on_play_stop = self._on_play_stop
            self.airplay_server.on_volume_change = self._on_volume_change

            await self.airplay_server.start()
            log.info(f"音箱 {self.device_name} 的 AirPlay 服务已启动，端口: {self.airplay_server.rtsp_port}")
        except Exception as e:
            log.error(f"启动音箱 {self.device_name} 的 AirPlay 服务失败: {e}")
            raise

    async def stop(self):
        """停止该音箱的 AirPlay 服务"""
        self._stopped = True
        self._airplay_active = False
        # 在途的“叫音箱播放 / 停止”回来一看号变了就放弃（不然后台重启后还会叫音箱放旧地址）
        self._gen += 1
        vt, self._vol_task = self._vol_task, None
        if vt and not vt.done():
            vt.cancel()
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        if self.airplay_server:
            srv = self.airplay_server
            srv.on_play_start = srv.on_play_stop = srv.on_volume_change = None
            await srv.stop()
            self.airplay_server = None
            log.info(f"音箱 {self.device_name} 的 AirPlay 服务已停止")
        release_port_slot(self._port_key)

    def _on_play_start(self, stream_url: str):
        """AirPlay 开始播放 - 直接推送到这个音箱

        注意: 这个回调从 RTSP 线程调用，不在 asyncio 事件循环中。
        必须使用 run_coroutine_threadsafe 安全调度异步任务。
        """
        if self._stopped:
            return
        log.info(f"AirPlay 音频推送到 {self.device_name}: {stream_url}")
        self._gen += 1
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self._play_on_speaker(stream_url, self._gen), self._loop)
        else:
            log.warning(f"AirPlay: 事件循环未运行，无法播放到 {self.device_name}")

    def _lock(self) -> asyncio.Lock:
        if self._cmd_lock is None:
            self._cmd_lock = asyncio.Lock()
        return self._cmd_lock

    async def _play_on_speaker(self, stream_url: str, gen: int | None = None):
        """在对应音箱上播放"""
        async with self._lock():
            if gen is not None and gen != self._gen:
                return          # 排队期间又有新的开始
            await self._play_locked(stream_url, gen)

    async def _play_locked(self, stream_url: str, gen: int | None):
        try:
            self._stream_url = stream_url
            self._airplay_active = True
            self._play_grace_until = time.time() + 10.0  # 10秒宽限期
            success = False
            for attempt in range(PLAY_RETRIES):
                success = await self.controller.play_url(stream_url)
                if success or attempt == PLAY_RETRIES - 1:
                    break
                if gen is not None and gen != self._gen:
                    return
                log.info(f"AirPlay 推送到 {self.device_name} 没成功，{PLAY_RETRY_WAIT:g}s 后重试")
                await asyncio.sleep(PLAY_RETRY_WAIT)
            if gen is not None and gen != self._gen:
                # 等小米云回话期间这次作废了（停了、后台重启了）：音箱正被叫去拉已经停掉的流，
                # 补叫一次停（新会话的推送有锁排在后面，不会被这一下停掉），也不再设音量
                if success:
                    try:
                        await self.controller.stop(also_pause=False)
                    except Exception as e:
                        log.warning(f"AirPlay 作废的推送补叫停出错: {e!r}")
                return
            if success:
                # 宽限期从推送成功算：重试过几次的话，前面那 10 秒已经用掉了
                self._play_grace_until = time.time() + 10.0
                log.info(f"AirPlay 音频已在 {self.device_name} 开始播放: {stream_url}")
                self._start_poll()
                if self.config:
                    default_vol = getattr(self.config, 'default_volume', 0)
                    follow_dev_vol = getattr(self.config, 'follow_device_volume', False)
                    if follow_dev_vol:
                        await self._follow_device_volume()
                    elif default_vol > 0:
                        await asyncio.sleep(0.5)
                        await self.controller.set_volume(default_vol)
                        self._music_volume = default_vol
                        if self.airplay_server:
                            self.airplay_server._last_volume_db = self._vol_pct_to_db(default_vol)
                        log.info(f"AirPlay 已应用默认音量到 {self.device_name}: {default_vol}%")
            else:
                log.warning(f"AirPlay 音频在 {self.device_name} 播放失败（重试 {PLAY_RETRIES} 次）")
                self._start_poll()     # 开了自动续播的话，轮询会接着试
        except Exception as e:
            log.error(f"AirPlay 播放到 {self.device_name} 失败: {e}")

    @staticmethod
    def _vol_pct_to_db(volume: int) -> float:
        """音箱百分比 → AirPlay dB 值（线性映射逆运算）

        iOS 步骤 1-16 线性映射: -28.125 dB ~ 0 dB → 音箱 6% ~ 100%
        逆向: dB = (volume - 6) / 94 * 28.125 - 28.125
        """
        if volume <= 0:
            return -144.0
        if volume >= 100:
            return 0.0
        if volume <= 6:
            return -28.125
        return (volume - 6) / 94.0 * 28.125 - 28.125

    def _on_play_stop(self):
        """AirPlay 停止播放

        注意: 这个回调从 RTSP 线程调用，不在 asyncio 事件循环中。
        """
        if self._stopped:
            return
        log.info(f"AirPlay 停止播放到 {self.device_name}")
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self._stop_speaker(self._gen), self._loop)
        else:
            log.warning(f"AirPlay: 事件循环未运行，无法停止 {self.device_name}")

    async def _stop_speaker(self, gen: int | None = None):
        """停止音箱播放"""
        async with self._lock():
            if gen is not None and gen != self._gen:
                log.info(f"AirPlay: {self.device_name} 已经开始新的播放，不再执行之前的停止")
                return
            await self._stop_locked()

    async def _stop_locked(self):
        self._airplay_active = False
        self._stream_url = ""
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        ok = False
        for attempt in range(2):            # 小米云偶尔回“request timed out”：过一秒再叫一次
            try:
                ok = bool(await self.controller.stop(also_pause=False))
            except Exception:
                ok = False
            if ok:
                break
            if attempt == 0:
                log.warning(f"AirPlay: 叫 {self.device_name} 停止没成功，1 秒后再试一次")
                await asyncio.sleep(1.0)
        # 音箱停了（或者实在叫不停）才让音频流关掉，免得音箱还在拉就 404、报“播放失败”
        notify = getattr(self.airplay_server, "speaker_stopped", None)
        if notify:
            try:
                notify()
            except Exception as e:
                log.warning(f"AirPlay: 通知关流出错: {e}")

    async def _follow_device_volume(self):
        """跟随音箱当前音量。读失败就不动（以前拿记着的值当真音量，刚启动是 50，
        被小爱打断续播后音箱从 20 一下跳到 50）"""
        current_vol = None
        for attempt in range(2):
            if attempt:
                # 刚开始播放音箱在切换，小米接口常回 101，隔一会再读一次
                await asyncio.sleep(FOLLOW_VOLUME_RETRY_DELAY)
            try:
                current_vol = await self.controller.get_volume(strict=True)
            except Exception as e:
                log.error(f"AirPlay 获取当前音量失败: {e}")
                current_vol = None
            if current_vol is not None:
                break
        if current_vol is None:
            log.warning(f"AirPlay 读 {self.device_name} 的音量没成功，这次不跟随")
            return
        self._music_volume = current_vol
        if self.airplay_server:
            self.airplay_server._last_volume_db = self._vol_pct_to_db(current_vol)
        log.info(f"AirPlay 已跟随设备当前音量到 {self.device_name}: {current_vol}%")

    def _start_poll(self):
        """启动 AirPlay 状态轮询任务（仅在 auto_resume_on_interrupt 开启时）"""
        # 未开启自动续播则不启动轮询，避免无意义的 API 调用
        if self.config and not getattr(self.config, 'auto_resume_on_interrupt', False):
            return
        if self._poll_task and not self._poll_task.done():
            return  # 已在运行
        self._poll_task = asyncio.create_task(self._poll_speaker_state())

    async def _poll_speaker_state(self):
        """轮询音箱状态，检测打断并自动续播

        当音箱被语音唤醒打断（status 从 playing 变成 stopped）时，
        只要 AirPlay 音频流仍然活跃，就自动重新 play_url 恢复播放。
        """
        try:
            while self._airplay_active and self._stream_url:
                await asyncio.sleep(3)  # 3秒轮询一次
                if not self._airplay_active or not self._stream_url:
                    break

                # 检查 AirPlay 音频流是否还在输出
                if self.airplay_server and not self.airplay_server.is_playing:
                    break

                # 宽限期内不轮询
                if time.time() < self._play_grace_until:
                    continue

                try:
                    status = await asyncio.wait_for(
                        self.controller.get_status(), timeout=10
                    )
                    speaker_status = status.get("status", 0)
                    # status: 0=stopped, 1=playing, 2=paused
                    if speaker_status == 1:
                        continue  # 正在播放，一切正常

                    # 音箱不在播放状态，但 AirPlay 流还在 → 被打断了
                    log.info(
                        f"[{self.device_name}] AirPlay 检测到播放中断 "
                        f"(speaker_status={speaker_status})，"
                        f"等待后自动续播..."
                    )
                    # 等待打断结束（如语音回复完毕）
                    resume_delay = 5
                    if self.config:
                        resume_delay = getattr(self.config, 'resume_delay_seconds', 5)
                    gen = self._gen
                    await asyncio.sleep(resume_delay)

                    # 再次检查 AirPlay 是否仍然活跃
                    if not self._airplay_active or not self._stream_url:
                        break
                    if self.airplay_server and not self.airplay_server.is_playing:
                        break
                    # 等的这几秒里换了会话（新的已经在推）：不再推，免得和新会话撞车
                    if gen != self._gen or time.time() < self._play_grace_until:
                        continue

                    # 重新播放（使用新 URL 防止音箱缓存旧响应）
                    base_url = self._stream_url.split('?')[0]
                    fresh_url = f"{base_url}?sid={int(time.time())}"
                    log.info(f"[{self.device_name}] AirPlay 自动续播: {fresh_url}")
                    self._play_grace_until = time.time() + 10.0
                    success = await self.controller.play_url(fresh_url)
                    if success:
                        log.info(f"[{self.device_name}] AirPlay 续播成功")
                        if self._music_volume is not None and self._vol_pending is None:
                            # 小爱说话用的是它自己的音量，续播后音箱停在那个音量，设回放歌时的
                            await asyncio.sleep(0.5)
                            if self._vol_pending is None:
                                log.info(f"[{self.device_name}] 续播后音量设回 {self._music_volume}%")
                                self._queue_volume(self._music_volume)
                    else:
                        log.warning(f"[{self.device_name}] AirPlay 续播失败")

                except Exception:
                    pass
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    def _on_volume_change(self, vol_db: float):
        """处理音量改变

        注意: 这个回调从 RTSP 线程调用，不在 asyncio 事件循环中。

        iOS 步骤 1-16 线性映射 dB → 音箱百分比:
          步骤 0 (静音) → 0%
          步骤 1 (-28.125 dB) → 6%
          步骤 8 (-15.0 dB)  → 50%
          步骤 16 (0 dB)     → 100%
        """
        if self._stopped:
            return
        if vol_db <= -144:
            volume = 0
        elif vol_db >= 0:
            volume = 100
        else:
            # 线性映射: -28.125 dB ~ 0 dB → 6% ~ 100%
            volume = int(6 + (vol_db + 28.125) / 28.125 * 94)
            volume = max(0, min(100, volume))
            if volume == 0 and vol_db > -144:
                volume = 1

        if self._ignore_start_volume(volume):
            log.info(f"AirPlay 刚开始播放，跟随音箱当前音量，不用 iPhone 记着的 {volume}%")
            return
        log.info(f"AirPlay 音量同步到 {self.device_name}: {vol_db} dB -> {volume}%")
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._queue_volume, volume)

    def _ignore_start_volume(self, volume: int) -> bool:
        """开头几秒 iPhone 会把它记着的音量发过来，跟随音箱时不用它。
        只认开头第一次发来的那个值：这几秒里你按了音量键（值变了）照样发
        （.10 12-29 07:44:57 从 19 按到 38，被当成“记着的”丢了，音箱还是 19）"""
        if not (self.config and getattr(self.config, "follow_device_volume", False)):
            return False
        began = getattr(self.airplay_server, "last_begin_at", 0.0) or 0.0
        if not (began > 0 and time.time() - began < START_VOLUME_IGNORE_SEC):
            return False
        ref = getattr(self, "_start_vol_ref", None)
        if ref is None or ref[0] != began:
            self._start_vol_ref = (began, volume, False)
            return True
        if ref[2] or volume != ref[1]:
            self._start_vol_ref = (began, ref[1], True)   # 你动过了：这次开头后面的都照发
            return False
        return True

    def _queue_volume(self, volume: int):
        """（事件循环里）记下最新音量；没有在发的就开始发"""
        self._vol_pending = volume
        if self._vol_task is None or self._vol_task.done():
            self._vol_task = asyncio.get_running_loop().create_task(self._send_volume())

    async def _send_volume(self):
        retried = False
        while self._vol_pending is not None:
            volume, self._vol_pending = self._vol_pending, None
            try:
                ok = await self.controller.set_volume(volume)
            except Exception as e:
                log.error(f"AirPlay 设音量出错: {e}")
                ok = False
            if not ok and self._vol_pending is None and not retried:
                retried = True
                self._vol_pending = volume
                await asyncio.sleep(VOLUME_RETRY_WAIT)
                continue
            retried = False
            if ok:
                self._music_volume = volume
            if self._vol_pending is not None:
                await asyncio.sleep(VOLUME_MIN_GAP)


class AirPlayManager:
    """管理所有音箱的 AirPlay 接收器"""

    def __init__(self, hostname: str, config=None):
        self.hostname = hostname
        self.config = config
        self.speaker_airplays: dict[str, SpeakerAirPlay] = {}  # did -> SpeakerAirPlay
        self._shared_zeroconf: Zeroconf | None = None

    async def start_for_speakers(self, controllers: dict[str, SpeakerController]):
        """为所有音箱启动 AirPlay 服务"""
        # 创建一个共享的 Zeroconf 实例（只有内置 AirPlay 1 要用；AirPlay 2 由 shairport 经 avahi 广播）
        if not self._shared_zeroconf and resolve_airplay_mode(self.config) == "ap1":
            self._shared_zeroconf = Zeroconf(ip_version=IPVersion.All)
            log.info("创建共享 Zeroconf 实例用于所有音箱")

        # 同名音箱：did 最小的那台用名字算设备号（只有一台时和以前一样），其余的加上 did。
        # 每次启动都重算（改名、删音箱后不留旧的），按 did 排序所以重启后也不变
        owners: dict[str, str] = {}
        for d in sorted(controllers, key=str):
            owners.setdefault(controllers[d].speaker.get_dlna_name(), str(d))

        for did, controller in controllers.items():
            if did in self.speaker_airplays:
                # 已经存在，跳过
                continue

            speaker_airplay = None
            try:
                speaker_airplay = SpeakerAirPlay(
                    self.hostname, controller, self._shared_zeroconf,
                    config=self.config
                )
                name = speaker_airplay.device_name
                if owners.get(name, str(did)) != str(did):
                    speaker_airplay.id_seed = f"{name}#{did}"
                await speaker_airplay.start()
                self.speaker_airplays[did] = speaker_airplay
            except Exception as e:
                log.error(f"为音箱 {controller.speaker.get_dlna_name()} 启动 AirPlay 失败: {e}")
                # 起到一半的（音频端口、端口槽）还回来，不然下次重启绑不上 5011
                try:
                    if speaker_airplay is not None:
                        await speaker_airplay.stop()
                except Exception as e2:
                    log.warning(f"清理没起来的 AirPlay 出错: {e2!r}")

        log.info(f"共启动了 {len(self.speaker_airplays)} 个音箱的 AirPlay 服务")

    async def stop(self):
        """停止所有 AirPlay 服务"""
        for did, speaker_airplay in list(self.speaker_airplays.items()):
            try:
                await speaker_airplay.stop()
            except Exception as e:
                log.error(f"停止音箱 AirPlay 失败: {e}")
        self.speaker_airplays.clear()

        # 关闭共享的 zeroconf
        if self._shared_zeroconf:
            try:
                self._shared_zeroconf.close()
                log.info("共享 Zeroconf 已关闭")
            except Exception as e:
                log.error(f"关闭 Zeroconf 失败: {e}")
            self._shared_zeroconf = None

        log.info("所有 AirPlay 服务已停止")

    async def restart_for_speakers(self, controllers: dict[str, SpeakerController]):
        """重新为音箱启动 AirPlay 服务"""
        await self.stop()
        await self.start_for_speakers(controllers)
