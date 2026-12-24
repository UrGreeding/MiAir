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


class SpeakerSyncMixin:
    """从 DeviceServer 拆出来的方法（原样搬过来），DeviceServer 继承它"""

    async def _poll_speaker_states(self):
        """定期轮询音箱实际播放状态，同步渲染器状态并发送事件通知"""
        try:
            while True:
                await asyncio.sleep(5)
                for udn, renderer in self.renderers.items():
                    if not renderer.speaker:
                        continue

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
                        continue

                    if not renderer.current_uri:
                        continue
                    try:
                        status = await asyncio.wait_for(
                            renderer.speaker.get_status(), timeout=10
                        )
                        await self._sync_renderer_state(udn, renderer, status)
                    except Exception as e:
                        log.warning(
                            f"[{renderer.friendly_name}] 轮询状态暂时失败 (网络或 API 超时): {e}"
                        )
        except asyncio.CancelledError:
            pass

    async def _sync_renderer_state(
        self, udn: str, renderer: DLNARenderer, status: dict
    ):
        """同步单个渲染器状态"""
        speaker_status = status.get("status", 0)
        new_state = {
            0: TRANSPORT_STATE_STOPPED,
            1: TRANSPORT_STATE_PLAYING,
            2: TRANSPORT_STATE_PAUSED,
        }.get(speaker_status, TRANSPORT_STATE_STOPPED)

        if renderer.transport_state == new_state:
            return

        old_state = renderer.transport_state

        # TRANSITIONING 保护：play()/seek() 正在执行中，轮询结果是过时的，跳过同步
        if old_state == TRANSPORT_STATE_TRANSITIONING:
            return

        # 宽限期内：音箱还没真正开始播放（转码中），不覆盖 PLAYING 状态
        if (
            renderer._play_grace_until > 0
            and time.time() < renderer._play_grace_until
            and old_state == TRANSPORT_STATE_PLAYING
            and new_state != TRANSPORT_STATE_PLAYING
        ):
            return

        # 跳过从 PAUSED 到 PLAYING 的状态更新
        if old_state == TRANSPORT_STATE_PAUSED and new_state == TRANSPORT_STATE_PLAYING:
            return

        renderer.transport_state = new_state
        log_message = self._handle_state_transition(
            udn, renderer, old_state, new_state
        )

        await renderer.notify_state_change()
        log.info(f"[{renderer.friendly_name}] 状态同步: {log_message}")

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

        if new_state == TRANSPORT_STATE_STOPPED and old_state in (
            TRANSPORT_STATE_PLAYING, TRANSPORT_STATE_PAUSED
        ):
            if renderer._play_start_time > 0:
                renderer._accumulated_time += time.time() - renderer._play_start_time
            renderer._play_start_time = 0.0
            renderer.transport_state = TRANSPORT_STATE_PAUSED

            if renderer._stuck_paused_since == 0.0:
                renderer._stuck_paused_since = time.time()

            if (
                self.config
                and self.config.auto_resume_on_interrupt
                and not renderer._user_stopped
                and (time.time() - renderer._stuck_paused_since) < 15
            ):
                if udn in self._resume_tasks:
                    self._resume_tasks[udn].cancel()
                delay = self.config.resume_delay_seconds
                self._resume_tasks[udn] = asyncio.create_task(
                    self._auto_resume_after_delay(udn, delay)
                )
                log.info(
                    f"[{renderer.friendly_name}] 将在 {delay} 秒后自动恢复播放"
                )
            return f"{old_state} -> PAUSED (保持位置)"

        if new_state == TRANSPORT_STATE_STOPPED:
            renderer._accumulated_time = 0.0
            renderer._play_start_time = 0.0

        return f"{old_state} -> {new_state}"

    async def _auto_resume_after_delay(self, udn: str, delay: int):
        """实验性功能：延迟后自动恢复播放"""
        try:
            scheduled_at = time.time()
            r0 = self.renderers.get(udn)
            music_vol = getattr(r0, "_music_volume", None) if r0 else None
            await asyncio.sleep(delay)
            renderer = self.renderers.get(udn)
            if not renderer:
                return
            if getattr(renderer, "_last_control_time", 0.0) > scheduled_at:
                # 等的这几秒里手机自己按过暂停/播放等，以手机为准
                log.info(f"[{renderer.friendly_name}] 等待期间手机有操作，不自动续播")
                return

            # 检查当前状态是否仍然是PAUSED
            if renderer.transport_state == TRANSPORT_STATE_PAUSED:
                log.info(f"[{renderer.friendly_name}] 自动恢复播放")
                ok = await renderer.play()
                if ok and music_vol is not None:
                    # 小爱说话用它自己的音量，续播后音箱停在那个音量，设回放歌时的
                    await asyncio.sleep(0.5)
                    if renderer._last_control_time <= scheduled_at:
                        if await renderer.set_volume(music_vol):
                            log.info(f"[{renderer.friendly_name}] 续播后音量设回 {music_vol}%")
                            await renderer.notify_state_change()
            
            # 清除任务引用
            if udn in self._resume_tasks:
                del self._resume_tasks[udn]
        except asyncio.CancelledError:
            # 任务被取消，正常情况
            pass
        except Exception as e:
            log.error(f"自动恢复播放失败: {e}")
