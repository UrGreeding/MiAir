"""AirPlay 1 的 FLUSH：RTP-Info 里 rtptime=T 表示「T 之前的不要了」，T 及以后是新的，要留着。

原来：收到 FLUSH 就把整条直播流队列清空（还换了会话号），收包线程那边又把刚到的新包和
排序缓冲整个扔掉，反而让解码队列里的旧包照样播出。开头 pyatv 的 FLUSH 晚到一点，
已经进队列的新声音就被清掉了（.10 上 7 次遇到 1 次，少 3.2 秒）。
"""

import os
import queue
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair.airplay import audio_stream as asm  # noqa: E402
from miair.airplay.rtp import RtpReorderer  # noqa: E402
from miair.airplay.rtsp_handler import RtspHandlerMixin  # noqa: E402

FRAME = 352


def _frame(i: int) -> bytes:
    return bytes([i % 256]) * (FRAME * 4)


def _drain(srv) -> list[bytes]:
    out = []
    while True:
        try:
            x = srv._audio_queue.get_nowait()
        except queue.Empty:
            return out
        if x is not None:
            out.append(x)


def test_flush_before_keeps_new_audio():
    srv = asm.AudioStreamServer("127.0.0.1")
    srv.start_streaming()
    base = 0xFFFFF000            # 故意跨 32 位回绕
    ts = [(base + i * FRAME) & 0xFFFFFFFF for i in range(20)]
    for i in range(20):
        srv.write_pcm(_frame(i), ts[i])
    sid = srv._session_id
    srv.flush_before(ts[12])     # 12 号以前的不要了
    assert srv._session_id == sid, "FLUSH 不该换会话号"
    # 解码线程手上还压着的旧帧、补的静音（时间戳 0），晚到的也要扔
    srv.write_pcm(_frame(11), ts[11])
    srv.write_pcm(b"\x00" * FRAME * 4, 0)
    srv.write_pcm(_frame(20), (base + 20 * FRAME) & 0xFFFFFFFF)
    srv.write_pcm(b"\x00" * FRAME * 4, 0)        # 新的开始以后补的静音照常
    got = _drain(srv)
    assert got == [_frame(i) for i in range(12, 21)] + [b"\x00" * FRAME * 4], [g[0] for g in got]


def test_flush_without_position_clears_all():
    srv = asm.AudioStreamServer("127.0.0.1")
    srv.start_streaming()
    for i in range(5):
        srv.write_pcm(_frame(i), 1000 + i * FRAME)
    srv.flush_all()
    srv.write_pcm(_frame(9), 1000 + 9 * FRAME)
    assert _drain(srv) == [_frame(9)]


def test_shairport_path_without_timestamps_unaffected():
    srv = asm.AudioStreamServer("127.0.0.1")
    srv.start_streaming()
    srv.write_pcm(_frame(1))
    srv.write_pcm(_frame(2))
    assert _drain(srv) == [_frame(1), _frame(2)]


def test_reorderer_drop_before_keeps_later_packets():
    r = RtpReorderer(lambda *a: None, b"\x00" * 4, max_size=64)
    for s in (65530, 65531, 65532, 65533, 65534, 65535, 0, 1, 2):   # 跨 16 位回绕
        r.insert(s, s * FRAME, b"p%d" % s)
    r.drop_before(65534)
    out = [p.seq for p in r.pump(0.0)]
    assert out == [65534, 65535, 0, 1, 2], out
    r.insert(65533, 0, b"old")              # 比 FLUSH 点还旧的晚到包不收
    assert [p.seq for p in r.pump(0.0)] == []


class _FakeServer(RtspHandlerMixin):
    def __init__(self):
        import threading
        self._stream_server = asm.AudioStreamServer("127.0.0.1")
        self._stream_server.start_streaming()
        self._flush_flag = threading.Event()
        self._flush_point = None


def test_on_flush_parses_rtp_info():
    s = _FakeServer()
    for i in range(10):
        s._stream_server.write_pcm(_frame(i), 5000 + i * FRAME)
    s._on_flush("seq=48927;rtptime=%d" % (5000 + 4 * FRAME))
    assert s._flush_point == (48927, 5000 + 4 * FRAME)
    assert s._flush_flag.is_set()
    assert _drain(s._stream_server) == [_frame(i) for i in range(4, 10)]
    s._flush_flag.clear()
    s._stream_server.write_pcm(_frame(1), 1)
    s._on_flush("")                          # 没给位置：全清
    assert s._flush_point is None and s._flush_flag.is_set()
    assert _drain(s._stream_server) == []
