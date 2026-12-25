"""音箱卡一下，延迟不能越积越多。

2026-12-24：用户反映 B 站投屏「只要卡一次，声音和画面就差得更多」。原因：
发给音箱的那一步有一个没有上限的待发列表，系统发送缓存也能自己涨到 4MB（20 多秒），
音箱 Wi-Fi 一卡，这期间的声音全存下来；音箱恢复后只按实时速度放，存下的就一直卡在中间。
这里用真的 TCP 连接模拟：「音箱」按实时速度读、中途停 3 秒（接收缓存很小，
和音箱一样卡住就收不进来），恢复后看它听到的比最新的声音晚多少。
"""

import asyncio
import os
import socket
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair.airplay import audio_stream as asm  # noqa: E402

BPS = 44100 * 4
CHUNK = 5632                      # 约 32ms，和 shairport 一次读的差不多，4 字节对齐
CHUNK_SEC = CHUNK / BPS


def _chunk(i: int) -> bytes:
    return struct.pack("<I", i) * (CHUNK // 4)


class _Producer(threading.Thread):
    """按实时速度往流里写带编号的声音块（代替 shairport）"""

    def __init__(self, srv):
        super().__init__(daemon=True)
        self.srv, self.latest, self.stop = srv, -1, False

    def run(self):
        t0, i = time.monotonic(), 0
        while not self.stop:
            self.srv.write_pcm(_chunk(i))
            self.latest = i
            i += 1
            delay = t0 + i * CHUNK_SEC - time.monotonic()
            if delay > 0:
                time.sleep(delay)


async def _open_speaker(port: int):
    """接收缓存很小的客户端（音箱那边卡住时，服务器这边也写不进去）"""
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.setblocking(False)
    await asyncio.get_running_loop().sock_connect(s, ("127.0.0.1", port))
    r, w = await asyncio.open_connection(sock=s, limit=4096)
    w.write(b"GET /airplay/stream.wav HTTP/1.1\r\nHost: x\r\n\r\n")
    await w.drain()
    while (await r.readline()) not in (b"\r\n", b""):
        pass
    return r, w


class _Dechunk:
    """解 HTTP chunked，按需要的字节数读出正文"""

    def __init__(self, r):
        self.r, self.left, self.buf = r, 0, b""

    async def read(self, n: int) -> bytes:
        while len(self.buf) < n:
            if self.left == 0:
                line = await self.r.readline()
                if line in (b"\r\n",):
                    continue
                self.left = int(line.strip() or b"0", 16)
                if self.left == 0:
                    raise EOFError
            part = await self.r.read(min(self.left, n - len(self.buf)))
            if not part:
                raise EOFError
            self.left -= len(part)
            self.buf += part
            if self.left == 0:
                await self.r.readexactly(2)
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


async def _measure_lag_after_stall(stall_sec: float) -> tuple[float, int]:
    srv = asm.AudioStreamServer("127.0.0.1", 0)
    await srv.start()
    srv.start_streaming()
    prod = _Producer(srv)
    prod.start()
    r, w = await _open_speaker(srv.port)
    d = _Dechunk(r)
    try:
        await d.read(44)                              # WAV 头
        last = -1

        async def play(seconds: float):
            """按实时速度读（音箱放多快就收多快）"""
            nonlocal last
            t0, n = time.monotonic(), 0
            while time.monotonic() - t0 < seconds:
                blk = await asyncio.wait_for(d.read(CHUNK), 5)
                v = struct.unpack_from("<I", blk)[0]
                if v != 0:                            # 0 是保持连接的静音（和第 0 块一样，不影响）
                    last = v
                n += 1
                delay = t0 + n * CHUNK_SEC - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)

        await play(1.0)
        await asyncio.sleep(stall_sec)                # 音箱 Wi-Fi 卡住
        await play(2.0)
        lag = (prod.latest - last) * CHUNK_SEC
        return lag, last
    finally:
        prod.stop = True
        w.close()
        srv.stop_streaming()
        await srv.stop()


