"""AirPlay 1 收包：乱序重排、补包、播放节奏、对时（从 server.py 拆出）"""

from collections import deque
from dataclasses import dataclass
import logging
import threading
import time


log = logging.getLogger("miair")


def rtp_diff(a: int, b: int) -> int:
    """a - b，按 32 位 RTP 时间戳回绕处理（结果在 ±2^31 之内）"""
    return ((a - b + 0x80000000) & 0xFFFFFFFF) - 0x80000000


@dataclass
class PacketData:
    """解码队列中的音频包"""
    seq: int          # 序列号；-1 = 静音帧
    timestamp: int    # RTP 时间戳 (32-bit)；0 = 无时间戳
    payload: bytes    # 加密音频数据或静音帧


class JitterBuffer:
    """RTP 包环形缓冲区

    512 条目 (~4.1 秒 @ 44100Hz/352spf)，自动淘汰最旧条目。
    替代 dict-based jitter_buffer，提供更大的抖动容忍窗口。
    """

    BUFFER_SIZE = 512

    def __init__(self, max_size: int = BUFFER_SIZE):
        self._max_size = max_size
        # seq -> (timestamp, payload)。dict 保留插入顺序，最旧的就是第一个键。
        # （原来另用一个 deque 记顺序，但 drain/pop 取走的包从不从 deque 里删，
        #   播一小时攒几十万条，只增不减）
        self._packets: dict[int, tuple[int, bytes]] = {}

    def insert(self, seq: int, rtp_timestamp: int, payload: bytes) -> None:
        """插入包。满时淘汰最旧条目。重复 seq 覆盖。"""
        if seq in self._packets:
            self._packets[seq] = (rtp_timestamp, payload)
            return
        while len(self._packets) >= self._max_size:
            self._packets.pop(next(iter(self._packets)))
        self._packets[seq] = (rtp_timestamp, payload)

    def has(self, seq: int) -> bool:
        return seq in self._packets

    def pop(self, seq: int) -> tuple[int, bytes] | None:
        """取出并删除指定 seq 的包。"""
        pkt = self._packets.pop(seq, None)
        return pkt

    def drain(self, start_seq: int) -> list[tuple[int, int, bytes]]:
        """从 start_seq 开始按序取出连续的包，遇到缺口停止。
        返回 [(seq, timestamp, payload), ...]"""
        result = []
        seq = start_seq
        while seq in self._packets:
            ts, payload = self._packets.pop(seq)
            result.append((seq, ts, payload))
            seq = (seq + 1) & 0xFFFF
        return result

    def gap_missing(self, next_seq: int) -> list[int]:
        """返回 next_seq 到下一个可用包之间的缺失 seq 列表。最多扫描 32 个位置。"""
        missing = []
        seq = next_seq
        for _ in range(32):
            if seq in self._packets:
                break
            missing.append(seq)
            seq = (seq + 1) & 0xFFFF
        else:
            # 扫描了 32 个位置都没找到，只返回前几个
            missing = missing[:8]
        return missing

    def next_available_after(self, seq: int) -> int | None:
        """找 seq 之后最近的可用 seq。"""
        s = seq
        for _ in range(self._max_size):
            if s in self._packets:
                return s
            s = (s + 1) & 0xFFFF
        return None

    def clear(self) -> None:
        self._packets.clear()

    def __len__(self) -> int:
        return len(self._packets)

    def __contains__(self, seq: int) -> bool:
        return seq in self._packets


