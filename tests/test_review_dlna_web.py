"""2026-12-25 代码检查：DLNA 快进缓冲被清、拿不到快进地址时位置错、网页设备名 XSS、
端口校验、小米登录并发 / 网络抖动触发重启。

只用标准库就能导入（miair 的东西在各个函数里再导入），本机没装依赖时也能单独跑前端那几项。"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

APP_JS = os.path.join(HERE, "..", "miair", "web", "static", "app.js")


# ---------------------------------------------------------------- A. 快进缓冲

class _FakeRenderer:
    def __init__(self, cur="", nxt=""):
        self.current_uri = cur
        self.next_uri = nxt


def _done_buf(url, size):
    """已经下完的缓冲"""
    from miair.dlna.media_buffer import MediaBuffer
    b = MediaBuffer(url)
    b.data = bytearray(b"\x00" * size)
    b.total_size = size
    b.download_complete = True
    b._headers_event.set()
    b._complete_event.set()
    return b


def _server_with_fake_ffmpeg():
    from miair.dlna.device_server import DeviceServer
    srv = DeviceServer("127.0.0.1", 0)

    async def fake_ffmpeg(data, secs, ct, room=None):
        return b"\x01" * 300                      # 快进结果：一小段
    srv._ffmpeg_seek = fake_ffmpeg
    return srv


def test_seek_many_times_keeps_playing_original():
    """快进十几次后，正在播的原曲（和下一首）的缓冲不能被“按最老”清掉"""
    from miair.dlna import media_proxy

    async def run():
        srv = _server_with_fake_ffmpeg()
        a, b = "http://192.0.2.1/a.flac", "http://192.0.2.1/b.flac"
        srv.renderers = {"u": _FakeRenderer(a, b)}
        # 原曲和下一首先进缓冲（最老）
        for url in (a, b):
            bid = "orig-" + url[-6:]
            srv._media_buffers[bid] = _done_buf(url, 1000)
            srv._url_to_buffer[url] = bid
            srv._buffer_created_time[bid] = time.time()
        a_id, b_id = srv._url_to_buffer[a], srv._url_to_buffer[b]
        for i in range(media_proxy._MAX_BUFFERS + 5):
            url = await srv.create_seek_url(a, 10.0 + i, 200.0, "u")
            assert url, f"第 {i + 1} 次快进失败"
        assert srv._url_to_buffer.get(a) == a_id and a_id in srv._media_buffers, \
            f"正在播的原曲缓冲被清掉了: {list(srv._media_buffers)}"
        assert srv._url_to_buffer.get(b) == b_id and b_id in srv._media_buffers, "下一首的缓冲被清掉了"
        assert len(srv._media_buffers) <= media_proxy._MAX_BUFFERS, len(srv._media_buffers)

        # 内存超限时也先清快进结果，不清原曲
        srv._max_buffer_memory = 2300
        srv._cleanup_by_memory()
        assert a_id in srv._media_buffers and b_id in srv._media_buffers, "按内存清理把原曲清掉了"
        total = sum(len(x.data) for x in srv._media_buffers.values())
        assert total <= 2300, total
        if srv._proxy_session:
            await srv._proxy_session.close()
    asyncio.run(run())


def test_seek_new_buffer_waits_for_download():
    """快进时原曲缓冲没了要新建：不能刚建好（还没拿到大小）就判失败，要等一等"""
    from miair.dlna import media_proxy
    from miair.dlna.media_buffer import MediaBuffer

    class SlowBuf(MediaBuffer):
        async def start_download(self, session):
            async def go():
                await asyncio.sleep(0.3)               # 0.3 秒后才拿到头和数据
                self.content_type = "audio/flac"
                self.data = bytearray(b"\x00" * 5000)
                self.total_size = 5000
                self._headers_event.set()
                self.download_complete = True
                self._complete_event.set()
            self._download_task = asyncio.create_task(go())

    async def run():
        old = media_proxy.MediaBuffer
        media_proxy.MediaBuffer = SlowBuf
        srv = _server_with_fake_ffmpeg()
        try:
            a = "http://192.0.2.1/a.flac"
            srv.renderers = {"u": _FakeRenderer(a)}
            url = await srv.create_seek_url(a, 30.0, 200.0, "u")
            assert url, "新建缓冲后立刻判“大小为 0”失败了"
        finally:
            media_proxy.MediaBuffer = old
            if srv._proxy_session:
                await srv._proxy_session.close()
    asyncio.run(run())


# ---------------------------------------------------------------- B. 位置

class _Speaker:
    did = "1"

    def __init__(self):
        self.calls = []

    async def play_url(self, url):
        self.calls.append(("play", url))
        return True

    async def stop(self, **kw):              # 快进前只停一次：stop(also_pause=False)
        self.calls.append(("stop",))
        return True

    async def pause(self):
        self.calls.append(("pause",))
        return True


def _renderer():
    from miair.dlna import renderer as rmod
    sp = _Speaker()
    r = rmod.DLNARenderer("uuid:t", "测试", sp)
    r.proxy_url_func = lambda uri, udn: "http://127.0.0.1:1/media/x"
    return r, sp, rmod


def test_play_fallback_from_start_resets_position():
    """续播时拿不到快进地址，退回从头播：位置要清零，不能还显示 30 秒"""
    async def run():
        r, sp, rmod = _renderer()
        await r.set_av_transport_uri("http://192.0.2.1/a.flac", "")
        r._track_duration = 200.0
        r._accumulated_time = 30.0

        async def no_seek(uri, pos, dur, udn):
            return None
        r.seek_url_func = no_seek
        assert await r.play()
        assert ("play", "http://127.0.0.1:1/media/x") in sp.calls, sp.calls
        pos = r._get_elapsed_time()
        assert pos < 2.0, f"从头播了，位置却是 {pos:.1f} 秒"
    asyncio.run(run())


def test_seek_while_playing_without_url_fails():
    """正在播时快进拿不到地址：要回失败，不能只改内部位置假装成功（手机进度条和实际声音对不上）"""
    async def run():
        r, sp, rmod = _renderer()
        await r.set_av_transport_uri("http://192.0.2.1/a.flac", "")
        r._track_duration = 200.0
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        r._play_start_time = time.time()

        async def no_seek(uri, pos, dur, udn):
            return None
        r.seek_url_func = no_seek
        ok = await r.seek("REL_TIME", "00:01:40")
        assert ok is False, "拿不到快进地址还回了成功"
        assert r._get_elapsed_time() < 5.0, f"没快进成功，位置却跳到了 {r._get_elapsed_time():.1f}"
    asyncio.run(run())


def test_play_does_not_hold_lock_while_seeking():
    """续播等快进地址（可能几十秒）时不能一直占着锁：状态轮询、暂停都会被卡住"""
    async def run():
        r, sp, rmod = _renderer()
        await r.set_av_transport_uri("http://192.0.2.1/a.flac", "")
        r._track_duration = 200.0
        r._accumulated_time = 10.0
        locked = []

        async def slow_seek(uri, pos, dur, udn):
            await asyncio.sleep(0.2)
            locked.append(r._lock.locked())
            return "http://127.0.0.1:1/media/seek"
        r.seek_url_func = slow_seek
        assert await r.play()
        assert locked == [False], "等快进地址时还占着锁"
        assert ("play", "http://127.0.0.1:1/media/seek") in sp.calls, sp.calls
        assert abs(r._get_elapsed_time() - 10.0) < 2.0, r._get_elapsed_time()
    asyncio.run(run())


def test_stop_during_seek_wait_wins():
    """快进还在等新地址（要几秒）时手机按了停止：地址拿到后不能再叫音箱放"""
    async def run():
        r, sp, rmod = _renderer()
        await r.set_av_transport_uri("http://192.0.2.1/a.flac", "")
        r._track_duration = 200.0
        assert await r.play()
        sp.calls.clear()

        async def slow_seek(uri, pos, dur, udn):
            await asyncio.sleep(0.3)
            return "http://127.0.0.1:1/media/seek"
        r.seek_url_func = slow_seek
        seek = asyncio.create_task(r.seek("REL_TIME", "00:01:00"))
        await asyncio.sleep(0.1)
        await r.stop()                          # 等地址的时候按了停止
        await seek
        plays = [c for c in sp.calls if c[0] == "play"]
        assert not plays, f"停止之后快进又叫音箱放了: {sp.calls}"
        assert r.transport_state == rmod.TRANSPORT_STATE_STOPPED, r.transport_state
    asyncio.run(run())


# ---------------------------------------------------------------- C. 网页 XSS

def _js_template_exprs(src):
    """找出 app.js 里所有模板字符串的 ${...}（按括号配对，嵌套的模板里的也会单独找出来）"""
    out = []
    for m in re.finditer(r"\$\{", src):
        i, depth = m.end(), 1
        while depth and i < len(src):
            c = src[i]
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            i += 1
        line = src.count("\n", 0, m.start()) + 1
        out.append((line, src[m.end():i - 1].strip()))
    return out


# 不用转义的插值：结果只会是程序里写死的字符串、数字，或者不是拼进 HTML 的（textContent / className / 请求体）
_SAFE_EXPR = {
    "isSelected ? 'selected' : ''",
    "isSelected ? 'true' : 'false'",      # aria-checked，只会是这两个字
    "compat.on ? 'checked' : ''",
    "s.airplay_active ? 'badge-airplay' : 'badge-dlna'",
    "s.airplay_active ? 'AirPlay' : 'DLNA'",
    "isPlaying ? 'playing' : ''",
    "info.image",                         # 只会是 deviceModelMap 里写死的文件名
    "data.renderers_count",               # textContent
    "_account.devices",                   # textContent
    "_webLogin.user",                     # btn.title（属性赋值，不解析 HTML）
    "type",                               # className
    "text",                               # showLoading 的按钮文字，程序里写死的
    "uid", "token",                       # JSON 请求体
    "label",                              # showTip 的提示文字（textContent），程序里写死的
}


def test_app_js_escapes_html():
    """设备名、型号、来源这些来自后端 / 用户的字符串拼进 innerHTML 前都要转义；
    did 不能再拼进 onclick 的 JS 字符串里"""
    src = open(APP_JS, encoding="utf-8").read()
    assert re.search(r"function escapeHtml\(", src), "没有 escapeHtml"
    bad = []
    for line, expr in _js_template_exprs(src):
        if expr in _SAFE_EXPR or expr.startswith("escapeHtml(") or expr.startswith("encodeURIComponent("):
            continue
        # 条件里套模板的：条件本身只是布尔判断，里面的模板会被单独检查
        if re.fullmatch(r"(compat\.show|showBadge) \? `[\s\S]*` : ''", expr):
            continue
        if expr.startswith("isPlaying ? '正在播放' : (stateMap["):
            continue
        bad.append(f"第 {line} 行: ${{{expr[:60]}}}")
    assert not bad, "没转义的插值:\n" + "\n".join(bad)
    assert not re.search(r"on\w+=\"[^\"]*'\$\{", src), "还有把变量拼进 onclick 之类 JS 字符串的写法"


_NODE_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const els = {};
function el(id) {
  if (!els[id]) els[id] = { id, value: '', checked: false, innerHTML: '', textContent: '', hidden: false,
    style: {}, dataset: {}, classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
    querySelector(){ return null; }, querySelectorAll(){ return []; }, addEventListener(){} };
  return els[id];
}
const posts = [];
const ctx = { console, setTimeout: () => 0, setInterval: () => 0, URL,
  fetch: async (url, opt) => { posts.push([url, opt && opt.body]); return { status: 200, ok: true, json: async () => ({}) }; },
  document: { addEventListener(){}, getElementById: el, querySelectorAll: () => [], querySelector: () => null },
  window: { fetch: async () => ({ status: 200, json: async () => ({}) }) }, location: { pathname: '/' } };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
const evil = '<img src=x onerror=alert(1)>"\'';
const r = {};
r.esc = vm.runInContext('escapeHtml(' + JSON.stringify(evil) + ')', ctx);
ctx.__devs = [{ miotDID: "1');alert(1);('", name: evil, hardware: evil }];
vm.runInContext('renderDeviceList(__devs, "")', ctx);
r.devices = el('device-list').innerHTML;
ctx.__spk = [{ dlna_name: evil, hardware: evil, airplay_active: true, airplay_client: evil, transport_state: 'PLAYING' }];
vm.runInContext('renderRenderers(__spk)', ctx);
r.renderers = el('renderers-list').innerHTML;
// 端口填空 / 乱填：不提交，也不能因为 NaN !== NaN 一直显示“有改动”
el('input-dlna-port').value = ''; el('input-web-port').value = '8300';
el('input-resume-delay').value = '5'; el('input-default-volume').value = '38';
el('input-airplay2-offset').value = '0'; el('input-airplay-mode').value = 'auto';
vm.runInContext('loadFormData({})', ctx);
r.dirtyAfterLoad = vm.runInContext('experimentalDirty()', ctx);
(async () => {
  el('input-dlna-port').value = 'abc';
  await vm.runInContext('saveExperimental()', ctx);
  r.postsBadPort = posts.filter(p => p[0] === './api/setting').length;
  el('input-dlna-port').value = '8200'; el('input-resume-delay').value = '';
  await vm.runInContext('saveExperimental()', ctx);
  r.body = (posts.filter(p => p[0] === './api/setting')[0] || [])[1] || '';
  console.log(JSON.stringify(r));
})();
"""


