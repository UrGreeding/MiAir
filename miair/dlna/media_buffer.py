"""服务端音频缓冲 - 下载完整音频到内存以支持 Range/Seek"""

import asyncio
import logging
import os
import re
from typing import Callable

import aiohttp

log = logging.getLogger("miair")

# 浏览器 UA，防止远端拒绝
_UA = (
    "Mozilla/5.0 (Linux; Android 12) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Mobile Safari/537.36"
)

# 多线程下载配置
_DOWNLOAD_THREADS = 8  # 并发下载线程数
_CHUNK_SIZE = 1024 * 1024  # 每个分块大小 1MB
_MIN_SIZE_FOR_MULTI_THREAD = 5 * 1024 * 1024  # 最小5MB才使用多线程
# 单首最多缓冲 40MB：容器只有 128MB。更大的不放进内存，让音箱直接去原地址拉
_MAX_BYTES = 40 * 1024 * 1024
TOO_BIG = "文件太大，不缓冲"


class MediaBuffer:
    """管理单个音频文件的下载缓冲（内存）"""

    def __init__(self, remote_url: str):
        self.remote_url = remote_url
        self.content_type: str = "audio/mpeg"
        self.total_size: int = 0  # Content-Length（0 表示未知）
        self.data = bytearray()
        self.download_complete: bool = False
        self.error: str | None = None
        self._headers_event = asyncio.Event()
        self._complete_event = asyncio.Event()
        self._download_task: asyncio.Task | None = None
        self._converting: bool = False  # 转换中标志
        self._converted: bool = False   # 已转换标志
        self._convert_event = asyncio.Event()  # 转换完成事件
        self._supports_range: bool = False  # 服务器是否支持Range请求
        # 分段下载时每段的 (起点, 终点) 和已写入字节数；单线程下载时为 None（数据按顺序追加）
        self._chunks: list[tuple[int, int]] | None = None
        self._chunk_done: list[int] = []
        # 由 DeviceServer 设置：再放 n 字节进内存行不行（所有缓冲加起来不超上限）
        self.memory_guard: Callable[[int], bool] | None = None
        # 要转 WAV 的音箱：转好的 WAV 放这个临时文件，直接从文件发（不放内存）
        self._wav_path: str | None = None

    @property
    def downloaded_size(self) -> int:
        return len(self.data)

    @property
    def contiguous_bytes(self) -> int:
        """从头开始连续下好的字节数。分段下载一开始就整块预分配，len(data) 不代表下了多少"""
        if self.download_complete or self._chunks is None:
            return len(self.data)
        n = 0
        for (start, end), done in zip(self._chunks, self._chunk_done):
            n += done
            if done < end - start + 1:
                break
        return n

    async def start_download(self, session: aiohttp.ClientSession):
        """启动后台下载任务"""
        self._download_task = asyncio.create_task(self._do_download(session))

    async def _do_download(self, session: aiohttp.ClientSession):
        """执行下载，写入内存 bytearray"""
        try:
            # 首先尝试获取文件信息。HEAD 失败（带签名的地址常常拒绝 HEAD、超时）不算下载失败，
            # 接着用 GET 下，类型和大小从 GET 的回应里拿
            headers = {"User-Agent": _UA}
            try:
                async with session.head(
                    self.remote_url,
                    headers=headers,
                    # HEAD 失败已经不要紧（接着用 GET 下），别等太久：不理 HEAD 的服务器以前要白等 30 秒
                    timeout=aiohttp.ClientTimeout(total=5, connect=3),
                    allow_redirects=True,
                ) as resp:
                    if resp.status in (200, 206):
                        ct = resp.headers.get("Content-Type")
                        if ct:
                            self.content_type = ct.split(";")[0].strip()
                            self._ct_from_server = True

                        cl = resp.headers.get("Content-Length")
                        if cl:
                            try:
                                self.total_size = int(cl)
                            except ValueError:
                                pass

                        # 检查是否支持Range请求
                        accept_ranges = resp.headers.get("Accept-Ranges", "")
                        self._supports_range = "bytes" in accept_ranges.lower()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.info(f"HEAD 请求失败（{e!r}），直接下载")
            self._headers_event.set()
            
            if self.total_size > _MAX_BYTES:
                self.error = TOO_BIG
                log.info(f"音频 {self.total_size // 1024 // 1024}MB 太大，不缓冲，让音箱直接拉原地址")
                return

            # 如果HEAD请求没有明确支持Range，尝试发送一个测试Range请求
            if not self._supports_range and self.total_size > _MIN_SIZE_FOR_MULTI_THREAD:
                self._supports_range = await self._test_range_support(session)
            
            # 根据文件大小和服务器支持情况选择下载方式
            if (self._supports_range and 
                self.total_size > _MIN_SIZE_FOR_MULTI_THREAD):
                # 使用多线程下载
                log.info(f"使用多线程下载: {self.total_size} bytes, {_DOWNLOAD_THREADS} 线程")
                await self._do_multi_thread_download(session)
            else:
                # 使用单线程下载
                if self.total_size > _MIN_SIZE_FOR_MULTI_THREAD:
                    log.info(f"服务器不支持Range，使用单线程下载: {self.total_size} bytes")
                await self._do_single_thread_download(session)
                
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.error = str(e) or type(e).__name__
            self.data = bytearray()           # 下了一半的不留（以前一直占着内存上限）
            log.error(f"音频缓冲下载失败: {e!r}")
        finally:
            self._headers_event.set()
            self._complete_event.set()
    
    async def _test_range_support(self, session: aiohttp.ClientSession) -> bool:
        """测试服务器是否实际支持Range请求"""
        try:
            # 尝试请求前1024字节
            headers = {
                "User-Agent": _UA,
                "Range": "bytes=0-1023"
            }
            async with session.get(
                self.remote_url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10, connect=5),
                allow_redirects=True,
            ) as resp:
                if resp.status == 206:  # Partial Content
                    return True
                elif resp.status == 200:
                    # 有些服务器会返回200而不是206，但也支持Range
                    # 检查Content-Range头
                    content_range = resp.headers.get("Content-Range", "")
                    if content_range:
                        return True
        except Exception:
            pass
        return False

    async def _do_single_thread_download(self, session: aiohttp.ClientSession):
        """单线程下载"""
        headers = {"User-Agent": _UA}
        async with session.get(
            self.remote_url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=300, connect=15),
            allow_redirects=True,
        ) as resp:
            if resp.status not in (200, 206):
                self.error = f"HTTP {resp.status}"
                return
            if not getattr(self, "_ct_from_server", False):
                ct = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                # 只认音频 / 视频类型；“二进制文件”这种笼统的不要（代理下完会按文件头再认）
                if ct.startswith(("audio/", "video/")):
                    self.content_type = ct
            if not self.total_size and resp.status == 200 and resp.content_length:
                if resp.content_length > _MAX_BYTES:
                    self.error = TOO_BIG
                    log.info("音频太大，不缓冲，让音箱直接拉原地址")
                    return
                self.total_size = resp.content_length

            async for chunk in resp.content.iter_chunked(65536):
                if len(self.data) + len(chunk) > _MAX_BYTES:   # 没报大小、边下边发现太大
                    self.data = bytearray()
                    self.error = TOO_BIG
                    log.info("音频超过缓冲上限，不缓冲，让音箱直接拉原地址")
                    return
                if self.memory_guard and not self.memory_guard(len(chunk)):
                    # 所有缓冲加起来超了总内存上限（容器只有 128MB）
                    self.data = bytearray()
                    self.error = TOO_BIG
                    log.info("缓冲总内存到上限，这首不缓冲，让音箱直接拉原地址")
                    return
                self.data.extend(chunk)

        if not self.total_size:
            self.total_size = len(self.data)
        self.download_complete = True
        log.info(
            f"音频缓冲完成(单线程): {self.total_size} bytes, "
            f"{self.remote_url[:80]}..."
        )

    async def _do_multi_thread_download(self, session: aiohttp.ClientSession):
        """多线程分块下载（线程安全）"""
        total_size = self.total_size
        chunk_size = max(_CHUNK_SIZE, total_size // _DOWNLOAD_THREADS)
        
        # 创建分块列表
        chunks = []
        for i in range(0, total_size, chunk_size):
            end = min(i + chunk_size - 1, total_size - 1)
            chunks.append((i, end))

        if self.memory_guard and not self.memory_guard(total_size):
            self.error = TOO_BIG
            log.info("缓冲总内存到上限，这首不缓冲，让音箱直接拉原地址")
            return

        # 初始化数据缓冲区（整块预分配；真正下好多少看 contiguous_bytes）
        data = bytearray(total_size)
        self.data = data
        self._chunk_done = [0] * len(chunks)
        self._chunks = chunks

        # 并发下载所有分块（都在事件循环里跑，写同一个 bytearray 的不同段，不需要锁）
        semaphore = asyncio.Semaphore(_DOWNLOAD_THREADS)

        async def download_chunk(idx: int, start: int, end: int) -> bool:
            async with semaphore:
                headers = {
                    "User-Agent": _UA,
                    "Range": f"bytes={start}-{end}"
                }
                try:
                    async with session.get(
                        self.remote_url,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=120, connect=10),
                        allow_redirects=True,
                    ) as resp:
                        # 只接 206 且 Content-Range 正好是要的那段：以前 200 也接，
                        # 服务器不管 Range 回整个文件时切片赋值把缓冲撑大、数据全乱
                        if resp.status != 206:
                            log.warning(f"分块下载: 服务器回 HTTP {resp.status}，不是分段")
                            return False
                        m = re.match(r"bytes\s+(\d+)-(\d+)/", resp.headers.get("Content-Range", ""))
                        if not m or int(m.group(1)) != start or int(m.group(2)) != end:
                            log.warning(
                                f"分块下载: Content-Range 不对 "
                                f"({resp.headers.get('Content-Range')!r}，要 {start}-{end})")
                            return False
                        # 边读边写进预分配的缓冲，不再整段读出来再复制
                        pos = start
                        with memoryview(data) as mv:
                            async for piece in resp.content.iter_chunked(65536):
                                n = len(piece)
                                if pos + n > end + 1:
                                    log.warning(f"分块下载: 数据比要的长 ({start}-{end})")
                                    return False
                                mv[pos:pos + n] = piece
                                pos += n
                                self._chunk_done[idx] = pos - start
                        if pos != end + 1:
                            log.warning(f"分块下载: 数据不完整 {pos - start}/{end - start + 1}")
                            return False
                        return True
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.error(f"分块下载失败 ({start}-{end}): {e}")
                    return False

        # 启动所有下载任务
        tasks = [download_chunk(i, start, end) for i, (start, end) in enumerate(chunks)]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        # 检查是否所有分块都下载成功
        success_count = sum(1 for r in results if r is True)
        if success_count == len(chunks):
            self.download_complete = True
            log.info(
                f"音频缓冲完成(多线程): {self.total_size} bytes, "
                f"{len(chunks)} 个分块, {self.remote_url[:80]}..."
            )
        else:
            # 有分块下载失败，尝试使用单线程重新下载
            log.warning(f"多线程下载部分失败 ({success_count}/{len(chunks)})，回退到单线程")
            self._chunks = None
            self._chunk_done = []
            self.data = bytearray()  # 清空缓冲区
            await self._do_single_thread_download(session)

    async def wait_for_headers(self, timeout: float = 30.0):
        """等待 HTTP 头就绪（content_type / total_size）"""
        try:
            await asyncio.wait_for(self._headers_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            self.error = "等待响应头超时"

    async def wait_for_completion(self, timeout: float = 120.0, abort: bool = True):
        """等待整个下载完成。abort=False：等不到就回来，下载接着下（音箱来拉时用：
        以前到点就把还在下的删了，一首慢慢下的大文件要从头再下一遍）"""
        try:
            await asyncio.wait_for(self._complete_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            if not abort:
                return
            self.error = "下载超时"
            # 把下载停掉：以前还在后台接着下，手机一重试又开一份，内存里就是两份
            if self._download_task and not self._download_task.done():
                self._download_task.cancel()
            self.data = bytearray()

    def cleanup(self):
        """清理：取消下载任务、释放内存、删掉转好的 WAV 临时文件"""
        if self._download_task and not self._download_task.done():
            self._download_task.cancel()
        self.data = bytearray()
        self.download_complete = False
        path, self._wav_path = self._wav_path, None
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
