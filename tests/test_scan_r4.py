"""第 4 轮扫代码：网页后台、网页脚本、Bark 通知。"""
import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair import notify as nt  # noqa: E402

APP_JS = os.path.join(os.path.dirname(__file__), "..", "miair", "web", "static", "app.js")


async def _serve(conf_dir, **cfg):
    from aiohttp import web
    from miair.config import Config
    from miair.web import api

    class App:
        dlna_running = False
        renderers = {}

    config = Config(conf_path=conf_dir, cookie="")
    for k, v in cfg.items():
        setattr(config, k, v)
    runner = web.AppRunner(api.create_web_app(config, App()))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}", config


def _with_server(fn, **cfg):
    import aiohttp
    from miair.web import api

    async def run(d):
        old = api._restart_process
        api._restart_process = lambda: None
        runner, base, config = await _serve(d, **cfg)
        try:
            async with aiohttp.ClientSession() as s:
                return await fn(s, base, config)
        finally:
            api._restart_process = old
            await runner.cleanup()

    with tempfile.TemporaryDirectory() as d:
        return asyncio.run(run(d))


def test_unselected_long_name_does_not_block_save():
    """账号里没选的音箱名字是小米云给的、可能很长：以前一起检查，一台超过 20 个字就怎么都保存不了"""
    async def go(s, base, config):
        body = {"mi_did": "1", "speakers": {
            "1": {"dlna_name": "书房", "compatibility_mode": None},
            "2": {"dlna_name": "Xiaomi Smart Speaker Living Room North", "compatibility_mode": None}}}
        async with s.post(base + "/api/setting", json=body) as r:
            assert r.status == 200, await r.text()
        assert config.get_speaker("1").dlna_name == "书房"
        assert "2" not in config.speakers, "没选的音箱不该建记录"
    _with_server(go)


def test_unselected_stored_speaker_with_cloud_name_not_checked():
    """以前选过、没自己起名的音箱（存的名字是空的，网页显示小米云的长名字）：取消选中它也要能保存"""
    async def go(s, base, config):
        sp2 = config.get_speaker("2")
        sp2.name = "Xiaomi Smart Speaker Living Room North"
        sp2.dlna_name = ""
        body = {"mi_did": "1", "speakers": {
            "1": {"dlna_name": "书房", "compatibility_mode": None},
            "2": {"dlna_name": sp2.get_dlna_name(), "compatibility_mode": None}}}
        async with s.post(base + "/api/setting", json=body) as r:
            assert r.status == 200, await r.text()
    _with_server(go)


def test_masked_key_from_other_tab_not_rejected():
    """另一个标签页刚改了 Key，这页还显示旧 Key 的打码值：保存别的设置不该被拒"""
    async def go(s, base, config):
        async with s.post(base + "/api/setting", json={"bark_key": "********1234"}) as r:
            assert r.status == 200, await r.text()
        assert config.bark_key == "NEWKEY5678"
    _with_server(go, bark_key="NEWKEY5678")


def test_bad_speakers_format_changes_nothing():
    """speakers 里有不是对象的：以前端口这些先改进内存再 500，下次保存一起写进去"""
    async def go(s, base, config):
        body = {"dlna_port": 8210, "mi_did": "1", "speakers": {"1": None}}
        async with s.post(base + "/api/setting", json=body) as r:
            assert r.status == 400, (r.status, await r.text())
        assert config.dlna_port == 8200, config.dlna_port
        async with s.post(base + "/api/setting", data="{not json",
                          headers={"Content-Type": "application/json"}) as r:
            assert r.status == 400, (r.status, await r.text())
    _with_server(go)