class RtpReorderer:
    """RTP 包排序 + 丢包重传：只负责「按序交出包」，不管时间。

    原实现每发现一个缺包就立刻往解码队列塞一帧静音、每重试一次再塞一帧，
    等重传的包真到了又照常播出 —— 丢一个包就多出好几帧静音（咔哒、断一下），
    输出还越拖越长。现在：等重传期间什么都不塞；真等不到（GIVE_UP_TIME）
    才按缺的帧数补静音、跳过去；放弃后才到的旧包直接丢掉。
    """

    BASE_INTERVAL = 0.040   # 第一次重试间隔，之后翻倍
    MAX_INTERVAL = 0.5
    GIVE_UP_TIME = 0.5      # Wi-Fi 重传一般几十毫秒就回来；再久就补静音跳过，免得后面的包一起迟到
    MAX_GAP_FILL = 64       # 一次最多补这么多帧静音（约 0.5s）
    SCAN_THRESHOLD = 8      # 缺口后面已经攒了这么多包才认定是丢包（而不是还在路上）

    def __init__(self, request_retransmit, silence_frame: bytes, max_size: int = JitterBuffer.BUFFER_SIZE):
        self.jb = JitterBuffer(max_size=max_size)
        self.next_seq = -1
        self._request = request_retransmit
        self._silence = silence_frame
        # seq -> (首次请求时间, 上次请求时间, 已请求次数)
        self._rt: dict[int, tuple[float, float, int]] = {}
        self.filled = 0          # 累计补了多少帧静音（统计用）
        self.late_dropped = 0    # 放弃后才到的包

    def __len__(self) -> int:
        return len(self.jb)

    def reset(self, seq: int = -1) -> None:
        self.jb.clear()
        self._rt.clear()
        self.next_seq = seq

    def drop_before(self, seq: int) -> None:
        """FLUSH 到 seq：之前的包扔掉，seq 及以后的（可能已经到了）留着，从 seq 接着交"""
        def before(s: int) -> bool:
            return ((s - seq) & 0xFFFF) >= 0x8000
        for s in [s for s in self.jb._packets if before(s)]:
            self.jb.pop(s)
        for s in [s for s in self._rt if before(s)]:
            del self._rt[s]
        if self.next_seq == -1 or before(self.next_seq):
            self.next_seq = seq

    def insert(self, seq: int, rtp_timestamp: int, payload: bytes) -> None:
        if self.next_seq == -1:
            self.next_seq = seq
        elif ((seq - self.next_seq) & 0xFFFF) >= 0x8000:
            # 比 next_seq 还旧：已经交出去或已放弃，再放进来只会卡在缓冲里
            self.late_dropped += 1
            return
        self.jb.insert(seq, rtp_timestamp, payload)

    def _drain(self, out: list) -> None:
        drained = self.jb.drain(self.next_seq)
        for d_seq, d_ts, d_payload in drained:
            out.append(PacketData(d_seq, d_ts, d_payload))
            self._rt.pop(d_seq, None)
        if drained:
            self.next_seq = (drained[-1][0] + 1) & 0xFFFF

    def pump(self, now: float) -> list:
        """交出现在能按序交出的包；顺便处理缺包（请求重传 / 放弃补静音）。"""
        out: list = []
        self._drain(out)
        if len(self.jb) <= self.SCAN_THRESHOLD:
            return out
        for missing in self.jb.gap_missing(self.next_seq):
            st = self._rt.get(missing)
            if st is None:
                self._request(missing, 1)
                self._rt[missing] = (now, now, 1)
                continue
            first, last, n = st
            if now - first > self.GIVE_UP_TIME:
                nxt = self.jb.next_available_after(self.next_seq)
                if nxt is None and len(self.jb):
                    # 断档比缓冲还长（Wi-Fi 断了 4 秒多、序号跳了又没有 FLUSH）：跳到缓冲里最近的包。
                    # 以前在这里干等，缓冲满了只会扔最老的，一直没声音，直到手机暂停一下
                    nxt = min(self.jb._packets, key=lambda q: (q - self.next_seq) & 0xFFFF)
                if nxt is not None:
                    gap = (nxt - self.next_seq) & 0xFFFF
                    fill = min(gap, self.MAX_GAP_FILL)
                    out.extend(PacketData(-1, 0, self._silence) for _ in range(fill))
                    self.filled += fill
                    if gap > len(self._rt) * 4:
                        self._rt.clear()
                    else:
                        for k in range(gap):
                            self._rt.pop((self.next_seq + k) & 0xFFFF, None)
                    self.next_seq = nxt
                    self._drain(out)
                break
            if now - last >= min(self.BASE_INTERVAL * (2 ** (n - 1)), self.MAX_INTERVAL):
                self._request(missing, 1)
                self._rt[missing] = (first, now, n + 1)
        return out


