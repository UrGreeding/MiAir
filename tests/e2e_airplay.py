"""AirPlay 端到端：pyatv 当 iPhone 推一段连续正弦波 → AirPlayServer → 自己当音箱拉 WAV 流 → 查断音 / 跳变 / 多出来的静音

不碰真音箱：on_play_start 回调换成自己去拉流。
需要：镜像里的依赖（av / aiohttp …）+ 宿主上装好的 pyatv（atvremote）。
用法（在 .10 上，容器用 host 网络）：
  python tests/e2e_airplay.py --atvremote /tmp/atvenv/bin/atvremote --input /tmp/e2e/tone.wav --seconds 40
模拟丢包另外在宿主上用 iptables 对 RTP 端口随机丢包。
--impl shairport：换成 ShairportAirPlayServer（AirPlay 2 版 shairport-sync 也收 AirPlay 1 的发送端，
pyatv 走的就是这条），验证 shairport → stdout → 直播流这一路。容器里要先起 dbus / avahi。
"""

import argparse
import asyncio
import math
import os
import resource
import struct
import sys
import time
import wave

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiohttp  # noqa: E402

from miair.airplay.server import AirPlayServer  # noqa: E402

RATE = 44100


def make_tone(path: str, seconds: float, freq: float = 440.0, amp: int = 12000) -> None:
    n = int(seconds * RATE)
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        buf = bytearray()
        for i in range(n):
            v = int(amp * math.sin(2 * math.pi * freq * i / RATE))
            buf += struct.pack("<hh", v, v)
        w.writeframes(bytes(buf))


def analyze(pcm: bytes, amp: int = 12000, freq: float = 440.0) -> dict:
    """只看左声道。返回有声段长度、断音次数 / 总时长、跳变次数。"""
    n = len(pcm) // 4
    left = struct.unpack("<%dh" % (2 * n), pcm[: n * 4])[0::2] if n else ()
    quiet = amp * 0.02
    first = next((i for i, v in enumerate(left) if abs(v) > quiet), None)
    last = next((n - 1 - i for i, v in enumerate(reversed(left)) if abs(v) > quiet), None)
    if first is None:
        return {"tone_sec": 0.0, "gaps": 0, "gap_ms": 0.0, "jumps": 0}
    seg = left[first:last + 1]
    # 断音：连续 > 2ms 都接近 0（正弦过零只有一两个采样）
    gaps, gap_samples, run = 0, 0, 0
    for v in seg:
        if abs(v) <= quiet:
            run += 1
        else:
            if run > RATE * 0.002:
                gaps += 1
                gap_samples += run
            run = 0
    # 跳变：相邻采样差远超正弦最大斜率（丢了一段 / 插了一段）
    max_step = amp * 2 * math.pi * freq / RATE
    jumps = sum(1 for a, b in zip(seg, seg[1:]) if abs(b - a) > max_step * 3 and abs(a) > quiet and abs(b) > quiet)
    return {"tone_sec": round(len(seg) / RATE, 3), "gaps": gaps,
            "gap_ms": round(gap_samples * 1000 / RATE, 1), "jumps": jumps}


PULL_SCRIPT = r"""
import sys, time, urllib.request
secs, out = float(sys.argv[1]), sys.argv[2]
url = sys.stdin.readline().strip()     # 进程先起好，拿到地址马上拉（.10 上起 Python 要 2~3 秒）
end = time.time() + secs
with urllib.request.urlopen(url, timeout=5) as r, open(out, "wb") as f:
    while time.time() < end:
        b = r.read(65536)
        if not b:
            break
        f.write(b)
"""


class _null:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *a):
        return False


