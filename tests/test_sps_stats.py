"""shairport 的「统计」输出（2026-12-30 打开）

12-29 19:37～20:49 那次播放断了 22 次音，每次 0.25～1.2 秒，miair 这边 CPU、积压都正常，
是 shairport 那一下没交出声音；详细日志关着（开着一分钟两万多行），判断不了是网络还是对时。
shairport 的 statistics 每 8 秒一行（对时误差、丢包、来晚、补发请求……），量很小：
- 每行带时间存进单独的小文件，以后对着卡顿的时间看；
- 主日志只记不正常的（丢包 / 来晚 / 补发变多、对时误差大、这 8 秒一帧都没收到），不刷屏。
"""
import logging
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import miair.airplay.shairport as sp  # noqa: E402

# shairport 5.9 player.c statistics_item 的表头原文（缓冲模式 / 实时模式，log_verbosity = 0）
BUF_HEAD = "Av Sync Error (ms) | Net Sync PPM | All Sync PPM | Output FPS (r) | Output FPS (c)"
RT_HEAD = ("Av Sync Error (ms) | All Sync PPM | Av Sync Window (ms) | Missing | Resend Reqs | "
           "Output FPS (r) | Output FPS (c)")


class _FakeProc:
    def __init__(self, data: bytes):
        import io as _io
        self.stderr = _io.BytesIO(data)


def _svc():
    s = sp.ShairportAirPlayServer.__new__(sp.ShairportAirPlayServer)
    s._verbosity = 0
    return s


def _run(lines: list[str], path: str) -> list[str]:
    seen = []
    h = logging.Handler()
    h.emit = lambda r: seen.append(r.getMessage())
    sp.log.addHandler(h)
    old = sp.STATS_LOG_PATH
    sp.STATS_LOG_PATH = path
    try:
        data = "".join(x + "\n" for x in lines).encode()
        _svc()._stderr_loop(_FakeProc(data))
    finally:
        sp.STATS_LOG_PATH = old
        sp.log.removeHandler(h)
    return seen


def test_config_turns_statistics_on():
    conf = sp.build_config(name="x", device_id="AA:BB:CC:DD:EE:FF", port=5010,
                           udp_port_base=5012, metadata_pipe="/tmp/m",
                           latency_offset=0.0, statistics=True)
    diag = conf[conf.index("diagnostics = {"):]
    assert 'statistics = "yes";' in diag, conf
    off = sp.build_config(name="x", device_id="AA:BB:CC:DD:EE:FF", port=5010,
                          udp_port_base=5012, metadata_pipe="/tmp/m",
                          latency_offset=0.0, statistics=False)
    assert "statistics" not in off


def test_statistics_on_by_default_can_turn_off():
    old = os.environ.pop("MIAIR_SHAIRPORT_STATS", None)
    try:
        assert sp.stats_enabled() is True
        for v in ("0", "no", "off", "false"):
            os.environ["MIAIR_SHAIRPORT_STATS"] = v
            assert sp.stats_enabled() is False, v
        os.environ["MIAIR_SHAIRPORT_STATS"] = "1"
        assert sp.stats_enabled() is True
    finally:
        os.environ.pop("MIAIR_SHAIRPORT_STATS", None)
        if old is not None:
            os.environ["MIAIR_SHAIRPORT_STATS"] = old


def test_normal_rows_go_to_file_not_main_log():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "stats.log")
        seen = _run([
            BUF_HEAD,
            "             -0.53          0.0          0.0       44100.03       44099.98",
            "              1.20          0.0          0.0       44100.02       44100.01",
            "warning: something else",
        ], path)
        text = open(path, encoding="utf-8").read()
    # 表头和两行数字都进了文件，每行带时间
    assert BUF_HEAD in text and "-0.53" in text and "1.20" in text, text
    assert all(ln[:4].isdigit() for ln in text.splitlines()), text
    # 正常的统计不进主日志；别的 shairport 输出照旧进
    assert seen == ["[shairport] warning: something else"], seen


