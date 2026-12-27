"""运行监控：采样、事件、存取、网页接口"""
import asyncio
import json
import logging
import os
import re
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair import monitor as mon  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


def _proc(shairports=(), self_kb=40 * 1024):
    """假 /proc：shairports = [(pid, rss_kb, swap_kb)]，外加一个别的进程和 self"""
    d = tempfile.mkdtemp()

    def add(name, pid, rss, swap):
        os.makedirs(os.path.join(d, str(pid)))
        with open(os.path.join(d, str(pid), "comm"), "w") as f:
            f.write(name + "\n")
        with open(os.path.join(d, str(pid), "status"), "w") as f:
            f.write(f"Name:\t{name}\nVmRSS:\t {rss} kB\nVmSwap:\t {swap} kB\n")
    for pid, rss, swap in shairports:
        add("shairport-sync", pid, rss, swap)
    add("python", 1, 50 * 1024, 0)
    os.makedirs(os.path.join(d, "self"))
    with open(os.path.join(d, "self", "status"), "w") as f:
        f.write(f"VmRSS:\t {self_kb} kB\nVmSwap:\t 0 kB\n")
    return d


def _cg(cur_mb=60, max_mb=256, kills=0, cpu_usec=None):
    d = tempfile.mkdtemp()
    if cpu_usec is not None:
        with open(os.path.join(d, "cpu.stat"), "w") as f:
            f.write(f"usage_usec {cpu_usec}\nuser_usec 1\nsystem_usec 1\n")
    with open(os.path.join(d, "memory.current"), "w") as f:
        f.write(str(cur_mb * 1048576))
    with open(os.path.join(d, "memory.max"), "w") as f:
        f.write(str(max_mb * 1048576) if max_mb else "max")
    with open(os.path.join(d, "memory.events"), "w") as f:
        f.write(f"low 0\nhigh 0\nmax 3\noom 1\noom_kill {kills}\n")
    return d


def _mon(**kw):
    return mon.Monitor(tempfile.mkdtemp(), **kw)


def test_shairport_mem_sums_rss_and_swap():
    d = _proc([(27, 36 * 1024, 35 * 1024)])
    assert mon.shairport_mem(d) == (71.0, 27)
    assert mon.shairport_mem(_proc()) == (None, None)


def test_cgroup_mem():
    assert mon.cgroup_mem(_cg(82, 256, 2)) == (82.0, 256.0, 2)
    used, limit, _ = mon.cgroup_mem(_cg(82, 0))
    assert used == 82.0 and limit is None          # 没设上限是 "max"
    assert mon.cgroup_mem(tempfile.mkdtemp()) == (None, None, None)


def test_sample_records_and_oom_event():
    cg = _cg(60, 256, 1)
    m = _mon(proc_root=_proc([(27, 20 * 1024, 0)]), cg_root=cg, playing=lambda: True)
    m._last_kills = 1
    m.sample(1000.0)
    assert m.samples[-1] == [1000.0, 20.0, 40.0, 60.0, 1, 27, None, None, None]
    assert m.limit_mb == 256.0
    with open(os.path.join(cg, "memory.events"), "w") as f:
        f.write("oom_kill 2\n")
    m.sample(1060.0)
    assert [e[1] for e in m.events] == ["oom"], m.events


def test_play_start_between_samples_counts_as_playing():
    """一分钟里放过一下就算这一分钟在放，不然短的播放画不出来"""
    m = _mon(proc_root=_proc(), cg_root=_cg(), playing=lambda: False)
    m.on_log(logging.INFO, "AirPlay 2: 开始播放 (pbeg) → 小爱音箱Play", 999.0)
    m.sample(1000.0)
    m.sample(1060.0)
    assert [s[4] for s in m.samples] == [1, 0]


