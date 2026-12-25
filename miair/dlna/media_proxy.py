"""DLNA：手机投来的媒体地址 → 下载缓冲 / 转码 / 视频只取声音，再给音箱拉"""

import asyncio
import logging
import re
import secrets
import time

import aiohttp
from aiohttp import web

from miair.dlna.media_buffer import TOO_BIG, MediaBuffer

log = logging.getLogger("miair")

# 最多同时保留的音频缓冲数（含 seek 缓冲）
_MAX_BUFFERS = 10


class MediaProxyMixin:
    """从 DeviceServer 拆出来的方法（原样搬过来），DeviceServer 继承它"""

    def _get_proxy_session(self) -> aiohttp.ClientSession:
        """获取/创建用于下载的持久 session，带连接池限制和超时"""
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
        if remote_url in self._url_to_buffer:
            buf = self._media_buffers.get(self._url_to_buffer[remote_url])
            if buf and not buf.error:
                return  # 已在缓冲
        self._cleanup_old_buffers()
        buffer_id = secrets.token_urlsafe(16)
        buf = MediaBuffer(remote_url)
        self._media_buffers[buffer_id] = buf
        self._url_to_buffer[remote_url] = buffer_id
        self._buffer_created_time[buffer_id] = time.time()
        asyncio.get_running_loop().create_task(buf.start_download(self._get_proxy_session()))
        log.info(f"预缓冲已启动: {remote_url[:80]}...")

    def create_proxy_url(self, remote_url: str, udn: str = "") -> str:
        """为远端 URL 创建本地代理 URL（复用已有缓冲或新建）"""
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
        self._cleanup_old_buffers()
        buffer_id = secrets.token_urlsafe(16)
        buf = MediaBuffer(remote_url)
        self._media_buffers[buffer_id] = buf
        self._url_to_buffer[remote_url] = buffer_id
        self._buffer_created_time[buffer_id] = time.time()   # 以前漏了：按时间的清理永远清不到
        asyncio.get_running_loop().create_task(buf.start_download(self._get_proxy_session()))

        token = secrets.token_urlsafe(16)
        self._proxy_tokens[token] = (buffer_id, 0, udn)
        url = f"http://{self.hostname}:{self.dlna_port}/media/{token}"
        return url

    async def create_seek_url(
        self, original_url: str, seek_seconds: float, duration: float, udn: str = ""
    ) -> str | None:
        """为 Seek 创建格式正确的音频代理 URL（支持 FLAC/MP3 等）"""
        if duration <= 0 or seek_seconds < 0:
            log.warning(f"Seek: 无效的时间参数 {seek_seconds}/{duration}")
            return None
        if seek_seconds >= duration:
            log.warning(f"Seek: 时间超出范围 {seek_seconds}/{duration}")
            return None

        buffer_id = self._url_to_buffer.get(original_url)
        buf = self._media_buffers.get(buffer_id) if buffer_id else None

        # 找不到缓冲（或者已经被清掉）就新建一个
        if buf is None:
            log.info("Seek: 未找到缓冲，尝试创建新缓冲...")
            self._cleanup_old_buffers()
            buffer_id = secrets.token_urlsafe(16)
            buf = MediaBuffer(original_url)
            self._media_buffers[buffer_id] = buf
            self._url_to_buffer[original_url] = buffer_id
            self._buffer_created_time[buffer_id] = time.time()
            # 启动下载
            asyncio.get_running_loop().create_task(buf.start_download(self._get_proxy_session()))
            log.info("Seek: 已启动新缓冲下载")

        if buf.error:
            log.warning(f"Seek: 缓冲出错: {buf.error}")
            return None

        # 等缓冲下完（最多 15 秒）。以前新建缓冲后马上看 total_size，
        # 那时还没拿到响应头，必定是 0，快进直接失败
        if not buf.download_complete:
            log.info("Seek: 等待缓冲完成...")
            try:
                await asyncio.wait_for(buf._complete_event.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                log.warning("Seek: 缓冲等待超时，尝试使用当前可用数据")
                # 如果缓冲未完成但有足够数据（至少2MB），继续处理
                if len(buf.data) < 2 * 1024 * 1024:
                    log.warning(f"Seek: 缓冲数据不足 ({len(buf.data)} bytes)")
                    return None
        if buf.error:
            log.warning(f"Seek: 缓冲出错: {buf.error}")
            return None
        if not buf.data:
            log.warning("Seek: 缓冲里没有数据")
            return None

        seek_ratio = seek_seconds / duration
        fmt = self._detect_audio_format(buf.data)
        log.info(
            f"Seek 开始: {seek_seconds:.1f}/{duration:.1f}s, "
            f"格式={fmt}, content_type={buf.content_type}, "
            f"大小={buf.total_size}, 缓冲完成={buf.download_complete}"
        )

        # 1) 尝试 ffmpeg（最可靠）
        seeked_data = await self._ffmpeg_seek(
            buf.data, seek_seconds, buf.content_type
        )

        # 2) 回退: 格式感知的纯 Python seek
        if seeked_data is None:
            seeked_data = self._format_seek(buf.data, seek_ratio, buf.content_type)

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

        self._cleanup_old_buffers()
        seek_bid = secrets.token_urlsafe(16)
        self._media_buffers[seek_bid] = seek_buf
        self._buffer_created_time[seek_bid] = time.time()

        token = secrets.token_urlsafe(16)
        self._proxy_tokens[token] = (seek_bid, 0, udn)
        url = f"http://{self.hostname}:{self.dlna_port}/media/{token}"
        log.info(
            f"Seek 音频就绪: {len(seeked_data)} bytes "
            f"(原 {buf.total_size}, seek {seek_seconds:.1f}/{duration:.1f}s)"
        )
        return url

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

    def _cleanup_candidates(self) -> list[str]:
        """可以清的缓冲，先清的排前面：
        先是快进结果（不在 _url_to_buffer 里的），按从老到新；再是不在用的原曲缓冲。
        正在用的原曲（当前 / 下一首）不在里面"""
        protected = self._protected_buffer_ids()
        originals = set(self._url_to_buffer.values())
        seek_ids, orig_ids = [], []
        for bid in self._media_buffers:          # dict 按加入顺序，前面的老
            if bid in protected:
                continue
            (orig_ids if bid in originals else seek_ids).append(bid)
        return seek_ids + orig_ids

    def _cleanup_old_buffers(self):
        """清理旧缓冲，保持数量不超过 _MAX_BUFFERS 且内存不超限"""
        candidates = self._cleanup_candidates()
        while len(self._media_buffers) >= _MAX_BUFFERS and candidates:
            self._remove_buffer(candidates.pop(0))
        # 按内存上限清理
        self._cleanup_by_memory()

    def _cleanup_by_memory(self):
        """清理缓冲直到总内存用量低于上限（正在用的原曲不清）"""
        total_mem = sum(len(buf.data) for buf in self._media_buffers.values())
        if total_mem <= self._max_buffer_memory:
            return
        candidates = self._cleanup_candidates()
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
                now = time.time()
                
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
                        if not buf or not buf.download_complete:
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
        except asyncio.CancelledError:
            pass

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

        # 检查是否需要转码（不支持无损格式的音箱）
        needs_conversion = False
        if udn and not buf._converted:
            renderer = self.renderers.get(udn)
            if renderer and renderer.speaker:
                speaker = renderer.speaker.speaker
                needs_conversion = speaker.needs_audio_conversion(buf.content_type)

        # 等待下载完成
        await buf.wait_for_completion(timeout=120)
        if buf.error == TOO_BIG:
            raise web.HTTPFound(buf.remote_url)    # 太大的不缓冲：让音箱直接去原地址拉
        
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
        try:
            await response.prepare(request)
            pos = actual_start
            end = actual_start + content_length
            while pos < end:
                chunk_end = min(pos + 65536, end)
                chunk = bytes(data[pos:chunk_end])
                await response.write(chunk)
                bytes_sent += len(chunk)
                pos = chunk_end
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
        await buf.wait_for_completion(timeout=120)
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
        try:
            while pos < content_length:
                chunk_end = min(pos + 65536, content_length)
                chunk = bytes(data[pos:chunk_end])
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