def test_masked_bark_key_with_paste_rejected():
    """在打码的 Key 后面接着粘贴：以前当成没改，悄悄用旧 Key，网页还说已保存"""
    async def go(s, base, config):
        async with s.post(base + "/api/setting", json={"bark_key": "********1234NEWKEY"}) as r:
            assert r.status == 400, (r.status, await r.text())
        assert config.bark_key == "OLDKEY001234"
        async with s.post(base + "/api/setting", json={"bark_key": "********1234"}) as r:
            assert r.status == 200, await r.text()
        assert config.bark_key == "OLDKEY001234"
        async with s.post(base + "/api/setting", json={"bark_key": "NEWKEY5678"}) as r:
            assert r.status == 200, await r.text()
        assert config.bark_key == "NEWKEY5678"
    _with_server(go, bark_key="OLDKEY001234")


def test_update_does_not_block_loop():
    """一键更新：以前下载、解压都在主循环里，下载那阵 AirPlay、DLNA 全停"""
    import urllib.request
    from miair.web import api

    def slow(*a, **k):
        time.sleep(1.0)
        raise OSError("连不上")

    async def go(s, base, config):
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.05)
                ticks += 1
        t = asyncio.ensure_future(ticker())
        async with s.post(base + "/api/update") as r:
            txt = await r.text()
            assert r.status == 500 and "连不上" in json.loads(txt)["error"], (r.status, txt[:200])
        t.cancel()
        return ticks

    olds = (urllib.request.urlretrieve, urllib.request.urlopen, api._is_docker, api._get_app_dir)
    with tempfile.TemporaryDirectory() as app_dir:
        urllib.request.urlretrieve = slow
        urllib.request.urlopen = slow
        api._is_docker = lambda: False
        api._get_app_dir = lambda: app_dir
        try:
            ticks = _with_server(go)
        finally:
            (urllib.request.urlretrieve, urllib.request.urlopen, api._is_docker, api._get_app_dir) = olds
    assert ticks >= 10, f"下载那一秒里主循环只走了 {ticks} 下"


def test_update_rejects_path_escape():
    """源码包里的 ../ 路径不能写到程序目录外面"""
    import urllib.request
    from miair.web import api
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in (("MiAir-main/ok.txt", b"ok"), ("MiAir-main/../evil.txt", b"x")):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
    raw = buf.getvalue()
    old = urllib.request.urlopen
    urllib.request.urlopen = lambda *a, **k: io.BytesIO(raw)
    try:
        with tempfile.TemporaryDirectory() as root:
            app_dir = os.path.join(root, "app")
            os.makedirs(app_dir)
            err = None
            try:
                api._download_and_extract("http://192.0.2.1/x.tar.gz", app_dir)
            except ValueError as e:
                err = e
            assert err is not None, "路径跑出程序目录没拦"
            assert not os.path.exists(os.path.join(root, "evil.txt"))
    finally:
        urllib.request.urlopen = old


def test_bark_failure_does_not_burn_cooldown():
    """Bark 那一下没发出去：以前也占 30 分钟冷却，这期间再出事也不推"""
    class Cfg:
        bark_enabled = True
        bark_server = "https://bark.example"
        bark_key = "KEY123"
    tries = []
    done = threading.Event()

    def sender(server, key, title, body):
        tries.append(title)
        if len(tries) == 1:
            done.set()
            return False, "超时"
        done.set()
        return True, "ok"
    n = nt.Notifier(Cfg(), sender=sender)
    n.on_event("crash", "shairport-sync 退出", t=1000.0)
    assert done.wait(3)
    end = time.time() + 2
    while time.time() < end and n._last_sent.get("crash") is not None:
        time.sleep(0.02)
    done.clear()
    n.on_event("crash", "shairport-sync 又退出", t=1100.0)
    done.wait(3)
    end = time.time() + 2
    while len(tries) < 2 and time.time() < end:
        time.sleep(0.02)
    assert len(tries) == 2, f"第一次没发成，第二次也被冷却挡了: {tries}"


