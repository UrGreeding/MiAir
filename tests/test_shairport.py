"""AirPlay 2（shairport-sync）接入：配置生成、元数据解析、开始/停止/音量、PCM → 直播流

真的 shairport-sync 要苹果设备才能发 AirPlay 2，这里用一个假的 shairport（Python 脚本）：
按配置里的端口发元数据、往 stdout 按节奏吐 PCM，验证 MiAir 这一侧的接线。
"""

import asyncio
import base64
import math
import os
import struct
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiohttp  # noqa: E402

from miair.airplay import shairport as sp  # noqa: E402
from miair.airplay import server as srvmod  # noqa: E402
from miair.airplay import ports  # noqa: E402


FAKE_SHAIRPORT = r'''
import base64, math, os, re, struct, sys, time
conf = open(sys.argv[sys.argv.index("-c") + 1]).read()
pipe = re.search(r'pipe_name = "([^"]*)";', conf).group(1)
name = re.search(r'name = "([^"]*)";', conf).group(1)
fd = os.open(pipe, os.O_WRONLY)          # 和真的 shairport 一样往命名管道写 XML
def meta(code, data=b""):
    s = "<item><type>%s</type><code>%s</code><length>%d</length>" % (b"ssnc".hex(), code.hex(), len(data))
    if data:
        s += '\n<data encoding="base64">\n' + base64.b64encode(data).decode() + "</data></item>\n"
    else:
        s += "</item>\n"
    os.write(fd, s.encode())
sys.stderr.write("fake shairport for %s\n" % name); sys.stderr.flush()
time.sleep(0.3)
meta(b"pvol", b"-15.00,-15.00,-30.00,0.00")
meta(b"pbeg")
out = sys.stdout.buffer
frames = 352
for blk in range(int(2.0 * 44100 / frames)):          # 2 秒 440Hz，按真实节奏
    buf = bytearray()
    for i in range(frames):
        v = int(8000 * math.sin(2 * math.pi * 440 * (blk * frames + i) / 44100))
        buf += struct.pack("<hh", v, v)
    out.write(buf); out.flush()
    time.sleep(frames / 44100)
out.write(b"\x01\x00" * 2000); out.flush()   # pend 前后的零星数据不应该让播放重新开始
meta(b"pend")
out.write(b"\x01\x00" * 2000); out.flush()
time.sleep(60)
'''


def _write_fake(tmp: str) -> str:
    path = os.path.join(tmp, "fake_shairport.py")
    with open(path, "w") as f:
        f.write(FAKE_SHAIRPORT)
    wrapper = os.path.join(tmp, "shairport-sync")
    with open(wrapper, "w") as f:
        f.write(f'#!/bin/sh\nexec "{sys.executable}" "{path}" "$@"\n')
    os.chmod(wrapper, 0o755)
    return wrapper


def test_build_config():
    conf = sp.build_config(name='小爱音箱"Play', device_id="AA:BB:CC:DD:EE:01", port=5010,
                           udp_port_base=5012, metadata_pipe="/tmp/x.meta", latency_offset=-0.4)
    assert 'name = "小爱音箱\\"Play";' in conf
    assert 'output_backend = "stdout";' in conf
    assert "port = 5010;" in conf and "udp_port_base = 5012;" in conf
    assert "airplay_device_id = 0xAABBCCDDEE01L;" in conf
    assert 'ignore_volume_control = "yes";' in conf          # 不做软件音量（底噪）
    assert "audio_backend_latency_offset_in_seconds = -0.400;" in conf
    assert "audio_backend_buffer_desired_length_in_seconds = 0.2;" in conf
    # 超出 shairport 能接受的范围（.10 上 -3 被它直接当 0）就夹到边上
    conf3 = sp.build_config(name="x", device_id="AA:BB:CC:DD:EE:01", port=1, udp_port_base=3,
                            metadata_pipe="/tmp/x", latency_offset=-3)
    assert "audio_backend_latency_offset_in_seconds = -0.500;" in conf3
    assert "output_rate = 44100;" in conf and 'output_format = "S16_LE";' in conf
    assert 'pipe_name = "/tmp/x.meta";' in conf
    assert "socket_address" not in conf          # 5.x 不走 UDP


def test_parse_pipe_items():
    # 真 shairport-sync 5.9 写出来的样子（.10 上抓的）
    raw = (b"<item><type>73736e63</type><code>70626567</code><length>0</length></item>\n"
           b"<item><type>73736e63</type><code>70766f6c</code><length>21</length>\n"
           b'<data encoding="base64">\nLTE1LjAwLC0xNS4wMCwtMzAuMDAsMC4wMA==</data></item>\n'
           b"<item><type>73736e63</type><code>70656e64</code><length>0</len")
    items, rest = sp.parse_pipe_items(raw)
    assert items == [("ssnc", "pbeg", b""), ("ssnc", "pvol", b"-15.00,-15.00,-30.00,0.00")], items
    assert rest.startswith(b"<item>") and b"70656e64" in rest
    items2, rest2 = sp.parse_pipe_items(rest + b"gth></item>\n")
    assert items2 == [("ssnc", "pend", b"")] and rest2 == b""
    # 垃圾不会越积越多
    assert sp.parse_pipe_items(b"xxxx" * 100)[1] == b""
    assert sp.parse_volume(b"-144.00,-96.3,-30,0") == -144.0
    assert sp.parse_volume(b"junk") is None