def test_app_js_behaviour_with_node():
    """有 node 时真跑一遍 app.js：恶意设备名渲染出来不能带标签；端口 NaN 不提交、不误判有改动。
    （测试镜像里没有 node 就跳过，靠上面的静态检查）"""
    node = shutil.which("node")
    if not node:
        print("（没有 node，跳过）")
        return
    with tempfile.TemporaryDirectory() as d:
        h = os.path.join(d, "h.js")
        with open(h, "w", encoding="utf-8") as f:
            f.write(_NODE_HARNESS)
        p = subprocess.run([node, h, APP_JS], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr[-800:]
    r = json.loads(p.stdout.strip().splitlines()[-1])
    assert r["esc"] == "&lt;img src=x onerror=alert(1)&gt;&quot;&#39;", r["esc"]
    for k in ("devices", "renderers"):
        assert "<img src=x" not in r[k], f"{k} 里恶意名字没转义: {r[k][:300]}"
    assert "alert(1);('" not in r["devices"].replace("&#39;", "'").split("data-did")[0], "did 进了 onclick"
    assert r["dirtyAfterLoad"] is False, "端口是空的，没改任何东西也显示“有改动”"
    assert r["postsBadPort"] == 0, "端口乱填也提交了"
    body = json.loads(r["body"] or "{}")
    assert body.get("dlna_port") == 8200, f"端口改好后要能提交: {r['body']}"
    assert "resume_delay_seconds" not in body, f"空着的数字项不该提交（以前是 NaN → null）: {r['body']}"


# ---------------------------------------------------------------- D. 端口校验

async def _serve_web(conf_dir):
    from aiohttp import web
    from miair.config import Config
    from miair.web import api

    class App:
        dlna_running = False
        renderers = {}

    config = Config(conf_path=conf_dir, cookie="")
    runner = web.AppRunner(api.create_web_app(config, App()))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}", config


