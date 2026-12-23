"""直播流前面的 PCM 队列：上限按时长算（3.2 秒），跟每块多大无关；满了从最旧的扔到 3/4。

shairport 那边改成一次读 32ms（原来 8ms）以后，按「块数」封顶的老队列会变成 12.8 秒、
一次扔 3.2 秒声音，所以改成按字节。
"""

import os
import queue
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair.airplay import audio_stream as asm  # noqa: E402

BPS = 44100 * 4   # 每秒字节数（16 位立体声）


def _fill(srv, chunk_ms: int, seconds: float) -> int:
    n = int(BPS * chunk_ms / 1000)
    n -= n % 4
    total = 0
    i = 0
    while total < seconds * BPS:
        srv.write_pcm(bytes([i % 256]) * n)
        total += n
        i += 1
    return n


def _queued_sec(srv) -> float:
    return srv._audio_queue.queued_bytes / BPS


def test_cap_is_time_based_not_chunk_based():
    for chunk_ms in (8, 32, 100):
        srv = asm.AudioStreamServer("127.0.0.1")
        srv.start_streaming()
        _fill(srv, chunk_ms, 3.0)
        assert 2.9 < _queued_sec(srv) <= 3.2, (chunk_ms, _queued_sec(srv))
        assert srv._dropped_ms == 0
        _fill(srv, chunk_ms, 0.5)        # 超过 3.2 秒 → 扔掉最旧的，剩 3/4 左右
        assert 2.2 < _queued_sec(srv) <= 3.2, (chunk_ms, _queued_sec(srv))
        assert 500 < srv._dropped_ms < 1200, (chunk_ms, srv._dropped_ms)


def test_drops_oldest_keeps_newest():
    srv = asm.AudioStreamServer("127.0.0.1")
    srv.start_streaming()
    n = _fill(srv, 32, 4.0)
    q = srv._audio_queue
    items = []
    while True:
        try:
            items.append(q.get_nowait())
        except queue.Empty:
            break
    last_i = int(4.0 * BPS / n + 0.999) - 1
    assert items[-1] == bytes([last_i % 256]) * n, "最新的一块不该被扔"
    assert items[0] != bytes([0]) * n, "最旧的应该被扔掉"
    assert q.queued_bytes == 0


def test_get_timeout_and_wakeup():
    q = asm.PcmQueue(BPS)
    t0 = time.time()
    try:
        q.get(timeout=0.05)
        raise AssertionError("空队列应该超时")
    except queue.Empty:
        pass
    assert time.time() - t0 >= 0.04
    threading.Timer(0.05, lambda: q.put_pcm(b"\x01\x00" * 4)).start()
    assert q.get(timeout=2) == b"\x01\x00" * 4
    q.put_nowait(None)                   # 结束标记不占字节、超了上限也放得进去
    assert q.get_nowait() is None and q.queued_bytes == 0


def test_stop_and_start_clear_queue():
    srv = asm.AudioStreamServer("127.0.0.1")
    srv.start_streaming()
    _fill(srv, 32, 1.0)
    srv.stop_streaming()
    assert srv._audio_queue.get_nowait() is None      # 只剩结束标记
    srv.start_streaming()
    assert srv._audio_queue.queued_bytes == 0
    try:
        srv._audio_queue.get_nowait()
        raise AssertionError("重新开始后队列应该是空的")
    except queue.Empty:
        pass