def test_device_id_stable_and_matches_builtin():
    assert sp.device_id_for("小爱音箱Play") == sp.device_id_for("小爱音箱Play")
    s = srvmod.AirPlayServer.__new__(srvmod.AirPlayServer)
    s.device_name = "小爱音箱Play"
    assert sp.device_id_for("小爱音箱Play") == s._generate_device_id()


def test_handle_metadata_begin_end_volume():
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    events = []
    srv.on_play_start = lambda url: events.append(("start", url))
    srv.on_play_stop = lambda: events.append(("stop",))
    srv.on_volume_change = lambda db: events.append(("vol", db))
    srv.handle_metadata("ssnc", "pvol", b"-20.0,0,0,0")
    srv.handle_metadata("ssnc", "snam", "张三的iPhone".encode())
    assert srv.client_name == "张三的iPhone"
    srv.handle_metadata("ssnc", "pbeg", b"")
    srv.handle_metadata("ssnc", "prsm", b"")      # 已在播，不重复开始
    assert srv.is_playing
    srv.handle_metadata("core", "pend", b"")      # 不是 ssnc，忽略
    assert srv.is_playing
    srv.handle_metadata("ssnc", "pend", b"")
    srv.handle_metadata("ssnc", "pend", b"")      # 重复结束只算一次
    assert srv.is_playing                         # pend 先等一会儿，看是不是切歌
    srv._idle_check(time.time() + sp.END_GRACE_SEC + 0.1)
    assert not srv.is_playing
    kinds = [e[0] for e in events]
    assert kinds == ["vol", "start", "stop"], events
    assert events[0][1] == -20.0
    assert "/airplay/stream.wav" in events[1][1]


def _tone(ms: int = 100, amp: int = 8000) -> bytes:
    n = 44100 * ms // 1000
    return b"".join(struct.pack("<hh", v, v) for v in
                    (int(amp * math.sin(2 * math.pi * 440 * i / 44100)) for i in range(n)))


def test_pause_resume_after_idle_stop():
    """暂停超过 30 秒：shairport 不出数据，会话被当成没声音结束；再按继续（pres）要重新开始。
    .10 上 08:48 那次就是这样：结束之后再也没起来。"""
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    events = []
    srv.on_play_start = lambda url: events.append("start")
    srv.on_play_stop = lambda: events.append("stop")
    srv.handle_metadata("ssnc", "pbeg", b"")
    srv.handle_metadata("ssnc", "paus", b"")      # 暂停本身不结束
    assert srv.is_playing
    srv._idle_check(time.time() + sp.IDLE_STOP_SEC + 1)
    assert not srv.is_playing
    srv.handle_metadata("ssnc", "pres", b"")      # 继续
    assert srv.is_playing, "暂停很久后按继续，没有重新开始"
    assert events == ["start", "stop", "start"], events


def test_sound_after_idle_stop_restarts():
    """切歌后 shairport 停了一阵又出声、但没发任何元数据：有声音就重新开始；静音和 pend 之后的不算"""
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    events = []
    srv.on_play_start = lambda url: events.append("start")
    srv.on_play_stop = lambda: events.append("stop")
    srv.handle_metadata("ssnc", "pbeg", b"")
    srv._idle_check(time.time() + sp.IDLE_STOP_SEC + 1)
    assert not srv.is_playing
    srv._on_pcm(b"\x00\x00" * 2000, time.time())          # 静音不算
    assert not srv.is_playing
    srv._on_pcm(_tone(), time.time())
    assert srv.is_playing, "没声音结束后又有声音，没有重新开始"
    srv.handle_metadata("ssnc", "pend", b"")             # 发送端明确结束
    srv._idle_check(time.time() + sp.END_GRACE_SEC + 0.1)
    srv._on_pcm(_tone(), time.time())
    assert not srv.is_playing, "pend 之后的声音不该把播放拉起来"
    assert events == ["start", "stop", "start", "stop"], events


def test_build_config_verbosity():
    kw = dict(name="x", device_id="AA:BB:CC:DD:EE:01", port=1, udp_port_base=3, metadata_pipe="/tmp/x",
              latency_offset=0)
    assert "log_verbosity = 0;" in sp.build_config(**kw)
    assert "log_verbosity = 2;" in sp.build_config(**kw, verbosity=2)
    assert "log_verbosity = 3;" in sp.build_config(**kw, verbosity=9)
    assert "log_verbosity = 0;" in sp.build_config(**kw, verbosity="junk")


