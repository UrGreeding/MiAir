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


async def run(args) -> dict:
    loop = asyncio.get_running_loop()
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
    srv.on_play_stop = lambda *a, **k: None
    srv.on_volume_change = lambda *a, **k: None
    await srv.start()
    print(f"RTSP 端口 {srv.rtsp_port}", flush=True)
    if args.impl == "shairport":
        await asyncio.sleep(3)   # 等 shairport 起来、开始监听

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
        t_end = time.time() + args.seconds
        async with aiohttp.ClientSession() as s:
            async with s.get(box["url"], timeout=aiohttp.ClientTimeout(total=None)) as r:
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
    if "rror" in out:
        print("pyatv 输出:", out[-600:])
    if args.dump:
        with open(args.dump, "wb") as f:
            f.write(data)
    pcm = bytes(data[44:]) if data[:4] == b"RIFF" else bytes(data)
    res = analyze(pcm)
    res["bytes"] = len(data)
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
    ap.add_argument("--port", type=int, default=0, help="shairport 用的端口（0 = 随便找一个空的）")
    args = ap.parse_args()
    if not os.path.exists(args.input):
        make_tone(args.input, args.tone_sec)
    res = asyncio.run(run(args))
    print("结果:", res, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