def test_on_log_kinds():
    m = _mon()
    cases = {
        "AirPlay 2: shairport 占了 86M 内存（它自己只涨不落），趁没在放重启一下": "mem_restart",
        "shairport-sync 退出 (code=-9)，2s 后重启": "crash",
        "音频流: 音箱卡了一下，扔掉积压的 800ms": "stutter",
        "音频流: 断档补了约 989ms 静音，扣回 0ms": "stutter",
        "AirPlay 2: shairport 在出静音（3s），172KB/s": "silence",
        "音频流: 积压 0.5s，加快 1% 慢慢追（不扔声音）": "catchup",
        "AirPlay 2: 停止播放 (pend) → 小爱音箱Play": "play_stop",
        "AirPlay 2: 局域网里搜不到「小爱音箱Play」，重启 shairport 重新广播": "mdns",
        "AirPlay 2: nqptp 不在了（对时用，没有它 iPhone 连不上），重新拉起": "nqptp",
        "play_url 失败: Error https://api2.mina.mi.com/remote/ubus: {'code': 101}": "cloud_fail",
        "重新登录后 set_volume 仍然失败: x": "cloud_fail",
        "AirPlay 音频在 小爱音箱Play 播放失败（重试 3 次）": "cloud_fail",
    }
    for msg, kind in cases.items():
        m.on_log(logging.INFO, msg, time.time())
        assert m.events[-1][1] == kind, (msg, m.events[-1])
    n = len(m.events)
    m.on_log(logging.INFO, "随便一句", time.time())
    assert len(m.events) == n
    m.on_log(logging.ERROR, "AirPlay 2: 启动 shairport-sync 失败（稍后再试）: x", time.time())
    assert m.events[-1][1] == "error"


def test_event_rules_match_real_log_lines():
    """日志措辞改了、监控没跟着改，就会悄悄收不到事件：每条规则都要能对上代码里真有的日志"""
    src = ""
    for dp, _, fs in os.walk(os.path.join(ROOT, "miair")):
        for fn in fs:
            if fn.endswith(".py") and fn != "monitor.py":
                with open(os.path.join(dp, fn), encoding="utf-8") as f:
                    src += f.read()
    # f-string 里的 {变量} 换成 0，当作真打出来的一行
    lines = [re.sub(r"\{[^}]*\}", "0", x) for x in re.findall(r'log\.(?:info|warning|error)\(f?"([^"]+)"', src)]
    for kind, pat in mon.EVENT_RULES:
        assert any(pat.search(s) for s in lines), f"{kind}: 代码里找不到对应的日志 {pat.pattern}"


def test_save_load_and_trim():
    d = tempfile.mkdtemp()
    m = mon.Monitor(d, proc_root=_proc(), cg_root=_cg())
    now = time.time()
    m.samples = [[now - mon.KEEP_SEC - 100, 1, 1, 1, 0, 1, 1, 1, None], [now - 60, 2, 2, 2, 1, 1, 1, 1, 0.5]]
    m.events = [[now - 30, "crash", "x"]]
    m.save()
    m2 = mon.Monitor(d)
    assert len(m2.samples) == 1 and m2.samples[0][1:] == [2, 2, 2, 1, 1, 1, 1, 0.5]
    assert m2.events and m2.events[0][1] == "crash"
    # 坏文件不崩
    with open(os.path.join(d, mon.FILE_NAME), "w") as f:
        f.write("{坏")
    assert mon.Monitor(d).samples == []


def test_events_capped():
    m = _mon()
    for i in range(mon.MAX_EVENTS + 50):
        m.add_event("error", str(i), time.time())
    assert len(m.events) == mon.MAX_EVENTS and m.events[-1][2] == str(mon.MAX_EVENTS + 49)


