"""网页首页：CSS / JS 拆成单独文件后，首页里的地址带内容版本号（改了就换，浏览器不会用旧缓存），
而且引用的文件都拿得到；不依赖国内经常打不开的外部字体（会卡住页面）。"""

import asyncio
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402


async def _serve(conf_dir):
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
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


def test_index_assets_versioned_and_served():
    async def go(conf_dir):
        runner, base = await _serve(conf_dir)
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(base + "/") as r:
                    assert r.status == 200
                    assert "no-cache" in r.headers.get("Cache-Control", "")
                    html = await r.text()
                assert "__ASSET_VER__" not in html
                assert "fonts.googleapis.com" not in html and "fonts.gstatic.com" not in html
                refs = re.findall(r'(?:href|src)="(/static/app\.(?:css|js)\?v=([0-9a-f]{8,}))"', html)
                assert {u.split("?")[0] for u, _ in refs} == {"/static/app.css", "/static/app.js"}, refs
                assert len({v for _, v in refs}) == 1
                for url, _ in refs:
                    async with http.get(base + url) as r:
                        assert r.status == 200, url
                        body = await r.text()
                        assert len(body) > 1000, url
                async with http.get(base + "/static/app.js") as r:
                    js = await r.text()
                # 页面里 onclick 用到的函数都在 app.js 里定义
                for fn in set(re.findall(r'on(?:click|change|input)="(\w+)\(', html)):
                    assert re.search(r"(function\s+%s\b|\b%s\s*=)" % (fn, fn), js), f"app.js 里没有 {fn}"
        finally:
            await runner.cleanup()

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(go(d))