def test_save_setting_validates_ports():
    """端口填空 / 乱填 / 超范围：返回 400 + 中文错误，配置不动；合法的存成整数"""
    import aiohttp
    from miair.web import api

    async def run(d):
        old = api._restart_process
        restarted = []
        api._restart_process = lambda: restarted.append(1)
        runner, base, config = await _serve_web(d)
        try:
            async with aiohttp.ClientSession() as s:
                for body in ({"dlna_port": ""}, {"dlna_port": None}, {"web_port": "abc"},
                             {"dlna_port": 0}, {"web_port": 70000}, {"dlna_port": 8.5},
                             {"resume_delay_seconds": ""}, {"default_volume": "x"},
                             {"dlna_port": True}):
                    async with s.post(base + "/api/setting", json=body) as r:
                        txt = await r.text()
                        assert r.status == 400, f"{body} 应该被拒: {r.status} {txt[:200]}"
                        assert re.search(r"[\u4e00-\u9fff]", json.loads(txt).get("error", "")), txt
                    assert config.dlna_port == 8200 and config.web_port == 8300, (body, config.dlna_port)
                    assert not os.path.exists(os.path.join(d, "config.json")), f"{body} 不合法还存盘了"
                assert not restarted
                async with s.post(base + "/api/setting", json={"dlna_port": "8210", "web_port": 8310}) as r:
                    assert r.status == 200, await r.text()
                await asyncio.sleep(0.05)
                saved = json.load(open(os.path.join(d, "config.json"), encoding="utf-8"))
                assert saved["dlna_port"] == 8210 and saved["web_port"] == 8310, saved
        finally:
            api._restart_process = old
            await runner.cleanup()

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_config_repairs_bad_saved_port():
    """以前存进去的空端口（null）：读配置时恢复默认值，不能让 DLNA 永久起不来"""
    from miair.config import Config
    with tempfile.TemporaryDirectory() as d:
        with open(os.path.join(d, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"dlna_port": None, "web_port": "abc", "resume_delay_seconds": None,
                       "hostname": "127.0.0.1"}, f)
        c = Config.load(d)
        assert c.dlna_port == 8200 and c.web_port == 8300, (c.dlna_port, c.web_port)
        assert c.resume_delay_seconds == 5, c.resume_delay_seconds