def test_same_interface_as_builtin():
    """代码里所有 xxx.airplay_server.<属性> 的用法，两种接收器都得有（网页状态接口就因缺 client_name 报过错）"""
    import re
    root = os.path.join(os.path.dirname(__file__), "..", "miair")
    used = set()
    for dirpath, _, files in os.walk(root):
        for fn in files:
            if fn.endswith(".py"):
                src = open(os.path.join(dirpath, fn), encoding="utf-8").read()
                used |= set(re.findall(r"airplay_server\.([A-Za-z_]\w*)", src))
    assert {"is_playing", "client_name"} <= used, used
    sh = sp.ShairportAirPlayServer("127.0.0.1", "T")
    missing = [a for a in sorted(used) if not hasattr(sh, a)]
    assert not missing, f"ShairportAirPlayServer 缺: {missing}"


def test_pcm_peak():
    import struct
    assert sp.pcm_peak(b"") == 0
    assert sp.pcm_peak(b"\x00\x00" * 700) == 0
    assert sp.pcm_peak(struct.pack("<%dh" % 700, *([5000, -6000] * 350))) == 6000


def test_nqptp_running_by_process():
    with tempfile.TemporaryDirectory() as d:
        for pid, comm in (("1", "sh"), ("42", "python")):
            os.makedirs(os.path.join(d, pid))
            open(os.path.join(d, pid, "comm"), "w").write(comm + "\n")
        os.makedirs(os.path.join(d, "self"))
        assert not sp.nqptp_running(d)
        os.makedirs(os.path.join(d, "77"))
        open(os.path.join(d, "77", "comm"), "w").write("nqptp\n")
        assert sp.nqptp_running(d)
    assert not sp.nqptp_running("/no/such/proc")


def test_port_slot_stable_per_name():
    old_base, old_slots = ports._PORT_BASE, dict(ports._slots)
    try:
        ports._PORT_BASE = 5010
        ports._slots.clear()
        a = ports.alloc_port_slot("音箱A")
        b = ports.alloc_port_slot("音箱B")
        assert (a, b) == (5010, 5020)
        # 重启服务（restart_for_speakers）再要一次：还是原来的端口
        assert ports.alloc_port_slot("音箱A") == 5010
        assert ports.alloc_port_slot("音箱B") == 5020
        assert ports.alloc_port_slot("音箱C") == 5030
    finally:
        ports._PORT_BASE = old_base
        ports._slots.clear()
        ports._slots.update(old_slots)


def test_port_slot_kept_after_rename_and_freed_on_release():
    """改名后后台重启：按音箱 did 分端口，名字变了还是 5010；
    停掉的音箱把端口还回来，换一台音箱也从 5010 开始。"""
    old_base, old_slots = ports._PORT_BASE, dict(ports._slots)
    try:
        ports._PORT_BASE = 5010
        ports._slots.clear()
        assert ports.alloc_port_slot("did-1") == 5010
        ports.release_port_slot("did-1")
        assert ports.alloc_port_slot("did-1") == 5010
        ports.release_port_slot("did-1")
        assert ports.alloc_port_slot("did-2") == 5010
        assert ports.alloc_port_slot("did-3") == 5020
        ports.release_port_slot("did-2")
        assert ports.alloc_port_slot("did-4") == 5010
    finally:
        ports._PORT_BASE = old_base
        ports._slots.clear()
        ports._slots.update(old_slots)


def test_speaker_airplay_port_key_is_did():
    import inspect
    from miair.airplay import speaker_airplay as sa
    src = inspect.getsource(sa.SpeakerAirPlay)
    assert "alloc_port_slot(self.device_name)" not in src
    assert "release_port_slot" in src


def test_resolve_mode_and_config_clamp():
    from miair.airplay import speaker_airplay as sa
    from miair.config import Config

    class C:
        airplay_mode = "auto"

    old = sa.shairport_available
    try:
        sa.shairport_available = lambda: True
        assert sa.resolve_airplay_mode(C) == "ap2"
        C.airplay_mode = "ap1"
        assert sa.resolve_airplay_mode(C) == "ap1"
        sa.shairport_available = lambda: False
        C.airplay_mode = "ap2"
        assert sa.resolve_airplay_mode(C) == "ap1"   # 没有 shairport 就退回
    finally:
        sa.shairport_available = old

    with tempfile.TemporaryDirectory() as d:
        c = Config(conf_path=d, airplay_mode="bogus", airplay2_latency_offset=-99)
        assert c.airplay_mode == "auto" and c.airplay2_latency_offset == -0.5
        c.airplay2_latency_offset = -0.3
        c.save()
        c2 = Config.load(d)
        assert c2.airplay2_latency_offset == -0.3 and c2.airplay_mode == "auto"


def test_fake_shairport_end_to_end():
    """假 shairport：元数据开始 → 拉流拿到连续正弦波 → 音量回调 → 元数据结束 → 停止回调"""
    if sys.platform == "win32":
        return  # 包装脚本是 sh
    with tempfile.TemporaryDirectory() as tmp:
        old_bin = sp.SHAIRPORT_BIN
        sp.SHAIRPORT_BIN = _write_fake(tmp)
        try:
            asyncio.run(_run_fake(tmp))
        finally:
            sp.SHAIRPORT_BIN = old_bin