def test_abnormal_rows_logged_in_plain_words():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "stats.log")
        seen = _run([
            RT_HEAD,
            "              0.31          0.0          8.00          0           0       44100.0       44100.0",
            "              0.40          0.0          8.00          3           5       44100.0       44100.0",
            "             35.20          0.0          8.00          3           5       44100.0       44100.0",
            "No frames received in the last sampling interval.",
        ], path)
    msgs = [m for m in seen if m.startswith("shairport 统计")]
    assert len(msgs) == 3, seen
    assert "丢包 +3" in msgs[0] and "补发请求 +5" in msgs[0], msgs
    assert "对时误差 35.2ms" in msgs[1] and "丢包" not in msgs[1], msgs
    assert "一帧也没收到" in msgs[2], msgs
    assert not [m for m in seen if m.startswith("[shairport]")], seen


def test_new_header_resets_counters():
    """每次开始播放 shairport 会重新打表头、计数从 0 算；不能拿上一次的数去比"""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "stats.log")
        seen = _run([
            RT_HEAD,
            "              0.31          0.0          8.00          9           9       44100.0       44100.0",
            RT_HEAD,
            "              0.31          0.0          8.00          0           0       44100.0       44100.0",
        ], path)
    msgs = [m for m in seen if m.startswith("shairport 统计")]
    # 第一行 9 是这次播放开头就有的，记一次；换了新的一次播放、从 0 开始不算异常
    assert len(msgs) == 1 and "丢包 +9" in msgs[0], seen


def test_stats_file_capped():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "stats.log")
        old = sp.STATS_LOG_MAX_BYTES
        sp.STATS_LOG_MAX_BYTES = 2000
        try:
            rows = [BUF_HEAD] + ["             -0.53          0.0          0.0       44100.03       44099.98"] * 200
            _run(rows, path)
        finally:
            sp.STATS_LOG_MAX_BYTES = old
        assert os.path.getsize(path) <= 2000
        assert os.path.getsize(path + ".1") <= 2000   # 旧的留一份


def test_unwritable_stats_file_does_not_break_reading():
    seen = _run([BUF_HEAD, "  -0.5  0.0  0.0  44100.0  44100.0", "warning: x"],
                os.path.join(tempfile.gettempdir(), "no-such-dir-miair", "stats.log"))
    assert "[shairport] warning: x" in seen, seen


# ---- 12-30 20:40 实测：日志级别 0 时缓冲模式的统计行是空的 ----
# stdout 输出拿不到声卡延迟，shairport 5.9 用 ap2_buffered_nodelay 这套列（player.c 3378）：
# 级别 0 一列都不打，级别 1 才有 Min Buffer Size。级别 1 时每行前面带 "文件:行号"
# （debug.c generate_preliminary_string：时间前缀关掉后是 ' "player.c:4266" ' + 正文）。
def _p(src, msg):
    return f' "{src}" {msg}'


def test_statistics_needs_log_level_1_without_time_prefix():
    conf = sp.build_config(name="x", device_id="AA:BB:CC:DD:EE:FF", port=5010,
                           udp_port_base=5012, metadata_pipe="/tmp/m",
                           latency_offset=0.0, verbosity=0, statistics=True)
    diag = conf[conf.index("diagnostics = {"):]
    assert "log_verbosity = 1;" in diag, diag
    assert 'log_show_time_since_startup = "no";' in diag, diag
    assert 'log_show_time_since_last_message = "no";' in diag, diag
    assert 'log_show_file_and_line = "yes";' in diag, diag
    off = sp.build_config(name="x", device_id="AA:BB:CC:DD:EE:FF", port=5010,
                          udp_port_base=5012, metadata_pipe="/tmp/m",
                          latency_offset=0.0, verbosity=0, statistics=False)
    assert "log_verbosity = 0;" in off, off
    # 手动调成 2 排查时不被统计压低
    hi = sp.build_config(name="x", device_id="AA:BB:CC:DD:EE:FF", port=5010,
                         udp_port_base=5012, metadata_pipe="/tmp/m",
                         latency_offset=0.0, verbosity=2, statistics=True)
    assert "log_verbosity = 2;" in hi, hi


