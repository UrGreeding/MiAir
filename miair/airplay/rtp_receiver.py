"""AirPlay 1：收声音包（RTP）、补包请求（RTCP）、对时、解码"""

import logging
import queue
import socket
import struct
import threading
import time

from Crypto.Cipher import AES


from miair.airplay.rtp import NTPClockSync, PacketData, RtpReorderer

log = logging.getLogger("miair")


class RtpReceiverMixin:
    """从 AirPlayServer 拆出来的方法（原样搬过来），AirPlayServer 继承它"""

    def _init_decoder(self):
        """初始化音频解码器"""
        import av   # 只有内置 AirPlay 1 用；放这里，用 AirPlay 2 时整个程序不加载 PyAV
        try:
            # 从 fmtp 参数中提取 bitdepth，默认 16
            bitdepth = 16
            p = self._fmtp_params
            if len(p) >= 3:
                try:
                    bitdepth = int(p[2])
                except (ValueError, IndexError):
                    pass

            if self._audio_format == 0x2:  # ALAC
                codec = av.codec.Codec("alac", "r")
                self._codec_context = av.codec.CodecContext.create(codec)
                self._codec_context.sample_rate = self._sample_rate
                self._codec_context.layout = "stereo" if self._channels >= 2 else "mono"
                
                # ALAC 解码器需要设置正确的采样格式
                if bitdepth == 24:
                    self._codec_context.format = av.AudioFormat("s32p")
                else:
                    self._codec_context.format = av.AudioFormat("s16p")
                
                # ALAC extradata ("magic cookie") - 36 bytes
                if len(p) >= 11:
                    try:
                        spf = int(p[0])
                        # 格式: size(4) + 'alac'(4) + version(4) + ALACSpecificConfig
                        extradata = struct.pack(
                            ">I4sIIBBBBBBHIII",
                            36, b"alac", 0,
                            spf,            # frameLength
                            int(p[1]),      # compatibleVersion
                            bitdepth,       # bitDepth
                            int(p[3]),      # historyMult
                            int(p[4]),      # initialHistory
                            int(p[5]),      # riceLimit
                            int(p[6]),      # numChannels
                            int(p[7]),      # maxRunLength
                            int(p[8]),      # maxFrameBytes
                            int(p[9]),      # avgBitRate
                            int(p[10]),     # sampleRate
                        )
                        self._codec_context.extradata = extradata
                    except (ValueError, IndexError, struct.error) as e:
                        log.warning(f"ALAC extradata 构建失败: {e}")
                        extradata = struct.pack(
                            ">I4sIIBBBBBBHIII",
                            36, b"alac", 0,
                            352, 0, 16, 40, 10, 14, 2, 255, 0, 0, 44100
                        )
                        self._codec_context.extradata = extradata
                else:
                    # 默认配置
                    extradata = struct.pack(
                        ">I4sIIBBBBBBHIII",
                        36, b"alac", 0,
                        352, 0, bitdepth, 40, 10, 14, self._channels, 255, 0, 0, self._sample_rate
                    )
                    self._codec_context.extradata = extradata
                
                # 打开解码器
                self._codec_context.open()
            elif self._audio_format == 0x4:  # AAC
                codec = av.codec.Codec("aac", "r")
                self._codec_context = av.codec.CodecContext.create(codec)
                self._codec_context.sample_rate = self._sample_rate
                self._codec_context.layout = "stereo" if self._channels >= 2 else "mono"
                self._codec_context.open()
            elif self._audio_format == 0x1:  # PCM
                self._codec_context = None

            # 重采样仅做格式转换 (planar→packed s16le)，不改变采样率
            # 之前 44100→48000 是冗余的，MP3 模式下 ffmpeg 还会再转回 44100
            self._resampler = av.AudioResampler(
                format=av.AudioFormat("s16").packed,
                layout="stereo" if self._channels >= 2 else "mono",
                rate=self._sample_rate,  # 保持原始采样率，避免冗余重采样
            )

            self._stream_server.set_audio_params(self._sample_rate, self._channels, 2)
            # 预计算单帧静音数据 (352 samples * ch * 2 bytes)，避免循环中反复分配
            self._silence_frame = b'\x00' * (self._sample_rate * self._channels * 2 * 352 // self._sample_rate)
            log.info(f"音频解码器初始化: fmt={self._audio_format}, sr={self._sample_rate}, ch={self._channels}, bits={bitdepth}")
        except Exception as e:
            log.error(f"解码器初始化失败: {e}")
            import traceback
            log.error(traceback.format_exc())

    def _request_retransmit(self, start_seq: int, count: int):
        """向 iPhone 发送 RTCP REXMIT_REQUEST 请求重传丢失的 RTP 包

        RTCP type 0xd5 (213) 格式:
          byte 0:   0x80 (version=2)
          byte 1:   0xd5 (type)
          byte 2-3: length in 32-bit words
          byte 4-5: start sequence number
          byte 6-7: amount of following missing packets
        """
        sock = self._rtcp_control_socket
        addr = self._rtcp_control_addr
        if not sock or not addr:
            return
        try:
            req = bytearray(8)
            req[0] = 0x80
            req[1] = 0xd5  # REXMIT_REQUEST
            req[2:4] = (2).to_bytes(2, 'big')  # length = 8 bytes / 4 = 2 words
            req[4:6] = start_seq.to_bytes(2, 'big')
            req[6:8] = count.to_bytes(2, 'big')
            sock.sendto(bytes(req), addr)
        except Exception as e:
            log.debug(f"RTCP 重传请求失败: {e}")

    def _rtcp_loop(self, rtcp_socket: socket.socket):
        """RTCP 控制包接收循环

        处理:
        - TIME_ANNOUNCE (0xd4/212): NTP 时间同步
        - REXMIT_RESPONSE (0xd6/214): iPhone 返回的重传包，注入 RTP 数据流
        """
        log.info("RTCP 线程启动")
        try:
            while self._running:
                try:
                    data, addr = rtcp_socket.recvfrom(1500)
                    if not data or len(data) < 4:
                        continue
                    # 只收当前手机发的（局域网里谁都能往这个端口发，一个假的同步包能让解码停住）
                    cli = self._rtsp_client_addr
                    if cli and addr[0] != cli[0]:
                        continue

                    # 记录 iPhone 控制端口地址（用于发送重传请求）
                    if not self._rtcp_control_addr:
                        self._rtcp_control_addr = addr

                    ptype = data[1]
                    if ptype == 212:  # TIME_ANNOUNCE_NTP (D4 sync 包)
                        if len(data) >= 20:
                            sender_rtp_ts = int.from_bytes(data[4:8], 'big')
                            ntp_sec = int.from_bytes(data[8:12], 'big')
                            ntp_frac = int.from_bytes(data[12:16], 'big')
                            ntp_time = ntp_sec + (ntp_frac * 2**-32)
                            play_at_rtp_ts = int.from_bytes(data[16:20], 'big')
                            if self._timing_pacer:
                                self._timing_pacer.update_anchor(
                                    sender_rtp_ts, ntp_time, play_at_rtp_ts)
                    elif ptype == 214:  # REXMIT_RESPONSE — iPhone 重传的 RTP 包
                        # data[4:] 是完整的 RTP 包，注入 RTP 数据 socket
                        rtp_data = data[4:]
                        if len(rtp_data) >= 12 and self._rtp_data_socket:
                            try:
                                rtp_port = self._rtp_data_socket.getsockname()[1]
                                self._rtp_data_socket.sendto(rtp_data, ('127.0.0.1', rtp_port))
                            except Exception as e:
                                log.debug(f"RTCP 重传包注入失败: {e}")
                except socket.timeout:
                    continue
                except OSError:
                    break
        except Exception:
            log.exception("RTCP 线程出错退出")
        finally:
            rtcp_socket.close()
            log.info("RTCP 线程已停止")

    def _timing_loop(self, timing_socket: socket.socket):
        """双向 NTP 时间同步循环

        - 响应 iPhone 的 0x52 timing 请求（原有逻辑）
        - 主动向 iPhone 发送 0x52 timing 请求（每 3 秒一次，前 3 次 300ms 间隔）
        - 从 0x53 响应计算 RTT，更新 NTPClockSync 延迟估计
        """
        NTP_EPOCH = NTPClockSync.NTP_EPOCH_OFFSET
        # 发送间隔: 前 3 次 300ms（快速收敛），之后 3 秒
        _fast_pings_left = 3
        _fast_interval = 0.3
        _normal_interval = 3.0
        _last_send_time = 0.0
        _pending_seq: int | None = None
        _send_mono: float = 0.0

        try:
            while self._running:
                # --- 主动发送 timing request ---
                now = time.time()
                client_addr = self._timing_client_addr
                interval = _fast_interval if _fast_pings_left > 0 else _normal_interval
                if client_addr and (now - _last_send_time) >= interval:
                    self._timing_request_seq = (self._timing_request_seq + 1) & 0xFFFF
                    _pending_seq = self._timing_request_seq
                    _send_mono = time.perf_counter()

                    req = bytearray(32)
                    req[0] = 0x80
                    req[1] = 0x52  # TIME_REQUEST
                    req[2:4] = self._timing_request_seq.to_bytes(2, 'big')
                    # bytes 24-31: our send time as NTP timestamp
                    ntp_now = now + NTP_EPOCH
                    ntp_sec = int(ntp_now)
                    ntp_frac = int((ntp_now - ntp_sec) * (2**32))
                    req[24:28] = ntp_sec.to_bytes(4, 'big')
                    req[28:32] = ntp_frac.to_bytes(4, 'big')

                    try:
                        timing_socket.sendto(bytes(req), client_addr)
                        if _fast_pings_left > 0:
                            _fast_pings_left -= 1
                    except Exception:
                        pass
                    _last_send_time = now

                # --- 接收并处理包 ---
                try:
                    data, addr = timing_socket.recvfrom(256)
                except socket.timeout:
                    continue
                if not data or len(data) < 32:
                    continue
                cli = self._timing_client_addr
                if cli and addr[0] != cli[0]:
                    continue                      # 不是当前手机发来的对时回复

                ptype = data[1] & 0x7f

                if ptype == 0x52:
                    # iPhone 发来 timing request → 回复 response
                    recv_now = time.time()
                    ntp_recv = recv_now + NTP_EPOCH
                    ntp_sec = int(ntp_recv)
                    ntp_frac = int((ntp_recv - ntp_sec) * (2**32))

                    response = bytearray(32)
                    response[0] = 0x80
                    response[1] = 0xd3  # timing response (0x53 | marker)
                    response[2:4] = data[2:4]  # 复制 sequence number
                    response[4:12] = data[24:32]  # 复制 reference send time
                    response[12:16] = ntp_sec.to_bytes(4, 'big')
                    response[16:20] = ntp_frac.to_bytes(4, 'big')
                    send_now = time.time() + NTP_EPOCH
                    send_sec = int(send_now)
                    send_frac = int((send_now - send_sec) * (2**32))
                    response[20:24] = send_sec.to_bytes(4, 'big')
                    response[24:28] = send_frac.to_bytes(4, 'big')

                    timing_socket.sendto(bytes(response), addr)

                elif ptype == 0x53:
                    # iPhone 回复 timing response → 计算 RTT
                    resp_seq = (data[2] << 8) | data[3]
                    if _pending_seq is not None and resp_seq == _pending_seq:
                        recv_mono = time.perf_counter()
                        if self._clock_sync:
                            self._clock_sync.update_latency(_send_mono, recv_mono)
                        _pending_seq = None

        except Exception:
            log.exception("对时线程出错退出")
        finally:
            timing_socket.close()

    def _rtp_receive_loop(self, rtp_socket: socket.socket):
        """RTP 音频数据接收循环 — 两阶段管道 + 时间调度

        Stage 1 (receiver): recvfrom → 环形缓冲区 → 按序发送到解码队列
        Stage 2 (decoder):  解码队列 → PlaybackPacer 调度 → 解密 → ALAC 解码 → write_pcm

        接收线程只做 UDP 读取和轻量操作，永远不被解码阻塞。
        """
        log.info("RTP 接收线程启动")

        # 等待流媒体激活
        wait_count = 0
        while self._running and not self._stream_server._active and wait_count < 50:
            time.sleep(0.1)
            wait_count += 1

        if not self._stream_server._active:
            log.warning("RTP: 流媒体未激活，退出接收线程")
            rtp_socket.close()
            return

        log.info("RTP: 开始接收音频数据")

        # 预计算常用值
        _session_key = self._session_key
        _session_iv16 = self._session_iv16
        _write_pcm = self._stream_server.write_pcm
        _decode_audio = self._decode_audio
        _silence_frame = self._silence_frame
        _recv_buf = bytearray(2048)

        # 解码队列
        decode_queue: queue.Queue[PacketData | None] = queue.Queue(maxsize=2000)
        running = True

        # ---- Stage 2: 解码线程（带 pacer 调度） ----
        def _decoder_worker():
            _pacer = self._timing_pacer
            try:
                while running:
                    try:
                        item = decode_queue.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    if item is None:
                        break

                    # 时间调度: 等到正确时刻再释放帧
                    if _pacer and item.timestamp > 0:
                        if not _pacer.wait_for_frame(item.timestamp):
                            continue  # 太晚了，跳过

                    # 静音帧直接写入（时间戳 0）
                    if item.seq == -1:
                        _write_pcm(item.payload, 0)
                        continue

                    # 解密
                    payload = item.payload
                    if _session_key and _session_iv16:
                        try:
                            plen = len(payload)
                            decrypt_len = plen & ~0xF
                            if decrypt_len > 0:
                                cipher = AES.new(_session_key, AES.MODE_CBC, _session_iv16)
                                decrypted = cipher.decrypt(payload[:decrypt_len])
                                if decrypt_len < plen:
                                    decrypted = decrypted + bytes(memoryview(payload)[decrypt_len:])
                                payload = decrypted
                        except Exception:
                            _write_pcm(_silence_frame, item.timestamp)
                            continue

                    # 解码并输出
                    decoded = _decode_audio(payload)
                    if decoded:
                        _write_pcm(decoded, item.timestamp)
            except Exception as e:
                log.error(f"RTP 解码线程异常: {e}")

        decoder_thread = threading.Thread(target=_decoder_worker, daemon=True)
        decoder_thread.start()

        # ---- Stage 1: 接收 + 排序 + 丢包重传（逻辑在 RtpReorderer） ----
        try:
            reorder = RtpReorderer(self._request_retransmit, _silence_frame, max_size=512)
            _pacer = self._timing_pacer

            # 启动缓冲
            STARTUP_BUFFER_TARGET = 32  # ~256ms @ 44100Hz/352spf
            startup_buffered = False
            queue_full_drops = 0

            while self._running:
                try:
                    nbytes, addr = rtp_socket.recvfrom_into(_recv_buf)
                    if nbytes < 12:
                        continue
                    # 只收当前手机的包和本机回灌的重传包（同 RTCP、对时端口：局域网里谁都能往这发）
                    cli = self._rtsp_client_addr
                    if cli and addr[0] != cli[0] and addr[0] != "127.0.0.1":
                        continue

                    seq = (_recv_buf[2] << 8) | _recv_buf[3]
                    rtp_timestamp = (_recv_buf[4] << 24) | (_recv_buf[5] << 16) | \
                                   (_recv_buf[6] << 8) | _recv_buf[7]
                    payload = bytes(_recv_buf[12:nbytes])

                    # 跟踪最新 RTP 状态（供 FLUSH/RECORD 响应使用）
                    self._last_rtp_seq = seq
                    self._last_rtp_timestamp = rtp_timestamp

                    reorder.insert(seq, rtp_timestamp, payload)

                    # 启动预缓冲: 等待足够帧数
                    if not startup_buffered:
                        if len(reorder) < STARTUP_BUFFER_TARGET:
                            continue
                        # 等待 pacer 锚点（如果还没收到 D4 sync）
                        if _pacer and not _pacer.has_anchor:
                            if len(reorder) < STARTUP_BUFFER_TARGET * 2:
                                continue
                        startup_buffered = True

                    # 检查 FLUSH 请求。原来 reset(seq) 再 continue：刚到的新包和排序缓冲里的
                    # 一起扔掉，解码队列里的旧包反而照样播。现在只扔 FLUSH 点之前的；
                    # 解码队列里的旧帧到 write_pcm 那里按时间戳扔。
                    if self._flush_flag.is_set():
                        self._flush_flag.clear()
                        point = self._flush_point
                        if point is not None:
                            reorder.drop_before(point[0])
                        else:
                            reorder.reset()
                            reorder.insert(seq, rtp_timestamp, payload)
                        if _pacer:
                            _pacer.reset()

                    for item in reorder.pump(time.perf_counter()):
                        try:
                            decode_queue.put(item, timeout=0.5)
                        except queue.Full:
                            # 解码线程卡住了才会到这里；记一下，别静默吞掉
                            queue_full_drops += 1
                            if queue_full_drops <= 5 or queue_full_drops % 100 == 0:
                                log.warning(f"RTP: 解码队列满，丢弃 1 包（累计 {queue_full_drops}）")

                except socket.timeout:
                    continue
                except OSError:
                    break

        except Exception as e:
            log.error(f"RTP 接收错误: {e}")
        finally:
            running = False
            if self._timing_pacer:
                self._timing_pacer.reset()
            try:
                decode_queue.put_nowait(None)
            except queue.Full:
                pass
            rtp_socket.close()
            try:
                log.info(f"RTP 接收线程结束（补静音 {reorder.filled} 帧，迟到丢弃 {reorder.late_dropped} 包）")
            except NameError:
                log.info("RTP 接收线程结束")

    def _decode_audio(self, data: bytes) -> bytes | None:
        """解码音频数据为 PCM"""
        import av   # 只有内置 AirPlay 1 用；放这里，用 AirPlay 2 时整个程序不加载 PyAV
        if not self._codec_context:
            # L16（未压缩 PCM）按 RTP 惯例是网络字节序（大端），输出的 WAV 要小端：换一下字节序。
            # 原来原样转发，pyatv 这类发 L16 的发送端放出来全是噪声（iPhone 发 ALAC，不走这里）
            if self._audio_format == 0x1 and len(data) >= 2:
                import array
                a = array.array("h")
                a.frombytes(data[: len(data) // 2 * 2])
                a.byteswap()
                return a.tobytes()
            return data

        silence = self._silence_frame

        try:
            packet = av.packet.Packet(data)
            frames = self._codec_context.decode(packet)
            if not frames:
                return silence

            ch2 = self._channels * 2
            parts = []
            for frame in frames:
                resampled = self._resampler.resample(frame)
                if isinstance(resampled, list):
                    for f in resampled:
                        mv = memoryview(f.planes[0])
                        parts.append(bytes(mv[:f.samples * ch2]))
                else:
                    mv = memoryview(resampled.planes[0])
                    parts.append(bytes(mv[:resampled.samples * ch2]))
            return b"".join(parts) if parts else silence
        except Exception:
            return silence