async def _run_fake(tmp: str):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    stopped = asyncio.Event()
    box = {"vol": []}

    def on_start(url):
        box["url"] = url
        loop.call_soon_threadsafe(started.set)

    srv = sp.ShairportAirPlayServer("127.0.0.1", "假音箱", conf_dir=tmp)
    srv.on_play_start = on_start
    srv.on_play_stop = lambda: loop.call_soon_threadsafe(stopped.set)   # 从 shairport 的线程来
    srv.on_volume_change = lambda db: box["vol"].append(db)
    await srv.start()
    data = bytearray()
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        async with aiohttp.ClientSession() as s:
            async with s.get(box["url"]) as r:
                assert r.status == 200
                t_end = time.time() + 4
                while time.time() < t_end and not stopped.is_set():
                    try:
                        chunk = await asyncio.wait_for(r.content.read(65536), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    if not chunk:
                        break
                    data += chunk
        await asyncio.wait_for(stopped.wait(), timeout=5)
        await asyncio.sleep(0.8)
        assert not srv.is_playing, "pend 之后的零星数据把播放又拉起来了"
    finally:
        await srv.stop()

    assert box["vol"] == [-15.0], box["vol"]
    assert data[:4] == b"RIFF"
    pcm = bytes(data[44:])
    n = len(pcm) // 4
    left = struct.unpack("<%dh" % (2 * n), pcm[: n * 4])[0::2]
    loud = [i for i, v in enumerate(left) if abs(v) > 200]
    assert loud, "没收到声音"
    seg = left[loud[0]:loud[-1] + 1]
    # 收到的有声部分约 2 秒（拉流前积在队列里的也在），中间没有 >2ms 的断口
    assert 1.5 * 44100 < len(seg) < 2.3 * 44100, len(seg) / 44100
    run = worst = 0
    for v in seg:
        run = run + 1 if abs(v) <= 200 else 0
        worst = max(worst, run)
    assert worst < 44100 * 0.002, worst
    # 是 440Hz 的正弦：相邻采样差不会太大（没有被截断拼接）
    assert max(abs(seg[i + 1] - seg[i]) for i in range(len(seg) - 1)) < 8000 * 2 * math.pi * 440 / 44100 * 1.5


class _FakeProc:
    def __init__(self, data: bytes):
        import io as _io
        self.stderr = _io.BytesIO(data)


def _bare_service(verbosity):
    s = sp.ShairportAirPlayServer.__new__(sp.ShairportAirPlayServer)
    s._verbosity = verbosity
    return s


def test_verbose_stderr_goes_to_file_not_log():
    """详细日志（>=2）整块写文件，不逐行进 Python 日志（22:43 一分钟两万行把 CPU 吃满）"""
    import logging
    seen = []
    h = logging.Handler(); h.emit = lambda r: seen.append(r.getMessage())
    sp.log.addHandler(h)
    try:
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sps.log")
            old = sp.DEBUG_LOG_PATH
            sp.DEBUG_LOG_PATH = path
            try:
                lines = b"".join(b"line %d lead time -1.1\n" % i for i in range(2000))
                _bare_service(3)._stderr_loop(_FakeProc(lines))
            finally:
                sp.DEBUG_LOG_PATH = old
            assert open(path, "rb").read() == lines
        assert not [m for m in seen if m.startswith("[shairport]")], seen[:3]
    finally:
        sp.log.removeHandler(h)


def test_verbose_stderr_file_capped():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "sps.log")
        import io as _io
        data = b"x" * 1000 + b"\n"
        reader = _io.BufferedReader(_io.BytesIO(data * 50), 1024)
        _bare_service(3)._stderr_to_file(reader, path=path, max_bytes=4096)
        assert 0 < os.path.getsize(path) <= 4096


def test_quiet_stderr_still_logged():
    import logging
    seen = []
    h = logging.Handler(); h.emit = lambda r: seen.append(r.getMessage())
    sp.log.addHandler(h)
    try:
        _bare_service(0)._stderr_loop(_FakeProc(b"warning: something\n\n"))
    finally:
        sp.log.removeHandler(h)
    assert seen == ["[shairport] warning: something"], seen


def test_offset_range_for_video_apps():
    """B 站缓冲模式只提前约 0.7 秒发声音：-1.6 全被扔掉；超出 -0.5～0 的都夹回来"""
    from miair.config import clamp_airplay2_offset
    assert clamp_airplay2_offset(-1.6) == -0.5
    assert clamp_airplay2_offset(1.0) == 0.0
    assert clamp_airplay2_offset("x") == 0.0
    assert sp.clamp_offset(-1.6) == -0.5 and sp.clamp_offset(0.5) == 0.0


