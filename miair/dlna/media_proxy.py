"""DLNA：手机投来的媒体地址 → 下载缓冲 / 转码 / 视频只取声音，再给音箱拉"""

from collections import OrderedDict
import asyncio
import logging
import os
import re
import secrets
import time

import aiohttp
from aiohttp import web

from miair.dlna.media_buffer import TOO_BIG, MediaBuffer

log = logging.getLogger("miair")

# 最多同时保留的音频缓冲数（含 seek 缓冲）
_MAX_BUFFERS = 10
# 快进时等原曲下完最多等这么久（秒）；手机的 Seek 请求在等着回，不能太长
_SEEK_WAIT = 15.0
# 下载没完时快进：目标位置后面至少还要有这么多已下好的数据才用
_SEEK_READY_MARGIN = 512 * 1024
# 读曲长（ffmpeg 读文件头）最多等这么久（秒）：在状态轮询里跑
_PROBE_TIMEOUT = 3.0


# 音箱来拉时最多等下载这么久；等不到回 503 让音箱再试，下载接着下（以前到点就把下了一半的删掉）
_PROXY_WAIT_SEC = 120.0
# 按文件头认出的格式 → 发给音箱的 Content-Type（服务器拒绝 HEAD 时只能靠这个）
_FMT_CONTENT_TYPE = {
    "mp3": "audio/mpeg", "wav": "audio/wav", "flac": "audio/flac", "ogg": "audio/ogg",
    "m4a": "audio/mp4", "aac": "audio/aac", "wma": "audio/x-ms-wma",
}
# 估算曲长只写这么多到临时文件（FLAC / MP3 的曲长都在开头）；m4a 的信息可能在末尾，写整首
_PROBE_HEAD_BYTES = 2 * 1024 * 1024


def _probe_head_len(data) -> int:
    """读曲长要写到临时文件的前多少字节；0 = 写整首（m4a 的信息可能在末尾，别的格式不认识）。
    MP3 开头的 ID3 标签、FLAC 开头的元数据块里常带几 MB 的封面：跳过它们再多写 2MB"""
    if len(data) < 10:
        return 0
    if bytes(data[:3]) == b"ID3":
        size = 0
        for b in bytes(data[6:10]):
            size = (size << 7) | (b & 0x7F)        # syncsafe 整数
        size += 10 + (10 if data[5] & 0x10 else 0)  # 头 10 字节，有尾巴再加 10
        return size + _PROBE_HEAD_BYTES
    if bytes(data[:4]) == b"fLaC":
        pos = 4
        while pos + 4 <= len(data):
            hdr = data[pos]
            pos += 4 + int.from_bytes(bytes(data[pos + 1:pos + 4]), "big")
            if hdr & 0x80:                          # 最后一个元数据块
                break
        return pos + _PROBE_HEAD_BYTES
    head = bytes(data[:4])
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return _PROBE_HEAD_BYTES                   # 没标签的 MP3
    return 0