# 12-30 23:23 实测：B 站放了 10 分 43 秒一次断档都没有，Min Buffer Size 却一直是 0～50 字节，
# 缓冲模式手机本来就是现送现放，见底不代表有问题，只进统计文件，不进主日志。
def test_level1_buffered_rows_parsed_low_buffer_not_in_main_log():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "stats.log")
        seen = _run([
            _p("player.c:4266", "Min Buffer Size"),
            _p("player.c:4266", "          512k"),
            _p("player.c:4266", "          3200"),
            _p("player.c:4266", "      4194303k"),   # 这 8 秒没读过数据（-1 按无符号打）
        ], path)
        text = open(path, encoding="utf-8").read()
    assert "Min Buffer Size" in text and "512k" in text and "3200" in text, text
    msgs = [m for m in seen if m.startswith("shairport 统计")]
    assert not msgs, seen
    assert not [m for m in seen if m.startswith("[shairport]")], seen


def test_level1_debug_lines_go_to_stats_file_main_log_keeps_informs():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "stats.log")
        seen = _run([
            _p("rtsp.c:2444", "Connection 1: SETRATEANCHOR something debug"),
            _p("player.c:4327", 'Connection 1: AirPlay 2 Buffered playback. Source: "x". '
                                "Input format: AAC/48000/F24/2. Output format: 44100/S16_LE/2."),
            _p("player.c:2200", "Connection 1: Playback stopped. Total playing time 00:01:00."),
            _p("rtsp.c:100", "*warning: something odd"),
        ], path)
        text = open(path, encoding="utf-8").read()
    assert "[rtsp.c:2444] Connection 1: SETRATEANCHOR" in text, text
    assert seen == [
        '[shairport] Connection 1: AirPlay 2 Buffered playback. Source: "x". '
        "Input format: AAC/48000/F24/2. Output format: 44100/S16_LE/2.",
        "[shairport] Connection 1: Playback stopped. Total playing time 00:01:00.",
        "[shairport] warning: something odd",
    ], seen


def test_level1_debug_lines_rate_limited():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "stats.log")
        _run([_p("rtsp.c:1", f"debug line {i}") for i in range(sp.STATS_EXTRA_PER_MIN + 50)], path)
        lines = open(path, encoding="utf-8").read().splitlines()
    assert len(lines) == sp.STATS_EXTRA_PER_MIN + 1, len(lines)
    assert "后面的不记了" in lines[-1], lines[-1]


def test_startup_lines_with_time_prefix_not_in_main_log():
    """配置里关时间前缀的那一项，shairport 启动时读到之前的几十行还带着时间（12-30 21:36 实测 59 行）"""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "stats.log")
        seen = _run([
            '         0.000014542 "shairport.c:3564" metadata socket address is "(null)" port 0.',
            '         0.017402280 "metadata/pipe.c:145" metadata pipe name is "/tmp/x.meta".',
            '         1.000000000          0.000014542 "shairport.c:1" both times shown',
        ], path)
        text = open(path, encoding="utf-8").read()
    assert not seen, seen
    assert "[shairport.c:3564] metadata socket" in text and "[metadata/pipe.c:145]" in text, text
    assert "both times shown" in text, text


if __name__ == "__main__":
    fails = 0
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for n, f in tests:
        try:
            f()
            print("ok", n)
        except Exception as e:  # noqa: BLE001
            fails += 1
            print("FAIL", n, repr(e)[:300])
    print(f"通过 {len(tests) - fails}，失败 {fails}")
    sys.exit(1 if fails else 0)