class PlaybackPacer:
    """帧释放调度器 — 将 RTP 时间戳映射到本地时钟，控制解码线程的帧释放时机

    时间锚点由 D4 sync 包 (RTCP TIME_ANNOUNCE) 提供：
      playAtRtpTimestamp 对应 NTP 时间 → 映射到本地 perf_counter。
    无锚点时退化为启动缓冲模式（累积 32 帧后立即释放）。
    """

    def __init__(self, sample_rate: int = 44100):
        self._sample_rate = sample_rate
        # 锚点: RTP 时间戳 → 本地 perf_counter 时间
        self._anchor_rtp_ts: int | None = None
        self._anchor_perf: float = 0.0
        self._lock = threading.Lock()
        # 漂移校正: 实际/期望时间比的 EMA
        self._drift_rate: float = 1.0
        # 目标延迟: 帧释放提前量，补偿 HTTP 缓冲 + 网络 + 音箱缓冲
        self._target_latency_sec: float = 0.200
        # 启动缓冲
        self._startup_count: int = 0
        self._startup_target: int = 32  # ~256ms
        self._started: bool = False
        # 迟到纠正: 重锚点限速、重锚次数、上次 D4 锚点更新时间
        self._last_reanchor_perf: float = 0.0
        self._reanchor_count: int = 0
        self._last_anchor_update_perf: float = 0.0
        # 上一个 D4 的 (play_at, 收到时刻)：只拿来量时钟快慢，和锚点分开（锚点带着 0.2 秒预留，
        # 以前拿锚点量，每秒都少算 0.2 秒，速度比例一直往 0.8 靠，节奏被压快 20%）
        self._last_d4: tuple[int, float] | None = None

    @property
    def has_anchor(self) -> bool:
        return self._anchor_rtp_ts is not None

    def update_anchor(self, sender_rtp_ts: int, ntp_time: float,
                      play_at_rtp_ts: int) -> None:
        """从 D4 sync 包更新时间锚点。

        D4 包含义: sender 在 NTP 时间 ntp_time 时，RTP 时钟为 sender_rtp_ts，
        且 play_at_rtp_ts 对应的音频应该被播放。
        我们用 play_at_rtp_ts 作为锚点，因为它直接告诉我们「这个 RTP 时间戳
        应该在什么时刻播放」。
        """
        now_perf = time.perf_counter()
        with self._lock:
            self._last_anchor_update_perf = now_perf
            if self._anchor_rtp_ts is None:
                # 首次同步: 建立锚点
                self._anchor_rtp_ts = play_at_rtp_ts
                self._anchor_perf = now_perf + self._target_latency_sec
                self._started = False
                self._startup_count = 0
            else:
                # 后续同步: 计算漂移率（和上一个 D4 比，不和带预留延迟的锚点比）
                prev = self._last_d4
                if prev is None:
                    audio_elapsed = real_elapsed = 0.0
                else:
                    audio_elapsed = rtp_diff(play_at_rtp_ts, prev[0]) / self._sample_rate
                    real_elapsed = now_perf - prev[1]
                if audio_elapsed > 0.5:
                    measured_rate = real_elapsed / audio_elapsed
                    # EMA 更新 (alpha=0.05 温和收敛)
                    self._drift_rate += 0.05 * (measured_rate - self._drift_rate)
                    # 定期重锚点防止累积误差
                    self._anchor_rtp_ts = play_at_rtp_ts
                    self._anchor_perf = now_perf + self._target_latency_sec
            if (self._last_d4 is None or
                    rtp_diff(play_at_rtp_ts, self._last_d4[0]) / self._sample_rate > 0.5):
                self._last_d4 = (play_at_rtp_ts, now_perf)

    # 两次重锚之间的最小间隔，避免抖动时反复重锚
    _REANCHOR_MIN_INTERVAL: float = 0.5

    def _reanchor(self, rtp_timestamp: int, now: float) -> bool:
        """把锚点重设到当前帧。调用方须已持有 self._lock。返回是否真的重锚了。"""
        if now - self._last_reanchor_perf < self._REANCHOR_MIN_INTERVAL:
            return False
        self._anchor_rtp_ts = rtp_timestamp
        self._anchor_perf = now + self._target_latency_sec
        self._last_reanchor_perf = now
        self._reanchor_count += 1
        return True

    def wait_for_frame(self, rtp_timestamp: int) -> bool:
        """解码线程调用。等到帧应该释放的时刻。

        返回 True = 播放，False = 太晚了跳过。

        帧迟到超过 100ms 时**不再丢帧**：丢帧会让音箱少播约 8ms 音频，听感上就是
        一次断音。改为重设锚点后照常播出 —— 时序同样被校正（延迟不会累积），
        但不损失任何音频。实测（小爱音箱 Pro / Windows）迟到量稳定在 100~110ms
        （刚好越过阈值一点点），原实现在这种情况下每几秒就丢一帧。
        """
        if rtp_timestamp == 0:
            return True  # 静音帧直接播放

        with self._lock:
            if self._anchor_rtp_ts is None:
                # 无锚点: 启动缓冲模式
                self._startup_count += 1
                if self._startup_count >= self._startup_target:
                    self._started = True
                return True

            # 计算此帧应该释放的时刻
            audio_offset = rtp_diff(rtp_timestamp, self._anchor_rtp_ts) / self._sample_rate
            target_perf = self._anchor_perf + audio_offset * self._drift_rate

        now = time.perf_counter()
        wait_time = target_perf - now

        if wait_time > 1.0:
            # 要等一秒多：锚点不对（乱来的同步包、时间戳跳了）。以前照睡，可能睡几小时，
            # 解码线程卡死、声音全停。重设锚点照常放
            with self._lock:
                self._anchor_rtp_ts = rtp_timestamp
                self._anchor_perf = now + self._target_latency_sec
                self._last_reanchor_perf = now
                self._reanchor_count += 1
            time.sleep(self._target_latency_sec)
            return True
        if wait_time > 0.005:  # 超过 5ms 才 sleep
            time.sleep(wait_time)
            return True

        if wait_time < -0.100:  # 超过 100ms 过期
            with self._lock:
                reanchored = self._reanchor(rtp_timestamp, now)
                count = self._reanchor_count
                since_anchor = (
                    now - self._last_anchor_update_perf
                    if self._last_anchor_update_perf > 0
                    else -1.0
                )
            if reanchored and (count <= 10 or count % 50 == 0):
                # 原实现在此分支完全静默，出问题时无从察觉
                log.info(
                    f"Pacer: 帧迟到 {abs(wait_time) * 1000:.0f}ms，已重设锚点而非丢帧"
                    f"（距上次 D4 同步 {since_anchor * 1000:.0f}ms，累计 {count} 次）"
                )
            return True

        return True  # 稍微迟到但可接受

    def reset(self) -> None:
        """FLUSH 时重置。"""
        with self._lock:
            self._anchor_rtp_ts = None
            self._anchor_perf = 0.0
            self._drift_rate = 1.0
            self._last_d4 = None
            self._startup_count = 0
            self._started = False
            # FLUSH 后允许立刻重锚（_reanchor_count 保留，用于统计）
            self._last_reanchor_perf = 0.0


class NTPClockSync:
    """NTP 时钟同步 — 跟踪本机与 iPhone 的网络延迟"""

    NTP_EPOCH_OFFSET = 2208988800.0  # 1900-01-01 到 1970-01-01 的秒数

    def __init__(self):
        self._latency_ms: float = 50.0  # 估计的单向延迟 (ms)
        self._rtt_samples: deque[float] = deque(maxlen=20)
        self._lock = threading.Lock()

    @property
    def latency_ms(self) -> float:
        return self._latency_ms

    def update_latency(self, request_sent_mono: float, response_recv_mono: float) -> None:
        """从 timing exchange 的往返时间更新延迟估计。"""
        rtt = response_recv_mono - request_sent_mono
        if rtt <= 0 or rtt > 1.0:  # 丢弃异常值
            return
        with self._lock:
            self._rtt_samples.append(rtt)
            if len(self._rtt_samples) >= 3:
                sorted_rtts = sorted(self._rtt_samples)
                median_rtt = sorted_rtts[len(sorted_rtts) // 2]
                self._latency_ms = (median_rtt / 2.0) * 1000.0
