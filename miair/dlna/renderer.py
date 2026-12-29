"""DLNA 渲染器状态机"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Callable

from miair.const import (
    TRANSPORT_STATE_NO_MEDIA,
    TRANSPORT_STATE_PAUSED,
    TRANSPORT_STATE_PLAYING,
    TRANSPORT_STATE_STOPPED,
    TRANSPORT_STATE_TRANSITIONING,
    TRANSPORT_STATUS_OK,
)
from miair.speaker import SpeakerController

log = logging.getLogger("miair")

_STOP_RETRY_SEC = 1.5     # 暂停/停止时小米云失败，过多久再叫一次停


class DLNARenderer:
    """每个音箱对应一个 DLNA 渲染器实例，管理传输状态"""

    def __init__(self, udn: str, friendly_name: str, speaker: SpeakerController, default_volume: int = 50, config=None):
        self.udn = udn
        self.friendly_name = friendly_name
        self.speaker = speaker
        self.config = config
        # 保存did以便快速访问
        self.did = speaker.did
        self._lock = asyncio.Lock()
        # 每次 设地址/播放/暂停/停止/切歌 加一；还在准备的播放发现它变了就不再叫音箱播放
        self._op_seq = 0
        # 放歌时的音量；叫了小爱后续播，音箱会停在小爱自己的音量，续播后设回这个
        self._music_volume: int | None = None

        # 传输状态
        self.transport_state = TRANSPORT_STATE_NO_MEDIA
        self.transport_status = TRANSPORT_STATUS_OK
        self.current_uri = ""
        self.current_uri_metadata = ""
        self.play_speed = "1"

        # 音量/静音
        self.volume = default_volume
        self._volume_at = 0.0                  # 记着的音量上次从音箱读到 / 设好的时间
        self._volume_refreshing = False
        self.mute = False
        self._pre_mute_volume = default_volume

        # 事件管理器 (由 DeviceServer 注入)
        self.event_manager = None
        # 代理 URL 生成函数 (由 DeviceServer 注入)
        self.proxy_url_func = None
        self.extract_url_func = None
        self._current_is_video = False
        # Seek 代理 URL 生成函数 (由 DeviceServer 注入)
        self.seek_url_func = None
        # 预缓冲函数 (由 DeviceServer 注入，SetAVTransportURI 时提前下载)
        self.pre_buffer_func = None
        # 代理中止回调 (由 DeviceServer 注入，替代双向引用)
        self.abort_proxy_func: Callable[[str], None] | None = None
        # 代理恢复回调 (由 DeviceServer 注入，暂停后恢复代理访问)
        self.resume_proxy_func: Callable[[str], None] | None = None

        # 位置追踪 (基于定时器的近似值)
        self._play_start_time: float = 0.0
        self._accumulated_time: float = 0.0
        self._track_duration: float = 0.0

        # Next URI
        self.next_uri: str = ""
        self.next_uri_metadata: str = ""
        
        # 播放状态检查任务
        self._play_check_task: asyncio.Task | None = None
        # play() 后的宽限期，在此时间之前轮询不覆盖 PLAYING 状态
        self._play_grace_until: float = 0.0
        # 用户主动暂停/停止标志：True 表示用户手动暂停/停止，不应自动续播
        self._user_stopped: bool = False
        # 最后一次接收 DLNA 控制命令的时间（用于检测控制端断开）
        self._last_control_time: float = 0.0
        # 检测 "音箱已停而渲染器被强制保持PAUSED" 的起始时间
        # 当此模式持续超过阈值时，判定控制端已断开并重置为空闲
        self._stuck_paused_since: float = 0.0
        # 标记是否已应用过默认音量（避免切歌时重复重置）
        self._volume_initialized: bool = False
        # 手机最后一次发“改变状态”的指令（播放/暂停/调音量等，不含 Get* 查询）的时间；
        # 自动续播用它判断等待期间手机有没有动过
        self._last_user_op_time: float = 0.0
        # close() 之后为 True：服务在关停，所有操作直接返回、不再叫音箱、不再建任务
        self._closed: bool = False
        # 自己起的零散任务（自动切歌、默认音量、通知等），留引用免得被回收，close() 时一起取消
        self._tasks: set[asyncio.Task] = set()

    def _spawn(self, coro) -> asyncio.Task | None:
        """起一个后台任务并留引用；关了就不再起"""
        if self._closed:
            coro.close()
            return None
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def close(self):
        """服务关停时调用（同步）：之后 play/seek/切歌都直接返回 False，取消自己的任务"""
        self._closed = True
        self._op_seq += 1          # 正在准备的播放回来一看序号变了也会放弃
        if self._play_check_task:
            self._play_check_task.cancel()
            self._play_check_task = None
        for t in list(self._tasks):
            t.cancel()
        self._tasks.clear()

    async def _retry_stop(self, my_op: int):
        """暂停/停止时小米云那一下失败：状态已经记成停了（轮询不会再纠正），
        万一音箱没因为断流停下就会一直放、手机却显示停了。过一会儿再叫一次停（只一次）"""
        await asyncio.sleep(_STOP_RETRY_SEC)
        if self._closed or my_op != self._op_seq or not self.speaker:
            return              # 这期间用户又操作了，或者关服务了
        try:
            ok = await self.speaker.stop()
            log.info(f"[{self.friendly_name}] 再叫一次停止：{'成功' if ok else '还是失败'}")
        except Exception as e:
            log.warning(f"[{self.friendly_name}] 再叫一次停止出错: {e!r}")

    async def _closed_after_play(self, ok: bool) -> bool:
        """叫音箱播放回来后服务已经关了（后台重启）：音箱正被叫去拉已经没了的地址，
        小爱会报“播放失败”，补叫一次停。返回是不是已经关了"""
        if not self._closed:
            return False
        if ok and self.speaker:
            try:
                await self.speaker.stop(also_pause=False)
            except Exception as e:
                log.warning(f"[{self.friendly_name}] 关服务后补叫停出错: {e!r}")
        return True

    def _unblock_proxy(self):
        """要叫音箱去拉地址之前放行代理（暂停/切歌时 abort 会把本音箱加进屏蔽名单，拉了会 403）"""
        if self.resume_proxy_func:
            self.resume_proxy_func(self.udn)

    # 视频格式扩展名列表
    VIDEO_EXTENSIONS = {'.mp4', '.mov', '.avi', '.mkv', '.flv', '.wmv', '.m4v', '.3gp', '.ts', '.mts', '.m2ts'}
    
    def _is_video_uri(self, uri: str) -> bool:
        """检查URI是否为视频文件"""
        uri_lower = uri.lower()
        # 检查常见的视频扩展名
        for ext in self.VIDEO_EXTENSIONS:
            if uri_lower.endswith(ext) or f"{ext}?" in uri_lower or f"{ext}&" in uri_lower:
                return True
        # 检查URL中的content-type提示
        if 'video/' in uri_lower:
            return True
        return False

    @staticmethod
    def _is_video_metadata(metadata: str) -> bool:
        """DIDL 元数据里声明是视频（res 的 protocolInfo 带 video/，或 upnp:class 是 videoItem）"""
        m = (metadata or "").lower()
        return ":video/" in m or "object.item.videoitem" in m

    def _video_play_url(self, position: float) -> str | None:
        if getattr(self, "_current_is_video", False) and self.extract_url_func and self.current_uri:
            return self.extract_url_func(self.current_uri, self.udn, position)
        return None

    def _needs_transcode(self) -> bool:
        """检查当前音箱是否需要转码（不支持无损格式的硬件）"""
        if not self.speaker:
            return False
        speaker_cfg = getattr(self.speaker, 'speaker', None)
        if not speaker_cfg:
            return False
        return getattr(speaker_cfg, 'hardware', '') in (
            getattr(speaker_cfg, '_NON_LOSSLESS_HARDWARE', set())
        )
    
    async def set_av_transport_uri(self, uri: str, metadata: str = "") -> bool:
        """设置媒体 URI (DLNA SetAVTransportURI)"""
        # 视频（比如 B 站投屏）不再拒收：播放时走「只取声音」的流式转码，
        # 也不预缓冲 —— 整个视频读进内存会把小内存的机器撑爆
        is_video = self._is_video_uri(uri) or self._is_video_metadata(metadata)
        if is_video:
            log.info(f"[{self.friendly_name}] 视频地址，播放时只取声音: {uri[:80]}...")

        self._op_seq += 1
        async with self._lock:
            self.current_uri = uri
            self.current_uri_metadata = metadata
            self.transport_state = TRANSPORT_STATE_STOPPED
            # 重置位置
            self._play_start_time = 0.0
            self._accumulated_time = 0.0
            self._track_duration = self._parse_duration_from_metadata(metadata)
            self._current_is_video = is_video
            log.info(f"[{self.friendly_name}] SetAVTransportURI: {uri}")
        # 提前开始缓冲音频（在 Play 之前下载，减少等待）
        if self.pre_buffer_func and not is_video:
            self.pre_buffer_func(uri)
        await self.notify_state_change()
        return True

    def on_media_started(self):
        """代理开始给音箱发这首的数据：从这时开始算进度。play_url 一返回就开始计时的话，
        音箱还在等下载 / 转码（大文件好几秒），计时比声音快，快放完时会把歌尾切掉"""
        if self.transport_state != TRANSPORT_STATE_PLAYING or self._play_start_time <= 0:
            return
        now = time.time()
        if 0 < now - self._play_start_time < 150:   # 代理最多等下载 120 秒，再留点转码的时间
            self._play_start_time = now

    async def _check_play_status(self):
        """定期检查播放状态，当歌曲接近结束时主动触发下一曲"""
        near_end_count = 0  # 连续检测到接近结尾的次数
        while True:
            await asyncio.sleep(1)
            async with self._lock:
                if self.transport_state != TRANSPORT_STATE_PLAYING:
                    break
                
                # 计算当前播放位置
                current_position = self._get_elapsed_time()
                
                # 如果有曲长信息，且接近结束（剩余1秒以内）
                # 需要连续2次检测确认，避免位置计算偏差导致误触发
                if self._track_duration > 0 and (self._track_duration - current_position) < 1.0:
                    near_end_count += 1
                    if near_end_count >= 2:
                        log.info(f"[{self.friendly_name}] 歌曲即将结束，剩余 {self._track_duration - current_position:.1f} 秒")
                        # 主动触发下一曲
                        self._spawn(self.next_track())
                        break
                else:
                    near_end_count = 0

    async def play(self) -> bool:
        """开始播放 (DLNA Play)"""
        if self._closed:
            return False
        if self.transport_state == TRANSPORT_STATE_PLAYING and self.current_uri:
            # 已经在放、也没有新歌（设了新地址状态会变成停止）：什么都不做。
            # 以前会按已放的时间快进、再叫音箱放一遍，白卡一下。放在加序号之前，免得把正在做的操作作废
            log.info(f"[{self.friendly_name}] Play: 已经在放，不用再放")
            return True
        # 恢复代理访问（暂停时会屏蔽，此处解除以便音箱重新拉取音频）
        self._unblock_proxy()

        needs_transcode = self._needs_transcode()
        play_url = None
        self._op_seq += 1
        my_op = self._op_seq

        async with self._lock:
            if not self.current_uri:
                log.warning(f"[{self.friendly_name}] Play 但没有设置 URI")
                return False
            if not self.speaker:
                log.error(f"[{self.friendly_name}] 无可用 speaker 控制器")
                return False

            # 取消之前的检查任务
            if self._play_check_task:
                self._play_check_task.cancel()
                self._play_check_task = None

            was_playing = self.transport_state == TRANSPORT_STATE_PLAYING
            self.transport_state = TRANSPORT_STATE_TRANSITIONING
            self._transition_op = self._op_seq   # 谁标的“切换中”
            self._user_stopped = False
            self._stuck_paused_since = 0.0
            log.info(f"[{self.friendly_name}] Play: {self.current_uri}")

            # 计算当前播放位置（用于从暂停位置继续播放）。只有“在放”时才加上开始到现在的时间：
            # 停止 / 暂停时开始时间应该是 0，万一哪条路没清掉，也不能把很久以前的开始时间算进来
            resume_position = self._accumulated_time
            if was_playing and self._play_start_time > 0:
                resume_position += time.time() - self._play_start_time

            # 通过本地代理转发 URL (避免音箱直接拉取远端长 URL 失败)
            play_url = self.current_uri
            video_url = self._video_play_url(resume_position)
            if video_url:
                play_url = video_url
                log.info(f"[{self.friendly_name}] 视频取声音 URL: {play_url}")
            elif self.proxy_url_func:
                play_url = self.proxy_url_func(self.current_uri, self.udn) or self.current_uri
                log.info(f"[{self.friendly_name}] 代理 URL: {play_url}")

            # 有累计播放时间就要从那里继续（快进）；生成快进地址要等缓冲、跑 ffmpeg，
            # 可能几十秒，放到锁外做（和 seek() 一样），不然这段时间状态轮询、暂停都被卡住
            need_seek = resume_position > 0 and self.seek_url_func and not video_url
            seek_uri = self.current_uri
            # 不知道曲长就传 0：快进只用 ffmpeg 按秒定位，不按比例截（以前按 3600 秒算比例，
            # 从错误的位置放）；ffmpeg 不行就从头放
            track_duration = self._track_duration if self._track_duration > 0 else 0.0

        seek_url = None
        if need_seek:
            log.info(f"[{self.friendly_name}] 从 {self._format_time(resume_position)} 继续播放")
            seek_url = await self.seek_url_func(seek_uri, resume_position, track_duration, self.udn)

        async with self._lock:
            if self._closed:
                return False
            if self._op_seq != my_op:
                # 等快进地址期间手机又发了停止/暂停/换歌，以后来的为准
                log.info(f"[{self.friendly_name}] 播放准备期间有新操作，放弃这次播放")
                if self.transport_state == TRANSPORT_STATE_TRANSITIONING:
                    self.transport_state = TRANSPORT_STATE_STOPPED
                return False
            if need_seek:
                if seek_url:
                    play_url = seek_url
                    log.info(f"[{self.friendly_name}] Seek URL: {play_url}")
                else:
                    # 拿不到快进地址只能从头播：位置也要清零，不然手机进度条停在旧位置，
                    # 而且到“曲长 - 旧位置”时就被当成快播完自动切歌
                    log.warning(f"[{self.friendly_name}] 拿不到快进地址，从头播放")
                    self._accumulated_time = 0.0
                    self._play_start_time = 0.0

            # 转码模式: 立即标记为 PLAYING 并设置宽限期
            # 让手机端先收到 PLAYING 通知，避免转码期间手机显示暂停
            # WAV 转码很快（1-2秒），8秒宽限期绰绰有余
            if needs_transcode:
                self.transport_state = TRANSPORT_STATE_PLAYING
                self._play_grace_until = time.time() + 8.0
                log.info(f"[{self.friendly_name}] 转码模式: 先返回 PLAYING 状态")

        # 转码模式: 释放锁后立即推送 PLAYING 给手机端
        if needs_transcode:
            await self.notify_state_change()

        # 发送实际播放指令
        async with self._lock:
            if self._closed:
                return False
            if self._op_seq != my_op:
                # 准备期间（seek 等缓冲、转码）手机又发了停止/暂停/换歌，以后来的为准
                log.info(f"[{self.friendly_name}] 播放准备期间有新操作，放弃这次播放")
                if self.transport_state == TRANSPORT_STATE_TRANSITIONING:
                    self.transport_state = TRANSPORT_STATE_STOPPED
                self._play_grace_until = 0.0
                return False
            success = await self.speaker.play_url(play_url)
            if await self._closed_after_play(success):
                return False
            if success:
                self.transport_state = TRANSPORT_STATE_PLAYING
                self._play_start_time = time.time()
                if not needs_transcode:
                    self._play_grace_until = time.time() + 8.0
                log.info(f"[{self.friendly_name}] 播放成功")
                self._play_check_task = self._spawn(self._check_play_status())
                self._spawn(self._apply_default_volume())
            else:
                self.transport_state = TRANSPORT_STATE_STOPPED
                self._play_start_time = 0.0       # 停了就别留开始时间，不然下次播放会算进续播位置
                self._play_grace_until = 0.0
                log.error(f"[{self.friendly_name}] 播放失败")
        await self.notify_state_change()
        return success

    async def _apply_default_volume(self):
        """播放开始后应用默认音量（仅首次连接时应用，切歌不重置）"""
        try:
            if getattr(self.config, 'follow_device_volume', False):
                return
            
            # 仅首次播放时应用默认音量，避免切歌时覆盖用户调整的音量
            if self._volume_initialized:
                return
            
            default_vol = getattr(self.config, 'default_volume', 50)
            if default_vol <= 0:
                return
                
            await asyncio.sleep(0.5)
            if self.speaker:
                await self.speaker.set_volume(default_vol)
                self.volume = default_vol
                self._music_volume = default_vol
                self._volume_initialized = True
                log.info(f"[{self.friendly_name}] 已应用默认音量: {default_vol}%")
                await self.notify_state_change()
        except Exception as e:
            log.error(f"[{self.friendly_name}] 应用默认音量失败: {e}")

    async def pause(self) -> bool:
        """暂停播放 (DLNA Pause)"""
        # 中止媒体代理连接，让音箱失去音频源后停止播放
        # 解决部分型号（如 L05C）通过 MiNA API 发送 stop/pause 无效的问题
        if self.abort_proxy_func:
            self.abort_proxy_func(self.udn)
        self._op_seq += 1

        async with self._lock:
            if not self.speaker:
                self.transport_state = TRANSPORT_STATE_PAUSED
                return True
            # 先记“用户暂停”再叫小米云：等它回话的 1～2 秒里音箱已经停了，轮询读到“停了”
            # 会当成小爱打断，排一次自动续播，过几秒自己又放起来
            self._user_stopped = True
            self._stuck_paused_since = time.time()
            success = await self.speaker.pause()
            # 小米云那一下失败也照样记成“用户暂停”：上面已经断了音频，音箱随后会停，
            # 不记的话轮询会当成被小爱打断，过几秒自己又放起来
            if self._play_start_time > 0:
                self._accumulated_time += time.time() - self._play_start_time
                self._play_start_time = 0.0
            self.transport_state = TRANSPORT_STATE_PAUSED
            self._user_stopped = True
            # 启动 idle 超时计时器，以便控制端断开后可以正常重置
            self._stuck_paused_since = time.time()
            # 取消播放状态检查任务
            if self._play_check_task:
                self._play_check_task.cancel()
                self._play_check_task = None
            if success:
                log.info(f"[{self.friendly_name}] 已暂停")
            else:
                log.warning(f"[{self.friendly_name}] 暂停时小米云调用失败，仍按用户暂停处理，稍后再叫一次停")
                self._spawn(self._retry_stop(self._op_seq))
        await self.notify_state_change()
        return success

    async def stop(self) -> bool:
        """停止播放 (DLNA Stop)"""
        # 立即中止所有活跃的媒体代理连接，防止音箱在断开后播放缓存残余
        if self.abort_proxy_func:
            self.abort_proxy_func(self.udn)

        # 停止后解除暂停屏蔽（暂停时会加入屏蔽集合）
        if self.resume_proxy_func:
            self.resume_proxy_func(self.udn)
        self._op_seq += 1

        async with self._lock:
            if not self.speaker:
                self.transport_state = TRANSPORT_STATE_STOPPED
                return True
            success = await self.speaker.stop()
            # 小米云那一下失败也照样记成“用户停止”（音频已经断了），免得被当成打断自动续播
            self.transport_state = TRANSPORT_STATE_STOPPED
            self._accumulated_time = 0.0
            self._play_start_time = 0.0
            self._user_stopped = True
            # 取消播放状态检查任务
            if self._play_check_task:
                self._play_check_task.cancel()
                self._play_check_task = None
            if success:
                log.info(f"[{self.friendly_name}] 已停止")
            else:
                log.warning(f"[{self.friendly_name}] 停止时小米云调用失败，仍按用户停止处理，稍后再叫一次停")
                self._spawn(self._retry_stop(self._op_seq))
        await self.notify_state_change()
        return success

    async def reset_to_idle(self):
        """重置为空闲状态（控制端断开连接后调用）"""
        async with self._lock:
            if self.transport_state == TRANSPORT_STATE_NO_MEDIA:
                return
            old_state = self.transport_state
            self.transport_state = TRANSPORT_STATE_NO_MEDIA
            self.current_uri = ""
            self.current_uri_metadata = ""
            self.next_uri = ""
            self.next_uri_metadata = ""
            self._accumulated_time = 0.0
            self._play_start_time = 0.0
            self._track_duration = 0.0
            self._user_stopped = False
            self._stuck_paused_since = 0.0
            self._volume_initialized = False
            if self._play_check_task:
                self._play_check_task.cancel()
                self._play_check_task = None
            log.info(f"[{self.friendly_name}] 控制端断开，重置为空闲 ({old_state})")
        await self.notify_state_change()

    async def seek(self, unit: str, target: str) -> bool:
        """Seek - 生成格式正确的 seeked 音频并重新播放
        
        耗时的 seek_url_func 调用在锁外执行，避免长时间持有锁导致
        轮询任务阻塞和位置计算混乱。
        """
        if self._closed:
            return False
        if unit == "REL_TIME":
            seconds = self._parse_time(target)
            # 记下操作序号：等快进地址的几秒里手机按了停止/暂停/换歌，拿到地址后就不再叫音箱放
            async with self._lock:
                self._op_seq += 1
                my_op = self._op_seq

            # 先在锁外生成 seek URL（耗时操作：等待缓冲+ffmpeg）
            seek_url = None
            current_uri = None
            duration = 0.0
            if getattr(self, "_current_is_video", False) and self.speaker and self.current_uri:
                seek_url = self._video_play_url(seconds)
            elif self.seek_url_func and self.speaker and self.current_uri:
                async with self._lock:
                    duration = self._track_duration
                    current_uri = self.current_uri
                # 不知道曲长（duration=0）也试：快进地址那边只用 ffmpeg 按秒定位，不按比例截
                if current_uri and (duration <= 0 or seconds < duration):
                    seek_url = await self.seek_url_func(
                        current_uri, seconds, duration, self.udn
                    )

            # 然后在锁内修改状态
            async with self._lock:
                if self._closed:
                    return False
                if self._op_seq != my_op:
                    log.info(f"[{self.friendly_name}] Seek to {target} 期间有了新操作（停止/暂停/换歌），这次快进作废")
                    return False
                if seek_url:
                    log.info(
                        f"[{self.friendly_name}] Seek to {target} "
                        f"({seconds:.1f}s/{self._track_duration:.1f}s)"
                    )
                    
                    # 保存当前状态，以便在暂停状态下恢复
                    was_playing = self.transport_state == TRANSPORT_STATE_PLAYING
                    was_paused = self.transport_state == TRANSPORT_STATE_PAUSED
                    
                    self.transport_state = TRANSPORT_STATE_TRANSITIONING
                    
                    self._transition_op = self._op_seq   # 谁标的“切换中”
                    
                    # 如果当前正在播放，先停止（马上就要放新地址，只停一次不再暂停，少叫一次小米云）
                    if was_playing:
                        await self.speaker.stop(also_pause=False)
                    if self._closed:
                        return False

                    # 暂停时快进：暂停把本音箱屏蔽了，不放行的话音箱拉快进地址会 403
                    self._unblock_proxy()
                    success = await self.speaker.play_url(seek_url)
                    if await self._closed_after_play(success):
                        return False
                    if success:
                        self._accumulated_time = seconds
                        
                        # 如果之前是暂停状态，seek后暂停在当前位置
                        if was_paused:
                            await self.speaker.pause()
                            # 和 pause() 一样重新屏蔽，防止不理暂停的型号接着拉
                            if self.abort_proxy_func:
                                self.abort_proxy_func(self.udn)
                            self._play_start_time = 0.0
                            self.transport_state = TRANSPORT_STATE_PAUSED
                            log.info(f"[{self.friendly_name}] Seek 成功（保持暂停）")
                        else:
                            self._play_start_time = time.time()
                            self.transport_state = TRANSPORT_STATE_PLAYING
                            # 停止 / 准备中快进等于开始放：清掉“用户停了”，补上快放完的检查
                            # （以前漏了，之后被小爱打断不会续播）
                            self._user_stopped = False
                            self._stuck_paused_since = 0.0
                            if self._play_check_task is None or self._play_check_task.done():
                                self._play_check_task = self._spawn(self._check_play_status())
                            # 音箱加载新地址要几秒，这段时间轮询读到“停了”不算
                            self._play_grace_until = time.time() + 8.0
                            log.info(f"[{self.friendly_name}] Seek 成功")
                    else:
                        # 音箱已经停了：位置停在停下的地方，开始时间清零（不然下次播放会算进续播位置）
                        if was_playing and self._play_start_time > 0:
                            self._accumulated_time += time.time() - self._play_start_time
                        self._play_start_time = 0.0
                        self.transport_state = TRANSPORT_STATE_STOPPED
                        log.error(f"[{self.friendly_name}] Seek 播放失败")
                    # 在锁外发送通知
                    self._spawn(self.notify_state_change())
                    return success

                # 拿不到快进地址：正在播（或正在准备播）时音箱还在原位置放，
                # 只改内部位置会让手机进度条和实际声音对不上，所以回失败、位置不动
                if self.transport_state in (TRANSPORT_STATE_PLAYING, TRANSPORT_STATE_TRANSITIONING):
                    log.warning(f"[{self.friendly_name}] Seek to {target} 失败：拿不到快进地址")
                    return False
                # 暂停 / 停止时：只记下位置（软 Seek），下次 play() 从这里续播；
                # play() 那时还拿不到快进地址会从头播并把位置清零
                self._accumulated_time = seconds
                self._play_start_time = 0.0
                log.info(f"[{self.friendly_name}] Seek to {target} (soft)")
                return True
        elif unit == "TRACK_NR":
            log.info(f"[{self.friendly_name}] Seek TRACK_NR={target} (ignored)")
            return True
        return False

    async def _give_up_transition(self, my_op: int):
        """切歌半路放弃：音箱已经停了，状态还是自己标的“切换中”就改成停止并通知手机。
        不改的话一直卡在切换中（轮询碰到切换中直接跳过）。
        序号变了说明有更新的操作（播放/停止/换歌），状态归它管，不动"""
        async with self._lock:
            if (self._closed or self._op_seq != my_op
                    or self.transport_state != TRANSPORT_STATE_TRANSITIONING):
                return
            self.transport_state = TRANSPORT_STATE_STOPPED
            # 音箱停了，位置停在停下的地方
            if self._play_start_time > 0:
                self._accumulated_time += time.time() - self._play_start_time
                self._play_start_time = 0.0
        self._spawn(self.notify_state_change())

    async def next_track(self, already_stopped: bool = False) -> bool:
        """播放下一曲。already_stopped=True：轮询发现音箱自己放完停了，不用再叫停止、也不用等它停"""
        if self._closed:
            return False
        if self.next_uri:
            self._op_seq += 1
            my_op = self._op_seq
            want_uri = self.next_uri
            # 先停音箱再放下一首要 1 秒多：先标成“切换中”，轮询读到“停了”不会再判一次自然播完又切一次
            async with self._lock:
                self.transport_state = TRANSPORT_STATE_TRANSITIONING
                self._transition_op = self._op_seq   # 谁标的“切换中”
            # 先停止当前播放
            if self.abort_proxy_func:
                self.abort_proxy_func(self.udn)
            if self.speaker and not already_stopped:
                await self.speaker.stop()
                log.info(f"[{self.friendly_name}] 已停止当前播放，准备切换到下一曲")
                # 增加延迟到 1.0s，确保音箱完全停止播放并清空硬件缓存
                await asyncio.sleep(1.0)
            if self._closed:
                return False
            if self._op_seq != my_op or self.next_uri != want_uri:
                # 等音箱停的这 1 秒里手机自己换了歌/停了，不能再用旧的「下一首」盖掉
                log.info(f"[{self.friendly_name}] 切下一曲期间有新操作，放弃自动切歌")
                await self._give_up_transition(my_op)
                return False

            # 更新播放信息
            self.current_uri = self.next_uri
            self.current_uri_metadata = self.next_uri_metadata
            self.next_uri = ""
            self.next_uri_metadata = ""
            self._accumulated_time = 0.0
            self._track_duration = self._parse_duration_from_metadata(
                self.current_uri_metadata
            )
            self._current_is_video = (self._is_video_uri(self.current_uri)
                                      or self._is_video_metadata(self.current_uri_metadata))

            success = False
            if self.speaker:
                play_url = self._video_play_url(0.0) or self.current_uri
                if play_url == self.current_uri and self.proxy_url_func:
                    play_url = self.proxy_url_func(self.current_uri, self.udn) or self.current_uri
                async with self._lock:
                    if self._op_seq != my_op or self._closed:
                        return False
                    self.transport_state = TRANSPORT_STATE_TRANSITIONING
                    self._transition_op = self._op_seq   # 谁标的“切换中”
                # 上面 abort 把本音箱加进了屏蔽名单，叫音箱拉新歌前要放行，不然 403
                self._unblock_proxy()
                success = await self.speaker.play_url(play_url)
                if await self._closed_after_play(success):
                    return False
                async with self._lock:
                    if self._op_seq != my_op:
                        # 等小米云回话这 1～2 秒里手机换了歌 / 暂停 / 停止：不能再标成“在放”，
                        # 以前标了以后手机再按播放被当成“已经在放”，音箱一直放着旧的下一首。
                        # 不在这里叫停：新操作自己会推新歌或停（这里叫停可能把它刚推的停掉）。
                        # 新操作没动状态（快进拿不到地址直接返回）：“切换中”还是这里标的，
                        # 按实际结果收尾，不然一直卡在切换中（轮询碰到切换中就跳过）
                        if (self.transport_state == TRANSPORT_STATE_TRANSITIONING
                                and getattr(self, "_transition_op", None) == my_op):
                            if success:
                                self.transport_state = TRANSPORT_STATE_PLAYING
                                self._play_start_time = time.time()
                                self._play_grace_until = time.time() + 8.0
                            else:
                                self.transport_state = TRANSPORT_STATE_STOPPED
                            self._spawn(self.notify_state_change())
                        return False
                    if success:
                        self.transport_state = TRANSPORT_STATE_PLAYING
                        self._user_stopped = False          # 暂停时按的下一首：不再算“用户暂停”
                        self._stuck_paused_since = 0.0
                        self._play_start_time = time.time()
                        # 音箱加载新歌要几秒，这段时间轮询读到“停了”不算
                        self._play_grace_until = time.time() + 8.0
                        # 启动播放状态检查任务
                        if self._play_check_task:
                            self._play_check_task.cancel()
                            self._play_check_task = None
                        self._play_check_task = self._spawn(self._check_play_status())
                    else:
                        self.transport_state = TRANSPORT_STATE_STOPPED
                        self._play_start_time = 0.0   # 停了，不留旧歌的开始时间
        else:
            # 没有预设下一首 — 模拟"自然播完"信号
            # 将位置设到曲末，让控制端判定为自然结束并自动推进播放列表
            # 先停止当前播放，确保不会卡在最后三秒
            success = True
            # 记下现在的序号和歌：等音箱停的时候手机可能已经换了新歌开始放，回来就不能再动状态。
            # 这里不加序号：快放完时自动走到这里，加了会把手机正在准备的播放作废
            my_op = self._op_seq
            my_uri = self.current_uri
            if self.speaker and not already_stopped:
                await self.speaker.stop()
                log.info(f"[{self.friendly_name}] 已停止当前播放，模拟自然播完")
                # 添加短暂延迟，确保音箱完全停止播放
                await asyncio.sleep(0.5)
            if self._closed:
                return False

            async with self._lock:
                if self._op_seq != my_op or self.current_uri != my_uri:
                    log.info(f"[{self.friendly_name}] 模拟自然播完期间手机有新操作，状态归新操作管")
                    return False
                if self._track_duration > 0:
                    self._accumulated_time = self._track_duration
                self._play_start_time = 0.0
                self.transport_state = TRANSPORT_STATE_STOPPED
                # 取消播放状态检查任务
                if self._play_check_task:
                    self._play_check_task.cancel()
                    self._play_check_task = None
            log.info(
                f"[{self.friendly_name}] 切歌: 无 next_uri，"
                f"模拟自然播完 (位置={self._format_time(self._accumulated_time)})"
            )
        await self.notify_state_change()
        return success

    async def previous_track(self) -> bool:
        """上一曲 (重新播放当前曲)"""
        if self._closed:
            return False
        self._op_seq += 1
        my_op = self._op_seq
        async with self._lock:
            self._accumulated_time = 0.0
            self._play_start_time = time.time()
        ok = True
        if self.speaker and self.current_uri:
            play_url = self._video_play_url(0.0) or self.current_uri
            if play_url == self.current_uri and self.proxy_url_func:
                play_url = self.proxy_url_func(self.current_uri, self.udn) or self.current_uri
            async with self._lock:
                if self._op_seq != my_op or self._closed:
                    return False
                self.transport_state = TRANSPORT_STATE_TRANSITIONING
                self._transition_op = self._op_seq   # 谁标的“切换中”
            # 暂停后按上一首：暂停时屏蔽了代理，要放行
            self._unblock_proxy()
            ok = await self.speaker.play_url(play_url)
            if await self._closed_after_play(ok):
                return False
            # 和下一首一样：音箱真的放了，状态、宽限期、进度检查都要跟上
            async with self._lock:
                if self._op_seq != my_op:
                    return False          # 等音箱回话时手机又按了别的
                if ok:
                    self.transport_state = TRANSPORT_STATE_PLAYING
                    self._user_stopped = False
                    self._stuck_paused_since = 0.0      # 和 play()、seek() 一样清掉暂停计时
                    self._play_start_time = time.time()
                    self._play_grace_until = time.time() + 8.0
                    if self._play_check_task:
                        self._play_check_task.cancel()
                    self._play_check_task = self._spawn(self._check_play_status())
                else:
                    self.transport_state = TRANSPORT_STATE_STOPPED
                    self._play_start_time = 0.0       # 没放起来，开始时间清零
        await self.notify_state_change()
        return ok

    async def set_next_av_transport_uri(self, uri: str, metadata: str = ""):
        """设置下一首的 URI"""
        self.next_uri = uri
        self.next_uri_metadata = metadata
        log.info(f"[{self.friendly_name}] SetNextAVTransportURI: {uri}")

    def get_current_transport_actions(self) -> str:
        """根据当前状态返回可用动作列表"""
        if self.transport_state == TRANSPORT_STATE_PLAYING:
            return "Pause,Stop,Seek,Next"
        elif self.transport_state == TRANSPORT_STATE_PAUSED:
            return "Play,Stop,Seek,Next"
        elif self.transport_state == TRANSPORT_STATE_STOPPED:
            return "Play,Seek"
        elif self.transport_state == TRANSPORT_STATE_NO_MEDIA:
            return ""
        return "Play,Pause,Stop,Seek,Next"

    def get_transport_info(self) -> dict:
        """获取传输信息 (DLNA GetTransportInfo)"""
        return {
            "CurrentTransportState": self.transport_state,
            "CurrentTransportStatus": self.transport_status,
            "CurrentSpeed": self.play_speed,
        }

    def get_position_info(self) -> dict:
        """获取位置信息 (DLNA GetPositionInfo)"""
        rel_time = self._get_elapsed_time()
        duration = self._track_duration

        return {
            "Track": "1" if self.current_uri else "0",
            "TrackDuration": self._format_time(duration),
            "TrackMetaData": self.current_uri_metadata,
            "TrackURI": self.current_uri,
            "RelTime": self._format_time(rel_time),
            "AbsTime": self._format_time(rel_time),
            "RelCount": "0",
            "AbsCount": "0",
        }

    def get_media_info(self) -> dict:
        """获取媒体信息 (DLNA GetMediaInfo)"""
        return {
            "NrTracks": "1" if self.current_uri else "0",
            "MediaDuration": self._format_time(self._track_duration),
            "CurrentURI": self.current_uri,
            "CurrentURIMetaData": self.current_uri_metadata,
            "NextURI": self.next_uri,
            "NextURIMetaData": self.next_uri_metadata,
            "PlayMedium": "NETWORK",
            "RecordMedium": "NOT_IMPLEMENTED",
            "WriteStatus": "NOT_IMPLEMENTED",
        }

    def get_transport_settings(self) -> dict:
        """获取传输设置 (DLNA GetTransportSettings)"""
        return {
            "PlayMode": "NORMAL",
            "RecQualityMode": "NOT_IMPLEMENTED",
        }

    async def set_volume(self, volume: int) -> bool:
        """设置音量"""
        volume = max(0, min(100, volume))
        if not self.speaker:
            self.volume = volume
            return True
        success = await self.speaker.set_volume(volume)
        if success:
            self.volume = volume
            self._volume_at = time.time()
            if volume > 0:
                self.mute = False
                self._music_volume = volume
        return success

    # 记着的音量多久算旧：旧了手机再查时，后台从音箱读一次
    _VOLUME_STALE_SEC = 30.0

    async def get_volume(self) -> int:
        """获取音量：直接回记着的值。手机隔一两秒就查一次，以前每次都打小米云；
        音箱上实际的音量由状态轮询（speaker_sync._sync_renderer_state）顺手更新进来。
        轮询只在放歌时跑：刚连上、没在放时记着的是配置的默认值，这时后台读一次真的"""
        if (self.speaker and not self._volume_refreshing
                and time.time() - self._volume_at > self._VOLUME_STALE_SEC):
            self._volume_refreshing = True
            if self._spawn(self._refresh_volume()) is None:
                self._volume_refreshing = False
        return self.volume

    async def _refresh_volume(self):
        started_at = self._volume_at
        try:
            # strict：读失败回 None，不拿上次记着的值（默认 50）冒充真音量
            v = await self.speaker.get_volume(strict=True)
            if self._volume_at != started_at:
                # 读的这段时间手机设了音量（或轮询更新了），读回来的是旧值，不要
                return
            if isinstance(v, int) and 0 < v <= 100 and not self.mute and v != self.volume:
                self.volume = v
                await self.notify_state_change()
        except Exception as e:
            log.debug(f"[{self.friendly_name}] 读音箱音量失败: {e!r}")
        finally:
            if self._volume_at == started_at:
                self._volume_at = time.time()  # 失败了也算读过，不一直打小米云
            self._volume_refreshing = False

    async def set_mute(self, mute: bool) -> bool:
        """设置静音"""
        if mute and not self.mute:
            self._pre_mute_volume = self.volume
            if self.speaker:
                success = await self.speaker.set_volume(0)
            else:
                success = True
        elif not mute and self.mute:
            if self.speaker:
                success = await self.speaker.set_volume(self._pre_mute_volume)
            else:
                success = True
        else:
            success = True
        if success:
            self.mute = mute
        return success

    def get_mute(self) -> bool:
        """获取静音状态"""
        return self.mute

    async def notify_state_change(self):
        """发送状态变更事件通知"""
        if not self.event_manager:
            return
        try:
            await self.event_manager.notify_all(
                transport_state=self.transport_state, volume=self.volume)
        except Exception as e:
            log.error(f"[{self.friendly_name}] 事件通知失败: {e}")

    def _get_elapsed_time(self) -> float:
        """获取当前播放已经过的秒数（知道曲长时不超过曲长：本地计时可能比音箱快一点）"""
        elapsed = self._accumulated_time
        if self.transport_state == TRANSPORT_STATE_PLAYING and self._play_start_time > 0:
            elapsed += time.time() - self._play_start_time
        if self._track_duration > 0:
            elapsed = min(elapsed, self._track_duration)
        return elapsed

    @staticmethod
    def _format_time(seconds: float) -> str:
        """将秒数转换为 HH:MM:SS 格式"""
        if seconds <= 0:
            return "00:00:00"
        total = int(seconds)
        h = total // 3600
        m = (total % 3600) // 60
        s = total % 60
        return f"{h:02d}:{m:02d}:{s:02d}"

    @staticmethod
    def _parse_time(time_str: str) -> float:
        """解析 HH:MM:SS 格式为秒数"""
        try:
            parts = time_str.split(":")
            if len(parts) == 3:
                h, m, s = parts
                return int(h) * 3600 + int(m) * 60 + float(s)
            elif len(parts) == 2:
                m, s = parts
                return int(m) * 60 + float(s)
        except (ValueError, IndexError):
            pass
        return 0.0

    @staticmethod
    def _parse_duration_from_metadata(metadata: str) -> float:
        """从 DIDL-Lite 元数据中解析 duration"""
        if not metadata:
            return 0.0
        try:
            # 查找 duration 属性: duration="HH:MM:SS" 或 duration="H:MM:SS.xxx"
            match = re.search(r'duration="([^"]+)"', metadata)
            if match:
                duration_str = match.group(1)
                # 去掉毫秒部分
                if "." in duration_str:
                    duration_str = duration_str.split(".")[0]
                return DLNARenderer._parse_time(duration_str)

            # 备选: 尝试解析 XML
            root = ET.fromstring(metadata)
            for elem in root.iter():
                duration = elem.get("duration")
                if duration:
                    if "." in duration:
                        duration = duration.split(".")[0]
                    return DLNARenderer._parse_time(duration)
        except Exception:
            pass
        return 0.0