def start_sampler(interval: float = 0.005):
    """穷人版采样分析：每 5ms 看一眼各线程正在跑哪个函数，结束时打印最多的"""
    import collections
    import threading
    counts: collections.Counter = collections.Counter()
    stop = threading.Event()

    def loop():
        me = threading.get_ident()      # 只排除采样线程自己
        while not stop.is_set():
            for tid, frame in sys._current_frames().items():
                if tid == me:
                    continue
                f, own = frame, None
                if frame.f_code.co_name in ("wait", "select", "_worker", "readline", "read", "get") and \
                        frame.f_code.co_filename.endswith(("threading.py", "selectors.py", "queue.py")):
                    counts["(空闲等待)"] += 1
                    continue
                while f is not None:     # 找最里层、属于 miair 的那一帧
                    if "/miair/" in f.f_code.co_filename:
                        own = f"{os.path.basename(f.f_code.co_filename)}:{f.f_code.co_name}:{f.f_lineno}"
                        break
                    f = f.f_back
                top = f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_code.co_name}"
                counts[f"{top}  ←  {own}"] += 1
            thread_cpu()
            time.sleep(interval)

    tick = os.sysconf("SC_CLK_TCK")
    seen: dict[int, tuple[str, float]] = {}

    def thread_cpu():
        """各线程用掉的 CPU 秒数（/proc/self/task），线程结束前记下来"""
        for th in threading.enumerate():
            try:
                with open(f"/proc/self/task/{th.native_id}/stat") as f:
                    fields = f.read().rsplit(")", 1)[1].split()
                seen[th.native_id] = (th.name, (int(fields[11]) + int(fields[12])) / tick)
            except (OSError, TypeError, IndexError):
                pass

    t = threading.Thread(target=loop, daemon=True)
    t.start()

    def report():
        stop.set()
        thread_cpu()
        print("== 各线程 CPU 秒数 ==")
        for name, sec in sorted(seen.values(), key=lambda x: -x[1]):
            if sec >= 0.05:
                print(f"{sec:6.2f}s  {name}")
        total = sum(counts.values()) or 1
        print("== 采样（各线程合计，前 25）==")
        for k, v in counts.most_common(25):
            print(f"{v * 100 / total:5.1f}%  {k}")
    return report


def _cpu() -> float:
    ru = resource.getrusage(resource.RUSAGE_SELF)
    return ru.ru_utime + ru.ru_stime