_JS = r"""
const fs = require('fs'), vm = require('vm');
const els = {};
function el(id) {
  if (!els[id]) els[id] = { id, value: '', checked: false, innerHTML: '', textContent: '', hidden: false, className: '',
    style: {}, dataset: {}, classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
    querySelector(){ return null; }, querySelectorAll(){ return []; }, addEventListener(){} };
  return els[id];
}
let pending = [];
const fakeFetch = (url) => new Promise(res => pending.push({ url, res }));
const ctx = { console, setTimeout: () => 0, setInterval: () => 0, URL,
  fetch: fakeFetch,
  document: { addEventListener(){}, getElementById: (id) => id === 'btn-qr-start' && !els['qr-box-has-btn'] ? null : el(id),
              querySelectorAll: () => [], querySelector: () => null },
  window: { fetch: fakeFetch }, location: { pathname: '/' } };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
const r = {};
// 扫码窗口：二维码显示着时关掉
el('qr-box').innerHTML = '<img src="data:qr">';
el('qr-status').textContent = '请用米家扫码';
vm.runInContext('_qrSid = "abc"; closeAccountModal()', ctx);
r.qrBox = el('qr-box').innerHTML;
r.qrStatus = el('qr-status').textContent;
// 设置：慢的旧请求比新的晚回来
const loads = [];
for (const k of ['renderWebLogin', 'updateStatusBar', 'renderAccountState', 'refreshSaveButtons', 'fetchRenderers'])
  ctx[k] = () => {};
ctx.loadFormData = (d) => loads.push(d.tag);
(async () => {
  vm.runInContext('initialLoaded = false', ctx);
  const slow = ctx.fetchSetting(true);
  const fast = ctx.fetchSetting(false);
  pending[1].res({ status: 200, json: async () => ({ tag: 'new' }) });
  await fast;
  vm.runInContext('initialLoaded = false', ctx);
  pending[0].res({ status: 200, json: async () => ({ tag: 'old' }) });
  await slow;
  r.loads = loads;
  // 带设备列表的那次被后发的（不带列表）盖掉：列表照样要画
  const drawn = [];
  ctx.renderDeviceList = (list) => drawn.push(list.length);
  ctx.selectionDirty = () => false;
  pending = [];
  const withList = ctx.fetchSetting(true);
  const plain = ctx.fetchSetting(false);
  pending[1].res({ status: 200, json: async () => ({ tag: 'plain' }) });
  await plain;
  pending[0].res({ status: 200, json: async () => ({ tag: 'list', device_list: [{ miotDID: '1' }, { miotDID: '2' }] }) });
  await withList;
  r.drawn = drawn;
  console.log(JSON.stringify(r));
})();
"""