def test_report_growth_only_same_process_while_playing():
    m = _mon()
    now = time.time()
    t = now - 3600
    # 放 20 分钟涨 20M；中间换了进程（重启）那一下不算；没在放的不算
    s = []
    for i in range(21):
        s.append([t + i * 60, 10 + i, 40, 60, 1, 27, 2.0 + i % 2, 10.0, 0.4])
    s.append([t + 21 * 60, 9, 40, 60, 1, 99, 2.0, 10.0, 0.4])            # 重启了：掉回 9M
    for i in range(1, 6):
        s.append([t + (21 + i) * 60, 9 + 50 * i, 40, 60, 0, 99, 1.0, 10.0, None])   # 没在放，涨了也不算
    m.samples = s
    m.events = [[now - 100, "mem_restart", "a"], [now - 90, "stutter", "b"], [now - 99999, "crash", "old"]]
    r = m.report(24, 80)
    assert r["grow_mb_per_hour"] == 60.0, r["grow_mb_per_hour"]
    assert r["play_minutes"] == 20
    assert r["counts"] == {"mem_restart": 1, "stutter": 1}
    assert r["threshold_mb"] == 80 and r["current"]["shairport_mb"] == 259
    assert r["backlog"] == {"avg": 0.4, "max": 0.4}, "积压只算在放的时候"
    assert r["cpu"]["max"] == 3.0 and r["host_cpu"]["avg"] == 10.0
    # 放得太短不给涨速（不准）
    m.samples = s[:5]
    assert m.report(24, 80)["grow_mb_per_hour"] is None


def test_start_stop_hooks_logger_and_saves():
    async def run():
        d = tempfile.mkdtemp()
        m = mon.Monitor(d, proc_root=_proc(), cg_root=_cg())
        logging.getLogger("miair").setLevel(logging.INFO)    # 程序里 _setup_logging 也是这么设的
        await m.start()
        logging.getLogger("miair").info("shairport-sync 退出 (code=-9)，2s 后重启")
        await m.stop()
        kinds = [e[1] for e in m.events]
        assert kinds[:2] == ["start", "crash"], kinds
        with open(os.path.join(d, mon.FILE_NAME), encoding="utf-8") as f:
            assert [e[1] for e in json.load(f)["events"]][:2] == ["start", "crash"]
        n = len(m.events)
        logging.getLogger("miair").info("shairport-sync 退出 (code=1)，2s 后重启")
        assert len(m.events) == n, "停了以后不该再收日志"
    asyncio.run(run())


def test_any_playing():
    from miair.app import MiAir as MiAirApp
    from miair.const import TRANSPORT_STATE_PLAYING

    class Srv:
        def __init__(self, p):
            self.is_playing = p

    class SA:
        def __init__(self, p):
            self.airplay_server = Srv(p)

    class Mgr:
        def __init__(self, *ps):
            self.speaker_airplays = {str(i): SA(p) for i, p in enumerate(ps)}

    class R:
        def __init__(self, st):
            self.transport_state = st
    app = MiAirApp.__new__(MiAirApp)
    app.airplay_manager, app.renderers = None, {}
    assert app.any_playing() is False
    app.airplay_manager = Mgr(False, True)
    assert app.any_playing() is True
    app.airplay_manager = Mgr(False)
    app.renderers = {"u": R(TRANSPORT_STATE_PLAYING)}
    assert app.any_playing() is True


def test_web_page_has_monitor():
    with open(os.path.join(ROOT, "miair/web/static/index.html"), encoding="utf-8") as f:
        html = f.read()
    assert 'id="mon-section"' in html and "/static/monitor.js?v=__ASSET_VER__" in html
    with open(os.path.join(ROOT, "miair/web/api.py"), encoding="utf-8") as f:
        src = f.read()
    assert '"monitor.js"' in src, "monitor.js 改了网页要拿到新版本（算进版本号）"


