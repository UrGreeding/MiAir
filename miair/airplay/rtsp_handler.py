"""AirPlay 1：处理 iPhone 发来的 RTSP 指令（OPTIONS / ANNOUNCE / SETUP / RECORD / ...）"""

import base64
import logging
import socket
import threading
import time


from miair.airplay.ap1_auth import AIRPORT_PRIVATE_KEY, AP1Security
from miair.airplay.ports import bind_preferred
from miair.airplay.rtp import NTPClockSync, PlaybackPacer

log = logging.getLogger("miair")



# RTSP 请求头、请求体最多这么大（封面图几百 KB；再大就是乱来的，断开）
_MAX_HEADER_BYTES = 16 * 1024
_MAX_BODY_BYTES = 4 * 1024 * 1024

class RtspHandlerMixin:
    """从 AirPlayServer 拆出来的方法（原样搬过来），AirPlayServer 继承它"""

    def _handle_rtsp_client(self, sock: socket.socket, addr: tuple):
        """处理 RTSP 客户端连接"""
        log.info(f"AirPlay 客户端连接: {addr}")
        # 这条连接的会话标记：ANNOUNCE / SETUP 时把它设成“当前会话”。播放状态、客户端地址
        # 都在 self 上只有一份，以前随便哪条连接（问一下 /info 的、断网后还没超时的旧连接）
        # 断开时都会把正在放的停掉、把地址改掉
        my_session = object()
        pending = b""          # 上一个请求后面多读到的字节（下一个请求的开头）
        session_active = False
        rtp_socket = None
        rtp_thread = None
        control_socket = None
        timing_socket = None
        teardown_done = False  # 避免 TEARDOWN 和 finally 双重触发回调

        # 设置客户端 socket 超时，防止无限阻塞导致线程卡死
        sock.settimeout(30.0)
        # 关闭 Nagle 算法，RTSP 响应立即发送
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        try:
            while self._running:
                # 读取 RTSP 请求头（最多 16KB：局域网里谁都能连，不限的话一直发能把内存吃光）
                data = pending
                pending = b""
                while b"\r\n\r\n" not in data:
                    if len(data) > _MAX_HEADER_BYTES:
                        log.warning(f"RTSP 请求头太大，断开: {addr}")
                        return
                    chunk = sock.recv(4096)
                    if not chunk:
                        log.info(f"AirPlay 客户端关闭连接: {addr}")
                        return
                    data += chunk

                header_end = data.find(b"\r\n\r\n")
                header_lines = data[:header_end].decode("utf-8", errors="replace").split("\r\n")
                body = data[header_end + 4:]

                if not header_lines:
                    log.warning("RTSP 空请求头")
                    continue

                request_line = header_lines[0]
                parts = request_line.split()
                if len(parts) < 3:
                    log.warning(f"RTSP 无效请求行: {request_line}")
                    continue

                method = parts[0]
                path = parts[1]
                protocol = parts[2]

                headers = {}
                for line in header_lines[1:]:
                    if ":" in line:
                        key, value = line.split(":", 1)
                        headers[key.strip()] = value.strip()

                # 记录客户端名称 (通常在 X-Apple-Device-Name 或 User-Agent)
                if "X-Apple-Device-Name" in headers:
                    self._client_name = headers["X-Apple-Device-Name"]
                elif "User-Agent" in headers and not self._client_name:
                    ua = headers["User-Agent"]
                    if "/" in ua:
                        self._client_name = ua.split("/")[0]

                # 如果有 Content-Length，继续读取请求体
                content_length = int(headers.get("Content-Length", 0))
                if content_length < 0 or content_length > _MAX_BODY_BYTES:
                    log.warning(f"RTSP 请求体太大（{content_length}），断开: {addr}")
                    return
                if content_length > 0 and len(body) < content_length:
                    # bytearray 追加，不每次拷贝整个 body（4MB 封面以前要拷贝几 GB）
                    buf = bytearray(body)
                    while len(buf) < content_length:
                        chunk = sock.recv(65536)
                        if not chunk:
                            log.info(f"AirPlay 客户端关闭连接: {addr}")
                            return
                        buf += chunk
                    body = bytes(buf)
                # 多读到的是下一个请求的开头，留着（以前直接扔了，那个请求永远没回应）
                pending = body[content_length:]
                body = body[:content_length]

                cseq = headers.get("CSeq", "0")

                if method == "OPTIONS":
                    response_headers = {
                        "Public": "ANNOUNCE, SETUP, RECORD, PAUSE, FLUSH, FLUSHBUFFERED, TEARDOWN, OPTIONS, POST, GET, PUT, SETPEERSX, SETMAGICCOOKIE, GET_PARAMETER, SET_PARAMETER",
                        "Apple-Jack-Status": "connected; type=analog",
                    }
                    # AirPlay 1 认证: 响应 Apple-Challenge
                    apple_challenge = headers.get("Apple-Challenge")
                    if apple_challenge:
                        apple_response = AP1Security.compute_apple_response(
                            apple_challenge,
                            self.ipv4_bin,
                            self.device_id_bin,
                        )
                        response_headers["Apple-Response"] = apple_response
                    self._send_rtsp_response(sock, 200, cseq, response_headers)

                elif method == "ANNOUNCE":
                    self._take_session(my_session, sock, addr)
                    self._is_playing = True
                    self._handle_announce(sock, headers, body, cseq)

                elif method == "SETUP":
                    self._take_session(my_session, sock, addr)
                    # 同一条连接又 SETUP 一次：先关掉上次的端口（以前留着，收包 / 对时线程一直跑；
                    # 收包线程还在旧端口上，新端口的声音没人收）
                    for s in (rtp_socket, control_socket, timing_socket):
                        if s:
                            try:
                                s.close()
                            except OSError:
                                pass
                    rtp_thread = None
                    session_active, rtp_socket, control_socket, timing_socket = self._handle_setup(sock, headers, cseq)

                elif method == "RECORD":
                    self._handle_record(sock, cseq)
                    # 启动 RTP 接收线程
                    if rtp_socket and not rtp_thread:
                        rtp_thread = threading.Thread(
                            target=self._rtp_receive_loop,
                            args=(rtp_socket,),
                            daemon=True,
                        )
                        rtp_thread.start()

                elif method == "PAUSE":
                    self._stream_server.stop_streaming()
                    self._send_rtsp_response(sock, 200, cseq)

                elif method == "TEARDOWN":
                    teardown_done = True
                    if getattr(self, "_active_session", None) is my_session:
                        self._is_playing = False
                        self._client_name = ""
                        self._stream_server.stop_streaming()
                        self._active_session = None
                        self._safe_call_on_play_stop()
                    self._send_rtsp_response(sock, 200, cseq)
                    break

                elif method == "FLUSH":
                    # FLUSH 中的 RTP-Info 头告知接收端：从此 seq/rtptime 开始新的播放
                    self._on_flush(headers.get("RTP-Info", ""))
                    # 响应中返回当前接收端的 RTP 状态
                    self._send_rtsp_response(sock, 200, cseq, {
                        "RTP-Info": f"seq={self._last_rtp_seq};rtptime={self._last_rtp_timestamp}",
                    })

                elif method == "FLUSHBUFFERED":
                    # FLUSHBUFFERED 用于 buffered 模式，包含 from_seq/until_seq 范围
                    rtp_info = headers.get("RTP-Info", "")
                    log.info(f"RTSP FLUSHBUFFERED: RTP-Info={rtp_info}")
                    self._on_flush("")
                    self._send_rtsp_response(sock, 200, cseq, {
                        "RTP-Info": f"seq={self._last_rtp_seq};rtptime={self._last_rtp_timestamp}",
                    })

                elif method == "GET_PARAMETER":
                    vol_body = f"volume: {self._last_volume_db:.2f}\r\n".encode()
                    self._send_rtsp_response(sock, 200, cseq, {
                        "Content-Type": "text/parameters",
                        "Content-Length": str(len(vol_body)),
                    })
                    sock.sendall(vol_body)

                elif method == "SET_VOLUME_NOTIFICATION":
                    self._send_rtsp_response(sock, 200, cseq)

                elif method == "SET_PARAMETER":
                    content_type = headers.get("Content-Type", "")
                    if not content_type.startswith("image/"):
                        body_str = body.decode("utf-8", errors="replace")
                        
                        # 解析音量: volume: -15.00
                        if "volume:" in body_str:
                            try:
                                vol_str = body_str.split("volume:")[1].strip().split("\r\n")[0]
                                vol_db = float(vol_str)
                                self._last_volume_db = vol_db
                                log.info(f"AirPlay 调节音量: {vol_db} dB")
                                if self.on_volume_change:
                                    self.on_volume_change(vol_db)
                            except Exception as e:
                                log.error(f"解析音量失败: {e}")
                    else:
                        pass
                    self._send_rtsp_response(sock, 200, cseq)

                elif method == "POST" and path == "/fp-setup":
                    self._handle_fp_setup(sock, body, cseq)

                elif method == "POST":
                    log.info(f"未处理的 POST 路径: {path}")
                    self._send_rtsp_response(sock, 200, cseq)

                elif method == "GET" and path.split("?")[0] == "/info":
                    # 发送端（iPhone / pyatv）连上来先问「你是什么设备」。原来走到下面的兜底，
                    # 回一个空的 200，pyatv 解析 plist 直接报错退出；按 mDNS 里广播的内容如实回答
                    self._send_info(sock, cseq)

                else:
                    log.info(f"未处理的 RTSP 方法: {method} {path}")
                    self._send_rtsp_response(sock, 200, cseq)

        except socket.timeout:
            log.warning(f"RTSP 客户端超时: {addr}")
        except Exception as e:
            log.error(f"RTSP handler error: {e}")
        finally:
            # 无论正常 TEARDOWN 还是异常断开，都要重置播放状态——但只限当前会话这条连接
            mine = getattr(self, "_active_session", None) is my_session
            if mine:
                self._is_playing = False
                self._client_name = ""
                self._active_session = None
                self._active_sock = None
            # 关闭所有 socket（RTP、RTCP control、timing）
            for s in (rtp_socket, control_socket, timing_socket):
                if s:
                    try:
                        s.close()
                    except Exception:
                        pass
            sock.close()
            log.info(f"AirPlay 客户端断开: {addr}")
            # 异常断开时触发 on_play_stop 回调（TEARDOWN 已触发过则跳过；不是当前会话的不管）
            if mine and not teardown_done:
                self._safe_call_on_play_stop()

    def _take_session(self, my_session, sock: socket.socket, addr) -> None:
        """这条连接成为当前会话：记下客户端地址；换了连接（另一台手机、断网重连）就把旧连接断掉，
        它的收包线程跟着停（以前两条连接的声音写进同一个队列，解码器也被两个线程同时用）。
        新会话开始时清掉上次留下的 FLUSH（以前暂停后留着，新连接一来按旧序号扔包，静音几分钟）"""
        self._rtsp_client_addr = addr
        old = getattr(self, "_active_session", None)
        if old is my_session:
            return
        old_sock = getattr(self, "_active_sock", None)
        self._active_session = my_session
        self._active_sock = sock
        self._flush_flag.clear()
        self._flush_point = None
        if old is not None and old_sock is not None and old_sock is not sock:
            log.info("AirPlay: 新的连接接管播放，断开旧连接")
            try:
                old_sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _on_flush(self, rtp_info: str) -> None:
        """FLUSH：RTP-Info 里有 seq / rtptime 就只扔那之前的（之后的是新声音，可能已经到了）；
        没有就全清。收包线程那边按 _flush_point 处理排序缓冲。"""
        seq = rtptime = None
        for part in rtp_info.split(";"):
            k, _, v = part.strip().partition("=")
            try:
                if k == "seq":
                    seq = int(v) & 0xFFFF
                elif k == "rtptime":
                    rtptime = int(v) & 0xFFFFFFFF
            except ValueError:
                pass
        if seq is not None and rtptime is not None:
            log.info(f"RTSP FLUSH: seq={seq} rtptime={rtptime}（只扔这之前的）")
            self._flush_point = (seq, rtptime)
            self._stream_server.flush_before(rtptime)
        else:
            log.info(f"RTSP FLUSH: 没给位置（{rtp_info!r}），全清")
            self._flush_point = None
            self._stream_server.flush_all()
        self._flush_flag.set()

    def _handle_fp_setup(self, sock: socket.socket, body: bytes, cseq: str):
        """处理 FairPlay 认证 (POST /fp-setup)

        iOS 会发送两轮 fp-setup 请求:
        - 第一轮 (seq=1): 16 字节请求，返回 142 字节响应
        - 第二轮 (seq=3): 164 字节请求，返回 32 字节响应
        """
        log.info(f"FairPlay setup: 收到 {len(body)} 字节")

        if len(body) < 16:
            log.warning(f"FairPlay 请求太短: {len(body)} 字节")
            self._send_rtsp_response(sock, 400, cseq)
            return
        if len(body) == 164:
            self._fp_keymsg = body
            log.info("保存 FairPlay keymsg (164 字节)")

        try:
            response = self._playfair.fairplay_setup(self._fp_state, body)
            if response:
                log.info(f"FairPlay setup 响应: {len(response)} 字节")
                # 发送带二进制内容的 RTSP 响应
                self._send_rtsp_binary_response(sock, 200, cseq, response,
                                                 "application/octet-stream")
            else:
                log.warning("FairPlay setup 未能生成响应")
                self._send_rtsp_response(sock, 200, cseq)
        except Exception as e:
            log.error(f"FairPlay setup 错误: {e}")
            import traceback
            log.error(traceback.format_exc())
            self._send_rtsp_response(sock, 500, cseq)

    def _send_rtsp_binary_response(self, sock: socket.socket, status: int,
                                    cseq: str, body: bytes,
                                    content_type: str = "application/octet-stream"):
        """发送包含二进制内容体的 RTSP 响应"""
        status_text = {200: "OK", 400: "Bad Request", 500: "Internal Server Error"}.get(status, "OK")
        response = f"RTSP/1.0 {status} {status_text}\r\n"
        response += f"CSeq: {cseq}\r\n"
        response += "Server: AirTunes/105.1\r\n"
        response += f"Content-Type: {content_type}\r\n"
        response += f"Content-Length: {len(body)}\r\n"
        response += "\r\n"
        sock.sendall(response.encode("utf-8") + body)

    def _handle_announce(self, sock: socket.socket, headers: dict, body: bytes, cseq: str):
        """处理 ANNOUNCE 请求 - 解析 SDP"""
        sdp = body.decode("utf-8", errors="replace")

        # 解析 SDP 提取音频参数
        self._sample_rate = 44100
        self._channels = 2
        self._audio_format = 0
        aes_key = None
        aes_iv = None
        aes_key_type = None

        for line in sdp.split("\n"):
            line = line.strip()
            if not line:
                continue
            
            # i= 字段通常包含设备名称 (例如: i=Kiri的iPhone)
            if line.startswith("i="):
                name = line[2:].strip()
                if name:
                    self._client_name = name
                    log.info(f"从 SDP 中识别到客户端名称: {self._client_name}")

            if line.startswith("a=rtpmap:"):
                parts = line.split()
                if len(parts) >= 2:
                    fmt = parts[1]
                    if "AppleLossless" in fmt:
                        self._audio_format = 0x2
                    elif "mpeg4-generic" in fmt:
                        self._audio_format = 0x4
                    elif "L16" in fmt or "PCM" in fmt:
                        self._audio_format = 0x1
            elif line.startswith("a=fmtp:"):
                parts = line.split()
                self._fmtp_params = parts[1:]  # 保存完整 fmtp 参数（去掉 payload type）
                if len(parts) >= 12:
                    try:
                        sr, ch = int(parts[11]), int(parts[7])
                        # 采样率 0 会在解码、对时里除零，线程悄悄退出：不合理的值用默认的
                        if 8000 <= sr <= 192000 and 1 <= ch <= 8:
                            self._sample_rate, self._channels = sr, ch
                        else:
                            log.warning(f"AirPlay: SDP 里采样率 {sr} / 声道 {ch} 不对，用默认的")
                    except (ValueError, IndexError):
                        pass
            elif line.startswith("a=rsaaeskey:"):
                key_data = line.split(":", 1)[1].strip()
                # base64 可能缺少 padding
                key_data += "=" * (4 - len(key_data) % 4) if len(key_data) % 4 else ""
                aes_key = base64.b64decode(key_data)
                aes_key_type = "rsa"
            elif line.startswith("a=fpaeskey:"):
                key_data = line.split(":", 1)[1].strip()
                key_data += "=" * (4 - len(key_data) % 4) if len(key_data) % 4 else ""
                aes_key = base64.b64decode(key_data)
                aes_key_type = "fairplay"
            elif line.startswith("a=aesiv:"):
                iv_data = line.split(":", 1)[1].strip()
                iv_data += "=" * (4 - len(iv_data) % 4) if len(iv_data) % 4 else ""
                aes_iv = base64.b64decode(iv_data)

        if aes_key and aes_iv:
            if aes_key_type == "rsa":
                # 解密 RSA AES 密钥
                self._session_key = self._decrypt_rsa_aes_key(aes_key)
                log.info("音频加密已启用 (RSA)")
            else:
                # 解密 FairPlay AES 密钥
                try:
                    from miair.airplay.playfair import FairPlayAES
                    fp_aes = FairPlayAES(fpaeskey=aes_key, aesiv=aes_iv, keymsg=self._fp_keymsg)
                    self._session_key = fp_aes.aeskey
                    log.info("音频加密已启用 (FairPlay)")
                except ImportError as e:
                    log.error(f"无法加载 FairPlay 解密模块 (ap2): {e}")
                    # 如果缺少 ap2，尝试使用 fp_decrypt 中的逻辑或其他 fallback
                    self._session_key = None
            
            self._session_iv = aes_iv
            self._session_iv16 = aes_iv[:16] if aes_iv else None
        else:
            self._session_key = None
            self._session_iv = None
            self._session_iv16 = None
            log.info("音频未加密")

        # 初始化音频解码器
        self._init_decoder()

        self._send_rtsp_response(sock, 200, cseq)

    def _decrypt_rsa_aes_key(self, encrypted_key: bytes) -> bytes:
        """使用 AirPort 私钥解密 AES 密钥"""
        # RAOP 的 rsaaeskey 用的是 OAEP 填充（shairport-sync 也是）。以前按 PKCS#1 v1.5 解，
        # 解不出来就悄悄用全 0 的密钥，用 rsaaeskey 的发送端（iTunes 等）放出来全是噪音
        from Crypto.PublicKey import RSA
        from Crypto.Cipher import PKCS1_OAEP

        key = RSA.import_key(AIRPORT_PRIVATE_KEY)
        try:
            return PKCS1_OAEP.new(key).decrypt(encrypted_key)[:16]
        except (ValueError, TypeError) as e:
            log.error(f"AirPlay: 解不开 AES 密钥（{e}），这次声音会是噪音")
            return b"\x00" * 16

    def _handle_setup(self, sock: socket.socket, headers: dict, cseq: str) -> tuple:
        """处理 SETUP 请求

        客户端发送的 Transport 头包含客户端的 control_port 和 timing_port。
        服务端需要创建自己的三个 UDP socket:
        - server_port: 接收 RTP 音频数据
        - control_port: 接收/发送 RTCP 控制包
        - timing_port: 接收/发送 NTP timing 包
        """
        transport = headers.get("Transport", "")

        # 解析 iPhone 的 control_port 和 timing_port
        client_timing_port = 0
        client_control_port = 0
        for part in transport.split(";"):
            part = part.strip()
            if "timing_port" in part:
                try: client_timing_port = int(part.split("=")[1])
                except (ValueError, IndexError): pass
            elif "control_port" in part:
                try: client_control_port = int(part.split("=")[1])
                except (ValueError, IndexError): pass

        # 创建 RTP 接收 socket (server_port - 音频数据)
        rtp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rtp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # 增大内核 UDP 接收缓冲区到 1MB，防止高频小包场景下内核丢包
        rtp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1048576)
        rtp_socket.settimeout(1.0)
        bind_preferred(rtp_socket, (self._port_base + 2) if self._port_base else 0)
        server_port = rtp_socket.getsockname()[1]

        # 创建 RTCP 控制 socket (control_port)
        control_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        control_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        control_socket.settimeout(2.0)
        bind_preferred(control_socket, (self._port_base + 3) if self._port_base else 0)
        control_port = control_socket.getsockname()[1]

        # 存储 socket 引用，供 RTCP 重传使用
        self._rtcp_control_socket = control_socket
        self._rtp_data_socket = rtp_socket

        # 创建 timing socket (NTP 时间同步)
        timing_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        timing_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        timing_socket.settimeout(1.0)  # 短超时，timing_loop 内部管理发送间隔
        bind_preferred(timing_socket, (self._port_base + 4) if self._port_base else 0)
        timing_port = timing_socket.getsockname()[1]

        # 初始化时间同步对象
        self._timing_socket = timing_socket
        self._clock_sync = NTPClockSync()
        self._timing_pacer = PlaybackPacer(self._sample_rate)
        if client_timing_port > 0 and self._rtsp_client_addr:
            self._timing_client_addr = (self._rtsp_client_addr[0], client_timing_port)
        if client_control_port > 0 and self._rtsp_client_addr:
            self._rtcp_control_addr = (self._rtsp_client_addr[0], client_control_port)

        timing_thread = threading.Thread(
            target=self._timing_loop,
            args=(timing_socket,),
            daemon=True,
        )
        timing_thread.start()

        # 启动 RTCP (control) 接收线程
        rtcp_thread = threading.Thread(
            target=self._rtcp_loop,
            args=(control_socket,),
            daemon=True,
        )
        rtcp_thread.start()

        # 构建 Transport 响应 - RAOP 格式
        # server_port = RTP 音频端口, control_port = RTCP 端口, timing_port = NTP 端口
        transport_response = (
            f"RTP/AVP/UDP;unicast;mode=record;"
            f"server_port={server_port};"
            f"control_port={control_port};"
            f"timing_port={timing_port}"
        )

        log.info(f"SETUP 响应: server_port={server_port}, control_port={control_port}, timing_port={timing_port}")

        self._send_rtsp_response(sock, 200, cseq, {
            "Transport": transport_response,
            "Session": "1",
            "Audio-Jack-Status": "connected; type=analog",
        })

        return True, rtp_socket, control_socket, timing_socket

    def _handle_record(self, sock: socket.socket, cseq: str):
        """处理 RECORD 请求 - 开始播放"""
        self.last_begin_at = time.time()      # 跟随音箱音量时，开头这阵手机发的音量不算
        self._stream_server.start_streaming()

        if self.on_play_start:
            try:
                self.on_play_start(self._stream_server.stream_url)
            except Exception as e:
                log.error(f"on_play_start error: {e}")

        self._send_rtsp_response(sock, 200, cseq, {
            "Audio-Latency": "0",
            "RTP-Info": f"seq={self._last_rtp_seq};rtptime={self._last_rtp_timestamp}",
        })

    def _send_info(self, sock: socket.socket, cseq: str) -> None:
        import plistlib
        info = {
            "deviceID": self.device_id,
            "macAddress": self.device_id,
            "features": self._INFO_FEATURES,
            "model": "AirPort4,107",
            "name": self.device_name,
            "sourceVersion": "105.1",
            "statusFlags": 4,
            "audioFormats": [{"type": 100, "audioInputFormats": 0x3FFFFFC, "audioOutputFormats": 0x3FFFFFC}],
            "audioLatencies": [{"type": 100, "audioType": "default", "inputLatencyMicros": 0, "outputLatencyMicros": 0}],
        }
        body = plistlib.dumps(info, fmt=plistlib.FMT_BINARY)
        self._send_rtsp_response(sock, 200, cseq, {
            "Content-Type": "application/x-apple-binary-plist",
            "Content-Length": str(len(body)),
        }, body=body)

    def _send_rtsp_response(self, sock: socket.socket, code: int, cseq: str, headers: dict | None = None,
                            body: bytes | None = None):
        """发送 RTSP 响应"""
        messages = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            404: "Not Found",
            500: "Internal Server Error",
        }
        msg = messages.get(code, "Unknown")

        response = f"RTSP/1.0 {code} {msg}\r\n"
        response += f"CSeq: {cseq}\r\n"
        # AirPlay 1 使用 AirTunes/105.1，AirPlay 2 使用 366.0
        response += "Server: AirTunes/105.1\r\n"

        if headers:
            for key, value in headers.items():
                response += f"{key}: {value}\r\n"

        response += "\r\n"
        sock.sendall(response.encode() + (body or b""))