def test_pbeg_records_begin_time():
    s = sp.ShairportAirPlayServer.__new__(sp.ShairportAirPlayServer)
    s.last_begin_at = 0.0
    s._meta_seen = False
    s._pending_end = None
    s._playing = True
    s.on_volume_change = None
    s.device_name = "x"
    import threading
    s._lock = threading.RLock()   # 和正式代码一样（开始会话时会再拿一次）
    s.handle_metadata("ssnc", "pbeg", b"")
    assert time.time() - s.last_begin_at < 1


def _big_item(n_bytes: int) -> bytes:
    """一条很大的元数据（封面图之类），base64 每 76 个字符换行"""
    b64 = base64.b64encode(os.urandom(n_bytes))
    b64 = b"\n".join(b64[i:i + 76] for i in range(0, len(b64), 76))
    return (b"<item><type>73736e63</type><code>50494354</code><length>%d</length>\n"
            b'<data encoding="base64">\n' % n_bytes + b64 + b"</data></item>\n")


def test_big_metadata_item_does_not_hog_cpu():
    """一条很大的元数据一点点传过来，不能越攒越慢、占满 CPU。

    2026-12-24 22:13：QQ 音乐切歌后，读元数据的线程一直占 98% CPU（卡在
    parse_pipe_items 里，拿着 GIL），收声音的线程抢不到时间，shairport 每秒扔几十个
    「晚到」的包，听着一会卡一会卡。旧写法每读 4KB 就把攒下的整个重扫一遍。"""
    data = (b"<item><type>73736e63</type><code>70626567</code><length>0</length></item>\n"
            + _big_item(1_500_000)
            + b"<item><type>73736e63</type><code>70656e64</code><length>0</length></item>\n")
    parser = sp.MetaPipeParser()
    got = []
    t0 = time.perf_counter()
    for i in range(0, len(data), 4096):        # _meta_loop 一次读 4096
        got += parser.feed(data[i:i + 4096])
    cost = time.perf_counter() - t0
    assert [c for _, c, _ in got] == ["pbeg", "PICT", "pend"], [c for _, c, _ in got]
    assert len(got[1][2]) == 1_500_000
    assert cost < 1.0, f"解析 2MB 元数据用了 {cost:.1f}s，应该一下就完"


def test_meta_parser_split_anywhere_and_garbage_capped():
    """结束标记被切在两次读之间也能认出来；一直不结束的垃圾不会无限攒"""
    raw = (b"<item><type>73736e63</type><code>70626567</code><length>0</length></item>\n"
           b"<item><type>73736e63</type><code>70656e64</code><length>0</length></item>\n")
    for step in (1, 3, 7, 50):
        p = sp.MetaPipeParser()
        got = []
        for i in range(0, len(raw), step):
            got += p.feed(raw[i:i + step])
        assert [c for _, c, _ in got] == ["pbeg", "pend"], (step, got)
    p = sp.MetaPipeParser()
    p.feed(b"<item>" + b"A" * 4096)
    for _ in range(4000):                       # 16MB 一直不结束
        p.feed(b"A" * 4096)
    assert p.pending_bytes <= sp.MetaPipeParser.MAX_PENDING + 4096
    # 之后正常的还能解析
    assert [c for _, c, _ in p.feed(raw)] == ["pbeg", "pend"]


def test_pcm_peak_short_chunk():
    """收尾读到 1 个字节的非零块不能抛错（以前 max() 遇到空数组抛 ValueError，收声音的线程就死了）"""
    assert sp.pcm_peak(b"\x01") == 0
    assert sp.pcm_peak(b"") == 0


