"""AirPlay 音频 HTTP 流输出

将解码后的 PCM 音频数据转换为 HTTP 音频流，供小爱音箱播放。
支持两种输出格式:
- MP3: 兼容性好，适用于 L05B/L05C/LX06/L16A 等不支持 WAV 的音箱
- WAV: 零编码延迟，直接输出 PCM，适用于大多数音箱
"""

import array
import asyncio
from collections import deque
import logging
import queue
import struct
import subprocess
import threading
import time
import warnings

from aiohttp import web

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)   # 3.12 里还在，C 实现，变速很省
    try:
        import audioop
    except ImportError:            # 3.13 起没了（可装 audioop-lts）；没有就不慢慢消，只靠扔
        audioop = None

log = logging.getLogger("miair")

# --- 队列参数 ---
# 上限 5 秒的声音（比下面 3 秒的追延迟门槛大，平时由追延迟管）。原来只有 0.8s：音箱那边 Wi-Fi 一卡、拉流慢了不到一秒，
# 就一次扔掉 0.2s 声音，听起来就是「卡一下」。平时队列是空的（音箱拉得比实时快），
# 加大上限不增加正常延迟。按字节（时长）算，不按块数：AirPlay 1 一块 8ms，
# shairport 那边一次读 32ms，按块数的话同一个上限时长差 4 倍。
_QUEUE_MAX_SEC = 5.0

# 音箱连着却卡住（Wi-Fi 一顿）时，积压超过 3 秒就扔掉旧的、只留 1.5 秒。
# 门槛原来是 0.5 秒 / 留 0.2 秒：音箱一阵一阵收、Wi-Fi 顿零点几秒就会超，10 分钟扔了 17 次，
# 每扔一次就是一下卡顿（2026-12-24 19:00）。先保证流畅：顿一两秒的积压留着，真卡久了才追。
# 不扔的话音箱恢复后从最旧的放起，又只按实时速度放，存下的几秒就成了一直在的延迟，
# 卡一次多一截（2026-12-24 B 站：卡两次延迟从 2 秒涨到 4 秒）。宁可跳一小段，也要追回来。
# 音箱还没连上时不扔（刚开始播放、推送还在路上），免得把歌的开头剪掉。
_CATCHUP_HIGH_SEC = 3.0
_CATCHUP_KEEP_SEC = 1.5
# 没到扔的门槛的积压：音箱只按实时速度拉，自己消不掉，会一直多出几秒延迟（23:09 量到 3～4 秒）。
# 积压超过 0.5 秒就把声音加快 1%（音调高约 17 音分，听不出来），消到 0.35 秒停。
# 不扔、不跳，3 秒积压大约 5 分钟消完。
_DRAIN_START_SEC = 0.5
_DRAIN_STOP_SEC = 0.35
_DRAIN_SPEEDUP = 0.01
# 音箱连上时先把积压削到 0.3 秒再发：连上之前（等小米云转一圈，1～3 秒）积下的，音箱一连上
# 会一口气全拉走存进它自己的缓冲，miair 这边马上空了，加速、扔旧都管不着，
# 这一两秒就一直藏在音箱里（2026-12-24 B 站声音比画面晚）。代价是开头少放这一两秒。
_CONNECT_KEEP_SEC = 0.3
# 暂停/快进时 shairport 会一秒多什么都不出，再一下子补来一截。音箱没东西可放就停下重新缓冲，
# 从此一直晚一秒多（每快进一次多晚一次）。断档超过这么久就补静音，让音箱一直有得放；
# 声音回来后，补了多少就从积压里扣回多少（最多扣到只剩 _GAP_KEEP_SEC），总量和真实时间对得上
_GAP_FILL_SEC = 0.25
_GAP_KEEP_SEC = 0.1
# 声音回来后多长时间里按到达速度扣回补的静音（补来的那截是零点几秒内陆续到的）
_GAP_SETTLE_SEC = 2.0


# 落后这么多才算“音箱卡住了”、不追：一阵一阵拉流的音箱两次之间常隔零点几秒到一秒多，照常补
_GAP_STALL_SEC = 2.0