# ---------------------------------------------------------------- E. 小米登录

def _fake_auth(conf_dir, outcomes=None, login_delay=0.2):
    """账号密码模式的 AuthManager，MiAccount / MiNAService 换成假的"""
    import aiohttp
    from miair import auth as amod
    from miair.config import Config

    stats = {"login": 0, "list": 0}
    state = {"outcome": "ok"}

    class FakeAccount:
        def __init__(self, session, user, pw, token_store=None):
            self.token = None
            self.token_store = None

        async def login(self, sid):
            stats["login"] += 1
            await asyncio.sleep(login_delay)
            return True
        _login_once = login       # AuthManager 自己登录时直接调这个

    class FakeMina:
        def __init__(self, account):
            pass

        async def device_list(self):
            stats["list"] += 1
            o = state["outcome"]
            if o == "err":
                raise aiohttp.ClientConnectionError("网络断了")
            if o == "empty":
                return []
            return [{"miotDID": "1", "name": "x"}]

    class FakeMiio:
        def __init__(self, account):
            pass

    # 账号密码模式现在用 _GatedAccount（继承 MiAccount，加了登录退避）
    patches = {"MiAccount": FakeAccount, "_GatedAccount": FakeAccount,
               "MiNAService": FakeMina, "MiIOService": FakeMiio}
    olds = {k: getattr(amod, k) for k in patches}
    for k, v in patches.items():
        setattr(amod, k, v)

    def restore():
        for k, v in olds.items():
            setattr(amod, k, v)
    cfg = Config(conf_path=conf_dir, account="user", password="pw", cookie="", hostname="127.0.0.1")
    return amod.AuthManager(cfg), stats, state, restore