async def _session(script, burst_sec: float = 0.0):
    """script：[('play', 秒) | ('stall', 秒)]；burst_sec>0 时音箱一阵一阵地收（攒够这么多一次收完）。
    返回 (每段 play 结束时的延迟, 为追延迟扔掉的毫秒数, 最后收到的编号)"""
    srv = asm.AudioStreamServer("127.0.0.1", 0)
    await srv.start()
    srv.start_streaming()
    prod = _Producer(srv)
    prod.start()
    r, w = await _open_speaker(srv.port)
    d = _Dechunk(r)
    last, lags = -1, []
    try:
        await d.read(44)

        async def play(seconds):
            nonlocal last
            t0, n = time.monotonic(), 0
            per = max(1, int(burst_sec / CHUNK_SEC)) if burst_sec else 1
            while time.monotonic() - t0 < seconds:
                for _ in range(per):
                    v = struct.unpack_from("<I", await asyncio.wait_for(d.read(CHUNK), 5))[0]
                    if v:
                        last = v
                    n += 1
                delay = t0 + n * CHUNK_SEC - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)

        for kind, sec in script:
            if kind == "play":
                await play(sec)
                lags.append((prod.latest - last) * CHUNK_SEC)
            else:
                await asyncio.sleep(sec)
        return lags, srv._catchup_ms, last
    finally:
        prod.stop = True
        w.close()
        srv.stop_streaming()
        await srv.stop()


def test_no_trim_when_speaker_keeps_up():
    """音箱跟得上时一点都不能扔（不然好好的也会跳音）"""
    lags, trimmed, _ = asyncio.run(_session([("play", 4.0)]))
    assert trimmed == 0, f"音箱跟得上却扔了 {trimmed}ms"
    assert lags[-1] < 0.5, lags


def test_no_trim_when_speaker_reads_in_bursts():
    """2.4G Wi-Fi 省电时音箱一阵一阵地收（每 0.3 秒、1 秒收一次），也不能误扔"""
    for burst in (0.3, 1.0):
        lags, trimmed, _ = asyncio.run(_session([("play", 4.0)], burst_sec=burst))
        assert trimmed == 0, f"每 {burst} 秒收一次却扔了 {trimmed}ms"


def test_short_hiccups_are_not_trimmed():
    """音箱 Wi-Fi 顿一下（1 秒、2 秒）不能扔声音：扔一次就是听得见的一下卡顿。

    2026-12-24 19:00：门槛 0.5 秒时，10 分钟里扔了 17 次（多数 0.32 秒），
    用户听着「很容易卡顿」。顿一两秒的积压留着，音箱恢复后照常放，只是晚一点。"""
    for stall in (1.0, 2.0):
        lags, trimmed, _ = asyncio.run(_session([("play", 1.0), ("stall", stall), ("play", 1.5)]))
        assert trimmed == 0, f"只顿了 {stall} 秒却扔了 {trimmed}ms"


def test_long_stall_recovers():
    """卡 8 秒（比 5 秒的队列上限还长）也能追回来"""
    lags, trimmed, last = asyncio.run(_session([("play", 1.0), ("stall", 8.0), ("play", 2.0)]))
    assert last > 0 and lags[-1] < 3.5, lags
    assert trimmed > 3000, trimmed


def test_many_short_stalls_do_not_add_up():
    """反复小卡（0.8 秒）八次，延迟不能一次次往上加（不追的话会到 6 秒多）"""
    script = [("play", 1.0)] + [("stall", 0.8), ("play", 1.0)] * 8
    lags, _, _ = asyncio.run(_session(script))
    assert max(lags) < 3.6, lags


def test_lag_does_not_pile_up_after_stall():
    lag, last = asyncio.run(_measure_lag_after_stall(5.0))
    assert last > 0, "卡完以后应该还能收到声音"
    # 不追的话：卡 5 秒，延迟就多 5 秒左右，而且一直这样
    assert lag < 3.5, f"卡了 5 秒以后延迟 {lag:.2f}s，应该追回到 3.5 秒以内"


def test_two_stalls_do_not_add_up():
    async def run():
        srv = asm.AudioStreamServer("127.0.0.1", 0)
        await srv.start()
        srv.start_streaming()
        prod = _Producer(srv)
        prod.start()
        r, w = await _open_speaker(srv.port)
        d = _Dechunk(r)
        last = -1
        try:
            await d.read(44)

            async def play(seconds):
                nonlocal last
                t0, n = time.monotonic(), 0
                while time.monotonic() - t0 < seconds:
                    v = struct.unpack_from("<I", await asyncio.wait_for(d.read(CHUNK), 5))[0]
                    if v:
                        last = v
                    n += 1
                    delay = t0 + n * CHUNK_SEC - time.monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)

            lags = []
            await play(1.0)
            for _ in range(3):
                await asyncio.sleep(2.0)
                await play(1.5)
                lags.append((prod.latest - last) * CHUNK_SEC)
            return lags
        finally:
            prod.stop = True
            w.close()
            srv.stop_streaming()
            await srv.stop()

    lags = asyncio.run(run())
    assert max(lags) < 3.6, f"卡三次以后延迟 {lags}，不应该一次比一次多（不追的话到 6 秒）"