def test_pcm_loop_survives_error():
    """收声音的线程出一次错不能悄悄死掉（死了没人读 shairport 的输出，一直没声音）"""
    import io as _io
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    seen = []

    def on_pcm(chunk, now):
        seen.append(len(chunk))
        if len(seen) == 1:
            raise RuntimeError("模拟出错")
    srv._on_pcm = on_pcm

    class P:
        stdout = _io.BytesIO(b"\x01\x02" * (sp.READ_BYTES * 3 // 2))
    srv._pcm_loop(P())
    assert len(seen) == 3, f"出错以后就不收了: {seen}"


def test_watch_loop_survives_spawn_error():
    """看守线程重启 shairport 出错（比如写配置失败）不能死掉，之后还要接着看"""
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    srv._running = True
    calls = []

    class Dead:
        returncode = 1
        def poll(self):
            return 1
    srv._proc = Dead()

    def bad_spawn():
        calls.append("spawn")
        if len(calls) >= 2:
            srv._running = False
        raise OSError("模拟写配置失败")
    srv._spawn = bad_spawn
    old_sleep = sp.time.sleep
    sp.time.sleep = lambda s: None
    try:
        srv._watch_loop()
    finally:
        sp.time.sleep = old_sleep
    assert calls == ["spawn", "spawn"], f"出一次错看守线程就没了: {calls}"


# ---- shairport 内存只涨不落：没在放时太大就重启 ----
# .10 2026-12-27 18:38：shairport 播放中涨到 77M，加上主程序把容器 128M 撑满，被系统杀掉，正在放的歌断了

def _fake_proc_root(rss_kb: int, pid: int = 4321, tcp_lines=(), swap_kb: int = 0):
    d = tempfile.mkdtemp()
    os.makedirs(os.path.join(d, str(pid)))
    with open(os.path.join(d, str(pid), "status"), "w") as f:
        f.write(f"Name:\tshairport-sync\nVmRSS:\t   {rss_kb} kB\nVmSwap:\t   {swap_kb} kB\nThreads:\t14\n")
    os.makedirs(os.path.join(d, "net"))
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    with open(os.path.join(d, "net", "tcp"), "w") as f:
        f.write(head + "".join(tcp_lines))
    with open(os.path.join(d, "net", "tcp6"), "w") as f:
        f.write(head)
    return d


def _tcp_line(port: int, state: str):
    # 本地 192.0.2.10:port，对端 192.0.2.20:50000
    return f"   0: 0A0200C0:{port:04X} 140200C0:C350 {state} 00000000:00000000 00:00000000 00000000     0        0 1 1\n"


def _mem_srv(rss_kb, tcp_lines=(), playing=False, swap_kb=0):
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    srv._running = True
    srv.rtsp_port = 5010
    srv._playing = playing

    class Alive:
        pid = 4321
        returncode = None
        def poll(self):
            return None
    srv._proc = Alive()
    srv._proc_root = _fake_proc_root(rss_kb, tcp_lines=tcp_lines, swap_kb=swap_kb)
    calls = []
    srv._respawn = lambda: (calls.append("respawn"), True)[1]
    return srv, calls


def test_proc_rss_and_tcp_helpers():
    root = _fake_proc_root(81920, tcp_lines=[_tcp_line(5010, "01"), _tcp_line(5011, "0A")])
    assert sp.proc_mem_mb(4321, root) == 80.0
    assert sp.proc_mem_mb(9999, root) is None
    assert sp.tcp_established_on(5010, root) is True
    assert sp.tcp_established_on(5011, root) is False   # 只是在监听，不算有人连着
    assert sp.tcp_established_on(5012, root) is False


def test_mem_check_restarts_big_idle_shairport():
    srv, calls = _mem_srv(100 * 1024)
    srv._mem_check(time.time())
    assert calls == ["respawn"], f"没在放、内存 100M 应该重启: {calls}"


def test_mem_check_not_while_playing():
    srv, calls = _mem_srv(100 * 1024, playing=True)
    srv._mem_check(time.time())
    assert calls == [], "正在放的时候重启会把歌掐断"


def test_mem_check_not_while_phone_connected():
    srv, calls = _mem_srv(100 * 1024, tcp_lines=[_tcp_line(5010, "01")])
    srv._mem_check(time.time())
    assert calls == [], "手机还连着（暂停中），重启会把连接断掉"


def test_mem_check_not_while_end_pending():
    srv, calls = _mem_srv(100 * 1024)
    srv._pending_end = time.time() + 1
    srv._mem_check(time.time())
    assert calls == [], "切歌的空当（等结束中）不能重启"


def test_mem_check_small_and_interval():
    srv, calls = _mem_srv(20 * 1024)
    now = time.time()
    srv._mem_check(now)
    assert calls == [], "内存不大不用重启"
    srv._proc_root = _fake_proc_root(100 * 1024)
    srv._mem_check(now + 1)
    assert calls == [], "没到下次检查时间就不查"
    srv._mem_check(now + sp.MEM_CHECK_SEC + 1)
    assert calls == ["respawn"]


def test_watch_loop_runs_mem_check():
    srv, calls = _mem_srv(100 * 1024)
    n = [0]
    old_sleep = sp.time.sleep

    def fake_sleep(s):
        n[0] += 1
        if n[0] > 2:
            srv._running = False
    sp.time.sleep = fake_sleep
    try:
        srv._watch_loop()
    finally:
        sp.time.sleep = old_sleep
    assert calls == ["respawn"], f"看守线程没做内存检查: {calls}"


def test_mem_counts_swap():
    """.10 2026-12-27 21:42：shairport 内存里 36M + 交换区 35M = 71M，只看内存里的会一直不重启"""
    root = _fake_proc_root(36 * 1024, swap_kb=50 * 1024)
    assert sp.proc_mem_mb(4321, root) == 86.0
    srv, calls = _mem_srv(36 * 1024, swap_kb=50 * 1024)
    srv._mem_check(time.time())
    assert calls == ["respawn"], f"连交换区共 86M 应该重启: {calls}"


# ---- 在放什么：流类型 + 歌名歌手；结束时记收到哪些元数据（认 App 用） ----
def test_source_label_and_codes_summary():
    import logging
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    srv.on_play_start = lambda url: None
    srv.on_play_stop = lambda: None
    seen = []
    h = logging.Handler(); h.emit = lambda r: seen.append(r.getMessage())
    sp.log.addHandler(h)
    try:
        assert srv.source_label() == ""
        srv.handle_metadata("ssnc", "styp", b"Buffered")
        srv.handle_metadata("ssnc", "pbeg", b"")
        srv.handle_metadata("core", "minm", "晴天".encode())
        srv.handle_metadata("core", "asar", "周杰伦".encode())
        srv.handle_metadata("core", "asal", "叶惠美".encode())
        assert srv.source_label() == "听歌 · 晴天 - 周杰伦", srv.source_label()
        assert any("在放 听歌 · 晴天" in m for m in seen), seen
        srv.handle_metadata("core", "minm", "晴天".encode())       # 同一首不重复记
        assert sum("在放 听歌" in m for m in seen) == 1, seen
        srv.handle_metadata("ssnc", "pend", b"")
        srv._end_session("测试")
        summ = [m for m in seen if "这次收到的元数据" in m]
        assert summ and "core/minm×2" in summ[0] and "ssnc/styp×1" in summ[0] and "Buffered" in summ[0], summ
        # 换成看视频：上一首的歌名、专辑不能留着
        srv.handle_metadata("ssnc", "styp", b"Realtime")
        srv.handle_metadata("ssnc", "pbeg", b"")
        assert srv.source_label() == "", srv.source_label()
        srv.handle_metadata("core", "minm", "浙赣会战".encode())
        assert srv.source_label() == "看视频 · 浙赣会战", srv.source_label()
    finally:
        sp.log.removeHandler(h)


def test_title_arriving_before_pbeg_is_kept():
    """手机常常先发歌名再发 pbeg：开始播放时不能把这首的歌名清掉（以前在开始时清）"""
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    srv.on_play_start = lambda url: None
    srv.on_play_stop = lambda: None
    srv.handle_metadata("ssnc", "styp", b"Buffered")
    srv.handle_metadata("core", "minm", "晴天".encode())
    srv.handle_metadata("core", "asar", "周杰伦".encode())
    srv.handle_metadata("core", "asal", "叶惠美".encode())
    srv.handle_metadata("ssnc", "pbeg", b"")
    assert srv.source_label() == "听歌 · 晴天 - 周杰伦", srv.source_label()
    srv._end_session("测试")
    assert srv.now_title == "" and srv.now_artist == "", "结束后歌名还留着"


def test_title_after_pend_kept_when_pbeg_late():
    """pend 之后先来新歌名、pbeg 却过了 2 秒宽限才到：等结束时不能把新歌名清掉"""
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    srv.on_play_start = lambda url: None
    srv.on_play_stop = lambda: None
    srv.handle_metadata("ssnc", "pbeg", b"")
    srv.handle_metadata("core", "minm", "旧歌".encode())
    srv.handle_metadata("ssnc", "pend", b"")
    srv.handle_metadata("core", "minm", "新歌".encode())
    srv.handle_metadata("core", "asar", "新歌手".encode())
    srv._pending_end = time.time() - 1        # 宽限过了
    srv._idle_check(time.time())             # 看守线程把旧会话结束
    assert not srv.is_playing
    srv.handle_metadata("ssnc", "pbeg", b"")
    assert srv.now_title == "新歌" and srv.now_artist == "新歌手", (srv.now_title, srv.now_artist)
    # 正常结束（没有新歌名）照样清
    srv.handle_metadata("ssnc", "pend", b"")
    srv._pending_end = time.time() - 1
    srv._idle_check(time.time())
    srv.handle_metadata("ssnc", "pbeg", b"")
    srv._end_session("测试")
    assert srv.now_title == ""


def test_kind_from_content_not_stream_type():
    """听歌 / 看视频按内容认，不按流类型：.10 12-28 实测 B 站 19:01 用的是缓冲、20:20 被认成听歌；
    QQ 开歌词时反而是实时。音乐 App 发专辑名，视频 App 只有标题和 UP 主"""
    for styp in ("Buffered", "Realtime", ""):
        srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
        srv.stream_type = styp
        srv.handle_metadata("core", "minm", "被中国反超？美国为何丧失汽车霸权？【百国千城】".encode())
        srv.handle_metadata("core", "asar", "地缘志".encode())
        assert srv.source_label().startswith("看视频 · "), (styp, srv.source_label())
        srv2 = sp.ShairportAirPlayServer("127.0.0.1", "T")
        srv2.stream_type = styp
        srv2.handle_metadata("core", "minm", "几乎".encode())
        srv2.handle_metadata("core", "asar", "曾之乔".encode())
        srv2.handle_metadata("core", "asal", "几乎".encode())
        assert srv2.source_label() == "听歌 · 几乎 - 曾之乔", (styp, srv2.source_label())


def test_album_arriving_after_title_relogged_once():
    """专辑名比歌名晚一点到：先记的“看视频”要补记一条“听歌”，同样的不重复记"""
    import logging
    seen = []
    h = logging.Handler(); h.emit = lambda r: seen.append(r.getMessage())
    sp.log.addHandler(h)
    try:
        srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
        srv.handle_metadata("core", "asar", "周杰伦".encode())
        srv.handle_metadata("core", "minm", "晴天".encode())
        srv.handle_metadata("core", "asal", "叶惠美".encode())
        srv.handle_metadata("core", "asal", "叶惠美".encode())
    finally:
        sp.log.removeHandler(h)
    now = [m for m in seen if "在放" in m]
    assert now and "在放 听歌 · 晴天 - 周杰伦" in now[-1] and "专辑：叶惠美" in now[-1], now
    assert len(now) <= 2, now


# ---- 刚开机 nqptp 还没准备好：先等它，不让 shairport 起来就退出 ----
# .10 2026-12-28 16:14：容器刚起来 1 秒内就起 shairport，报 “NQPTP service ... does not seem to be
# initialised” 退出，2 秒后自己好了，但被记成一次“意外退出”、发了通知。

def _udp_table(ports):
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    rows = "".join(f"   {i}: 0100007F:{p:04X} 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 {100 + i}\n"
                   for i, p in enumerate(ports))
    return head + rows


def test_nqptp_ready_by_control_port():
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, "udp"), "w").write(_udp_table([319, 320]))
        assert not sp.nqptp_ready(d), "只绑了 319/320，控制端口还没好"
        open(os.path.join(d, "udp"), "w").write(_udp_table([319, 320, 9000]))
        assert sp.nqptp_ready(d)
        os.remove(os.path.join(d, "udp"))
        open(os.path.join(d, "udp6"), "w").write(_udp_table([9000]))
        assert sp.nqptp_ready(d), "只在 udp6 里也算"
    assert not sp.nqptp_ready("/no/such/net")


