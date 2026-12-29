"""AirPlay 接收服务主模块

基于 airplay2-receiver 的核心逻辑，简化为仅接收音频并输出到 HTTP 流。
支持 AirPlay 1 (RAOP) 协议。
"""

import asyncio
import logging
import socket
import threading
import time
from typing import Callable


from miair.airplay.audio_stream import AudioStreamServer
from miair.airplay.mdns import AirPlayMDNS
from miair.airplay.playfair import PlayFair
from miair.config import Config
from miair.airplay.ports import alloc_port_slot, bind_preferred
from miair.airplay.rtp import NTPClockSync, PlaybackPacer
from miair.airplay.rtp_receiver import RtpReceiverMixin
from miair.airplay.rtsp_handler import RtspHandlerMixin

log = logging.getLogger("miair")


# ============================================================
# 核心数据结构
# ============================================================

class AirPlayServer(RtspHandlerMixin, RtpReceiverMixin):
    """AirPlay 音频接收服务器

    实现 AirPlay 1 (RAOP) 协议接收音频，解码后输出到 HTTP 音频流。
    """

    def __init__(self, hostname: str, device_name: str = "MiAir", shared_zeroconf=None, speaker_hardware: str = "",
                 port_key: str = "", id_seed: str = ""):
        self.hostname = hostname
        self.device_name = device_name
        self.speaker_hardware = speaker_hardware
        self._id_seed = id_seed
        self.device_id = self._generate_device_id()
        self.ipv4 = self._get_ipv4()

        # RTSP 服务器
        self.rtsp_port = 0
        self._rtsp_socket: socket.socket | None = None
        self._rtsp_thread: threading.Thread | None = None
        self._running = False

        self._port_base = alloc_port_slot(port_key or device_name)   # None = 全部随机（原行为）

        # 音频流服务器 - 统一使用 WAV 输出（零编码延迟，不卡顿）
        self._stream_server = AudioStreamServer(
            hostname, (self._port_base + 1) if self._port_base else 0, audio_format="wav")
        self.stream_port = 0

        # mDNS 广播
        self._mdns = AirPlayMDNS(hostname, device_name, self.device_id, 0, shared_zeroconf)

        # 音频解码
        self._codec_context = None
        self._resampler = None
        self._session_key: bytes | None = None
        self._session_iv: bytes | None = None
        self._session_iv16: bytes | None = None  # 预切片的 16 字节 IV，避免每包切片
        self._audio_format = 0
        self._sample_rate = 44100
        self._channels = 2
        self._fmtp_params: list[str] = []  # SDP fmtp 参数
        self._silence_frame: bytes = b'\x00' * 1408  # 默认 1 帧静音 (44100Hz/2ch/16bit/352spf)

        # 回调
        self.on_play_start: Callable | None = None
        self.on_play_stop: Callable | None = None
        self.on_volume_change: Callable[[float], None] | None = None

        # FairPlay
        self._playfair = PlayFair()
        self._fp_state = PlayFair.fairplay_s()
        self._fp_keymsg = None
        self._last_volume_db: float = -15.0  # 默认音量
        self._client_name: str = ""  # 连接的客户端设备名称
        self._is_playing: bool = False # 是否正在播放
        self._loop: asyncio.AbstractEventLoop | None = None  # 事件循环引用（用于跨线程回调）

        # RTP 状态跟踪（用于 FLUSH/RECORD 响应的 RTP-Info 头）
        self._last_rtp_seq: int = 0
        self._last_rtp_timestamp: int = 0
        # RTCP 重传请求
        self._rtcp_control_socket: socket.socket | None = None
        self._rtcp_control_addr: tuple | None = None  # iPhone 的 control 地址
        self._rtp_data_socket: socket.socket | None = None  # RTP 数据 socket（用于注入重传包）
        self._flush_flag = threading.Event()  # FLUSH 请求标志（跨线程通知）
        self._active_session = None   # 当前会话是哪条 RTSP 连接（见 _take_session）
        self._active_sock = None
        self.last_begin_at = 0.0      # 上次开始放（RECORD）的时间
        # 同时最多处理这么多条 RTSP 连接（局域网里谁都能连，不限的话开上千条能把文件句柄耗光）
        self._client_slots = threading.BoundedSemaphore(16)
        self._flush_point: tuple[int, int] | None = None   # FLUSH 的 (seq, rtptime)；None = 全清

        # 时间同步（新增）
        self._timing_pacer: PlaybackPacer | None = None
        self._clock_sync: NTPClockSync | None = None
        self._timing_client_addr: tuple | None = None  # iPhone timing 端口地址
        self._timing_socket: socket.socket | None = None
        self._timing_request_seq: int = 0
        self._rtsp_client_addr: tuple | None = None  # RTSP 客户端 IP

    def _generate_device_id(self) -> str:
        """生成设备 MAC 地址格式的 ID

        基于设备名生成唯一 ID，确保每个音箱有不同的 ID。
        """
        # 使用设备名的 hash 来生成伪 MAC 地址，确保每个设备名对应唯一的 ID
        import hashlib
        h = hashlib.md5((getattr(self, "_id_seed", "") or self.device_name).encode()).hexdigest()[:12]
        return ":".join(f"{h[i:i+2].upper()}" for i in range(0, 12, 2))

    @property
    def device_id_bin(self) -> bytes:
        """获取设备 ID 的二进制格式（6 字节）"""
        return int(self.device_id.replace(":", ""), base=16).to_bytes(6, "big")

    def _get_ipv4(self) -> str:
        """获取 AirPlay 认证使用的 IPv4，保持与服务发布地址一致。"""
        try:
            socket.inet_pton(socket.AF_INET, self.hostname)
            if self.hostname not in ("0.0.0.0", "127.0.0.1"):
                return self.hostname
        except OSError:
            pass
        return Config._detect_local_ip()

    @property
    def ipv4_bin(self) -> bytes:
        """获取 IPv4 地址的二进制格式（4 字节）"""
        return socket.inet_pton(socket.AF_INET, self.ipv4)

    @property
    def is_playing(self) -> bool:
        """是否正在播放"""
        return self._is_playing

    @property
    def client_name(self) -> str:
        """获取当前连接的客户端名称"""
        return self._client_name

    async def start(self):
        """启动 AirPlay 服务"""
        # 保存事件循环引用，供 RTSP 线程安全回调使用
        self._loop = asyncio.get_running_loop()

        # 启动音频流 HTTP 服务器
        await self._stream_server.start()
        self.stream_port = self._stream_server.port

        # 启动 RTSP 服务器
        self._rtsp_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._rtsp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        bind_preferred(self._rtsp_socket, self._port_base or 0)
        self._rtsp_socket.listen(5)
        self.rtsp_port = self._rtsp_socket.getsockname()[1]

        # 启动 mDNS 广播
        self._mdns.update_port(self.rtsp_port)
        self._mdns.start()

        self._running = True
        self._rtsp_thread = threading.Thread(target=self._rtsp_loop, daemon=True)
        self._rtsp_thread.start()

        log.info(f"AirPlay 服务已启动: {self.device_name}")
        log.info(f"  RTSP 端口: {self.rtsp_port}")
        log.info(f"  音频流: {self._stream_server.stream_url}")

    async def stop(self):
        """停止 AirPlay 服务"""
        self._running = False
        if self._rtsp_socket:
            self._rtsp_socket.close()
        # 注销广播是同步的（要等广播发完、等线程，1 秒多），放到线程里做，不卡网页和监控
        await asyncio.to_thread(self._mdns.stop)
        await self._stream_server.stop()
        log.info("AirPlay 服务已停止")

    def _rtsp_loop(self):
        """RTSP 主循环"""
        while self._running:
            try:
                client_sock, client_addr = self._rtsp_socket.accept()
                if not self._client_slots.acquire(blocking=False):
                    log.warning(f"RTSP 连接太多，拒绝: {client_addr}")
                    client_sock.close()
                    continue
                handler = threading.Thread(
                    target=self._handle_rtsp_client_slot,
                    args=(client_sock, client_addr),
                    daemon=True,
                )
                handler.start()
            except OSError as e:
                if not self._running:
                    break
                # 句柄一时用完、连接被对方中止这类：歇一下接着收（以前直接退出，
                # 广播还在、手机看得到却再也连不上，要重启服务）
                log.warning(f"RTSP accept 出错（{e}），0.5 秒后接着收")
                time.sleep(0.5)
            except Exception as e:
                log.error(f"RTSP accept error: {e}")

    def _handle_rtsp_client_slot(self, sock, addr):
        try:
            self._handle_rtsp_client(sock, addr)
        finally:
            self._client_slots.release()

    def _safe_call_on_play_stop(self):
        """线程安全地调用 on_play_stop 回调
        
        从同步 RTSP 线程中安全地触发可能涉及异步操作的回调。
        使用 start() 时保存的事件循环引用，避免 Python 3.12 中
        asyncio.get_event_loop() 在非主线程不可靠的问题。
        """
        if not self.on_play_stop:
            return
        try:
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(self.on_play_stop)
            else:
                self.on_play_stop()
        except Exception as e:
            log.error(f"on_play_stop error: {e}")

    # 和 mdns.py 里广播的一致：AirPlay 1 纯音频（AirPort Express）
    _INFO_FEATURES = (1 << 9) | (1 << 14) | (1 << 18) | (1 << 19) | (1 << 20) | (1 << 22) | (1 << 23) | (1 << 27)


