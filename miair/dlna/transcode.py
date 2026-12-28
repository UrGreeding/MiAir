"""DLNA：用 ffmpeg 转码成 WAV、按时间定位、视频只取声音"""

import asyncio
import logging
import os
import secrets
import shutil
import tempfile

from aiohttp import web

from miair.dlna.media_buffer import MediaBuffer
from miair.dlna.media_buffer import _UA as _MEDIA_UA

log = logging.getLogger("miair")


class TranscodeMixin:
    """从 DeviceServer 拆出来的方法（原样搬过来），DeviceServer 继承它"""

    def _check_ffmpeg(self) -> str | None:
        """检测 ffmpeg（优先项目目录，其次系统 PATH）"""
        if self._ffmpeg_checked:
            return self._ffmpeg_path
        self._ffmpeg_checked = True
        # 1) 项目目录下的 ffmpeg
        project_dir = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        for name in ("ffmpeg.exe", "ffmpeg"):
            local = os.path.join(project_dir, name)
            if os.path.isfile(local):
                self._ffmpeg_path = local
                log.info(f"ffmpeg 可用 (项目目录): {self._ffmpeg_path}")
                return self._ffmpeg_path
        # 2) 系统 PATH
        self._ffmpeg_path = shutil.which("ffmpeg")
        if self._ffmpeg_path:
            log.info(f"ffmpeg 可用 (系统): {self._ffmpeg_path}")
        else:
            log.info("ffmpeg 未找到，Seek 将使用内置格式处理")
        return self._ffmpeg_path

    async def _ffmpeg_seek(
        self, data: bytes | bytearray, seek_seconds: float, content_type: str, room=None
    ) -> bytes | None:
        """用 ffmpeg 生成从 seek 位置开始的有效音频流。

        room(大小)：读进内存前问一下放不放得下（放得下时它会先腾地方），不行就不读、返回 None

        临时文件的写/读（最多 40MB）放到线程里做，不卡事件循环；读出来直接用 bytes，不再复制"""
        ffmpeg = self._check_ffmpeg()
        if not ffmpeg:
            return None

        # 用魔数检测实际格式，不依赖 content_type
        fmt = self._detect_audio_format(data)
        fmt_map = {
            "flac": ("flac", ".flac"),
            "mp3": ("mp3", ".mp3"),
            "ogg": ("ogg", ".ogg"),
            "aac": ("adts", ".aac"),
            "wav": ("wav", ".wav"),
            "m4a": ("ipod", ".m4a"),
            "wma": ("asf", ".wma"),
        }
        out_fmt, suffix = fmt_map.get(fmt, ("mp3", ".mp3"))

        in_fd, in_path = tempfile.mkstemp(suffix=suffix, prefix="miair_si_")
        out_fd, out_path = tempfile.mkstemp(suffix=suffix, prefix="miair_so_")
        os.close(in_fd)
        os.close(out_fd)
        proc = None
        try:
            await asyncio.to_thread(self._write_file, in_path, data)

            proc = await asyncio.create_subprocess_exec(
                ffmpeg, "-y",
                "-hide_banner", "-loglevel", "error", "-nostdin",
                "-ss", str(seek_seconds),
                "-i", in_path,
                "-c", "copy",
                "-f", out_fmt,
                out_path,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)

            if proc.returncode != 0:
                return None

            if room is not None and not room(os.path.getsize(out_path)):
                return None
            result = await asyncio.to_thread(self._read_file, out_path)
            return result if len(result) > 0 else None

        except asyncio.TimeoutError:
            log.warning("ffmpeg seek 超时")
            if proc:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except (asyncio.TimeoutError, Exception):
                    log.warning("ffmpeg seek 进程杀死后等待超时")
            return None
        except Exception:
            return None
        finally:
            # 确保进程已终止
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=3)
                except Exception:
                    pass
            for p in (in_path, out_path):
                try:
                    if os.path.exists(p):
                        os.unlink(p)
                except OSError:
                    pass

    def create_extract_url(self, remote_url: str, udn: str = "", start: float = 0.0) -> str:
        """视频地址 → 本地「只取声音」的 mp3 流地址。start 为起播位置（秒）。"""
        if not hasattr(self, "_extract_tokens"):
            self._extract_tokens: dict[str, tuple[str, float, str]] = {}
        if len(self._extract_tokens) > 64:          # 只留最近的，免得越积越多
            for k in list(self._extract_tokens)[:-32]:
                self._extract_tokens.pop(k, None)
        token = secrets.token_urlsafe(16)
        self._extract_tokens[token] = (remote_url, max(0.0, float(start or 0.0)), udn)
        return f"http://{self.hostname}:{self.dlna_port}/extract/{token}"

    @staticmethod
    def extract_cmd(ffmpeg: str, remote_url: str, start: float) -> list[str]:
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
               "-user_agent", _MEDIA_UA,
               "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        if start > 0:
            cmd += ["-ss", f"{start:.3f}"]
        # 地址来自局域网里的 DLNA 控制端，只许网络协议，防止 file:// 之类读本机文件
        cmd += ["-protocol_whitelist", "http,https,tcp,tls,crypto,hls,httpproxy",
                "-i", remote_url, "-vn", "-sn", "-dn",
                "-c:a", "libmp3lame", "-b:a", "192k", "-ar", "44100", "-ac", "2",
                "-id3v2_version", "0", "-f", "mp3", "pipe:1"]
        return cmd

    async def _handle_audio_extract(self, request: web.Request) -> web.StreamResponse:
        token = request.match_info.get("token", "")
        entry = getattr(self, "_extract_tokens", {}).get(token)
        if not entry:
            return web.Response(status=404, text="Not Found")
        remote_url, start, udn = entry
        if udn and udn in self._paused_proxy_udns:
            return web.Response(status=403, text="Paused")
        if request.method == "HEAD":
            return web.Response(status=200, headers={"Content-Type": "audio/mpeg"})

        # 登记到本音箱的活跃连接：暂停/停止/切歌时 abort_proxy_for_renderer 能把它取消，
        # finally 里会杀 ffmpeg（以前没登记，ffmpeg 一直跑到音箱自己断开）
        if udn:
            current_task = asyncio.current_task()
            tasks = self._active_proxy_tasks.setdefault(udn, set())
            tasks.add(current_task)
            current_task.add_done_callback(
                lambda t: self._active_proxy_tasks.get(udn, set()).discard(t))

        ffmpeg = self._check_ffmpeg() or "ffmpeg"
        proc = await asyncio.create_subprocess_exec(
            *self.extract_cmd(ffmpeg, remote_url, start),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        # stderr 在后台一直读掉（只留最后一点用来报错），不读的话 ffmpeg 报错多时管道写满会卡住
        err_tail = bytearray()

        async def drain_stderr():
            while True:
                line = await proc.stderr.read(4096)
                if not line:
                    return
                err_tail.extend(line)
                del err_tail[:-1024]
        err_task = asyncio.get_running_loop().create_task(drain_stderr())
        response = web.StreamResponse(status=200, headers={
            "Content-Type": "audio/mpeg", "Cache-Control": "no-cache", "Connection": "close"})
        sent = 0
        log.info(f"视频取声音开始（从 {start:.0f}s）: {remote_url[:80]}")
        try:
            first = await asyncio.wait_for(proc.stdout.read(65536), timeout=20)
            if not first:
                try:
                    await asyncio.wait_for(asyncio.shield(err_task), timeout=2)
                except Exception:
                    pass
                err = bytes(err_tail).decode("utf-8", "ignore")[-300:]
                log.error(f"视频取声音失败: {err}")
                return web.Response(status=502, text="Extract Failed")
            await response.prepare(request)
            await response.write(first)
            sent += len(first)
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                await response.write(chunk)
                sent += len(chunk)
            await response.write_eof()
        except asyncio.TimeoutError:
            log.error("视频取声音超时（20 秒没出数据）")
            return web.Response(status=504, text="Extract Timeout")
        except ConnectionError:
            pass  # 音箱断开
        except asyncio.CancelledError:
            raise  # 切歌、暂停、关服务中止了这个连接：下面杀掉 ffmpeg，再把取消传出去
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except Exception:
                    pass
            err_task.cancel()
            log.info(f"视频取声音结束，已送 {sent // 1024} KB")
        return response

    async def _convert_buffer_to_wav(self, buf: MediaBuffer) -> bool:
        """将缓冲中的音频一次性转换为 WAV (PCM) 格式

        WAV 转码极快（纯解码+写PCM），一首5分钟的歌通常1-2秒内完成。
        转好的 WAV 留在临时文件里（buf._wav_path），代理直接发文件；缓冲里还是原来的数据
        （快进也用原数据，小得多）。以前把 WAV 读进内存再复制一份，40MB 的 FLAC 峰值 160MB。
        临时文件在缓冲清理（MediaBuffer.cleanup）时删。
        """
        if buf._converted:
            return True
        if getattr(self, "_stopped", False):
            return False
        if buf._converting:
            # 另一个请求正在转码，等待完成
            try:
                await asyncio.wait_for(buf._convert_event.wait(), timeout=60)
            except asyncio.TimeoutError:
                pass
            return buf._converted
        
        # 已经是可直接播放的格式
        ct = buf.content_type.lower()
        if "wav" in ct or "x-wav" in ct or "mp3" in ct or "mpeg" in ct:
            buf._converted = True
            return True
        
        buf._converting = True
        # 上次没转成（被暂停 / 切歌打断、失败）事件还亮着：清掉，不然这次同时来的请求不等就走了
        buf._convert_event.clear()
        input_path = None
        output_path = None
        process = None

        keep_output = False
        try:
            # 写入临时输入文件（异步避免大文件写入阻塞事件循环）
            with tempfile.NamedTemporaryFile(suffix='.input', prefix="miair_wi_", delete=False) as f:
                input_path = f.name
            await asyncio.to_thread(self._write_file, input_path, buf.data)
            output_path = input_path + '.wav'
            
            ffmpeg_path = self._check_ffmpeg() or 'ffmpeg'
            cmd = [
                ffmpeg_path, '-y',
                '-hide_banner',
                '-loglevel', 'error',
                '-i', input_path,
                '-vn',                    # 禁用视频
                '-codec:a', 'pcm_s16le',  # 16-bit PCM
                '-ar', '44100',           # 44.1kHz 采样率
                '-ac', '2',               # 立体声
                '-threads', '0',          # 使用所有 CPU 核心
                output_path
            ]
            
            original_size = len(buf.data)
            log.info(f"WAV 转码开始: {buf.content_type} ({original_size} bytes)")
            
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE
            )
            
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(),
                    timeout=30  # WAV 转码很快，30 秒绰绰有余
                )
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except Exception:
                    pass
                log.error("WAV 转码超时")
                return False
            
            if process.returncode != 0:
                stderr_str = stderr.decode('utf-8', errors='ignore') if stderr else ""
                log.error(f"WAV 转码失败 (rc={process.returncode}): {stderr_str[:200]}")
                return False
            
            # 读取转码结果
            if not os.path.isfile(output_path):
                log.error("WAV 转码未产生输出文件")
                return False
            
            wav_size = os.path.getsize(output_path)
            if not wav_size:
                log.error("WAV 转码输出文件为空")
                return False
            if not buf.download_complete:
                # 转码期间缓冲被清掉了（切歌/停服）：结果不要了
                return False

            # 不读进内存：记下文件路径，代理直接从文件发
            if buf._wav_path:
                try:
                    os.unlink(buf._wav_path)
                except OSError:
                    pass
            buf._wav_path = output_path
            buf._converted = True
            keep_output = True

            log.info(
                f"WAV 转码完成: {wav_size} bytes "
                f"(原 {original_size} bytes, {wav_size / max(original_size, 1):.1f}x)，从临时文件发"
            )
            return True
            
        except Exception as e:
            log.error(f"WAV 转码异常: {e}")
            return False
        finally:
            # 被取消（切歌、暂停、关服务）时 ffmpeg 还在跑：杀掉，不然它在后台把整首解码完
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except BaseException:
                    pass
            # 清理临时文件和状态（转好的 WAV 留给代理发）
            for p in (input_path, None if keep_output else output_path):
                if p:
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
            buf._converting = False
            buf._convert_event.set()

    @staticmethod
    def _write_file(path: str, data: bytes | bytearray):
        """写入文件（在线程池中执行，避免阻塞事件循环）"""
        with open(path, 'wb') as f:
            f.write(data)

    @staticmethod
    def _read_file(path: str) -> bytes:
        """读取文件（在线程池中执行，避免阻塞事件循环）"""
        with open(path, 'rb') as f:
            return f.read()

    def _get_ffmpeg_input_format(self, content_type: str, remote_url: str = "") -> str:
        """根据Content-Type和URL获取ffmpeg输入格式"""
        content_type_lower = content_type.lower()
        
        # 首先检查URL后缀
        if remote_url:
            url_lower = remote_url.lower()
            if ".flac" in url_lower:
                return "flac"
            elif ".ogg" in url_lower or ".opus" in url_lower:
                return "ogg"
            elif ".wav" in url_lower:
                return "wav"
            elif ".m4a" in url_lower:
                return "aac"
            elif ".mp3" in url_lower:
                return "mp3"
        
        # 根据Content-Type判断
        if "flac" in content_type_lower:
            return "flac"
        elif "ogg" in content_type_lower or "opus" in content_type_lower:
            return "ogg"
        elif "wav" in content_type_lower:
            return "wav"
        elif "m4a" in content_type_lower or "aac" in content_type_lower:
            return "aac"
        elif "mp3" in content_type_lower or "mpeg" in content_type_lower:
            return "mp3"
        else:
            # 对于未知格式，尝试使用原始数据
            return "data"