async def run(args) -> dict:
    print(f"[CPU] 启动 + import：{_cpu():.2f}s", flush=True)
    loop = asyncio.get_running_loop()
    sel_stat = {"calls": 0, "events": 0, "who": {}}
    if args.sample:
        # 数事件循环转了多少圈、被谁叫醒
        orig_select = loop._selector.select

        def counted(timeout=None):
            r = orig_select(timeout)
            sel_stat["calls"] += 1
            sel_stat["events"] += len(r)
            for key, _ in r:
                cb = getattr(key.data, "__self__", None) if not isinstance(key.data, tuple) else None
                name = type(cb).__name__ if cb is not None else repr(key.data)[:60]
                sel_stat["who"][name] = sel_stat["who"].get(name, 0) + 1
            return r
        loop._selector.select = counted
    got = asyncio.Event()
    box: dict = {}

    def on_start(url, *a, **k):
        box["url"] = url
        loop.call_soon_threadsafe(got.set)

    if args.impl == "shairport":
        from miair.airplay.shairport import ShairportAirPlayServer
        srv = ShairportAirPlayServer("127.0.0.1", "MiAirE2E", port=args.port, latency_offset=0.0)
    else:
        srv = AirPlayServer("127.0.0.1", "MiAirE2E", None, speaker_hardware="LX05")
    srv.on_play_start = on_start
    pcm_stat = {"n": 0, "bytes": 0, "cpu": 0.0, "write_cpu": 0.0}
    if args.sample and hasattr(srv, "_on_pcm"):
        orig_on_pcm, orig_write = srv._on_pcm, srv._stream_server.write_pcm

        def timed_write(chunk):
            t = time.thread_time()
            orig_write(chunk)
            pcm_stat["write_cpu"] += time.thread_time() - t
        srv._stream_server.write_pcm = timed_write

        def counted_on_pcm(chunk, now):
            t = time.thread_time()
            orig_on_pcm(chunk, now)
            pcm_stat["n"] += 1
            pcm_stat["bytes"] += len(chunk)
            pcm_stat["cpu"] += time.thread_time() - t
        srv._on_pcm = counted_on_pcm
    srv.on_play_stop = lambda *a, **k: None
    srv.on_volume_change = lambda *a, **k: None
    await srv.start()
    print(f"RTSP 端口 {srv.rtsp_port}", flush=True)
    if args.impl == "shairport":
        await asyncio.sleep(3)   # 等 shairport 起来、开始监听

    pull = None
    if args.puller == "proc":
        # 提前起好，别让它的启动时间算进「音箱迟迟不来拉」（队列攒满 3.2 秒会扔最旧的）
        pull = await asyncio.create_subprocess_exec(sys.executable, "-c", PULL_SCRIPT, str(args.seconds),
                                                    "/tmp/e2e/pulled.raw", stdin=asyncio.subprocess.PIPE)
    sender = None
    if args.atvremote == "external":
        # 发送端在宿主机上跑（容器里没有 pyatv）：把端口写进文件，宿主机读到后自己启动 atvremote
        with open(args.port_file, "w") as f:
            f.write(str(srv.rtsp_port))
    else:
        sender = await asyncio.create_subprocess_exec(
            args.atvremote, "--manual", "--address", "127.0.0.1", "--port", str(srv.rtsp_port),
            "--protocol", "raop", "--id", "e2e", "--name", "e2e", f"stream_file={args.input}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    data = bytearray()
    try:
        await asyncio.wait_for(got.wait(), timeout=60)
        print("开始拉流:", box["url"], flush=True)
        cpu_play0 = _cpu()
        print(f"[CPU] 开始播放前：{cpu_play0:.2f}s", flush=True)
        t_end = time.time() + args.seconds
        if pull is not None:
            # 单独进程拉流写文件：本进程的 CPU 就只是服务端的
            pull.stdin.write((box["url"] + "\n").encode())
            await pull.stdin.drain()
            await pull.wait()
            with open("/tmp/e2e/pulled.raw", "rb") as f:
                data += f.read()
            t_end = 0
        async with aiohttp.ClientSession() as s:
            async with (s.get(box["url"], timeout=aiohttp.ClientTimeout(total=None)) if t_end else _null()) as r:
                while time.time() < t_end:
                    try:
                        chunk = await asyncio.wait_for(r.content.read(65536), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    if not chunk:
                        break
                    data += chunk
    finally:
        out = ""
        if sender is not None:
            if sender.returncode is None:
                sender.kill()
            out = (await sender.stdout.read()).decode("utf-8", "ignore")
            await sender.wait()
        await srv.stop()
    # 到这里为止的 CPU（服务端 + 轻量的拉流），不含下面的分析；比较性能用
    ru = resource.getrusage(resource.RUSAGE_SELF)
    cpu_sec = round(ru.ru_utime + ru.ru_stime, 2)
    print(f"[CPU] 播放这段：{cpu_sec - cpu_play0:.2f}s", flush=True)
    if args.sample and pcm_stat["n"]:
        print(f"[CPU] _on_pcm {pcm_stat['n']} 次，平均每块 {pcm_stat['bytes'] // pcm_stat['n']} 字节，"
              f"共 {pcm_stat['cpu']:.2f}s（其中 write_pcm {pcm_stat['write_cpu']:.2f}s）", flush=True)
    if args.sample:
        print(f"[CPU] 事件循环 select {sel_stat['calls']} 次，事件 {sel_stat['events']}："
              f"{sorted(sel_stat['who'].items(), key=lambda x: -x[1])[:6]}", flush=True)
    if "rror" in out:
        print("pyatv 输出:", out[-600:])
    if args.dump:
        with open(args.dump, "wb") as f:
            f.write(data)
    pcm = bytes(data[44:]) if data[:4] == b"RIFF" else bytes(data)
    res = analyze(pcm)
    res["bytes"] = len(data)
    res["cpu_sec"] = cpu_sec
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--atvremote", required=True, help="atvremote 路径；external = 由宿主机另外启动")
    ap.add_argument("--port-file", default="/tmp/e2e/port")
    ap.add_argument("--dump", default="/tmp/e2e/out.wav", help="收到的原始流存到这里，空字符串 = 不存")
    ap.add_argument("--input", required=True)
    ap.add_argument("--seconds", type=float, default=40)
    ap.add_argument("--tone-sec", type=float, default=30)
    ap.add_argument("--impl", choices=["builtin", "shairport"], default="builtin")
    ap.add_argument("--puller", choices=["inproc", "proc"], default="inproc",
                    help="proc = 拉流放到单独进程（量服务端 CPU 用）")
    ap.add_argument("--sample", action="store_true", help="打印采样分析")
    ap.add_argument("--port", type=int, default=0, help="shairport 用的端口（0 = 随便找一个空的）")
    args = ap.parse_args()
    if not os.path.exists(args.input):
        make_tone(args.input, args.tone_sec)
    report = start_sampler(0.2) if args.sample else None
    res = asyncio.run(run(args))
    if report:
        report()
    print("结果:", res, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