def test_reconnect_new_connection_takes_over():
    """音箱重连：新连接接手、收到连续的声音；旧连接关掉不能把新的一起掐断。
    原来旧连接收尾时设了全局的停止标记，新连接跟着断；新旧并存时两边轮流拿，一边一半。"""
    async def run():
        srv = asm.AudioStreamServer("127.0.0.1", 0)
        await srv.start()
        srv.start_streaming()
        prod = _Producer(srv)
        prod.start()
        try:
            ra, wa = await _open_speaker(srv.port)
            da = _Dechunk(ra)
            await da.read(44)
            for _ in range(10):
                await da.read(CHUNK)
            rb, wb = await _open_speaker(srv.port)       # 旧的还没断，新的连上来
            db = _Dechunk(rb)
            await db.read(44)
            await asyncio.sleep(0.3)
            wa.close()                                    # 旧的这时才断
            await asyncio.sleep(0.3)
            got = []
            t0 = time.monotonic()
            while time.monotonic() - t0 < 2.0:
                v = struct.unpack_from("<I", await asyncio.wait_for(db.read(CHUNK), 3))[0]
                got.append(v)
            clients = srv._has_clients
            wb.close()
            return got, clients
        finally:
            prod.stop = True
            srv.stop_streaming()
            await srv.stop()

    got, clients = asyncio.run(run())
    assert clients, "旧连接关了，新连接还在，应该还算有音箱在收"
    real = [v for v in got if v]
    assert len(real) > 40, f"新连接 2 秒只收到 {len(real)} 块"
    gaps = sum(1 for a, b in zip(real, real[1:]) if b != a + 1)
    assert gaps <= 1, f"新连接收到的声音不连续（断了 {gaps} 处），被旧连接分走了"


def test_backlog_trimmed_only_while_speaker_connected():
    srv = asm.AudioStreamServer("127.0.0.1")
    srv.start_streaming()
    n = 0
    # 音箱还没连上（刚开始播放、推送还在路上）：先存着，开头不能被剪掉
    while n * CHUNK < 2.0 * BPS:
        srv.write_pcm(_chunk(n)); n += 1
    assert srv._audio_queue.queued_bytes / BPS > 1.8
    # 音箱连着却不拉（卡住了）：积压不能超过 3 秒多
    srv._audio_queue.clear()
    srv._has_clients = True
    for _ in range(int(6.0 * BPS / CHUNK)):
        srv.write_pcm(_chunk(n)); n += 1
    assert srv._audio_queue.queued_bytes / BPS <= 3.1, srv._audio_queue.queued_bytes / BPS
    # 留下的是最新的那些
    first = srv._audio_queue.get_nowait()
    assert struct.unpack_from("<I", first)[0] > n - int(3.1 * BPS / CHUNK) - 1


# ---- 积压慢慢消（不扔、不跳）----

import array  # noqa: E402
import math  # noqa: E402


def _sine(start: int, frames: int, amp: int = 10000, hz: float = 440.0) -> bytes:
    """立体声正弦波，第 start 帧起 frames 帧（左右一样）"""
    a = array.array("h")
    for k in range(start, start + frames):
        v = int(amp * math.sin(2 * math.pi * hz * k / 44100))
        a.append(v)
        a.append(v)
    return a.tobytes()


def _run_realtime(srv, seconds: float, start_frame: int = 0):
    """不用真时间：写一块 32ms 的声音，「音箱」就按实时速度从队列拿走同样多的字节。
    返回 (拿走的所有声音, 写到第几帧)"""
    frames = CHUNK // 4
    got = bytearray()
    owed = 0
    n = int(seconds / CHUNK_SEC)
    f = start_frame
    for _ in range(n):
        srv.write_pcm(_sine(f, frames))
        f += frames
        owed += CHUNK
        while owed > 0:
            try:
                c = srv._audio_queue.get_nowait()
            except Exception:
                break
            got += c
            owed -= len(c)
    return bytes(got), f


