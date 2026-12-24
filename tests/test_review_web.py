"""2026-12-24 代码检查发现的网页、配置、DLNA 问题。"""

import asyncio
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from miair.web import login as lg  # noqa: E402

sys.path.insert(0, os.path.dirname(__file__))
from test_web_login import _serve  # noqa: E402


async def _login(s, base, user="admin", pw="pw1"):
    r = await s.post(base + "/api/login", json={"username": user, "password": pw})
    assert r.status == 200, await r.text()


def test_loopback_only_health_check_skips_login():
    """本机（127.0.0.1）来的请求以前一律不用登录：同一台机器上的反向代理、别的容器都能直接改设置。
    现在只放行健康检查 GET /api/status。"""
    async def run():
        with tempfile.TemporaryDirectory() as d:
            runner, base = await _serve(lg.WebLogin(d, "admin", "pw1"))   # 默认 trust_loopback
            try:
                async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                    r = await s.get(base + "/api/status")
                    assert r.status == 200, "健康检查要能用"
                    r = await s.get(base + "/", allow_redirects=False)
                    assert r.status in (302, 401), f"本机打开管理页不该免登录: {r.status}"
                    r = await s.post(base + "/api/web-login", json={})
                    assert r.status == 401, f"本机改密码不该免登录: {r.status}"
            finally:
                await runner.cleanup()
    asyncio.run(run())


def test_cross_site_post_rejected():
    """别的网页（哪怕同一台机器别的端口）借你的登录发 POST 改设置：要拒绝"""
    async def run():
        with tempfile.TemporaryDirectory() as d:
            login = lg.WebLogin(d, "admin", "pw1", trust_loopback=False)
            app = web.Application()
            login.setup(app)

            async def save(request):
                return web.json_response({"ok": True})
            app.router.add_post("/api/setting", save)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            base = f"http://127.0.0.1:{port}"
            try:
                async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                    await _login(s, base)
                    r = await s.post(base + "/api/setting", data="x=1",
                                     headers={"Origin": "http://127.0.0.1:9999",
                                              "Content-Type": "text/plain"})
                    assert r.status == 403, f"别的网页发来的 POST 不该通过: {r.status}"
                    r = await s.post(base + "/api/setting", json={},
                                     headers={"Origin": base})
                    assert r.status == 200, "自己页面发的要能用"
                    r = await s.post(base + "/api/setting", json={})       # 没带 Origin（curl 之类）
                    assert r.status == 200
            finally:
                await runner.cleanup()
    asyncio.run(run())


def test_password_hash_does_not_block_loop():
    """验证密码（PBKDF2）不能卡住整个程序：卡住时 AirPlay 的声音也停"""
    async def run():
        old = lg.PBKDF2_ROUNDS
        lg.PBKDF2_ROUNDS = 2_000_000          # 放大，让卡顿明显
        try:
            with tempfile.TemporaryDirectory() as d:
                login = lg.WebLogin(d, "admin", "pw1", trust_loopback=False)
                login.set_credentials("admin", "pw2")
                runner, base = await _serve(login)
                try:
                    gaps = []
                    stop = False

                    async def ticker():
                        last = time.monotonic()
                        while not stop:
                            await asyncio.sleep(0.01)
                            now = time.monotonic()
                            gaps.append(now - last)
                            last = now
                    t = asyncio.create_task(ticker())
                    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                        await _login(s, base, pw="pw2")
                    stop = True
                    await t
                    assert max(gaps) < 0.2, f"登录时程序卡了 {max(gaps):.2f}s"
                finally:
                    await runner.cleanup()
        finally:
            lg.PBKDF2_ROUNDS = old
    asyncio.run(run())


def test_config_save_is_atomic_and_private():
    """保存设置写到一半出事（进程被杀、磁盘满）不能把原来的设置文件写坏；文件里有小米密码，只给自己读"""
    from miair import config as cfgmod
    with tempfile.TemporaryDirectory() as d:
        c = cfgmod.Config.load(d)
        c.save()
        good = open(c.config_file, encoding="utf-8").read()
        assert json.loads(good)
        if os.name != "nt":
            assert (os.stat(c.config_file).st_mode & 0o777) == 0o600, oct(os.stat(c.config_file).st_mode)
        orig = cfgmod.json.dump

        def broken(obj, f, **kw):
            f.write('{"half": ')
            raise OSError("模拟写到一半")
        cfgmod.json.dump = broken
        try:
            try:
                c.save()
            except OSError:
                pass
        finally:
            cfgmod.json.dump = orig
        assert open(c.config_file, encoding="utf-8").read() == good, "写到一半出事，原来的设置文件被写坏了"


# ---- DLNA：内存 ----

def _dlna():
    from miair.dlna.device_server import DeviceServer
    return DeviceServer("127.0.0.1", 0)


def test_dlna_memory_cap_fits_container():
    """缓冲总上限以前是 200MB，容器只有 128MB：投几首无损歌就可能被系统杀掉"""
    srv = _dlna()
    assert srv._max_buffer_memory <= 64 * 1024 * 1024, srv._max_buffer_memory


def test_dlna_new_buffers_get_created_time():
    """播放时新建的缓冲以前没记创建时间，按时间的清理永远清不到它们"""
    async def run():
        srv = _dlna()
        srv.create_proxy_url("http://192.0.2.1/a.flac")
        bid = srv._url_to_buffer["http://192.0.2.1/a.flac"]
        assert bid in srv._buffer_created_time, "播放新建的缓冲没记创建时间"
        srv._cleanup_all_buffers()
    asyncio.run(run())


def test_dlna_too_big_redirects_instead_of_buffering():
    """太大的文件不整首放进内存：直接让音箱去原地址拉"""
    from miair.dlna import media_buffer as mb

    async def run():
        big = b"\x00" * (3 * 1024 * 1024)
        app = web.Application()

        async def song(request):
            return web.Response(body=big, content_type="audio/flac")
        app.router.add_route("*", "/big.flac", song)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/big.flac"
        old = getattr(mb, "_MAX_BYTES", None)
        mb._MAX_BYTES = 1024 * 1024
        try:
            buf = mb.MediaBuffer(url)
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                await buf.start_download(s)
                await buf.wait_for_completion(timeout=20)
            assert len(buf.data) <= mb._MAX_BYTES, f"太大的文件还是整首进了内存: {len(buf.data)}"
            assert buf.error == mb.TOO_BIG, buf.error
        finally:
            if old is None:
                del mb._MAX_BYTES
            else:
                mb._MAX_BYTES = old
            await runner.cleanup()
    asyncio.run(run())


def test_dlna_wait_timeout_cancels_download():
    """等下载超时以后要把下载停掉：以前还在后台接着下，手机一重试，内存里就是两份"""
    from miair.dlna import media_buffer as mb

    async def run():
        buf = mb.MediaBuffer("http://192.0.2.1/slow.flac")

        async def forever():
            await asyncio.sleep(3600)
        buf._download_task = asyncio.create_task(forever())
        await buf.wait_for_completion(timeout=0.05)
        await asyncio.sleep(0)
        assert buf._download_task.cancelled() or buf._download_task.done(), "超时后下载还在跑"
    asyncio.run(run())
