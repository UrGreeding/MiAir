"""网页保存设置：只改了“用到时才读”的项不重启；改了账号、音箱、名字、端口、AirPlay 模式才重启。

以前每次保存都让进程退出、Docker 把整个容器拉起来（十几秒，正在放的歌会断）。"""

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))



async def _serve_web(conf_dir):
    """起网页接口；app 用真的 restart_key，后台重启只记一笔"""
    from aiohttp import web
    from miair.app import MiAir
    from miair.config import Config
    from miair.web import api

    config = Config(conf_path=conf_dir, cookie="")

    class App:
        dlna_running = False
        renderers = {}
        restarting = False
        _running_web_port = config.web_port
        restart_key = MiAir.restart_key

        def __init__(self):
            self.config = config
            self.service_restarts = 0

        def request_restart_services(self):
            self.service_restarts += 1
            self._applied_key = self.restart_key()
            self.restarting = False

    app = App()
    runner = web.AppRunner(api.create_web_app(config, app))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}", config, app


def test_save_setting_restart_only_when_needed():
    import aiohttp
    from miair.web import api

    async def run(d):
        old = api._restart_process
        restarted = []
        api._restart_process = lambda: restarted.append(1)
        runner, base, config, app = await _serve_web(d)
        config.get_speaker("1").dlna_name = "客厅"
        config.mi_did = "1"
        app._applied_key = app.restart_key()     # 服务是按现在这套设置起的
        try:
            async with aiohttp.ClientSession() as s:
                async def post(body):
                    async with s.post(base + "/api/setting", json=body) as r:
                        assert r.status == 200, await r.text()
                        data = await r.json()
                    await asyncio.sleep(0.1)
                    return data

                # 1. 只改“用到时才读”的项（网页会连同没改的端口、AirPlay 模式一起发过来）
                data = await post({"auto_resume_on_interrupt": False, "resume_delay_seconds": 7,
                                   "follow_device_volume": True, "default_volume": 40,
                                   "auto_restart": True, "dlna_port": config.dlna_port,
                                   "web_port": config.web_port, "airplay_mode": config.airplay_mode,
                                   "airplay2_latency_offset": config.airplay2_latency_offset})
                assert not restarted, "只改了马上能生效的设置也重启了"
                assert data.get("restart") is False, data
                assert config.resume_delay_seconds == 7 and config.follow_device_volume is True

                # 2. 只改兼容模式（名字没变）
                await post({"speakers": {"1": {"dlna_name": "客厅", "compatibility_mode": True}}})
                assert not restarted, "只改兼容模式也重启了"
                assert config.get_speaker("1").compatibility_mode is True

                assert app.service_restarts == 0, "只改了马上能生效的设置也重启了服务"

                # 3. 改 DLNA 端口：只在后台重启服务，不重启整个程序（容器）
                data = await post({"dlna_port": config.dlna_port + 1})
                assert not restarted, "改 DLNA 端口把整个程序都重启了"
                assert app.service_restarts == 1 and data.get("restart") == "services", data

                # 4. 改音箱名字（先用改名接口存了，再点保存音箱）：也要后台重启，手机上看到的名字要重新广播
                async with s.post(base + "/api/speakers/1/rename", json={"dlna_name": "卧室"}) as r:
                    assert r.status == 200
                await post({"mi_did": "1", "speakers": {"1": {"dlna_name": "卧室"}}})
                assert app.service_restarts == 2 and not restarted, (app.service_restarts, restarted)

                # 5. 改网页端口：网页地址变了，只能整个程序重启
                data = await post({"web_port": config.web_port + 1})
                assert restarted == [1] and data.get("restart") is True, (restarted, data)
        finally:
            api._restart_process = old
            await runner.cleanup()

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


_NODE_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const els = {};
function el(id) {
  if (!els[id]) els[id] = { id, value: '', checked: false, innerHTML: '', textContent: '', className: '',
    style: {}, dataset: {}, classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
    querySelector(){ return null; }, querySelectorAll(){ return []; }, addEventListener(){}, setAttribute(){}, removeAttribute(){} };
  return els[id];
}
const r = { statusPolls: 0, reloads: 0, posts: 0 };
const json = (o, status = 200) => ({ status, ok: status === 200, json: async () => o });
const ctx = { console, URL, setInterval: () => 0, setTimeout: (f) => setImmediate(f),
  fetch: async (url, opt) => {
    if (url === './api/status') { r.statusPolls++; return json({ restarting: r.statusPolls < 3 }); }
    if (url === './api/setting' && opt && opt.method === 'POST') { r.posts++; return json({ ok: true, restart: 'services' }); }
    if (String(url).startsWith('./api/setting')) return json({ airplay_mode: r.posts ? 'ap2' : 'auto' });  // 存好后读回来是新值
    return json({});
  },
  document: { addEventListener(){}, getElementById: el, querySelectorAll: () => [], querySelector: () => null },
  location: { pathname: '/', reload() { r.reloads++; } } };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
el('input-dlna-port').value = '8200'; el('input-web-port').value = '8300';
el('input-resume-delay').value = '5'; el('input-default-volume').value = '38';
el('input-airplay2-offset').value = '0'; el('input-airplay-mode').value = 'auto';
vm.runInContext('loadFormData({})', ctx);
el('input-airplay-mode').value = 'ap2';
vm.runInContext('refreshSaveButtons()', ctx);
r.hint = el('tip-experimental').textContent;
(async () => {
  await vm.runInContext('saveExperimental()', ctx);
  r.tip = el('tip-experimental').textContent;
  console.log(JSON.stringify(r));
})();
"""


def test_web_page_waits_for_background_restart_without_reload():
    """保存要重启的设置：页面不刷新，一直看服务状态，重启好了提示（要 node；镜像里没有就跳过）"""
    import json
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        print("（没有 node，跳过）")
        return
    app_js = os.path.join(os.path.dirname(__file__), "..", "miair", "web", "static", "app.js")
    with tempfile.TemporaryDirectory() as d:
        h = os.path.join(d, "h.js")
        open(h, "w", encoding="utf-8").write(_NODE_HARNESS)
        p = subprocess.run([node, h, app_js], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr[-800:]
    r = json.loads(p.stdout.strip().splitlines()[-1])
    assert "后台重启服务" in r["hint"], f"保存前没提示会重启服务: {r['hint']!r}"
    assert r["posts"] == 1, r
    assert r["reloads"] == 0, "后台重启也把页面刷新了"
    assert r["statusPolls"] >= 3, f"没有一直看服务状态: {r}"
    assert "重启好" in r["tip"], f"重启好了没提示: {r['tip']!r}"


if __name__ == "__main__":
    test_save_setting_restart_only_when_needed()
    test_web_page_waits_for_background_restart_without_reload()
    print("通过")