def test_monitor_api():
    import aiohttp
    from aiohttp import web
    from miair.config import Config
    from miair.web import api

    async def run(d):
        config = Config(conf_path=d)

        class App:
            pass
        app = App()
        app.config = config
        app.monitor = None
        runner = web.AppRunner(api.create_web_app(config, app))
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(base + "/api/monitor") as r:
                    assert r.status == 503
                m = mon.Monitor(d, proc_root=_proc(), cg_root=_cg())
                m.samples = [[time.time() - 30, 20.0, 40.0, 60.0, 1, 27, 1.0, 9.0, 0.3]]
                app.monitor = m
                async with s.get(base + "/api/monitor?hours=999") as r:
                    data = await r.json()
                assert data["hours"] == 72.0, "最多给 3 天"
                assert data["threshold_mb"] == 80 and len(data["samples"]) == 1
                async with s.get(base + "/api/monitor?hours=abc") as r:
                    assert (await r.json())["hours"] == 24.0
        finally:
            await runner.cleanup()
    asyncio.run(run(tempfile.mkdtemp()))


def test_cpu_percent_of_whole_machine():
    """容器 CPU：两次读数之差 / 时间 / 核数；整台：/proc/stat 忙的占总的"""
    proc = _proc()
    with open(os.path.join(proc, "stat"), "w") as f:
        f.write("cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 1 1 1\n")
    cg = _cg(cpu_usec=1_000_000)
    m = _mon(proc_root=proc, cg_root=cg, ncpu=4)
    m.sample(1000.0)
    assert m.samples[-1][mon.F_CPU] is None and m.samples[-1][mon.F_HOST] is None, "第一次没有可比的"
    with open(os.path.join(cg, "cpu.stat"), "w") as f:
        f.write("usage_usec 13000000\n")             # 60 秒用了 12 秒 CPU，4 核 → 5%
    with open(os.path.join(proc, "stat"), "w") as f:
        f.write("cpu  130 0 130 840 100 0 0 0 0 0\n")  # 忙 +60，总 +200 → 30%
    m.sample(1060.0)
    assert m.samples[-1][mon.F_CPU] == 5.0, m.samples[-1]
    assert m.samples[-1][mon.F_HOST] == 30.0, m.samples[-1]


def test_backlog_sampled():
    vals = [0.8, None]
    m = _mon(proc_root=_proc(), cg_root=_cg(), backlog=lambda: vals.pop(0))
    m.sample(1000.0)
    m.sample(1060.0)
    assert [s[mon.F_LAG] for s in m.samples] == [0.8, None]
    m2 = _mon(proc_root=_proc(), cg_root=_cg(), backlog=lambda: 1 / 0)
    m2.sample(1000.0)
    assert m2.samples[-1][mon.F_LAG] is None, "读积压出错不能影响别的"


def test_pcm_queue_peak():
    from miair.airplay.audio_stream import PcmQueue
    q = PcmQueue(1 << 20)
    q.put_pcm(b"\x01" * 1000)
    q.put_pcm(b"\x01" * 1000)
    q.get_nowait()
    assert q.queued_bytes == 1000
    assert q.take_peak() == 2000, "要的是这段时间最多的时候，不是现在"
    assert q.take_peak() == 1000, "读完从现在的积压重新算"


def test_backlog_peak_sec_only_when_streaming():
    from miair.airplay.audio_stream import AudioStreamServer
    srv = AudioStreamServer("127.0.0.1", 0, audio_format="wav")
    srv._audio_queue.put_pcm(b"\x01" * (44100 * 4))
    assert srv.backlog_peak_sec() is None, "没在推流不算"
    srv._audio_queue.put_pcm(b"\x01" * (44100 * 4))
    srv._active = True
    assert srv.backlog_peak_sec() == 2.0


