"""第 2 轮：网页登录的几处安全问题

1. 同一个地址并发发一堆登录请求，以前"锁没锁"在算密码之前就查完了，
   一下能试远超 5 次；算密码还挤占默认线程池（AirPlay/DLNA 的读写也用它）。
2. Cookie 里没有时间，偷到一次永远能用；按"退出"也只是删了自己这边的 Cookie，
   别人手里那份照样能进。
"""

import asyncio
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiohttp  # noqa: E402

from miair.web import login as lg  # noqa: E402
from test_web_login import _serve  # noqa: E402


def test_concurrent_logins_cannot_bypass_lock():
    async def run():
        with tempfile.TemporaryDirectory() as d:
            wl = lg.WebLogin(d, "admin", "pw1", trust_loopback=False)
            calls = []
            orig = wl._check

            def slow_check(u, p):
                calls.append(threading.current_thread().name)
                time.sleep(0.05)
                return orig(u, p)
            wl._check = slow_check
            runner, base = await _serve(wl)
            try:
                async with aiohttp.ClientSession() as http:
                    async def one():
                        async with http.post(base + "/api/login",
                                             json={"username": "admin", "password": "x"}) as r:
                            return r.status
                    st = await asyncio.gather(*[one() for _ in range(20)])
            finally:
                await runner.cleanup()
            assert len(calls) <= lg.MAX_FAILS, f"并发 20 次实际验了 {len(calls)} 次密码"
            assert all(s in (401, 429) for s in st), st
            # 算密码不占默认线程池
            assert calls and all(n.startswith("miair-login") for n in calls), calls
    asyncio.run(run())


def _cookie_after_login(base, http):
    async def go():
        async with http.post(base + "/api/login", json={"username": "admin", "password": "pw1"}) as r:
            assert r.status == 200
        return r.cookies[lg.COOKIE_NAME].value
    return go()


def test_cookie_expires():
    async def run():
        with tempfile.TemporaryDirectory() as d:
            wl = lg.WebLogin(d, "admin", "pw1", trust_loopback=False)
            runner, base = await _serve(wl)
            real = time.time
            try:
                async with aiohttp.ClientSession() as http:
                    tok = await _cookie_after_login(base, http)
                    hdr = {"Cookie": f"{lg.COOKIE_NAME}={tok}"}
                    async with http.get(base + "/api/status", headers=hdr) as r:
                        assert r.status == 200
                    lg.time.time = lambda: real() + lg.COOKIE_MAX_AGE + 60
                    async with http.get(base + "/api/status", headers=hdr) as r:
                        assert r.status == 401, "过期的 Cookie 还能用"
            finally:
                lg.time.time = real
                await runner.cleanup()
    asyncio.run(run())


def test_logout_invalidates_cookie_even_after_restart():
    async def run():
        with tempfile.TemporaryDirectory() as d:
            wl = lg.WebLogin(d, "admin", "pw1", trust_loopback=False)
            runner, base = await _serve(wl)
            try:
                async with aiohttp.ClientSession() as http:
                    tok = await _cookie_after_login(base, http)
                    hdr = {"Cookie": f"{lg.COOKIE_NAME}={tok}"}
                    other = await _cookie_after_login(base, http)   # 另一台设备的登录
                    async with http.post(base + "/api/logout", headers=hdr) as r:
                        assert r.status == 200
                    async with http.get(base + "/api/status", headers=hdr) as r:
                        assert r.status == 401, "退出后旧 Cookie 还能用"
                    async with http.get(base + "/api/status",
                                        headers={"Cookie": f"{lg.COOKIE_NAME}={other}"}) as r:
                        assert r.status == 200, "退出一台把别的设备也踢了"
            finally:
                await runner.cleanup()
            # 重启后退出过的那个还是不能用
            wl2 = lg.WebLogin(d, "admin", "pw1", trust_loopback=False)
            runner, base = await _serve(wl2)
            try:
                async with aiohttp.ClientSession() as http:
                    async with http.get(base + "/api/status", headers=hdr) as r:
                        assert r.status == 401, "重启后退出过的 Cookie 又能用了"
            finally:
                await runner.cleanup()
    asyncio.run(run())