def test_concurrent_login_only_once():
    """几个协程同时发现没登录：只真登录一次，不能互相覆盖"""
    async def run(d):
        auth, stats, state, restore = _fake_auth(d)
        try:
            await asyncio.gather(*(auth.ensure_login() for _ in range(5)))
            assert stats["login"] == 1, f"同时登录了 {stats['login']} 次"
            assert auth.is_logged_in()
        finally:
            restore()
            await auth.close()
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_device_list_error_keeps_shared_session():
    """取设备列表网络出错：不能把别人（放歌、查状态）正在用的连接关掉"""
    async def run(d):
        auth, stats, state, restore = _fake_auth(d, login_delay=0)
        try:
            await auth.ensure_login()
            sess = auth.session
            state["outcome"] = "err"
            devs = await auth.get_device_list()
            assert devs == []
            assert not sess.closed, "网络出一次错就把共享连接关了"
            assert auth.session is sess
        finally:
            restore()
            await auth.close()
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_periodic_check_no_restart_on_network_blip():
    """定期检查设备列表：网络出错（不是列表真的空了）偶尔一两次不重启，连续 3 次才重启；
    列表真的空了照旧重启"""
    from miair import app as app_mod
    from miair.web import api
    import asyncio as real_asyncio
    import time as time_mod

    def run_with(outcomes):
        async def run(d):
            auth, stats, state, restore = _fake_auth(d, login_delay=0)
            auth.config.auto_restart = True
            m = app_mod.MiAir.__new__(app_mod.MiAir)
            m.config = auth.config
            m.auth = auth
            m.airplay_manager = None            # 真程序里都有：没在放
            m.renderers = {}
            restarted = []
            old_restart, old_asyncio, old_time = api._restart_process, app_mod.asyncio, time_mod.time
            offset = [0.0]
            it = [0]

            class FakeAsyncio:
                def __getattr__(self, n):
                    return getattr(real_asyncio, n)

                @staticmethod
                async def sleep(sec):
                    await real_asyncio.sleep(0)
                    if it[0] >= len(outcomes):
                        raise real_asyncio.CancelledError()
                    state["outcome"] = outcomes[it[0]]
                    it[0] += 1
                    offset[0] += 400                  # 每轮假装过了 400 秒（跳过启动后 5 分钟）

            api._restart_process = lambda: restarted.append(it[0])
            app_mod.asyncio = FakeAsyncio()
            time_mod.time = lambda: old_time() + offset[0]
            try:
                try:
                    await m._periodic_device_check()
                except real_asyncio.CancelledError:
                    pass
                await real_asyncio.sleep(0.05)
            finally:
                api._restart_process, app_mod.asyncio, time_mod.time = old_restart, old_asyncio, old_time
                restore()
                await auth.close()
            return restarted

        with tempfile.TemporaryDirectory() as d:
            return asyncio.run(run(d))

    r = run_with(["err", "err", "ok", "err", "err", "ok"])
    assert not r, f"网络偶尔出错就重启了（第 {r} 轮）"
    r = run_with(["err", "err", "err"])
    assert r, "连续 3 次出错应该重启"
    # 12-29 改：小米云正常回了空列表（音箱被解绑）重启也变不出来，不再重启（以前每 6 分钟重启一次）
    r = run_with(["ok", "empty"])
    assert not r, "列表真的空了还在重启"


if __name__ == "__main__":
    import traceback
    ok = fail = 0
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            try:
                f(); ok += 1; print("ok", n)
            except Exception as e:
                fail += 1; print("FAIL", n, type(e).__name__, str(e)[:300])
    print(f"通过 {ok}，失败 {fail}")