def gap_fill_span(now: float, last_rx: float, filled_upto: float | None,
                  bps: int, frame: int) -> tuple[int, float | None]:
    """断档时这一次该补多少字节静音，回 (字节数, 补到哪个时间点)。
    平常从上次补到的地方补到现在；但落后太多（音箱卡着不拉、这边没机会补）时不追：
    一口气补几秒静音会全塞进音箱，这截不在队列里，加速、扔旧都管不到，之后声音一直晚那么多。
    这时从“现在往前一个补静音间隔”接着补"""
    start = last_rx if filled_upto is None else filled_upto
    if now - start > _GAP_STALL_SEC:
        start = max(start, now - _GAP_FILL_SEC)
    n = int((now - start) * bps) // frame * frame
    if n <= 0:
        return 0, filled_upto
    return n, start + n / bps
# 发给音箱的那一步：一次最多交 0.1 秒；系统发送缓存固定 32KB（不让它自己涨到几 MB）、
# aiohttp 的写缓冲 16KB。这几处加起来不到半秒，卡住时声音只能堆在上面那个会扔旧的队列里（不然积压藏在这几处，门槛就管不住了）。
_BATCH_MAX_SEC = 0.1
_SOCK_SNDBUF = 32 * 1024
# 写给音箱的一块这么久还写不出去，就当音箱没了（突然断电、Wi-Fi 掉线不会正常断开，
# 不管的话要等十几分钟系统才判定连接超时，这期间一直以为音箱还连着）。
# 小爱说话时音箱会断开连接，不会卡在这里，所以给宽一点。
_WRITE_TIMEOUT_SEC = 15.0
_WRITE_BUF_HIGH = 16 * 1024


def ts_before(a: int, b: int) -> bool:
    """RTP 时间戳 a 是否在 b 之前（32 位回绕）"""
    return ((a - b) & 0xFFFFFFFF) >= 0x80000000


class PcmQueue:
    """按字节数封顶的 PCM 队列（线程安全）。满了从最旧的扔，扔到 3/4 以下，最新的总能放进去。

    方法名和 queue.Queue 一样（get / get_nowait / put_nowait），None 是结束标记，不占字节。
    每块可以带 RTP 时间戳（AirPlay 1 有，FLUSH 按它只扔旧的；shairport 那边没有）。
    """

    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.queued_bytes = 0
        self.peak_bytes = 0      # 上次 take_peak 以来积压最多的时候（运行监控用）
        self._dq: deque[tuple[bytes | None, int | None]] = deque()
        self._cv = threading.Condition()

    def put_nowait(self, item: bytes | None) -> None:
        with self._cv:
            self._dq.append((item, None))
            if item:
                self.queued_bytes += len(item)
            self._cv.notify()

    def put_pcm(self, data: bytes, ts: int | None = None) -> int:
        """放一块 PCM，返回因为超上限扔掉的字节数"""
        dropped = 0
        with self._cv:
            if self.queued_bytes + len(data) > self.max_bytes:
                target = self.max_bytes * 3 // 4 - len(data)
                while self._dq and self.queued_bytes > target and self._dq[0][0] is not None:
                    old, _ = self._dq.popleft()
                    self.queued_bytes -= len(old)
                    dropped += len(old)
            self._dq.append((data, ts))
            self.queued_bytes += len(data)
            if self.queued_bytes > self.peak_bytes:
                self.peak_bytes = self.queued_bytes
            self._cv.notify()
        return dropped

    def take_peak(self) -> int:
        """读出上次以来积压最多时的字节数，并从现在的积压重新算起"""
        with self._cv:
            p = max(self.peak_bytes, self.queued_bytes)
            self.peak_bytes = self.queued_bytes
            return p

    def trim_to(self, keep_bytes: int) -> int:
        """从最旧的扔，直到剩下不超过 keep_bytes，返回扔掉的字节数（结束标记不动）"""
        dropped = 0
        with self._cv:
            while self._dq and self.queued_bytes > keep_bytes and self._dq[0][0] is not None:
                old, _ = self._dq.popleft()
                self.queued_bytes -= len(old)
                dropped += len(old)
        return dropped

    def drop_front_while(self, is_old) -> int:
        """从最旧的开始扔，直到遇到 is_old(ts) 为假的那块（队列按时间排，旧的都在前面）"""
        n = 0
        with self._cv:
            while self._dq and self._dq[0][0] is not None and is_old(self._dq[0][1]):
                old, _ = self._dq.popleft()
                self.queued_bytes -= len(old)
                n += 1
        return n

    def _pop(self) -> bytes | None:
        item, _ = self._dq.popleft()
        if item:
            self.queued_bytes -= len(item)
        return item

    def get(self, timeout: float | None = None) -> bytes | None:
        with self._cv:
            if not self._dq:
                self._cv.wait(timeout)
                if not self._dq:
                    raise queue.Empty
            return self._pop()

    def get_nowait(self) -> bytes | None:
        with self._cv:
            if not self._dq:
                raise queue.Empty
            return self._pop()

    def clear(self) -> None:
        with self._cv:
            self._dq.clear()
            self.queued_bytes = 0