def test_start_waits_for_nqptp_before_spawn():
    """nqptp 在跑但还没准备好：start() 要等它好了才起 shairport。"""
    with tempfile.TemporaryDirectory() as tmp:
        srv = sp.ShairportAirPlayServer("127.0.0.1", "假音箱", conf_dir=tmp)
        state = {"ready": False, "checks": 0, "spawn_ready": None}

        def fake_ready(*a, **k):
            state["checks"] += 1
            if state["checks"] >= 4:
                state["ready"] = True
            return state["ready"]

        old = (sp.nqptp_running, sp.nqptp_ready)
        sp.nqptp_running = lambda *a, **k: True
        sp.nqptp_ready = fake_ready
        srv._spawn_safe = lambda: state.__setitem__("spawn_ready", state["ready"])
        srv._meta_loop = srv._watch_loop = srv._mdns_loop = lambda: None

        async def run():
            await srv.start()
            await srv.stop()
        try:
            asyncio.run(run())
        finally:
            sp.nqptp_running, sp.nqptp_ready = old
        assert state["spawn_ready"] is True, f"nqptp 还没准备好就起了 shairport: {state}"


def test_wait_nqptp_ready_gives_up():
    """一直没准备好：最多等 timeout 秒就放行；nqptp 根本没在跑就不等。"""
    slept = []
    old = (sp.nqptp_running, sp.nqptp_ready)
    try:
        sp.nqptp_running = lambda *a, **k: True
        sp.nqptp_ready = lambda *a, **k: False
        t0 = time.monotonic()
        assert sp.wait_nqptp_ready(timeout=0.3, sleep=lambda s: (slept.append(s), time.sleep(s))) is False
        assert 0.25 <= time.monotonic() - t0 < 2, "没按时放行"
        sp.nqptp_running = lambda *a, **k: False
        slept.clear()
        assert sp.wait_nqptp_ready(timeout=5, sleep=slept.append) is False and not slept
    finally:
        sp.nqptp_running, sp.nqptp_ready = old


