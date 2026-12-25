"""DLNA HTTP 服务 - 处理设备描述、SOAP 控制和事件订阅"""

import asyncio
import logging
from typing import TYPE_CHECKING

import aiohttp
from aiohttp import web

from miair.dlna.eventing import EventManager
from miair.dlna.media_buffer import MediaBuffer
from miair.dlna.renderer import DLNARenderer
from miair.dlna.audio_seek import AudioSeekMixin
from miair.dlna.media_proxy import MediaProxyMixin
from miair.dlna.speaker_sync import SpeakerSyncMixin
from miair.dlna.transcode import TranscodeMixin
from miair.dlna.upnp_handlers import UpnpHandlersMixin

if TYPE_CHECKING:
    from miair.config import Config

log = logging.getLogger("miair")


class DeviceServer(MediaProxyMixin, TranscodeMixin, AudioSeekMixin, UpnpHandlersMixin, SpeakerSyncMixin):
    """DLNA HTTP 服务器"""

    def __init__(self, hostname: str, dlna_port: int, config: "Config | None" = None):
        self.hostname = hostname
        self.dlna_port = dlna_port
        self.config = config
        self.renderers: dict[str, DLNARenderer] = {}  # udn -> DLNARenderer
        self.event_managers: dict[str, EventManager] = {}  # udn -> EventManager
        self.app = web.Application()
        self._runner = None
        self._poll_task: asyncio.Task | None = None
        # 音频缓冲系统
        self._media_buffers: dict[str, MediaBuffer] = {}  # buffer_id -> MediaBuffer
        self._proxy_tokens: dict[str, tuple[str, int, str]] = {}  # token -> (buffer_id, start_byte, udn)
        self._url_to_buffer: dict[str, str] = {}  # remote_url -> buffer_id (最新的)
        self._buffers_lock = asyncio.Lock()  # 保护上述三个字典的并发访问
        self._proxy_session: aiohttp.ClientSession | None = None
        self._ffmpeg_path: str | None = None
        self._ffmpeg_checked: bool = False
        # seek 缓冲的创建时间戳，用于 TTL 清理
        self._buffer_created_time: dict[str, float] = {}  # buffer_id -> time.time()
        # 缓冲最后被代理访问的时间，保护正在被流式传输的缓冲不被清理
        self._buffer_last_accessed: dict[str, float] = {}  # buffer_id -> time.time()
        # 实验性功能：打断后续播
        self._resume_tasks: dict[str, asyncio.Task] = {}  # udn -> resume task
        # 追踪活跃的代理任务，用于强制中止
        self._active_proxy_tasks: dict[str, set[asyncio.Task]] = {} # udn -> set of tasks
        # 暂停中屏蔽集合：暂停时加入，播放/停止时移除，阻止音箱重连拉取音频
        self._paused_proxy_udns: set[str] = set()
        # 周期性缓冲清理任务
        self._buffer_cleanup_task: asyncio.Task | None = None
        # 内存上限: 缓冲总大小不超过 48MB（原来 200MB，比容器的 128MB 还大，
        # 投几首无损歌就可能被系统杀掉；单首超过 40MB 的不缓冲，见 media_buffer._MAX_BYTES）
        self._max_buffer_memory = 48 * 1024 * 1024
        # fire-and-forget 任务集合
        self._background_tasks: set[asyncio.Task] = set()
        # stop() 之后为 True：不再新建下载 session、缓冲、代理/快进地址
        self._stopped = False
        self._setup_routes()

    def _setup_routes(self):
        """配置路由"""
        self.app.router.add_get(
            "/device/{udn}/description.xml", self._handle_description
        )
        self.app.router.add_get(
            "/device/{udn}/AVTransport.xml", self._handle_avtransport_scpd
        )
        self.app.router.add_get(
            "/device/{udn}/RenderingControl.xml", self._handle_rendering_control_scpd
        )
        self.app.router.add_get(
            "/device/{udn}/ConnectionManager.xml", self._handle_connection_manager_scpd
        )
        self.app.router.add_post(
            "/device/{udn}/AVTransport/control", self._handle_control
        )
        self.app.router.add_post(
            "/device/{udn}/RenderingControl/control", self._handle_control
        )
        self.app.router.add_post(
            "/device/{udn}/ConnectionManager/control", self._handle_control
        )
        # 事件订阅 - 使用通配路由处理 SUBSCRIBE/UNSUBSCRIBE
        self.app.router.add_route(
            "SUBSCRIBE", "/device/{udn}/{service}/event", self._handle_subscribe
        )
        self.app.router.add_route(
            "UNSUBSCRIBE", "/device/{udn}/{service}/event", self._handle_unsubscribe
        )
        # 媒体代理 (音箱从此拉取音频流)
        self.app.router.add_get("/media/{token}", self._handle_media_proxy)
        # 视频只取声音：边下边转 mp3 流，不把整个视频读进内存
        self.app.router.add_get("/extract/{token}", self._handle_audio_extract)

    def register_renderer(self, renderer: DLNARenderer):
        """注册渲染器"""
        self.renderers[renderer.udn] = renderer
        em = EventManager()
        self.event_managers[renderer.udn] = em
        renderer.event_manager = em
        renderer.proxy_url_func = self.create_proxy_url
        renderer.extract_url_func = self.create_extract_url
        renderer.seek_url_func = self.create_seek_url
        renderer.pre_buffer_func = self.start_buffering
        renderer.abort_proxy_func = self.abort_proxy_for_renderer
        renderer.resume_proxy_func = self.resume_proxy_for_renderer

    # ---- 音频缓冲/代理系统 ----

    # ---- 音频格式检测 ----

    # ---- ffmpeg seek ----

    # ---- 纯 Python 格式感知 seek ----

    # ---- 视频只取声音（DLNA 投视频，比如 B 站） ----

    async def start(self):
        """启动 HTTP 服务"""
        # 启动所有事件管理器
        for em in self.event_managers.values():
            em.start_cleanup()

        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "0.0.0.0", self.dlna_port)
        await site.start()
        log.info(f"DLNA HTTP 服务已启动: http://0.0.0.0:{self.dlna_port}")

        # 启动状态轮询
        self._poll_task = asyncio.create_task(self._poll_speaker_states())

        # 启动周期性缓冲清理
        self._buffer_cleanup_task = asyncio.create_task(self._periodic_buffer_cleanup())

    async def stop(self):
        """停止 HTTP 服务"""
        # 先立标志：停的过程中和之后，还在跑的播放/快进拿不到新地址，也不会再建 session
        self._stopped = True
        # 正在推流的连接先断掉（取声音的 ffmpeg 一直在推，等网页框架自己关会超时，旧的还在跑）
        for udn in list(self._active_proxy_tasks):
            self.abort_proxy_for_renderer(udn)
        # 停止轮询
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass

        # 停止周期性缓冲清理
        if self._buffer_cleanup_task:
            self._buffer_cleanup_task.cancel()
            try:
                await self._buffer_cleanup_task
            except asyncio.CancelledError:
                pass

        # 取消所有 background tasks
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()

        # 取消所有恢复任务（添加超时）
        if self._resume_tasks:
            for task in self._resume_tasks.values():
                task.cancel()
            # 等待所有任务完成或超时
            try:
                await asyncio.wait_for(
                    asyncio.gather(*self._resume_tasks.values(), return_exceptions=True),
                    timeout=2.0
                )
            except asyncio.TimeoutError:
                log.warning("恢复任务取消超时")
            self._resume_tasks.clear()

        for em in self.event_managers.values():
            await em.stop()
        self._cleanup_all_buffers()
        if self._proxy_session and not self._proxy_session.closed:
            await self._proxy_session.close()
        self._proxy_session = None
        if self._runner:
            # 添加超时，避免卡住
            try:
                await asyncio.wait_for(self._runner.cleanup(), timeout=3.0)
            except asyncio.TimeoutError:
                log.warning("DLNA HTTP 服务关闭超时")
        log.info("DLNA HTTP 服务已停止")