def _node():
    node = shutil.which("node")
    if not node:
        print("（没有 node，跳过）")
        return None
    with tempfile.TemporaryDirectory() as d:
        h = os.path.join(d, "h.js")
        with open(h, "w", encoding="utf-8") as f:
            f.write(_JS)
        p = subprocess.run([node, h, APP_JS], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr[-1500:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_web_qr_reset_on_close_and_stale_setting_ignored():
    """关扫码窗口收起二维码（以前留着，再打开扫了也没人问结果）；
    刷新设置只认最新一次（以前慢的旧请求晚回来，把表单改回保存前的值）"""
    r = _node()
    if r is None:
        return
    assert "btn-qr-start" in r["qrBox"], r["qrBox"]
    assert "扫一扫" in r["qrStatus"], r["qrStatus"]
    assert r["loads"] == ["new"], r["loads"]
    assert r["drawn"] == [2], f"被盖掉的那次带着设备列表，没画: {r['drawn']}"



# ---- shairport / 退出 ----

def _sps(**kw):
    from miair.airplay import shairport as sp
    s = sp.ShairportAirPlayServer("127.0.0.1", "小爱音箱Play", port=kw.pop("port", 0), conf_dir=tempfile.gettempdir())
    s._running = True
    s.rtsp_port = 5010
    for k, v in kw.items():
        setattr(s, k, v)
    return sp, s


def test_mdns_check_leaves_connected_phone_alone():
    """手机暂停中（会话已结束但还连着）：查不到广播也别重启 shairport，不然手机回来按继续没声"""
    sp, s = _sps()
    calls = []
    s.mdns_visible = lambda: False
    s._kill = lambda: calls.append("kill")
    s._spawn_safe = lambda: calls.append("spawn")
    s.restart_avahi = lambda: calls.append("avahi") or True
    s._sleep = lambda sec: True
    old = sp.tcp_established_on
    sp.tcp_established_on = lambda port, root="/proc": True
    try:
        s._mdns_check_once()
    finally:
        sp.tcp_established_on = old
    assert calls == [], calls


def test_respawn_rechecks_after_phone_started():
    """查广播那几秒里手机开始放了：拿到锁再看一次，不重启（以前照杀，刚开始的播放被掐断）"""
    sp, s = _sps()
    calls = []
    s._kill = lambda: calls.append("kill")
    s._spawn_safe = lambda: calls.append("spawn")
    s._playing = True
    old = sp.tcp_established_on
    sp.tcp_established_on = lambda port, root="/proc": False
    try:
        s._respawn()
    finally:
        sp.tcp_established_on = old
    assert calls == [], calls


def test_watchdog_ignores_gap_while_other_thread_respawns():
    """广播检查在别的线程里重启：看守线程正好看到“旧的杀了、新的还没起”，以前当成意外退出"""
    sp, s = _sps()
    s._proc = None
    s._idle_check = s._nqptp_check = s._mem_check = lambda now: None
    s._end_session = lambda why: None
    s._spawned_at = time.time()
    holding = threading.Event()
    release = threading.Event()

    def holder():
        with s._proc_lock:
            holding.set()
            release.wait(3)
    threading.Thread(target=holder, daemon=True).start()
    holding.wait(2)
    n = {"i": 0}
    real_sleep = time.sleep

    def fake_sleep(sec):
        n["i"] += 1
        if n["i"] >= 3:
            s._running = False
        real_sleep(0.01)
    old = sp.time.sleep
    sp.time.sleep = fake_sleep
    try:
        s._watch_loop()
    finally:
        sp.time.sleep = old
        release.set()
    assert s._restart_count == 0, "把别的线程重启的空当当成了意外退出"


def test_same_name_speakers_use_separate_files():
    """两台同名音箱：以前元数据管道、配置文件按名字分，两台写同一个"""
    _, a = _sps(port=5010)
    _, b = _sps(port=5020)
    assert a._meta_pipe != b._meta_pipe
    assert a._conf_path() != b._conf_path()


def test_app_stop_tells_speakers_to_stop_first():
    """docker stop / 部署时：先叫正在放的音箱停再关流（以前直接关，小爱报“播放失败”）"""
    from miair.app import MiAir
    from miair.config import Config
    order = []

    class Ctl:
        async def stop(self, **kw):
            order.append("speaker_stop")
            return True

    class SA:
        _airplay_active = True
        controller = Ctl()

    class Mgr:
        speaker_airplays = {"1": SA()}

        async def stop(self):
            order.append("airplay_stop")

    class Auth:
        async def close(self):
            pass

    async def run(d):
        config = Config(conf_path=d, cookie="userId=1; passToken=x")
        app = MiAir.__new__(MiAir)
        MiAir.__init__(app, config)
        app.airplay_manager = Mgr()
        app.auth = Auth()

        async def dlna_stop():
            order.append("dlna_stop")
        app._stop_dlna_services = dlna_stop
        await app.stop()
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))
    assert order and order[0] == "speaker_stop", order