# ---- 网页：几块能收起，收起时标题旁有一句状态；监控收着时不画图 ----
def test_web_sections_foldable():
    import re
    base = os.path.join(os.path.dirname(__file__), '..', 'miair', 'web', 'static')
    html = open(os.path.join(base, 'index.html'), encoding='utf-8').read()
    for key in ('mon', 'vol', 'airplay', 'bark', 'ports'):
        m = re.search(r'<details class="fold" data-fold="%s"[^>]*>\s*<summary>(<span class="fold-dot"[^>]*></span>)?'
                      r'<span class="fold-title">[^<]+</span><span class="fold-hint" id="hint-%s">' % (key, key), html)
        assert m, f'{key} 那块不能收起，或标题旁没有状态'
    assert html.count('<details') == html.count('</details>'), 'details 没配对'
    app = open(os.path.join(base, 'app.js'), encoding='utf-8').read()
    assert "'miair-fold-' + d.dataset.fold" in app and 'localStorage.setItem' in app, '没记住开着还是收着'
    assert 'updateFoldHints();' in app.split('function loadFormData', 1)[1].split('\n    }\n', 1)[0], '读完设置没更新状态'
    mon = open(os.path.join(base, 'monitor.js'), encoding='utf-8').read()
    assert 'if (isOpen()) render();' in mon, '监控收着时还在画图'
    assert "$('mon-fold').addEventListener('toggle'" in mon, '展开监控时没补画'


# ---- 监控展开后不再一大坨：四个数字当标签，一次只显示一张图或事件 ----
def test_web_monitor_tabs():
    base = os.path.join(os.path.dirname(__file__), '..', 'miair', 'web', 'static')
    html = open(os.path.join(base, 'index.html'), encoding='utf-8').read()
    assert 'id="mon-tabs"' in html, '没有标签'
    for t in ('mem', 'cpu', 'lag', 'ev'):
        assert '<div class="mon-pane" data-tab="%s" hidden>' % t in html, f'{t} 没有自己的一页'
    mon = open(os.path.join(base, 'monitor.js'), encoding='utf-8').read()
    assert "p.hidden = p.dataset.tab !== tab" in mon, '没有只显示选中的那页'
    assert "localStorage.setItem('miair-mon-tab', tab)" in mon, '没记住看的哪个标签'
    body = mon.split('    function render() {', 1)[1].split('\n    }\n', 1)[0]
    assert 'for (const c of CHARTS)' not in body, '还在一次画全部图'


# ---- 事件记上当时在放什么（听歌还是看视频），事件列表能点开、能按种类筛 ----
def test_event_records_source():
    d = tempfile.mkdtemp()
    cur = {"s": "看视频"}
    t0 = time.time() - 60
    m = mon.Monitor(d, proc_root=_proc(), cg_root=_cg(), source=lambda: cur["s"])
    m.on_log(logging.INFO, "音箱卡了一下，扔掉积压 1.0s", t0 + 0)
    cur["s"] = ""
    m.on_log(logging.INFO, "AirPlay 2: 停止播放 (pend) → x", t0 + 1)
    assert m.events[0] == [round(t0 + 0, 1), "stutter", "音箱卡了一下，扔掉积压 1.0s", "看视频"], m.events
    assert len(m.events[1]) == 3, "没在放时不该带来源"
    m.on_log(logging.INFO, "AirPlay 2: 在放 听歌 · 晴天 - 周杰伦 → x", t0 + 2)
    assert m.events[-1][1] == "now"
    m.save()
    assert len(mon.Monitor(d).events) == 3, "带来源的事件存了读不回来"
    # 抛错的来源不影响记事件
    m2 = mon.Monitor(d, proc_root=_proc(), cg_root=_cg(), source=lambda: 1 / 0)
    m2.on_log(logging.INFO, "音箱卡了一下", t0 + 3)
    assert m2.events[-1][1] == "stutter"


def test_web_events_clickable():
    base = os.path.join(os.path.dirname(__file__), '..', 'miair', 'web', 'static')
    js = open(os.path.join(base, 'monitor.js'), encoding='utf-8').read()
    assert "$('mon-events').addEventListener('click', toggleEv)" in js, '事件点不开'
    assert "class=\"ev-full\"" in js and "当时在放" in js, '点开没有全文 / 当时在放什么'
    assert "$('mon-chips').addEventListener('click'" in js and 'onlyKind' in js, '小标签点了不能只看这一种'