def test_bilibili_album_same_as_title_is_video():
    """.10 12-28 23:28：B 站把视频标题当专辑名又发了一遍，被认成了“听歌”"""
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    srv.stream_type = "Buffered"
    t = "自嗨锅破产、拉面说清店，网红速食怎么就活不长"
    srv.handle_metadata("core", "minm", t.encode())
    srv.handle_metadata("core", "asar", "某UP主".encode())
    srv.handle_metadata("core", "asal", t.encode())
    assert srv.source_label().startswith("看视频 · "), srv.source_label()
    srv2 = sp.ShairportAirPlayServer("127.0.0.1", "T")
    t2 = "被中国反超？美国为何丧失汽车霸权"
    srv2.handle_metadata("core", "minm", t2.encode())
    srv2.handle_metadata("core", "asal", t2.encode())
    assert srv2.source_label().startswith("看视频"), srv2.source_label()


def test_single_album_same_as_short_title_still_song():
    """单曲专辑名和歌名一样（短、没有视频那种标点）照样是听歌；专辑名不一样当然是听歌"""
    for title, album in (("几乎", "几乎"), ("一直都在", "一直都在"), ("晴天", "叶惠美"),
                         ("被中国反超？美国为何丧失汽车霸权", "某专辑")):
        srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
        srv.handle_metadata("core", "minm", title.encode())
        srv.handle_metadata("core", "asar", "歌手".encode())
        srv.handle_metadata("core", "asal", album.encode())
        assert srv.source_label().startswith("听歌 · "), (title, srv.source_label())