def test_qq_lyric_mode_counted_as_music_and_not_flooding():
    """QQ 音乐开着歌词：每唱一句把这句当歌名发一次，流类型是实时。
    .10 2026-12-28 18:51：被认成“看视频”，每 4 秒记一条“在放”，监控 98 条事件 60 条是歌词"""
    import logging
    sp, s = _sps()
    s.stream_type = "Realtime"
    s._playing = True
    lines = []
    h = logging.Handler()
    h.emit = lambda r: lines.append(r.getMessage())
    sp.log.addHandler(h)
    clock = {"t": 1000.0}
    old = sp.time.time
    sp.time.time = lambda: clock["t"]
    try:
        def meta(code, v):
            s.handle_metadata("core", code, v.encode())
        meta("asar", "晒焦的一双耳朵 — 杨丞琳")
        for i, line in enumerate(["快打烊的酒馆", "没有酒量的两个傻瓜", "结果还是在巷口",
                                  "无云的天空", "选择在旅程", "那是太随和的气候"]):
            clock["t"] += 4
            meta("minm", line)
        label = s.source_label()
        clock["t"] += 4
        meta("asar", "暧昧 — 杨丞琳")          # 下一首
        clock["t"] += 1
        meta("minm", "从你的眼神")
    finally:
        sp.time.time = old
        sp.log.removeHandler(h)
    now_lines = [x for x in lines if "在放" in x]
    assert label.startswith("听歌"), label
    assert "晒焦的一双耳朵" in label and "快打烊" not in label, label
    assert len(now_lines) <= 4, now_lines
    assert any("暧昧" in x for x in now_lines), now_lines


def test_normal_song_changes_still_logged():
    """平常换歌（隔几分钟、同一个歌手）照样每首记一条；B 站这类实时的照样算看视频"""
    import logging
    sp, s = _sps()
    s.stream_type = "Realtime"
    s._playing = True
    lines = []
    h = logging.Handler()
    h.emit = lambda r: lines.append(r.getMessage())
    sp.log.addHandler(h)
    clock = {"t": 1000.0}
    old = sp.time.time
    sp.time.time = lambda: clock["t"]
    try:
        s.handle_metadata("core", "asar", "某 UP 主".encode())
        for title in ("视频一", "视频二", "视频三"):
            clock["t"] += 200
            s.handle_metadata("core", "minm", title.encode())
    finally:
        sp.time.time = old
        sp.log.removeHandler(h)
    assert len([x for x in lines if "在放" in x]) == 3, lines
    assert s.source_label().startswith("看视频"), s.source_label()


def test_qq_lyric_mode_real_sequence_1954():
    """.10 2026-12-28 19:54 原样：先发歌名，再发作词作曲行，歌手栏在「韦礼安」和「一直都在 — 韦礼安」之间来回换。
    以前前十几秒都是“看视频”，认出来以后歌手栏每换一次又记一条"""
    import logging
    sp, s = _sps()
    s.stream_type = "Realtime"
    s._playing = True
    lines = []
    h = logging.Handler()
    h.emit = lambda r: lines.append(r.getMessage())
    sp.log.addHandler(h)
    clock = {"t": 1000.0}
    old = sp.time.time
    sp.time.time = lambda: clock["t"]
    seq = [(0, "minm", "一直都在"), (8, "asar", "韦礼安"), (0, "minm", "韦礼安"),
           (1, "asar", "一直都在 — 韦礼安"), (0, "minm", "词：林孝谦"),
           (3, "minm", "曲：JerryC/WeiBird 韦礼安")]
    for k in range(10):
        seq += [(4, "minm", f"歌词第 {k} 句"), (1, "asar", "韦礼安"), (2, "asar", "一直都在 — 韦礼安")]
    try:
        labels = []
        for dt, code, v in seq:
            clock["t"] += dt
            s.handle_metadata("core", code, v.encode())
            if code == "asar" and "—" in v:
                labels.append(s.source_label())
    finally:
        sp.time.time = old
        sp.log.removeHandler(h)
    now_lines = [x for x in lines if "在放" in x]
    assert all(l == "听歌 · 一直都在 — 韦礼安" for l in labels), labels
    assert len(now_lines) <= 3, now_lines
    assert "听歌" in now_lines[-1], now_lines

if __name__ == "__main__":
    ok = fail = 0
    for name in sorted(n for n in dir() if n.startswith("test_")):
        try:
            globals()[name]()
            ok += 1
            print("PASS", name)
        except Exception as e:  # noqa: BLE001
            fail += 1
            print("FAIL", name, repr(e)[:300])
    print(f"通过 {ok}，失败 {fail}")
