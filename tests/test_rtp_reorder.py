"""测试 RTP 排序 + 丢包重传（RtpReorderer）和 JitterBuffer

重点是原来的毛病：发现缺包就立刻塞静音、每重试一次再塞一帧，
重传的包到了又照常播出 —— 丢一个包多出好几帧静音，听起来就是卡一下。
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair.airplay.server import JitterBuffer, RtpReorderer  # noqa: E402

SILENCE = b"\x00" * 8


class Env:
    def __init__(self):
        self.requests: list[int] = []
        self.now = 100.0
        self.r = RtpReorderer(lambda seq, n: self.requests.append(seq), SILENCE)
        self.out = []

    def feed(self, seq, dt=0.008):
        self.now += dt
        self.r.insert(seq & 0xFFFF, (seq * 352) & 0xFFFFFFFF, b"p%d" % (seq & 0xFFFF))
        self.out += self.r.pump(self.now)

    def tick(self, dt):
        self.now += dt
        self.out += self.r.pump(self.now)

    def seqs(self):
        return [p.seq for p in self.out]

    def silences(self):
        return sum(1 for p in self.out if p.seq == -1)


def test_in_order_no_silence():
    e = Env()
    for s in range(200):
        e.feed(s)
    assert e.seqs() == list(range(200))
    assert e.requests == []


def test_retransmit_arrives_no_silence():
    """缺 5 号，后面 6..30 都到了，5 号重传 100ms 后到：一帧静音都不该有，顺序完整"""
    e = Env()
    for s in range(5):
        e.feed(s)
    for s in range(6, 31):
        e.feed(s)
    assert 5 in e.requests, "应当请求重传 5 号"
    assert e.silences() == 0, f"等重传期间塞了 {e.silences()} 帧静音"
    e.tick(0.1)
    e.feed(5)  # 重传到了
    assert e.silences() == 0
    assert e.seqs() == list(range(31))


def test_retry_backoff_requests_again():
    e = Env()
    for s in range(5):
        e.feed(s)
    for s in range(6, 20):
        e.feed(s)
    first = e.requests.count(5)
    for _ in range(20):
        e.tick(0.02)          # 0.4s 内（还没到放弃时间）
    assert e.requests.count(5) > first, "应当按退避再请求几次"
    assert e.requests.count(5) <= 6, f"请求太密: {e.requests.count(5)} 次"
    assert e.silences() == 0


def test_give_up_fills_exact_gap_and_drops_late():
    """一直等不到：超时后按缺的帧数补静音（缺 1 个就补 1 帧），之后迟到的包丢掉"""
    e = Env()
    for s in range(5):
        e.feed(s)
    for s in range(6, 20):
        e.feed(s)
    e.tick(RtpReorderer.GIVE_UP_TIME + 0.1)
    assert e.silences() == 1, f"缺 1 个包应补 1 帧静音，实际 {e.silences()}"
    seqs = e.seqs()
    assert seqs[:5] == list(range(5)) and seqs[5] == -1 and seqs[6:] == list(range(6, 20))
    n = len(e.out)
    e.feed(5)  # 放弃后才到
    assert len(e.out) == n, "放弃后迟到的包不该再交出"
    assert e.r.late_dropped == 1
    e.feed(20)
    assert e.seqs()[-1] == 20


def test_burst_loss_fill_count():
    """连丢 3 个：补 3 帧"""
    e = Env()
    for s in range(10):
        e.feed(s)
    for s in range(13, 30):
        e.feed(s)
    e.tick(RtpReorderer.GIVE_UP_TIME + 0.1)
    assert e.silences() == 3
    assert [s for s in e.seqs() if s != -1] == list(range(10)) + list(range(13, 30))


def test_seq_wraparound():
    e = Env()
    for s in range(65530, 65536 + 10):
        e.feed(s)
    assert e.seqs() == [s & 0xFFFF for s in range(65530, 65546)]
    assert e.silences() == 0


def test_reset_on_flush():
    e = Env()
    for s in range(10):
        e.feed(s)
    e.r.reset(500)
    for s in range(500, 510):
        e.feed(s)
    assert e.seqs() == list(range(10)) + list(range(500, 510))


def test_jitterbuffer_no_unbounded_growth():
    """原来另用 deque 记顺序，drain 后从不删，长时间播放只增不减"""
    jb = JitterBuffer(max_size=512)
    for s in range(20000):
        jb.insert(s & 0xFFFF, s, b"x")
        jb.drain(s & 0xFFFF)
    assert len(jb) == 0
    assert not hasattr(jb, "_order") or len(jb._order) < 1000


def test_jitterbuffer_evicts_oldest():
    jb = JitterBuffer(max_size=4)
    for s in range(6):
        jb.insert(s, s, b"x")
    assert len(jb) == 4
    assert 0 not in jb and 1 not in jb and 5 in jb
