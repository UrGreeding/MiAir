"""DLNA：定时查音箱播放状态，同步给手机；音箱被打断后自动续播"""

import asyncio
import logging
import time


from miair.const import (
    TRANSPORT_STATE_PAUSED,
    TRANSPORT_STATE_PLAYING,
    TRANSPORT_STATE_STOPPED,
    TRANSPORT_STATE_TRANSITIONING,
)
from miair.dlna.renderer import DLNARenderer

log = logging.getLogger("miair")

_IDLE_POLL_SEC = 30.0     # 用户自己暂停/停止后多久查一次音箱状态（只为同步音量）
# 不是用户按的停 / 暂停（自然放完、音箱上按暂停、被小爱打断）停这么久以后也放慢：
# 刚停下那会儿要勤查（看 2→0、排续播），过了 1 分钟还停着就只剩同步音量的用处
_SETTLED_SEC = 60.0

# 播放位置离曲末不到这么多秒时音箱停了，算自然播完
_NATURAL_END_MARGIN = 3.0
# 不知道曲长时：一直正常在放、至少放了这么久才停，算自然播完
_UNKNOWN_DURATION_MIN_PLAY = 10.0


class SpeakerSyncMixin:
    """从 DeviceServer 拆出来的方法（原样搬过来），DeviceServer 继承它"""

    async def _poll_speaker_states(self):
        """定期轮询音箱实际播放状态，同步渲染器状态并发送事件通知"""
        try:
            while True:
                await asyncio.sleep(5)
                for udn, renderer in list(self.renderers.items()):
                    await self._poll_one(udn, renderer)
        except asyncio.CancelledError:
            pass

    async def _poll_one(self, udn: str, renderer: DLNARenderer):
        """轮询一台音箱"""
        if not renderer.speaker:
            return

        # 检测控制端断开：渲染器处于终端状态（PAUSED/STOPPED）且有媒体URI
        # 1. PAUSED 振荡：音箱 STOP 但被强制保持 PAUSED 超过 30 秒
        #    语音打断场景（_user_stopped=False）：直接重置
        #    用户手动暂停（_user_stopped=True）：需确认无订阅者后重置
        # 2. STOPPED 持久：有 URI 但无控制活动超过 60 秒且无订阅者
        idle = False
        if (
            renderer.current_uri
            and renderer.transport_state == TRANSPORT_STATE_PAUSED
            and renderer._stuck_paused_since > 0
            and (time.time() - renderer._stuck_paused_since) > 30
        ):
            if not renderer._user_stopped:
                idle = True
            elif (
                renderer.event_manager
                and not renderer.event_manager.has_subscribers()
            ):
                idle = True
        elif (
            renderer.current_uri
            and renderer.transport_state == TRANSPORT_STATE_STOPPED
            and renderer._last_control_time > 0
            and (time.time() - renderer._last_control_time) > 60
            and renderer.event_manager
            and not renderer.event_manager.has_subscribers()
        ):
            idle = True

        if idle:
            try:
                await renderer.reset_to_idle()
            except Exception as e:
                log.warning(f"[{renderer.friendly_name}] 重置为空闲失败: {e}")
            renderer._stuck_paused_since = 0.0
            return

        if not renderer.current_uri:
            return
        # 记下轮询看到的状态从什么时候开始（各处改状态的地方很多，这里自己记）
        mono = time.monotonic()
        if getattr(renderer, "_poll_seen_state", None) != renderer.transport_state:
            renderer._poll_seen_state = renderer.transport_state
            renderer._poll_seen_since = mono
        settled = (mono - getattr(renderer, "_poll_seen_since", mono) > _SETTLED_SEC
                   and udn not in self._resume_tasks)
        # 停着 / 暂停着：轮询只剩同步音量的用处（不会续播、不会纠正状态）。
        # 手机 App 挂在后台时以前每 5 秒查一次小米云，一天 1.7 万次，放慢到 30 秒。
        # 用户自己按的马上放慢；别的（自然放完、音箱上暂停、被打断）停够 1 分钟再放慢
        if (renderer._user_stopped or settled) and renderer.transport_state in (
                TRANSPORT_STATE_PAUSED, TRANSPORT_STATE_STOPPED):
            now = time.monotonic()
            if now < getattr(renderer, "_next_idle_poll", 0.0):
                return
            renderer._next_idle_poll = now + _IDLE_POLL_SEC
        try:
            status = await asyncio.wait_for(
                renderer.speaker.get_status(), timeout=10
            )
            await self._sync_renderer_state(udn, renderer, status)
        except Exception as e:
            log.warning(
                f"[{renderer.friendly_name}] 轮询状态暂时失败 (网络或 API 超时): {e}"
            )

    async def _sync_renderer_state(
        self, udn: str, renderer: DLNARenderer, status: dict
    ):
        """同步单个渲染器状态"""
        if renderer._track_duration <= 0 and renderer.current_uri:
            # 手机没给曲长：歌下好了就从文件头读一个（每首只读一次）。不知道曲长时
            # 只能按“放了 10 秒以上就当放完”猜，被小爱打断也不续播
            est = await self._estimate_duration(renderer.current_uri)
            if est > 0 and renderer._track_duration <= 0:
                renderer._track_duration = est
        volume_changed = self._sync_volume_from_status(renderer, status)
        speaker_status = status.get("status", 0)
        new_state = {
            0: TRANSPORT_STATE_STOPPED,
            1: TRANSPORT_STATE_PLAYING,
            2: TRANSPORT_STATE_PAUSED,
        }.get(speaker_status, TRANSPORT_STATE_STOPPED)

        old_state = renderer.transport_state
        skip = (
            renderer.transport_state == new_state
            # TRANSITIONING 保护：play()/seek() 正在执行中，轮询结果是过时的，跳过同步
            or old_state == TRANSPORT_STATE_TRANSITIONING
            # 宽限期内：音箱还没真正开始播放（转码中），不覆盖 PLAYING 状态
            or (
                renderer._play_grace_until > 0
                and time.time() < renderer._play_grace_until
                and old_state == TRANSPORT_STATE_PLAYING
                and new_state != TRANSPORT_STATE_PLAYING
            )
            # 跳过从 PAUSED 到 PLAYING 的状态更新
            or (old_state == TRANSPORT_STATE_PAUSED and new_state == TRANSPORT_STATE_PLAYING)
            # 停止时读到音箱在放也不改：手机按了停止 / 播放失败，音箱那边可能还没停下来，
            # 改成“在放”的话开始时间是 0，进度不走，手机看到的是假在放
            or (old_state == TRANSPORT_STATE_STOPPED and new_state == TRANSPORT_STATE_PLAYING)
            # 停止时读到音箱“暂停”也不改：多半是手机刚换了新歌、音箱还停在上一首的暂停上，
            # 改成暂停的话新歌根本没放过，接着读到 0 还会排一次用户没要的续播
            or (old_state == TRANSPORT_STATE_STOPPED and new_state == TRANSPORT_STATE_PAUSED)
        )
        if old_state == TRANSPORT_STATE_PAUSED and new_state == TRANSPORT_STATE_STOPPED:
            # 暂停着、音箱报停止（LX05 暂停其实发的是停止，暂停后一直报 0；被小爱打断后也是）：
            # 本来就是“暂停”，不算变化，不改状态、不通知手机、不写日志（以前每 5 秒来一遍）
            self._note_paused_speaker_stopped(udn, renderer)
            skip = True
        if skip:
            if volume_changed:
                await renderer.notify_state_change()       # 音箱上调了音量，告诉手机
            return

        renderer.transport_state = new_state
        log_message = self._handle_state_transition(
            udn, renderer, old_state, new_state
        )

        await renderer.notify_state_change()
        log.info(f"[{renderer.friendly_name}] 状态同步: {log_message}")

    @staticmethod
    def _sync_volume_from_status(renderer: DLNARenderer, status: dict) -> bool:
        """轮询拿到的音量记下来（手机查 GetVolume 直接回这个，不再每次打小米云）。
        返回音量有没有变。读到 0 不信：get_status 缺字段时也是 0，静音由 SetMute 自己管"""
        try:
            vol = int(status.get("volume", 0))
        except (TypeError, ValueError):
            return False
        if not 0 < vol <= 100 or renderer.mute:
            return False
        changed = vol != renderer.volume
        renderer.volume = vol
        renderer._volume_at = time.time()
        if status.get("status") == 1 and renderer.transport_state == TRANSPORT_STATE_PLAYING:
            # 只有在放歌时读到的才算放歌音量；被小爱打断时读到的是小爱的
            renderer._music_volume = vol
        return changed

    def _is_natural_end(self, renderer: DLNARenderer, old_state: str) -> bool:
        """音箱从“放着”变成“停了”，是放完了还是被打断（叫了小爱等）？
        - 知道曲长：放到离曲末不到 3 秒算放完，之前就停了算打断
        - 不知道曲长：之前一直在正常放（PLAYING，不在刚开始的宽限期里）且放了一阵，算放完。
          当成打断的话续播会从头再放，永远循环；当成放完最多是被小爱打断后手机切到下一首"""
        if old_state != TRANSPORT_STATE_PLAYING:
            return False
        elapsed = renderer._accumulated_time
        if renderer._play_start_time > 0:
            elapsed += time.time() - renderer._play_start_time
        duration = renderer._track_duration
        if duration > 0:
            return elapsed >= duration - _NATURAL_END_MARGIN
        return elapsed >= _UNKNOWN_DURATION_MIN_PLAY

    def _handle_state_transition(
        self, udn: str, renderer: DLNARenderer,
        old_state: str, new_state: str
    ) -> str:
        """处理状态变迁的副作用，返回日志消息"""
        if new_state == TRANSPORT_STATE_PAUSED and old_state == TRANSPORT_STATE_PLAYING:
            if renderer._play_start_time > 0:
                renderer._accumulated_time += time.time() - renderer._play_start_time
                renderer._play_start_time = 0.0
            return f"{old_state} -> {new_state}"

        if new_state == TRANSPORT_STATE_PLAYING and old_state == TRANSPORT_STATE_PAUSED:
            renderer._play_start_time = time.time()
            return f"{old_state} -> {new_state}"

        if new_state == TRANSPORT_STATE_STOPPED and self._is_natural_end(renderer, old_state):
            # 自然播完：报 STOPPED、位置放在曲末（手机据此判断放完、自己切下一首），不续播
            if renderer._track_duration > 0:
                renderer._accumulated_time = renderer._track_duration
            elif renderer._play_start_time > 0:
                renderer._accumulated_time += time.time() - renderer._play_start_time
            renderer._play_start_time = 0.0
            renderer._stuck_paused_since = 0.0
            if renderer._play_check_task:
                renderer._play_check_task.cancel()
                renderer._play_check_task = None
            if udn in self._resume_tasks:
                self._resume_tasks.pop(udn).cancel()
            if renderer.next_uri:
                # 手机预设了下一首：直接切（和快放完时 _check_play_status 的做法一样）
                # 音箱已经自己停了，不用再叫停止、也不用等它停
                renderer._spawn(renderer.next_track(already_stopped=True))
                return f"{old_state} -> {new_state} (自然播完，切下一首)"
            return f"{old_state} -> {new_state} (自然播完)"

        if new_state == TRANSPORT_STATE_STOPPED and old_state in (
            TRANSPORT_STATE_PLAYING, TRANSPORT_STATE_PAUSED
        ):
            if renderer._play_start_time > 0:
                renderer._accumulated_time += time.time() - renderer._play_start_time
            renderer._play_start_time = 0.0
            renderer.transport_state = TRANSPORT_STATE_PAUSED

            if renderer._stuck_paused_since == 0.0:
                renderer._stuck_paused_since = time.time()
            # 放着时被打断：重新排续播（旧的作废）
            self._schedule_resume(udn, renderer, replace=True)
            return f"{old_state} -> PAUSED (保持位置)"

        if new_state == TRANSPORT_STATE_STOPPED:
            renderer._accumulated_time = 0.0
            renderer._play_start_time = 0.0

        return f"{old_state} -> {new_state}"

    def _note_paused_speaker_stopped(self, udn: str, renderer: DLNARenderer):
        """暂停着、音箱报停止：只补记“停住从什么时候开始”（空闲判断要用），
        还没排续播的才排（比如音箱先报暂停 2 再报停止 0）；已经排了的不动，不然每次轮询都往后推"""
        if renderer._stuck_paused_since == 0.0:
            renderer._stuck_paused_since = time.time()
        self._schedule_resume(udn, renderer, replace=False)

    def _schedule_resume(self, udn: str, renderer: DLNARenderer, replace: bool):
        """条件满足就排自动续播。replace=False 时已经排着的就不再排"""
        if not (
            self.config
            and self.config.auto_resume_on_interrupt
            and not renderer._user_stopped
            and (time.time() - renderer._stuck_paused_since) < 15
        ):
            return
        if udn in self._resume_tasks:
            if not replace:
                return
            self._resume_tasks[udn].cancel()
        delay = self.config.resume_delay_seconds
        task = asyncio.create_task(self._auto_resume_after_delay(udn, delay))
        self._resume_tasks[udn] = task
        # 跑完自己从字典里拿掉（只拿掉自己，免得把后来排的新任务删了）
        task.add_done_callback(
            lambda t, u=udn: self._resume_tasks.pop(u, None)
            if self._resume_tasks.get(u) is t else None)
        log.info(
            f"[{renderer.friendly_name}] 将在 {delay} 秒后自动恢复播放"
        )

    async def _auto_resume_after_delay(self, udn: str, delay: int):
        """实验性功能：延迟后自动恢复播放"""
        # 手机有没有动过，看两样：渲染器的操作序号（设地址/播放/暂停/停止/快进/切歌都会加）
        # 和“改变状态的指令”时间（还包括调音量）。手机每秒的 GetPositionInfo 等查询、
        # 续订事件都不算——以前用 _last_control_time，查询也刷新它，续播永远不触发
        def user_touched(r, seq0, t0) -> bool:
            return (getattr(r, "_op_seq", 0) != seq0
                    or getattr(r, "_last_user_op_time", 0.0) > t0)

        try:
            scheduled_at = time.time()
            r0 = self.renderers.get(udn)
            music_vol = getattr(r0, "_music_volume", None) if r0 else None
            seq0 = getattr(r0, "_op_seq", 0)
            await asyncio.sleep(delay)
            renderer = self.renderers.get(udn)
            if not renderer or renderer is not r0:
                return
            if user_touched(renderer, seq0, scheduled_at):
                # 等的这几秒里手机自己按过暂停/播放/调音量等，以手机为准
                log.info(f"[{renderer.friendly_name}] 等待期间手机有操作，不自动续播")
                return

            if getattr(renderer, "_user_stopped", False):
                log.info(f"[{renderer.friendly_name}] 是手机自己暂停的，不自动续播")
                return
            # 检查当前状态是否仍然是PAUSED
            if renderer.transport_state == TRANSPORT_STATE_PAUSED:
                log.info(f"[{renderer.friendly_name}] 自动恢复播放")
                ok = await renderer.play()
                seq1 = getattr(renderer, "_op_seq", 0)          # play() 自己加了一次
                if ok and music_vol is not None:
                    # 小爱说话用它自己的音量，续播后音箱停在那个音量，设回放歌时的
                    await asyncio.sleep(0.5)
                    if not user_touched(renderer, seq1, scheduled_at):
                        if await renderer.set_volume(music_vol):
                            log.info(f"[{renderer.friendly_name}] 续播后音量设回 {music_vol}%")
                            await renderer.notify_state_change()
        except asyncio.CancelledError:
            # 任务被取消，正常情况
            pass
        except Exception as e:
            log.error(f"自动恢复播放失败: {e}")