class MediaProxyMixin:
    """从 DeviceServer 拆出来的方法（原样搬过来），DeviceServer 继承它"""

    def _spawn_bg(self, coro) -> asyncio.Task:
        """起后台任务并留引用（不留引用的任务可能半路被回收），stop() 时统一取消"""
        task = asyncio.get_running_loop().create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _total_buffer_memory(self) -> int:
        return sum(len(b.data) for b in self._media_buffers.values())

    def _buffer_memory_ok(self, extra: int, first: set[str] | None = None) -> bool:
        """下载往内存里再放 extra 字节前问一下：超了总上限先清不在用的（first 里的最先清），还超就不行"""
        if getattr(self, "_stopped", False):
            return False
        if self._total_buffer_memory() + extra <= self._max_buffer_memory:
            return True
        self._cleanup_by_memory(extra, first)
        return self._total_buffer_memory() + extra <= self._max_buffer_memory

    def _drop_stale_downloads(self, keep_url: str = ""):
        """快速切歌时：不是任何音箱当前/下一首、还没下完的缓冲删掉（会停掉下载）。
        以前旧歌一直在后台下，切几首内存就叠起来了"""
        protected = self._protected_buffer_ids()
        for bid, buf in list(self._media_buffers.items()):
            if bid in protected or buf.download_complete or buf.error:
                continue
            if keep_url and buf.remote_url == keep_url:
                continue
            log.info(f"切歌了，停掉没用的下载: {buf.remote_url[:80]}")
            self._remove_buffer(bid)

    def _new_buffer(self, remote_url: str) -> tuple[str, MediaBuffer] | tuple[None, None]:
        """新建一个原曲缓冲并开始下载；服务停了返回 (None, None)"""
        if getattr(self, "_stopped", False):
            return None, None
        self._drop_stale_downloads(keep_url=remote_url)
        self._cleanup_old_buffers()
        buffer_id = secrets.token_urlsafe(16)
        buf = MediaBuffer(remote_url)
        buf.memory_guard = self._buffer_memory_ok
        self._media_buffers[buffer_id] = buf
        self._url_to_buffer[remote_url] = buffer_id
        self._buffer_created_time[buffer_id] = time.time()
        self._spawn_bg(buf.start_download(self._get_proxy_session()))
        return buffer_id, buf

    def _get_proxy_session(self) -> aiohttp.ClientSession | None:
        """获取/创建用于下载的持久 session，带连接池限制和超时；服务停了返回 None"""
        if getattr(self, "_stopped", False):
            return None
        if not self._proxy_session or self._proxy_session.closed:
            connector = aiohttp.TCPConnector(
                limit=50,  # 连接池上限（默认100太大，10太小会卡住多线程下载）
                ttl_dns_cache=300,  # DNS 缓存 5 分钟
            )
            self._proxy_session = aiohttp.ClientSession(
                connector=connector,
                timeout=aiohttp.ClientTimeout(total=120, connect=10, sock_read=60)
            )
        return self._proxy_session

    def start_buffering(self, remote_url: str):
        """预缓冲：在 SetAVTransportURI 时提前开始下载"""
        if getattr(self, "_stopped", False):
            return
        if remote_url in self._url_to_buffer:
            buf = self._media_buffers.get(self._url_to_buffer[remote_url])
            if buf and not buf.error:
                self._drop_stale_downloads(keep_url=remote_url)
                return  # 已在缓冲
        if self._new_buffer(remote_url)[0]:
            log.info(f"预缓冲已启动: {remote_url[:80]}...")

    def create_proxy_url(self, remote_url: str, udn: str = "") -> str | None:
        """为远端 URL 创建本地代理 URL（复用已有缓冲或新建）；服务停了返回 None"""
        if getattr(self, "_stopped", False):
            return None
        buffer_id = self._url_to_buffer.get(remote_url)
        if buffer_id and buffer_id in self._media_buffers:
            buf = self._media_buffers[buffer_id]
            if not buf.error:
                token = secrets.token_urlsafe(16)
                self._proxy_tokens[token] = (buffer_id, 0, udn)
                url = f"http://{self.hostname}:{self.dlna_port}/media/{token}"
                return url

            if buf.error == TOO_BIG:
                return remote_url          # 太大的不缓冲，音箱直接拉原地址

        # 创建新缓冲
        buffer_id, buf = self._new_buffer(remote_url)
        if not buffer_id:
            return None

        token = secrets.token_urlsafe(16)
        self._proxy_tokens[token] = (buffer_id, 0, udn)
        url = f"http://{self.hostname}:{self.dlna_port}/media/{token}"
        return url

    async def create_seek_url(
        self, original_url: str, seek_seconds: float, duration: float, udn: str = ""
    ) -> str | None:
        """为 Seek 创建格式正确的音频代理 URL（支持 FLAC/MP3 等）。

        duration <= 0 表示不知道曲长：只用 ffmpeg 按秒定位，不按比例截（比例算不准，
        会从错误的位置放）；ffmpeg 不行就返回 None，调用方从头放。服务停了返回 None。"""
        if getattr(self, "_stopped", False):
            return None
        if seek_seconds < 0:
            log.warning(f"Seek: 无效的时间参数 {seek_seconds}/{duration}")
            return None
        if duration > 0 and seek_seconds >= duration:
            log.warning(f"Seek: 时间超出范围 {seek_seconds}/{duration}")
            return None

        buffer_id = self._url_to_buffer.get(original_url)
        buf = self._media_buffers.get(buffer_id) if buffer_id else None

        # 找不到缓冲（或者已经被清掉）就新建一个
        if buf is None:
            log.info("Seek: 未找到缓冲，尝试创建新缓冲...")
            buffer_id, buf = self._new_buffer(original_url)
            if not buffer_id:
                return None
            log.info("Seek: 已启动新缓冲下载")

        if buf.error:
            log.warning(f"Seek: 缓冲出错: {buf.error}")
            return None

        # 等缓冲下完（有上限）。以前新建缓冲后马上看 total_size，
        # 那时还没拿到响应头，必定是 0，快进直接失败
        if not buf.download_complete:
            log.info("Seek: 等待缓冲完成...")
            try:
                await asyncio.wait_for(buf._complete_event.wait(), timeout=_SEEK_WAIT)
            except asyncio.TimeoutError:
                pass
        if getattr(self, "_stopped", False):
            return None
        if buf.error:
            log.warning(f"Seek: 缓冲出错: {buf.error}")
            return None

        partial = not buf.download_complete
        if partial:
            # 还没下完：只有目标位置落在“从头连续下好”的范围里才用，而且只用下好的那段。
            # 以前看 len(data) >= 2MB 就用，可分段下载一开始就整块预分配，
            # 拿的是带空洞（全 0）的数据
            ready = buf.contiguous_bytes
            if duration <= 0 or buf.total_size <= 0:
                log.warning("Seek: 还没下完，又不知道曲长/大小，没法判断目标位置下好没有")
                return None
            target = int(buf.total_size * seek_seconds / duration)
            if target + _SEEK_READY_MARGIN > ready:
                log.warning(f"Seek: 目标位置还没下到（目标约 {target}，已连续下好 {ready}）")
                return None
            log.warning(f"Seek: 缓冲没下完，先用已下好的 {ready} 字节（后面会提前结束）")
            # 复制一份：下载还在往原来的 bytearray 里追加，不能拿它给线程去写文件
            src = bytes(memoryview(buf.data)[:ready])
        else:
            src = buf.data
        if not src:
            log.warning("Seek: 缓冲里没有数据")
            return None

        # 跑 ffmpeg 前先粗估一下放不放得下这次的结果：快进结果是剩下那一段，
        # 约是原曲 ×（1 - 目标/曲长）；不知道曲长按整首算。以前按整首估，原曲又删不掉，
        # 超过总上限一半的歌（CD 音质 FLAC 24~40MB）都快进不了。真正的把关在 ffmpeg 之后。
        # 本音箱上次的快进结果这时不删：这次失败的话音箱还在放它
        estimate = len(src)
        if duration > 0:
            estimate = int(len(src) * (1 - seek_seconds / duration))
        # 这台音箱这首歌上次的快进结果新的放好后会换掉，算作能腾出来的，但这时不删：
        # 这次放不下或 ffmpeg 失败的话音箱还在放它（删了它的地址就失效，这首歌断掉）
        own_size = self._buffers_size(self._own_seek_buffers(original_url, udn))
        # 没下完时 src 是复制出来的一份，跑 ffmpeg 期间一直在内存里，也要算上
        extra = len(src) if partial else 0
        if not self._buffer_memory_ok(max(0, estimate - own_size) + extra):
            log.warning(f"Seek: 内存不够放快进结果（约 {estimate} 字节），不快进")
            return None

        fmt = self._detect_audio_format(src)
        log.info(
            f"Seek 开始: {seek_seconds:.1f}/{duration:.1f}s, "
            f"格式={fmt}, content_type={buf.content_type}, "
            f"大小={buf.total_size}, 缓冲完成={buf.download_complete}"
        )

        roomed = [False]

        def make_room(size: int) -> bool:
            """新结果要放进来了：先清别的（不在用的），算上换掉自己上次的之后放得下，
            才删自己上次的、腾出地方（ffmpeg 已经成功，这时删才安全）；放不下就什么都不动。
            在读进内存之前做，不然原曲 + 旧 + 新三份同时在内存，超过上限"""
            own = self._own_seek_buffers(original_url, udn)
            own_size = self._buffers_size(own)
            self._cleanup_by_memory(max(0, size - own_size) + extra)
            if self._total_buffer_memory() - own_size + size + extra > self._max_buffer_memory:
                log.warning(f"Seek: 内存不够放快进结果（{size} 字节），不快进")
                return False
            for bid in own:
                self._remove_buffer(bid)
            roomed[0] = True
            return True

        # 1) 尝试 ffmpeg（最可靠）
        seeked_data = await self._ffmpeg_seek(src, seek_seconds, buf.content_type, room=make_room)
        if getattr(self, "_stopped", False):
            return None

        # 2) 回退: 格式感知的纯 Python seek（按比例截）。不知道曲长、或者只有半截数据时
        #    比例是错的，不做
        if seeked_data is None and duration > 0 and not partial and not roomed[0]:
            seeked_data = self._format_seek(src, seek_seconds / duration, buf.content_type)

        if seeked_data is None or len(seeked_data) == 0:
            log.warning(f"Seek: 无法生成有效的 seeked 音频数据 (格式={fmt})")
            return None

        # 将 seeked 数据存为新缓冲
        seek_buf = MediaBuffer(original_url)
        seek_buf.data = seeked_data
        seek_buf.total_size = len(seeked_data)
        seek_buf.content_type = buf.content_type
        seek_buf.download_complete = True
        seek_buf._complete_event.set()

        # ffmpeg 那条路读之前已经腾好地方；按比例截的那条路在这里腾
        if not roomed[0] and not make_room(len(seeked_data)):
            return None
        seek_bid = secrets.token_urlsafe(16)
        self._media_buffers[seek_bid] = seek_buf
        self._buffer_created_time[seek_bid] = time.time()

        token = secrets.token_urlsafe(16)
        self._proxy_tokens[token] = (seek_bid, 0, udn)
        # 新的放好了，这台音箱这首歌以前的快进结果不要了（别的音箱放同一首的不动）
        self._drop_seek_buffers(original_url, udn, keep=seek_bid)
        self._cleanup_old_buffers()          # 个数上限
        url = f"http://{self.hostname}:{self.dlna_port}/media/{token}"
        log.info(
            f"Seek 音频就绪: {len(seeked_data)} bytes "
            f"(原 {buf.total_size}, seek {seek_seconds:.1f}/{duration:.1f}s)"
        )
        return url

    async def _estimate_duration(self, url: str) -> float:
        """已经下好的歌：用 ffmpeg 读文件头得到曲长（不解码，几十毫秒）；拿不到回 0。
        每个缓冲只读一次"""
        bid = self._url_to_buffer.get(url)
        buf = self._media_buffers.get(bid) if bid else None
        if not buf or not buf.download_complete or not buf.data:
            return 0.0
        cached = getattr(buf, "_duration_est", None)
        if cached is not None:
            return cached
        buf._duration_est = 0.0
        import re
        import tempfile
        data = buf.data
        head = _probe_head_len(data)
        if head:
            # 曲长在文件开头：跳过封面等标签再写 2MB 就够（以前整首写进临时文件，几十 MB）
            data = memoryview(data)[:head]
        fd, path = tempfile.mkstemp(prefix="miair_probe_")
        try:
            def write():
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
            await asyncio.to_thread(write)
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-hide_banner", "-i", path,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE)
            try:
                # 在状态轮询里跑，卡住会耽误别的音箱的轮询：最多等 3 秒
                _, err = await asyncio.wait_for(proc.communicate(), timeout=_PROBE_TIMEOUT)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return 0.0
            except asyncio.CancelledError:
                # 轮询被取消（关服务）：ffmpeg 不能留在后台；没读完，下次再读
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                raise
            m = re.search(rb"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", err or b"")
            if m and re.search(rb"estimat", err, re.IGNORECASE):
                # VBR MP3 没有 Xing 头：ffmpeg 只能按开头的码率估，能差几十秒。
                # 拿错的曲长判断放没放完，放完的歌会被当成打断又续播，不如不知道
                log.info("文件里读不到准确曲长（只能按码率估），不用")
            elif m:
                h, mi, se = int(m.group(1)), int(m.group(2)), float(m.group(3))
                buf._duration_est = h * 3600 + mi * 60 + se
                log.info(f"手机没给曲长，从文件读出 {buf._duration_est:.1f}s")
        except asyncio.CancelledError:
            buf._duration_est = None       # 没读完，下次轮询再读
            raise
        except Exception as e:
            log.debug(f"读曲长失败: {e!r}")
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        return buf._duration_est

    def _drop_seek_buffers(self, original_url: str, udn: str, keep: str = ""):
        """删掉这台音箱（udn）这首歌以前快进生成的缓冲。原曲那个不动；
        别的音箱放同一首歌的快进结果也不动（看它的代理地址是给谁的）"""
        for bid in self._own_seek_buffers(original_url, udn):
            if bid != keep:
                self._remove_buffer(bid)

    def _buffers_size(self, ids) -> int:
        return sum(len(self._media_buffers[b].data) for b in ids if b in self._media_buffers)

    def _own_seek_buffers(self, original_url: str, udn: str) -> set[str]:
        """这台音箱（udn）这首歌快进生成的缓冲（别的音箱也在用的不算）"""
        originals = set(self._url_to_buffer.values())
        mine = {bid for bid, _, u in self._proxy_tokens.values() if u == udn}
        others = {bid for bid, _, u in self._proxy_tokens.values() if u != udn}
        return {bid for bid, b in self._media_buffers.items()
                if b.remote_url == original_url and bid not in originals
                and bid in mine and bid not in others}

    def _playing_seek_buffers(self) -> set[str]:
        """每台音箱最新的那份快进结果，而且音箱还在放那首歌（多半正在放）"""
        newest: dict[str, tuple[float, str]] = {}
        originals = set(self._url_to_buffer.values())
        renderers = getattr(self, "renderers", {})
        for bid, _, u in self._proxy_tokens.values():
            if bid in originals or bid not in self._media_buffers:
                continue
            r = renderers.get(u)
            if r is None or getattr(r, "current_uri", "") != self._media_buffers[bid].remote_url:
                continue
            t = self._buffer_created_time.get(bid, 0.0)
            if u not in newest or t >= newest[u][0]:
                newest[u] = (t, bid)
        return {bid for _, bid in newest.values()}

    def _protected_buffer_ids(self) -> set[str]:
        """正在用的原曲缓冲（各渲染器当前和下一首对应的那个），清理时不能删。
        以前按“最老”删，快进几次后正在播的原曲最老，被删掉，之后再快进就找不到缓冲了"""
        ids = set()
        for renderer in getattr(self, "renderers", {}).values():
            for url in (getattr(renderer, "current_uri", ""), getattr(renderer, "next_uri", "")):
                bid = self._url_to_buffer.get(url) if url else None
                if bid:
                    ids.add(bid)
        return ids

    def _cleanup_candidates(self, first: set[str] | None = None) -> list[str]:
        """可以清的缓冲，先清的排前面：
        first 里的（快进的那台音箱自己上次的结果）；再是快进结果（不在 _url_to_buffer 里的），
        按从老到新；再是不在用的原曲缓冲。
        正在用的原曲（当前 / 下一首）、别的音箱最新的快进结果不在里面"""
        first = first or set()
        protected = self._protected_buffer_ids() | (self._playing_seek_buffers() - first)
        originals = set(self._url_to_buffer.values())
        first_ids, seek_ids, orig_ids = [], [], []
        for bid in self._media_buffers:          # dict 按加入顺序，前面的老
            if bid in first:
                first_ids.append(bid)
            elif bid in protected:
                continue
            else:
                (orig_ids if bid in originals else seek_ids).append(bid)
        return first_ids + seek_ids + orig_ids

    def _cleanup_old_buffers(self, first: set[str] | None = None):
        """清理旧缓冲，保持数量不超过 _MAX_BUFFERS 且内存不超限"""
        candidates = self._cleanup_candidates(first)
        while len(self._media_buffers) >= _MAX_BUFFERS and candidates:
            self._remove_buffer(candidates.pop(0))
        # 按内存上限清理
        self._cleanup_by_memory(0, first)

    def _cleanup_by_memory(self, extra: int = 0, first: set[str] | None = None):
        """清理缓冲直到总内存用量（加上马上要放的 extra）低于上限（正在用的原曲不清）"""
        total_mem = self._total_buffer_memory() + extra
        if total_mem <= self._max_buffer_memory:
            return
        candidates = self._cleanup_candidates(first)
        while total_mem > self._max_buffer_memory and candidates:
            bid = candidates.pop(0)
            buf = self._media_buffers.get(bid)
            freed = len(buf.data) if buf else 0
            self._remove_buffer(bid)
            total_mem -= freed

    def _remove_buffer(self, buffer_id: str):
        """移除一个缓冲及其关联的 token 和时间戳"""
        buf = self._media_buffers.pop(buffer_id, None)
        if buf:
            buf.cleanup()
        self._buffer_created_time.pop(buffer_id, None)
        self._buffer_last_accessed.pop(buffer_id, None)
        tokens_to_remove = [
            t for t, (bid, _, _) in self._proxy_tokens.items() if bid == buffer_id
        ]
        for t in tokens_to_remove:
            del self._proxy_tokens[t]
        urls_to_remove = [
            u for u, bid in self._url_to_buffer.items() if bid == buffer_id
        ]
        for u in urls_to_remove:
            del self._url_to_buffer[u]

    def _cleanup_all_buffers(self):
        """清理全部缓冲"""
        for buf in self._media_buffers.values():
            buf.cleanup()
        self._media_buffers.clear()
        self._proxy_tokens.clear()
        self._url_to_buffer.clear()
        self._buffer_created_time.clear()
        self._buffer_last_accessed.clear()

    async def _periodic_buffer_cleanup(self):
        """周期性清理已完成且长时间未访问的缓冲"""
        try:
            while True:
                await asyncio.sleep(60)  # 每 1 分钟检查一次
                self._cleanup_once(time.time())
        except asyncio.CancelledError:
            pass

    def _cleanup_once(self, now: float):
        """定时清理的一轮"""
        # 正在用的：各音箱当前 / 下一首的原曲、正在放的快进结果（以前快进结果过 2 分钟就被删，
        # 音箱慢慢拉着的那份没了，重连 404，歌断掉；数据还在发，内存却不算了）
        keep = self._protected_buffer_ids() | self._playing_seek_buffers()

        # 收集当前正在播放的 URL 集合（包括 next_uri）
        active_urls = set()
        for renderer in self.renderers.values():
            if renderer.current_uri:
                active_urls.add(renderer.current_uri)
            if renderer.next_uri:
                active_urls.add(renderer.next_uri)

        # 清理过时缓冲（创建超过 120 秒且已完成下载的）
        to_remove = []
        for bid, buf in self._media_buffers.items():
            if bid in keep:
                continue
            if buf.error and buf.error != TOO_BIG:
                # 下载失败的：过 2 分钟删掉（以前留着下了一半的数据，占着内存上限）
                created = self._buffer_created_time.get(bid, 0)
                if created > 0 and now - created > 120:
                    to_remove.append(bid)
                continue
            if not buf.download_complete:
                continue
            # 跳过最近 120 秒内被代理访问过的缓冲（正在被流式传输）
            last_access = self._buffer_last_accessed.get(bid, 0)
            if last_access > 0 and (now - last_access) < 120:
                continue
            created = self._buffer_created_time.get(bid, 0)
            if created > 0 and (now - created) > 120:
                # 检查是否是当前播放的源 URL
                is_active = False
                source_url = buf.remote_url
                if source_url in active_urls:
                    # 检查这个 buffer_id 是否是该 URL 的最新缓冲
                    if self._url_to_buffer.get(source_url) == bid:
                        is_active = True
                if not is_active:
                    to_remove.append(bid)

        for bid in to_remove:
            self._remove_buffer(bid)
        if to_remove:
            log.info(f"周期清理: 移除 {len(to_remove)} 个过时缓冲")

        # 原有的数量限制清理（也要跳过最近访问过的缓冲）
        if len(self._media_buffers) > _MAX_BUFFERS // 2:
            ids = list(self._media_buffers.keys())
            to_remove = ids[:len(ids) - _MAX_BUFFERS // 2]
            for bid in to_remove:
                buf = self._media_buffers.get(bid)
                if not buf or not buf.download_complete or bid in keep:
                    continue
                # 跳过最近被访问的缓冲
                la = self._buffer_last_accessed.get(bid, 0)
                if la > 0 and (now - la) < 120:
                    continue
                self._remove_buffer(bid)
        # 内存上限检查
        self._cleanup_by_memory()
        # 清理已完成的 background tasks
        self._background_tasks = {t for t in self._background_tasks if not t.done()}

    def _note_media_started(self, token: str, udn: str):
        """这个地址第一次开始给音箱发数据：告诉播放器从现在开始算进度
        （等下载、转码耽误的那几秒不算，不然计时比声音快，快放完时把歌尾切掉）"""
        started = getattr(self, "_started_tokens", None)
        if started is None:
            started = self._started_tokens = OrderedDict()
        if token in started:
            return
        started[token] = True
        while len(started) > 1000:
            started.popitem(last=False)          # 只丢最老的
        r = getattr(self, "renderers", {}).get(udn) if udn else None
        # 只认这首歌的：切了歌以后音箱才来拉上一首的地址，不能把新歌的计时挪了
        entry = self._proxy_tokens.get(token)
        buf = self._media_buffers.get(entry[0]) if entry else None
        if r is None or buf is None or getattr(r, "current_uri", None) != buf.remote_url:
            return
        fn = getattr(r, "on_media_started", None)
        if fn:
            try:
                fn()
            except Exception as e:
                log.warning(f"通知播放器开始发数据出错: {e}")

    def abort_proxy_for_renderer(self, udn: str):
        """立即中止指定渲染器的所有活跃代理连接，并屏蔽后续重连请求"""
        self._paused_proxy_udns.add(udn)
        tasks = self._active_proxy_tasks.get(udn)
        if tasks:
            log.info(f"[{udn}] 正在中止 {len(tasks)} 个活跃的媒体代理连接...")
            for task in list(tasks):
                if not task.done():
                    task.cancel()
            tasks.clear()

    def resume_proxy_for_renderer(self, udn: str):
        """恢复渲染器的代理访问（播放/停止时调用）"""
        self._paused_proxy_udns.discard(udn)

    async def _handle_media_proxy(self, request: web.Request) -> web.StreamResponse:
        """媒体代理处理器 - 从内存缓冲提供音频，支持 Range/Seek"""
        token = request.match_info.get("token", "")
        entry = self._proxy_tokens.get(token)
        if not entry:
            log.warning(f"代理请求无效 token: {token}")
            return web.Response(status=404, text="Not Found")

        buffer_id, base_offset, udn = entry

        # 暂停中的渲染器，拒绝代理请求（防止音箱重连拉取音频）
        if udn and udn in self._paused_proxy_udns:
            log.info(f"[{udn}] 暂停中，拒绝代理请求")
            return web.Response(status=403, text="Paused")

        buf = self._media_buffers.get(buffer_id)
        if not buf:
            log.warning(f"代理请求缓冲不存在: {buffer_id}")
            return web.Response(status=404, text="Buffer Not Found")

        # 更新最后访问时间，保护缓冲不被周期清理误删
        self._buffer_last_accessed[buffer_id] = time.time()

        # 注册任务到 udn 追踪列表
        if udn:
            current_task = asyncio.current_task()
            if udn not in self._active_proxy_tasks:
                self._active_proxy_tasks[udn] = set()
            self._active_proxy_tasks[udn].add(current_task)
            current_task.add_done_callback(lambda t: self._active_proxy_tasks[udn].discard(t))

        log.info(
            f"代理请求: base_offset={base_offset}, "
            f"下载进度={buf.downloaded_size}/{buf.total_size or '?'}")

        # 等待下载完成（等不到也不删：回 503 让音箱再来，下载接着下）
        await buf.wait_for_completion(timeout=_PROXY_WAIT_SEC, abort=False)
        if buf.error == TOO_BIG:
            raise web.HTTPFound(buf.remote_url)    # 太大的不缓冲：让音箱直接去原地址拉
        if not buf.error and not buf.download_complete:
            log.warning(f"代理请求：{_PROXY_WAIT_SEC:.0f} 秒还没下完，让音箱等会儿再来")
            return web.Response(status=503, headers={"Retry-After": "5"}, text="Downloading")
        # 下完了再看格式：按文件头认（服务器拒绝 HEAD 时 Content-Type 只是默认的 mp3），
        # 再决定要不要转码（以前下完之前就按默认类型判断了）
        if buf.download_complete and not buf._converted:
            ct = _FMT_CONTENT_TYPE.get(self._detect_audio_format(bytes(buf.data[:64])))
            if ct:
                buf.content_type = ct
        needs_conversion = False
        if udn and not buf._converted:
            renderer = self.renderers.get(udn)
            if renderer and renderer.speaker:
                speaker = renderer.speaker.speaker
                needs_conversion = speaker.needs_audio_conversion(buf.content_type)
        
        # 如果需要转码，一次性转为 WAV 再提供服务（WAV转码极快，几乎无感）
        if needs_conversion:
            if buf.error or not buf.download_complete:
                log.error(f"音频缓冲未就绪（转码前）: {buf.error}")
                return web.Response(status=502, text="Buffer Error")
            ok = await self._convert_buffer_to_wav(buf)
            if not ok:
                log.warning("WAV 转码失败，尝试原始格式提供服务")
        if buf.error or not buf.download_complete:
            log.error(f"音频缓冲未就绪: {buf.error}")
            return web.Response(status=502, text="Buffer Error")

        # 转好的 WAV 在临时文件里：直接发文件（aiohttp 自带 Range），不放进内存。
        # 以前读进内存再复制一份 bytearray，40MB 的 FLAC 转出来峰值 160MB，128MB 的容器扛不住
        wav_path = buf._wav_path
        if wav_path and base_offset == 0 and os.path.exists(wav_path):
            self._note_media_started(token, udn)
            return web.FileResponse(wav_path, headers={"Content-Type": "audio/wav"})

        data = buf.data
        total_file_size = len(data)
        content_type = buf.content_type

        # base_offset 之后的 "虚拟" 内容
        virtual_size = total_file_size - base_offset
        if virtual_size <= 0:
            return web.Response(status=416, text="Range Not Satisfiable")

        # 解析 Range 请求头
        range_header = request.headers.get("Range")
        if range_header:
            parsed = self._parse_range_header(range_header, virtual_size)
            if parsed is None:
                return web.Response(status=416, text="Range Not Satisfiable")
            range_start, range_end = parsed
            actual_start = base_offset + range_start
            actual_end = base_offset + range_end
            content_length = actual_end - actual_start + 1

            resp_headers = {
                "Content-Type": content_type,
                "Content-Length": str(content_length),
                "Content-Range": f"bytes {range_start}-{range_end}/{virtual_size}",
                "Accept-Ranges": "bytes",
            }
            response = web.StreamResponse(status=206, headers=resp_headers)
        else:
            actual_start = base_offset
            content_length = virtual_size

            resp_headers = {
                "Content-Type": content_type,
                "Content-Length": str(content_length),
                "Accept-Ranges": "bytes",
            }
            response = web.StreamResponse(status=200, headers=resp_headers)

        bytes_sent = 0
        # 用 memoryview 切片发，不再每块复制两次（data[a:b] 一次、bytes() 一次）。
        # 发的时候 data 不会被原地改：只有下完的缓冲才发，之后清理/转码都是换新对象
        mv = memoryview(data)
        self._note_media_started(token, udn)
        try:
            await response.prepare(request)
            pos = actual_start
            end = actual_start + content_length
            n_chunks = 0
            while pos < end:
                chunk_end = min(pos + 65536, end)
                chunk = mv[pos:chunk_end]
                await response.write(chunk)
                bytes_sent += len(chunk)
                pos = chunk_end
                n_chunks += 1
                if n_chunks % 16 == 0:       # 每 1MB 记一次“还在用”，慢慢拉的不会被定时清理删掉
                    self._buffer_last_accessed[buffer_id] = time.time()
            await response.write_eof()
            return response
        except asyncio.CancelledError:
            if bytes_sent >= content_length:
                return response
            raise
        except ConnectionError:
            if bytes_sent >= content_length:
                pass
            else:
                log.warning(f"代理连接中断: {bytes_sent}/{content_length} bytes")
            return response
        except Exception as e:
            if bytes_sent >= content_length:
                pass
            else:
                log.error(f"代理响应失败 ({bytes_sent}/{content_length} bytes): {e}")
            return response

    async def _handle_proxy_without_conversion(
        self, request: web.Request, buf: MediaBuffer
    ) -> web.StreamResponse:
        """不使用转换的代理处理（回退方案）"""
        # 等待下载完成
        await buf.wait_for_completion(timeout=_PROXY_WAIT_SEC, abort=False)
        if buf.error == TOO_BIG:
            raise web.HTTPFound(buf.remote_url)    # 太大的不缓冲：让音箱直接去原地址拉
        if buf.error or not buf.download_complete:
            return web.Response(status=502, text="Buffer Error")
        
        data = buf.data
        content_type = buf.content_type
        content_length = len(data)
        
        resp_headers = {
            "Content-Type": content_type,
            "Content-Length": str(content_length),
            "Accept-Ranges": "bytes",
        }
        response = web.StreamResponse(status=200, headers=resp_headers)
        
        await response.prepare(request)
        pos = 0
        mv = memoryview(data)
        try:
            while pos < content_length:
                chunk_end = min(pos + 65536, content_length)
                chunk = mv[pos:chunk_end]
                await response.write(chunk)
                pos = chunk_end
            await response.write_eof()
        except (ConnectionError, ConnectionResetError, BrokenPipeError):
            log.info(f"代理连接中断(无转换): 客户端断开 ({pos}/{content_length} bytes)")
        except Exception as e:
            if "Cannot write to closing transport" not in str(e):
                log.warning(f"代理响应失败(无转换): {e}")
        return response

    @staticmethod
    def _parse_range_header(
        header: str, total: int
    ) -> tuple[int, int] | None:
        """解析 Range 头 (bytes=start-end)"""
        m = re.match(r"bytes=(\d*)-(\d*)", header)
        if not m:
            return None
        start_str, end_str = m.group(1), m.group(2)
        if start_str:
            start = int(start_str)
            end = int(end_str) if end_str else total - 1
        elif end_str:
            suffix = int(end_str)
            start = max(total - suffix, 0)
            end = total - 1
        else:
            return None
        if start > end or start >= total:
            return None
        end = min(end, total - 1)
        return start, end
