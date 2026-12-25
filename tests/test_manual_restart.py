"""网页“重启服务”按钮：设置没变也要真的在后台重启 DLNA / AirPlay（放着没反应时点一下），
不重启整个程序；没登录 / 没选音箱时说明原因。"""

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def _app(d):
    from miair.app import MiAir
    from miair.config import Config
    config = Config(conf_path=d, cookie="userId=1; passToken=x")
    config.mi_did = "1"
    app = MiAir.__new__(MiAir)
    MiAir.__init__(app, config)
    return app


def test_forced_restart_runs_even_when_settings_unchanged():
    async def run(d):
        app = _app(d)
        starts = []

        async def start():
            starts.append(1)
            app.dlna_running = True
        app._start_dlna_services = start
        app.dlna_running = True
        app._applied_key = app.restart_key()       # 服务按现在这套设置起着
        await app.restart_services()                # 保存时：设置没变不重启
        assert starts == [], "设置没变，保存也重启了"
        app.request_restart_services(force=True)    # 手动点“重启服务”
        await app._restart_task
        assert starts == [1], "点了“重启服务”，服务没重启"
        assert not app.restarting and not app.last_restart_error
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


async def _serve(conf_dir, ready=True):
    from aiohttp import web
    from miair.config import Config
    from miair.web import api

    config = Config(conf_path=conf_dir, cookie="userId=1; passToken=x" if ready else "")
    config.mi_did = "1" if ready else ""

    class App:
        dlna_running = True
        renderers = {}
        restarting = False
        _running_web_port = config.web_port

        def __init__(self):
            self.config = config
            self.forced = []

        def _should_run(self):
            return bool(config.cookie and config.mi_did)

        def request_restart_services(self, force=False):
            self.forced.append(force)

    app = App()
    runner = web.AppRunner(api.create_web_app(config, app))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}", app


def test_restart_services_api():
    import aiohttp
    from miair.web import api

    async def run(d1, d2):
        old = api._restart_process
        whole = []
        api._restart_process = lambda: whole.append(1)
        try:
            runner, base, app = await _serve(d1)
            async with aiohttp.ClientSession() as s:
                async with s.post(base + "/api/restart-services") as r:
                    assert r.status == 200, await r.text()
                    data = await r.json()
            await runner.cleanup()
            assert data.get("ok") and data.get("restart") == "services", data
            assert app.forced == [True], f"没有强制后台重启: {app.forced}"
            assert not whole, "点“重启服务”把整个程序都重启了"

            runner, base, app = await _serve(d2, ready=False)
            async with aiohttp.ClientSession() as s:
                async with s.post(base + "/api/restart-services") as r:
                    data = await r.json()
            await runner.cleanup()
            assert not data.get("ok") and data.get("error"), f"没登录 / 没选音箱也说重启了: {data}"
            assert app.forced == []
        finally:
            api._restart_process = old
    with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
        asyncio.run(run(d1, d2))


_JS_CASES = {
    "ok": r"""
const span = { textContent: '重启' };
el('btn-restart-services').querySelector = () => span;
el('restart-services-desc').textContent = '放着没反应时点一下';
let posted = 0, polls = 0;
handler = async (url, opt) => {
  if (url === './api/restart-services') { posted++; return json({ ok: true, restart: 'services' }); }
  if (url === './api/status') { polls++; return json({ restarting: polls < 2, restart_error: '' }); }
  return json({});
};
ctx.setTimeout = (f) => setImmediate(f);
(async () => { await vm.runInContext('restartServicesNow()', ctx);
  console.log(JSON.stringify({ posted, desc: el('restart-services-desc').textContent,
    btn: span.textContent, disabled: el('btn-restart-services').disabled })); })();
""",
    "not_ready": r"""
const span = { textContent: '重启' };
el('btn-restart-services').querySelector = () => span;
handler = async (url) => url === './api/restart-services'
  ? json({ ok: false, error: '还没登录小米账号或没选音箱，没有服务可以重启' }) : json({});
ctx.setTimeout = (f, ms) => (ms && ms > 1000) ? 0 : setImmediate(f);
(async () => { await vm.runInContext('restartServicesNow()', ctx);
  console.log(JSON.stringify({ desc: el('restart-services-desc').textContent })); })();
""",
}


def _run_js(case):
    import json
    import shutil
    import subprocess
    import test_web_round2 as w
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.TemporaryDirectory() as d:
        h = os.path.join(d, "h.js")
        open(h, "w", encoding="utf-8").write(w._BASE + _JS_CASES[case])
        p = subprocess.run([node, h, w.APP_JS], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr[-800:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_restart_button_waits_and_reports():
    sys.path.insert(0, os.path.dirname(__file__))
    r = _run_js("ok")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["posted"] == 1, "点了按钮没叫后台重启"
    assert r["desc"] == "服务已重启好", f"重启好了没说一声: {r}"
    assert r["btn"] == "重启" and r["disabled"] is False, f"按钮没恢复: {r}"


def test_restart_button_shows_why_not():
    sys.path.insert(0, os.path.dirname(__file__))
    r = _run_js("not_ready")
    if r is None:
        return print("（没有 node，跳过）")
    assert "没登录" in r["desc"], f"没登录时没说原因: {r}"


def test_auto_restart_switch_replaced_by_button():
    html = open(os.path.join(os.path.dirname(__file__), "..", "miair", "web", "static", "index.html"),
                encoding="utf-8").read()
    assert 'id="chk-auto-restart"' not in html, "网页上还留着“出问题时自动重启”开关"
    assert 'id="btn-restart-services"' in html, "网页上没有“重启服务”按钮"
