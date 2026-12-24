"""网页登录保护：没登录看不到页面、调不了接口；错 5 次锁；改密码旧登录失效；没设密码照旧放行"""

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from miair.web import login as lg  # noqa: E402


async def _serve(login):
    app = web.Application()
    login.setup(app)

    async def index(request):
        return web.Response(text="管理页")

    async def status(request):
        return web.json_response({"ok": True})

    app.router.add_get("/", index)
    app.router.add_get("/api/status", status)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


def _run(coro):
    return asyncio.run(coro)


def test_blocks_until_login_then_allows():
    async def run():
        with tempfile.TemporaryDirectory() as d:
            runner, base = await _serve(lg.WebLogin(d, "admin", "pw1", trust_loopback=False))
            try:
                async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as http:  # IP 地址也收 Cookie（浏览器本来就收）
                    async with http.get(base + "/", allow_redirects=False) as r:
                        assert r.status == 302 and r.headers["Location"] == "/login"
                    async with http.get(base + "/api/status") as r:
                        assert r.status == 401
                    async with http.get(base + "/login") as r:
                        assert r.status == 200 and "密码" in await r.text()
                    async with http.post(base + "/api/login", json={"username": "admin", "password": "错"}) as r:
                        assert r.status == 401
                    async with http.post(base + "/api/login", json={"username": "admin", "password": "pw1"}) as r:
                        assert r.status == 200 and (await r.json())["ok"]
                    async with http.get(base + "/") as r:
                        assert r.status == 200 and await r.text() == "管理页"
                    async with http.get(base + "/api/status") as r:
                        assert r.status == 200
                    async with http.post(base + "/api/logout") as r:
                        assert r.status == 200
                    async with http.get(base + "/api/status") as r:
                        assert r.status == 401
            finally:
                await runner.cleanup()
    _run(run())


def test_lock_after_five_failures():
    async def run():
        with tempfile.TemporaryDirectory() as d:
            runner, base = await _serve(lg.WebLogin(d, "admin", "pw1", trust_loopback=False))
            try:
                async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as http:  # IP 地址也收 Cookie（浏览器本来就收）
                    for _ in range(5):
                        async with http.post(base + "/api/login", json={"username": "admin", "password": "x"}) as r:
                            assert r.status == 401
                    # 锁住后连对的也不让进
                    async with http.post(base + "/api/login", json={"username": "admin", "password": "pw1"}) as r:
                        assert r.status == 429
            finally:
                await runner.cleanup()
    _run(run())


def test_password_change_invalidates_cookie_and_secret_persists():
    with tempfile.TemporaryDirectory() as d:
        a = lg.WebLogin(d, "admin", "pw1")
        b = lg.WebLogin(d, "admin", "pw1")          # 重启：密钥从文件读回来，Cookie 还能用
        c = lg.WebLogin(d, "admin", "pw2")          # 改了密码
        assert a._token() == b._token()
        assert a._token() != c._token()


def test_no_password_means_open():
    async def run():
        with tempfile.TemporaryDirectory() as d:
            runner, base = await _serve(lg.WebLogin(d, "", "", trust_loopback=False))
            try:
                async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as http:  # IP 地址也收 Cookie（浏览器本来就收）
                    async with http.get(base + "/") as r:
                        assert r.status == 200
                    async with http.get(base + "/api/status") as r:
                        assert r.status == 200
            finally:
                await runner.cleanup()
    _run(run())


def test_loopback_trusted_for_healthcheck():
    async def run():
        with tempfile.TemporaryDirectory() as d:
            runner, base = await _serve(lg.WebLogin(d, "admin", "pw1"))
            try:
                async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as http:  # IP 地址也收 Cookie（浏览器本来就收）
                    async with http.get(base + "/api/status") as r:
                        assert r.status == 200
            finally:
                await runner.cleanup()
    _run(run())


def test_site_icon_without_login():
    """Sun-Panel 等导航页没登录也要拿到图标：/favicon.ico 给图片（以前 302 到登录页），登录页带 icon"""
    async def run():
        with tempfile.TemporaryDirectory() as d:
            runner, base = await _serve(lg.WebLogin(d, "admin", "pw1", trust_loopback=False))
            try:
                async with aiohttp.ClientSession() as http:
                    async with http.get(base + "/favicon.ico", allow_redirects=False) as r:
                        assert r.status == 200 and r.headers["Content-Type"] == "image/png"
                        assert (await r.read())[:8] == b"\x89PNG\r\n\x1a\n"
                    async with http.get(base + "/login") as r:
                        assert 'rel="icon"' in await r.text()
            finally:
                await runner.cleanup()
    _run(run())