def _backlog(srv) -> float:
    return srv._audio_queue.queued_bytes / BPS


def test_backlog_drains_slowly_without_trim():
    """音箱按实时速度拉时，积压（2 秒，没到扔的门槛）要慢慢消到半秒左右，而且不扔声音。

    2026-12-24 23:09：门槛放宽到 3 秒以后，积压一直留着，量下来 miair 这边多了 3～4 秒延迟。
    音箱只按实时速度拉，积压自己消不掉；现在加快 1% 慢慢消。"""
    srv = asm.AudioStreamServer("127.0.0.1")
    srv.start_streaming()
    srv._has_clients = True
    f = 0
    while _backlog(srv) < 2.0:                 # 音箱顿了一下，积了 2 秒
        srv.write_pcm(_sine(f, CHUNK // 4)); f += CHUNK // 4
    assert 1.9 < _backlog(srv) < 2.2
    _, f = _run_realtime(srv, 100.0, f)        # 放 100 秒：1% 能消 1 秒
    b100 = _backlog(srv)
    assert b100 < 1.2, f"放了 100 秒积压还有 {b100:.2f}s，应该消到 1.2 秒以内"
    _, f = _run_realtime(srv, 200.0, f)
    b300 = _backlog(srv)
    assert 0.2 < b300 < 0.6, f"放了 300 秒积压是 {b300:.2f}s，应该稳在半秒左右"
    assert srv._catchup_ms == 0 and srv._dropped_ms == 0, "慢慢消不能扔声音"


def test_drain_keeps_sound_continuous():
    """加速前后、加速过程中声音都连着，不能有跳变（扔一截会有很大的跳变）"""
    srv = asm.AudioStreamServer("127.0.0.1")
    srv.start_streaming()
    srv._has_clients = True
    f = 0
    pre = bytearray()
    while _backlog(srv) < 1.0:
        srv.write_pcm(_sine(f, CHUNK // 4)); f += CHUNK // 4
    got, f = _run_realtime(srv, 80.0, f)       # 1 秒积压 → 加速 → 回到半秒附近停下
    a = array.array("h", got[: len(got) - len(got) % 4])
    left = a[0::2]
    # 440Hz、幅度 10000：相邻两个采样最多差 2π·440/44100·10000 ≈ 627
    worst = max(abs(left[k + 1] - left[k]) for k in range(len(left) - 1))
    assert worst < 800, f"声音有跳变：相邻采样差到 {worst}"


def test_no_drain_when_no_backlog():
    """没积压（音箱跟得上）时原样转发，一个字节都不改"""
    srv = asm.AudioStreamServer("127.0.0.1")
    srv.start_streaming()
    srv._has_clients = True
    data = _sine(0, CHUNK // 4)
    srv.write_pcm(data)
    assert srv._audio_queue.get_nowait() == data


def test_backlog_before_connect_is_cut():
    """音箱连上之前积下的声音（等小米云转一圈的 1～3 秒），连上时先削到 0.3 秒再发。

    2026-12-24 23:41 B 站：积压 1.1 秒，音箱一连上就一口气全拉走，存进了音箱自己的缓冲，
    miair 这边马上空了，加速、扔旧都用不上；这一两秒藏在音箱里一直在，声音比画面晚。"""
    async def run():
        srv = asm.AudioStreamServer("127.0.0.1", 0)
        await srv.start()
        srv.start_streaming()
        n = 0
        while n * CHUNK < 2.0 * BPS:           # 音箱还没连上，先积了 2 秒
            n += 1
            srv.write_pcm(_chunk(n))
        r, w = await _open_speaker(srv.port)
        d = _Dechunk(r)
        try:
            await d.read(44)
            blk = await asyncio.wait_for(d.read(CHUNK), 5)
            return struct.unpack_from("<I", blk)[0], n
        finally:
            w.close()
            srv.stop_streaming()
            await srv.stop()

    first, newest = asyncio.run(run())
    behind = (newest - first + 1) * CHUNK_SEC
    assert behind <= 0.4, f"音箱连上时收到的第一块比最新的晚 {behind:.2f}s，应该削到 0.3 秒左右"




async def _gap_run(burst_spread: float, paced_speaker: bool = False):
    """断档 1.1 秒后补来半秒（burst_spread 秒内陆续到），量音箱收到的总量比真实时间多多少、最长空了多久"""
    srv = asm.AudioStreamServer("127.0.0.1", 0)
    await srv.start()
    srv.start_streaming()
    stop = threading.Event()

    def produce():
        t0, i = time.monotonic(), 0
        gap_at, gap_len, burst = 1.5, 1.1, 0.5
        while not stop.is_set():
            if time.monotonic() - t0 >= gap_at:
                time.sleep(gap_len)                       # 断档
                n = int(burst / CHUNK_SEC)
                for _ in range(n):                        # 补来半秒
                    srv.write_pcm(_chunk(i)); i += 1
                    if burst_spread:
                        time.sleep(burst_spread / n)
                base = time.monotonic(); n0 = i
                while not stop.is_set():                  # 之后照实时
                    srv.write_pcm(_chunk(i)); i += 1
                    d = base + (i - n0) * CHUNK_SEC - time.monotonic()
                    if d > 0:
                        time.sleep(d)
                return
            srv.write_pcm(_chunk(i)); i += 1
            d = t0 + i * CHUNK_SEC - time.monotonic()
            if d > 0:
                time.sleep(d)
    th = threading.Thread(target=produce, daemon=True)
    r, w = await _open_speaker(srv.port)
    d = _Dechunk(r)
    try:
        await d.read(44)
        th.start()
        t_start = time.monotonic()
        got, last_t, max_gap = 0, time.monotonic(), 0.0
        while time.monotonic() - t_start < 5.0:
            blk = await asyncio.wait_for(d.read(1024), 5)
            now = time.monotonic()
            max_gap = max(max_gap, now - last_t)
            last_t = now
            got += len(blk)
            if paced_speaker:                 # 音箱照实时速度拉（自己缓冲满了），多出来的留在 miair 队列里
                ahead = t_start + got / BPS - 0.3 - time.monotonic()
                if ahead > 0:
                    await asyncio.sleep(ahead)
        elapsed = time.monotonic() - t_start
        if paced_speaker:
            return max_gap, _backlog(srv)
        return max_gap, got / BPS - elapsed
    finally:
        stop.set()
        w.close()
        srv.stop_streaming()
        await srv.stop()


def test_gap_debt_taken_back_when_burst_trickles_in():
    """声音回来时补来的那截不是一下子全到，而是零点几秒内陆续到（音箱一边收一边拉走，
    miair 队列里从来攒不到 0.1 秒）：以前只在第一块回来时看一眼队列，一点没扣回，
    音箱里多出补的那截静音，每暂停/快进一次晚一截"""
    max_gap, extra = asyncio.run(_gap_run(burst_spread=0.15))
    assert max_gap < 0.45, f"断档时音箱有 {max_gap:.2f}s 没收到任何东西"
    assert extra < 0.25, f"收到的比真实时间多了 {extra:+.2f}s（补的静音没扣回来，会越拖越晚）"
    assert extra > -0.45, f"扣多了 {extra:+.2f}s（音箱会断粮）"


def test_source_gap_keeps_speaker_fed():
    """暂停/快进时 shairport 有一秒多什么都不出，然后一下子补来半秒（.10 2026-12-25 01:35:53 实测：
    音箱那 2 秒只拉到 0.9 秒的量）。音箱没东西可放就会停下重新缓冲，从此一直晚一秒多，
    每快进一次多晚一次。应该：断档时马上补静音让音箱一直有得放；声音回来后把补多的扣回来，
    总量和真实时间对得上。"""
    async def run():
        srv = asm.AudioStreamServer("127.0.0.1", 0)
        await srv.start()
        srv.start_streaming()
        stop = threading.Event()

        def produce():
            t0, i = time.monotonic(), 0
            gap_at, gap_len, burst = 1.5, 1.1, 0.5
            gapped = False
            while not stop.is_set():
                now = time.monotonic() - t0
                if not gapped and now >= gap_at:
                    gapped = True
                    time.sleep(gap_len)                       # 断档
                    for _ in range(int(burst / CHUNK_SEC)):   # 一下子补来半秒
                        srv.write_pcm(_chunk(i)); i += 1
                    t0 -= 0                                   # 之后照实时
                    base = time.monotonic(); n0 = i
                    while not stop.is_set():
                        srv.write_pcm(_chunk(i)); i += 1
                        d = base + (i - n0) * CHUNK_SEC - time.monotonic()
                        if d > 0:
                            time.sleep(d)
                    return
                srv.write_pcm(_chunk(i)); i += 1
                d = t0 + i * CHUNK_SEC - time.monotonic()
                if d > 0:
                    time.sleep(d)
        th = threading.Thread(target=produce, daemon=True)
        r, w = await _open_speaker(srv.port)
        d = _Dechunk(r)
        try:
            await d.read(44)
            th.start()
            t_start = time.monotonic()
            got, last_t, max_gap = 0, time.monotonic(), 0.0
            while time.monotonic() - t_start < 5.0:
                blk = await asyncio.wait_for(d.read(1024), 5)
                now = time.monotonic()
                max_gap = max(max_gap, now - last_t)
                last_t = now
                got += len(blk)
            elapsed = time.monotonic() - t_start
            return max_gap, got / BPS - elapsed
        finally:
            stop.set()
            w.close()
            srv.stop_streaming()
            await srv.stop()
    max_gap, extra = asyncio.run(run())
    assert max_gap < 0.45, f"断档时音箱有 {max_gap:.2f}s 没收到任何东西（会停下重新缓冲）"
    assert abs(extra) < 0.3, f"收到的声音比真实时间多/少了 {extra:+.2f}s（补的静音没扣回来）"


async def _late_start_run(first_audio_after: float, lead_in_zeros: float = 0.0):
    """音箱连上了，手机过一会儿才出第一声（AirPlay 2 刚开始要先缓冲），量第一声之前音箱收到多少静音。
    lead_in_zeros：shairport 先一口气吐出这么多秒全零（它的开场静音），再等 first_audio_after 秒出真声音"""
    srv = asm.AudioStreamServer("127.0.0.1", 0)
    await srv.start()
    srv.start_streaming()
    stop = threading.Event()

    def produce():
        if lead_in_zeros:
            srv.write_pcm(b"\x00" * (int(lead_in_zeros * BPS) // 4 * 4))
        time.sleep(first_audio_after)
        t0, i = time.monotonic(), 1                     # 从 1 起编号：0 号块全是 0，和静音分不出
        while not stop.is_set():
            srv.write_pcm(_chunk(i)); i += 1
            d = t0 + (i - 1) * CHUNK_SEC - time.monotonic()
            if d > 0:
                time.sleep(d)
    th = threading.Thread(target=produce, daemon=True)
    r, w = await _open_speaker(srv.port)
    d = _Dechunk(r)
    try:
        await d.read(44)
        th.start()
        silent = 0
        while True:
            blk = await asyncio.wait_for(d.read(4), 5)
            if blk != b"\x00\x00\x00\x00":
                return silent / BPS
            silent += 4
    finally:
        stop.set()
        w.close()
        srv.stop_streaming()
        await srv.stop()


def test_no_silence_before_first_audio():
    """2026-12-25 21:09：AirPlay 开始放，手机 0.9 秒后才出第一声，miair 先塞给音箱 0.88 秒静音，
    声音来了是照实时速度来的、扣不回来，整首歌都比歌词晚这么多。
    还没出过声时音箱等着就行（它还没开始放，等一下不会卡），不该补静音"""
    silent = asyncio.run(_late_start_run(0.9))
    assert silent < 0.1, f"第一声之前音箱收到了 {silent:.2f}s 静音，整首歌都会晚这么多"


def test_no_silence_fill_after_lead_in_zeros():
    """2026-12-25 22:06：shairport 开头先吐 0.3 秒左右全零的开场静音，再过 1 秒才出真声音。
    上一版只看「收没收到过东西」，全零也算，结果照样补了 0.96 秒静音、扣不回来。
    真声音（不全是零）出来之前都不该补"""
    silent = asyncio.run(_late_start_run(1.0, lead_in_zeros=0.3))
    assert silent < 0.45, f"真声音之前音箱收到了 {silent:.2f}s 静音（开场只有 0.3s），多出来的整首歌都会晚"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)


def test_gap_debt_taken_back_when_speaker_pulls_at_realtime():
    """防回归：音箱自己缓冲满了、照实时速度拉时，补来的那截也要扣回，不能留在 miair 队列里。
    （第 4 轮检查担心这种情况扣不回；实测系统发送缓存先把那截收下了，扣回照常，队列积压 0）"""
    max_gap, backlog = asyncio.run(_gap_run(burst_spread=0.15, paced_speaker=True))
    assert backlog < 0.25, f"声音回来后 miair 队列里还积着 {backlog:.2f}s（补的静音没扣回来）"