class AudioStreamServer:
    """HTTP 音频流服务器

    接收 PCM 音频数据，通过 HTTP 提供给小爱音箱播放。
    根据音箱型号选择 MP3 (ffmpeg 转码) 或 WAV (直接输出) 格式。
    """

    def __init__(self, hostname: str, port: int = 0, audio_format: str = "wav"):
        self.hostname = hostname
        self.port = port
        self._audio_format = audio_format  # "mp3" or "wav"
        self._dropped_ms = 0
        self._drop_logged_at = 0.0      # 丢弃的警告最多 10 秒记一次（音箱没在拉时每 0.8 秒一条，刷屏）
        self._drop_unlogged_ms = 0
        self._catchup_ms = 0            # 为了追回延迟扔掉的（累计）
        self._catchup_unlogged_ms = 0
        self._catchup_logged_at = 0.0
        self._drain_on = False           # 正在加快 1% 消积压
        self._drain_state = None         # audioop.ratecv 跨块的状态（接得上，不出咔哒声）
        self._drained_bytes = 0          # 这一轮加速省掉的字节
        self._drain_last: bytes = b""    # 加速时最后一帧（停下时接缝用）
        self._app = web.Application()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

        self._sample_rate = 44100
        self._channels = 2
        self._sample_width = 2  # 16-bit
        self._audio_queue = PcmQueue(self._queue_max_bytes())
        # FLUSH 之后：时间戳在这之前的（和补的静音）都不要了，直到第一块新的进来
        self._drop_before_ts: int | None = None
        self._active = False
        self._abort = False
        self._session_id = int(time.time())
        self._clients = 0               # 正在拉流的连接数（音箱重连时新旧会短暂并存）
        # 第几个连接：音箱重连时新的接手，旧的那个自己退出。原来旧连接收尾时设
        # self._abort = True，把刚连上的新连接也一起掐断；新旧并存时两边还会轮流从队列拿，
        # 一边一半，声音是碎的
        self._conn_gen = 0
        self._client_lock = threading.Lock()

        self._setup_routes()

    def _setup_routes(self):
        if self._audio_format == "mp3":
            self._app.router.add_get("/airplay/stream.mp3", self._handle_stream_mp3)
        else:
            self._app.router.add_get("/airplay/stream.wav", self._handle_stream_wav)

    @property
    def stream_url(self) -> str:
        ext = "mp3" if self._audio_format == "mp3" else "wav"
        return f"http://{self.hostname}:{self.port}/airplay/stream.{ext}?sid={self._session_id}"

    async def start(self):
        self._runner = web.AppRunner(self._app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "0.0.0.0", self.port)
        try:
            await self._site.start()
        except OSError as e:
            if not self.port:
                raise
            # 指定了固定端口但被占用：退回随机端口，别让整个 AirPlay 起不来
            log.warning(f"音频流端口 {self.port} 绑定失败（{e}），改用随机端口")
            self._site = web.TCPSite(self._runner, "0.0.0.0", 0)
            await self._site.start()
        self.port = self._site._server.sockets[0].getsockname()[1]
        log.info(f"AirPlay 音频流服务器: http://{self.hostname}:{self.port} (格式: {self._audio_format})")

    async def stop(self):
        self._active = False
        self._audio_queue.put_nowait(None)
        if self._runner:
            await self._runner.cleanup()

    def set_audio_params(self, sample_rate: int, channels: int, sample_width: int = 2):
        self._sample_rate = sample_rate
        self._channels = channels
        self._sample_width = sample_width
        self._audio_queue.max_bytes = self._queue_max_bytes()

    def _bytes_per_sec(self) -> int:
        return self._sample_rate * self._channels * self._sample_width

    def backlog_peak_sec(self) -> float | None:
        """上次读以来 miair 手里积压最多时有几秒声音（运行监控每分钟读一次）；没在推流返回 None"""
        peak = self._audio_queue.take_peak()
        if not self._active:
            return None
        return round(peak / self._bytes_per_sec(), 2)

    def _queue_max_bytes(self) -> int:
        return int(_QUEUE_MAX_SEC * self._bytes_per_sec())

    def start_streaming(self):
        self._active = True
        self._abort = False
        self._session_id = int(time.time())
        self._drop_before_ts = None
        self._audio_queue.clear()
        self._drain_reset()
        log.info(f"音频流: 开始接收 PCM 数据 (格式: {self._audio_format})")

    def stop_streaming(self):
        self._active = False
        self._abort = True
        self._audio_queue.clear()
        self._audio_queue.put_nowait(None)
        log.info("音频流: 停止接收 PCM 数据")

    def _is_old(self, ts: int | None, mark: int) -> bool:
        # 时间戳 0 = 补的静音帧：FLUSH 之后、新声音来之前补的也不要
        return ts is not None and (ts == 0 or ts_before(ts, mark))

    def flush_before(self, rtptime: int) -> None:
        """AirPlay 1 FLUSH 带了位置：这之前的不要了，之后的是新的、要留着。
        原来整个队列清空（还换会话号），FLUSH 晚到一点就把已经进来的新声音一起清掉。"""
        self._drop_before_ts = rtptime
        n = self._audio_queue.drop_front_while(lambda ts: self._is_old(ts, rtptime))
        if n:
            log.info(f"音频流: FLUSH 扔掉 {n} 块旧声音")

    def flush_all(self) -> None:
        """FLUSH 没给位置：队列全清（不换会话号，音箱接着拉同一个地址）"""
        self._drop_before_ts = None
        self._audio_queue.clear()

    def write_pcm(self, data: bytes, ts: int | None = None):
        """写入 PCM 音频数据 — 非阻塞，队列满时批量丢弃旧数据腾出空间。
        ts：这块的 RTP 时间戳（AirPlay 1 传，FLUSH 用；0 = 补的静音）"""
        if not self._active:
            return
        mark = self._drop_before_ts
        if mark is not None and ts is not None:
            if self._is_old(ts, mark):
                return
            self._drop_before_ts = None      # 新的来了，之后照常
        if self._has_clients:
            data = self._drain(data)
        dropped = self._audio_queue.put_pcm(data, ts)
        if self._has_clients:
            self._catch_up()
        if dropped:
            ms = dropped * 1000 // self._bytes_per_sec()
            self._dropped_ms += ms
            self._drop_unlogged_ms += ms
            now = time.time()
            if now - self._drop_logged_at >= 10.0:
                if self._has_clients:
                    log.warning(f"音频流: 音箱拉流跟不上，丢弃约 {self._drop_unlogged_ms}ms"
                                f"（累计 {self._dropped_ms}ms）")
                else:
                    # 叫小爱时、续播前音箱不拉流，满了清掉是正常的
                    log.info(f"音频流: 音箱没在拉流，清掉积压约 {self._drop_unlogged_ms}ms")
                self._drop_logged_at, self._drop_unlogged_ms = now, 0

    @property
    def _has_clients(self) -> bool:
        return self._clients > 0

    @_has_clients.setter
    def _has_clients(self, v: bool) -> None:   # 测试里直接设
        self._clients = 1 if v else 0

    def _drain_reset(self) -> None:
        self._drain_on, self._drain_state, self._drained_bytes = False, None, 0
        self._drain_last = b""

    def _smooth_join(self, data: bytes) -> bytes:
        """加速停下换回原样时，变速那边落后 1～2 个采样，接缝处会有一个小台阶。
        开头 64 帧从上一帧平滑过渡过来，把台阶抹平（只处理 16 位）。"""
        last = self._drain_last
        fw = self._sample_width * self._channels
        if self._sample_width != 2 or len(last) != fw or len(data) < fw:
            return data
        a = array.array("h", data[: len(data) - len(data) % fw])
        prev = array.array("h", last)
        ch = self._channels
        n = min(64, len(a) // ch)
        for c in range(ch):
            delta = prev[c] - a[c]
            for k in range(n):
                v = a[k * ch + c] + delta * (n - k) // (n + 1)
                a[k * ch + c] = -32768 if v < -32768 else 32767 if v > 32767 else v
        return a.tobytes() + data[len(a) * 2:]

    def _drain(self, data: bytes) -> bytes:
        """积压在 0.5～3 秒之间：这一块加快 1% 再放进队列（音箱照实时速度拉，积压就慢慢少了）"""
        if audioop is None or not data:
            return data
        bps = self._bytes_per_sec()
        queued = self._audio_queue.queued_bytes
        if not self._drain_on:
            if queued <= _DRAIN_START_SEC * bps:
                return data
            self._drain_on = True
            log.info(f"音频流: 积压 {queued / bps:.1f}s，加快 1% 慢慢追（不扔声音）")
        elif queued < _DRAIN_STOP_SEC * bps:
            ms = self._drained_bytes * 1000 // bps
            log.info(f"音频流: 积压回到 {_DRAIN_STOP_SEC}s 以内，这一轮追回 {ms}ms")
            data = self._smooth_join(data)
            self._drain_reset()
            return data
        rate = self._sample_rate
        try:
            out, self._drain_state = audioop.ratecv(
                data, self._sample_width, self._channels,
                rate, int(rate * (1 - _DRAIN_SPEEDUP)), self._drain_state)
        except Exception as e:           # 格式不对之类：别影响播放，原样放
            log.warning(f"音频流: 加速出错 {e}，这块原样放")
            self._drain_reset()
            return data
        self._drained_bytes += len(data) - len(out)
        fw = self._sample_width * self._channels
        if len(out) >= fw:
            self._drain_last = out[-fw:]
        return out

    def _catch_up(self) -> None:
        """音箱连着、积压却超过 3 秒（它卡住了）：扔旧的，只留 1.5 秒"""
        bps = self._bytes_per_sec()
        if self._audio_queue.queued_bytes <= int(_CATCHUP_HIGH_SEC * bps):
            return
        n = self._audio_queue.trim_to(int(_CATCHUP_KEEP_SEC * bps))
        if not n:
            return
        ms = n * 1000 // bps
        self._catchup_ms += ms
        self._catchup_unlogged_ms += ms
        now = time.time()
        if now - self._catchup_logged_at >= 10.0:
            log.info(f"音频流: 音箱卡了一下，扔掉积压的 {self._catchup_unlogged_ms}ms 旧声音追回延迟"
                     f"（累计 {self._catchup_ms}ms）")
            self._catchup_logged_at, self._catchup_unlogged_ms = now, 0

    def _limit_send_buffers(self, transport) -> None:
        """关 Nagle、发送缓存定小：卡住时声音不藏在系统缓存里（那里扔不掉，只会变成延迟）"""
        if transport is None:
            return
        try:
            transport.set_write_buffer_limits(high=_WRITE_BUF_HIGH)
        except Exception:
            pass
        sock = transport.get_extra_info('socket')
        if sock is None:
            return
        import socket as _sock
        for level, opt, val in ((_sock.IPPROTO_TCP, _sock.TCP_NODELAY, 1),
                                (_sock.SOL_SOCKET, _sock.SO_SNDBUF, _SOCK_SNDBUF)):
            try:
                sock.setsockopt(level, opt, val)
            except OSError:
                pass

    # ============================================================
    # WAV 模式 — 直接输出 PCM，零编码延迟
    # ============================================================

    def _reject_if_inactive(self) -> web.Response | None:
        """流已停止（TEARDOWN 后）返回 404 拒绝拉取，避免音箱把空响应当成 EOF
        反复重连该 URL 造成死循环（氛围灯闪烁、固件崩溃）。未停止返回 None。
        """
        if not self._active:
            log.info("AirPlay: 流已停止，拒绝拉取 (404)")
            return web.Response(status=404, headers={"Connection": "close"})
        return None

    def _build_wav_header(self, data_size: int = 0x7FFFFF00) -> bytes:
        byte_rate = self._sample_rate * self._channels * self._sample_width
        block_align = self._channels * self._sample_width
        bits_per_sample = self._sample_width * 8
        return struct.pack(
            '<4sI4s4sIHHIIHH4sI',
            b'RIFF', data_size + 36, b'WAVE',
            b'fmt ', 16, 1, self._channels,
            self._sample_rate, byte_rate, block_align, bits_per_sample,
            b'data', data_size,
        )

    async def _handle_stream_wav(self, request: web.Request) -> web.StreamResponse:
        """WAV 模式: 直接输出 PCM 数据，零编码延迟

        使用专用写入线程从队列批量读取数据，通过 asyncio 事件写回 HTTP 响应，
        避免每个包都经过 asyncio.to_thread 的调度开销。
        """
        rejected = self._reject_if_inactive()
        if rejected is not None:
            return rejected

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "audio/wav",
                "Cache-Control": "no-cache, no-store",
                "Pragma": "no-cache",
                "Connection": "close",
                "Transfer-Encoding": "chunked",
            },
        )
        await response.prepare(request)

        self._limit_send_buffers(request.transport)

        with self._client_lock:
            self._clients += 1
            self._conn_gen += 1
            gen = self._conn_gen
        self._abort = False  # 重置中断标志，允许续播

        log.info("AirPlay: 音箱开始拉取 WAV 音频流 (零编码延迟)")
        bps = self._bytes_per_sec()
        cut = self._audio_queue.trim_to(int(_CONNECT_KEEP_SEC * bps))
        self._drain_reset()
        if cut:
            log.info(f"音频流: 音箱连上前积压了 {cut * 1000 // bps}ms，先扔掉（不然藏进音箱缓冲，一直晚这么多）")

        # 使用 asyncio.Event 在写入线程和事件循环间通信
        loop = asyncio.get_event_loop()
        data_ready = asyncio.Event()
        pending_data: list[bytes] = []
        data_lock = threading.Lock()
        # 待发的交给事件循环取走了才拿下一批：音箱卡住、写不出去时，
        # 声音留在会扔旧的队列里，不在这里越堆越多（原来这个列表没有上限）
        taken = threading.Event()
        taken.set()
        batch_max = max(1, int(_BATCH_MAX_SEC * self._bytes_per_sec()))
        writer_done = False
        gen_closed = [False]

        def _reader_thread():
            """专用线程：从队列批量读取 PCM 并通知事件循环。

            断档（shairport 一阵子不出声，暂停、快进时常见）超过 _GAP_FILL_SEC 就补静音，
            补的量按真实经过的时间算，让音箱一直有得放（音箱断粮会停下重新缓冲，从此一直晚）。
            声音回来后 shairport 会把断掉的那段陆续补来：_GAP_SETTLE_SEC 内收到的比真实时间多出来的
            （留 _GAP_KEEP_SEC 余量），最多扣掉补过的静音那么多，扔最旧的。以前只在第一块回来时
            看一眼队列，补来的那截已经直接发给音箱了，几乎扣不回来"""
            nonlocal writer_done
            bps = self._bytes_per_sec()
            frame = self._channels * self._sample_width
            keep = int(_GAP_KEEP_SEC * bps)
            # 上次收到声音的时间。还没出过声时是 None：音箱还没开始放，等一下不会卡，不补静音
            # （以前从连上算起，AirPlay 2 开头要缓冲零点几秒，先塞给音箱一截静音，
            # 声音来了是照实时速度来的、扣不回来，整首歌都晚这么多；2026-12-25 21:09 塞了 0.88 秒）。
            # 「出过声」要等到第一块不全是零的：shairport 开头会先吐一小截全零的开场静音，
            # 再过一秒多才出真声音，全零也算的话照样补（22:06 补了 0.96 秒）
            last_rx = None

            def heard(chunk: bytes, now: float):
                nonlocal last_rx
                if last_rx is not None or chunk.strip(b'\x00'):
                    last_rx = now
            filled_upto = None             # 断档中：静音补到了哪个时间点
            debt = 0                       # 补了还没扣回的静音（字节）
            filled_ms = 0
            settle_t0 = None               # 声音回来的时间（扣回窗口开始）
            settle_sent = 0                # 回来后发出去的字节
            dropped = 0

            def settle(chunk: bytes, now: float) -> bytes:
                nonlocal debt, settle_t0, settle_sent, dropped, filled_ms
                if settle_t0 is None:
                    return chunk
                over = settle_sent + len(chunk) - int((now - settle_t0) * bps) - keep
                if over > 0 and debt > 0:
                    n = min(over, debt, len(chunk)) // frame * frame
                    chunk = chunk[n:]
                    debt -= n
                    dropped += n
                settle_sent += len(chunk)
                if debt <= 0 or now - settle_t0 >= _GAP_SETTLE_SEC:
                    log.info(f"音频流: 断档补了约 {filled_ms}ms 静音，声音回来后扣回 {dropped * 1000 // bps}ms")
                    settle_t0, debt, filled_ms, dropped = None, 0, 0, 0
                return chunk

            def push(items: list[bytes]):
                with data_lock:
                    pending_data.extend(items)
                    taken.clear()
                loop.call_soon_threadsafe(data_ready.set)

            try:
                while (self._active and not self._abort
                       and gen == self._conn_gen and not gen_closed[0]):
                    if not taken.wait(0.1):
                        continue
                    now = time.monotonic()
                    # 没断档时一直等到该补静音的时候（以前固定 20ms 醒一次，每块之间白醒）
                    if last_rx is None:
                        wait = 0.1
                    else:
                        wait = 0.02 if filled_upto is not None else max(0.005, last_rx + _GAP_FILL_SEC - now)
                    try:
                        chunk = self._audio_queue.get(timeout=wait)
                    except queue.Empty:
                        now = time.monotonic()
                        if last_rx is not None and now - last_rx >= _GAP_FILL_SEC:
                            n, filled_upto = gap_fill_span(now, last_rx, filled_upto, bps, frame)
                            if n > 0:
                                if now - last_rx <= 3.0:   # 断档 3 秒内补的才扣回（再长就是真没声音了）
                                    debt += n
                                    filled_ms += n * 1000 // bps
                                push([b'\x00' * n])
                        continue
                    if chunk is None:
                        break
                    now = time.monotonic()
                    heard(chunk, now)
                    if filled_upto is not None:            # 断档结束，声音回来了
                        filled_upto = None
                        if debt > 0:
                            settle_t0, settle_sent, dropped = now, 0, 0
                    # 本地批量收集，避免每个 chunk 都加锁；一批最多 0.1 秒
                    batch = []
                    size = 0
                    ended = False
                    while True:
                        chunk = settle(chunk, now)
                        if chunk:
                            batch.append(chunk)
                            size += len(chunk)
                        if size >= batch_max:
                            break
                        try:
                            chunk = self._audio_queue.get_nowait()
                        except queue.Empty:
                            break
                        if chunk is None:
                            ended = True
                            break
                        now = time.monotonic()
                        heard(chunk, now)
                    if batch:
                        push(batch)
                    if ended:
                        break
            except Exception as e:
                log.error(f"WAV reader 异常: {e}")
            finally:
                writer_done = True
                loop.call_soon_threadsafe(data_ready.set)

        dead = False
        reader = threading.Thread(target=_reader_thread, daemon=True)
        reader.start()

        try:
            # 发送 WAV 头
            await asyncio.wait_for(response.write(self._build_wav_header()), _WRITE_TIMEOUT_SEC)

            while not writer_done:
                await data_ready.wait()
                if gen != self._conn_gen:
                    log.info("AirPlay: 音箱重新连上了，旧的 WAV 连接退出")
                    break
                data_ready.clear()
                with data_lock:
                    chunks = pending_data
                    pending_data = []
                    taken.set()
                if chunks:
                    # 批量写入：合并所有 chunk 一次性写出
                    await asyncio.wait_for(response.write(b"".join(chunks)), _WRITE_TIMEOUT_SEC)
        except (ConnectionResetError, BrokenPipeError):
            log.info("AirPlay: 音箱断开 WAV 音频流连接")
        except asyncio.TimeoutError:
            dead = True
            log.warning(f"AirPlay: 音箱 {_WRITE_TIMEOUT_SEC:.0f} 秒没收数据，当作断开")
        except Exception:
            pass
        finally:
            writer_done = True   # 只让自己这个连接的 reader 退出，不碰全局的 _abort
            gen_closed[0] = True
            taken.set()
            with self._client_lock:
                self._clients = max(0, self._clients - 1)

        if dead:
            if request.transport is not None:
                request.transport.abort()       # 发不出去的数据不等了，直接断
        else:
            try:
                await asyncio.wait_for(response.write_eof(), 5)
            except Exception:
                pass
        log.info("AirPlay: WAV 音频流结束")
        return response

    # ============================================================
    # MP3 模式 — ffmpeg 实时转码 (用于不支持 WAV 的音箱)
    # ============================================================

    async def _handle_stream_mp3(self, request: web.Request) -> web.StreamResponse:
        rejected = self._reject_if_inactive()
        if rejected is not None:
            return rejected

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "audio/mpeg",
                "Cache-Control": "no-cache, no-store",
                "Pragma": "no-cache",
                "Connection": "close",
            },
        )
        await response.prepare(request)

        self._limit_send_buffers(request.transport)

        with self._client_lock:
            self._clients += 1
            self._conn_gen += 1
            gen = self._conn_gen
        self._abort = False  # 重置中断标志，允许续播

        log.info("AirPlay: 音箱开始拉取 MP3 音频流")

        import os
        ffmpeg_bin = "ffmpeg"
        if os.path.exists("ffmpeg.exe"):
            ffmpeg_bin = os.path.abspath("ffmpeg.exe")
        elif os.path.exists("bin/ffmpeg.exe"):
            ffmpeg_bin = os.path.abspath("bin/ffmpeg.exe")

        ffmpeg_cmd = [
            ffmpeg_bin,
            "-loglevel", "error",
            "-fflags", "+nobuffer+flush_packets",
            "-flags", "low_delay",
            "-f", "s16le",
            "-ar", str(self._sample_rate),
            "-ac", str(self._channels),
            "-i", "pipe:0",
            "-acodec", "libmp3lame",
            "-compression_level", "0",  # 最快编码速度
            "-ab", "128k",
            "-ac", "2",
            "-ar", "44100",
            "-flush_packets", "1",
            "-id3v2_version", "0",
            "-f", "mp3",
            "pipe:1"
        ]

        try:
            proc = subprocess.Popen(
                ffmpeg_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except FileNotFoundError:
            log.error("ffmpeg 未找到，无法转码音频流")
            with self._client_lock:
                self._clients = max(0, self._clients - 1)
            await response.write_eof()
            return response

        def drain_stderr():
            try:
                while True:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    line_str = line.decode('utf-8', errors='ignore').strip()
                    if line_str and 'rror' in line_str:
                        pass
            except Exception:
                pass

        threading.Thread(target=drain_stderr, daemon=True).start()

        def feed_ffmpeg():
            empty_streak = 0
            try:
                # 音箱重连了（来了新连接）就不再从共用队列拿：以前旧的还会拿 0.5 秒，新旧轮流各拿一块，声音断断续续
                while gen == self._conn_gen and not self._abort:
                    try:
                        chunk = self._audio_queue.get(timeout=0.05)
                        if chunk is None:
                            break
                        # 批量收集数据后一次性写入，减少 write 系统调用次数
                        chunks = [chunk]
                        for _ in range(15):
                            try:
                                extra = self._audio_queue.get_nowait()
                                if extra is None:
                                    proc.stdin.close()
                                    return
                                chunks.append(extra)
                            except queue.Empty:
                                break
                        proc.stdin.write(b"".join(chunks))
                        empty_streak = 0
                    except queue.Empty:
                        empty_streak += 1
                        if empty_streak > 40:
                            silence = b'\x00' * (self._sample_rate * self._channels * self._sample_width // 50)
                            try:
                                proc.stdin.write(silence)
                            except Exception:
                                break
                        continue
                    except (BrokenPipeError, OSError):
                        break
            except Exception:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        threading.Thread(target=feed_ffmpeg, daemon=True).start()

        # 从 ffmpeg stdout 读取并写给客户端
        try:
            while self._active and not self._abort and gen == self._conn_gen:
                audio_data = await asyncio.to_thread(proc.stdout.read, 8192)
                if not audio_data or self._abort or gen != self._conn_gen:
                    break
                await response.write(audio_data)
        except (ConnectionResetError, BrokenPipeError):
            log.info("AirPlay: 音箱断开 MP3 音频流连接")
        except Exception:
            pass
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass

        with self._client_lock:
            self._clients = max(0, self._clients - 1)

        try:
            await response.write_eof()
        except Exception:
            pass
        log.info("AirPlay: MP3 音频流结束")
        return response
