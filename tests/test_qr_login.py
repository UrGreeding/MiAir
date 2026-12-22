"""扫码登录：假的小米账号服务器走一遍 取码 → 取图 → 等待 → 确认，确认后凭据存进 config.cookie

不连真小米。网页接口（/api/qr/*）也走一遍，重启进程换成空操作。
"""

import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from miair import qr_login  # noqa: E402
from miair.auth import parse_cookie_string  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\nfake"


class FakeAccount:
    """模拟 account.xiaomi.com：前 polls_waiting 次长轮询返回“还没确认”，之后返回凭据"""

    def __init__(self, polls_waiting=1, expire=False):
        self.polls_waiting = polls_waiting
        self.expire = expire
        self.polls = 0
        self.base = ""

    def app(self):
        a = web.Application()
        a.router.add_get("/pass/serviceLogin", self.service_login)
        a.router.add_get("/longPolling/loginUrl", self.login_url)
        a.router.add_get("/qr.png", self.qr_png)
        a.router.add_get("/lp", self.lp)
        return a

    @staticmethod
    def _wrap(obj):
        return web.Response(text="&&&START&&&" + json.dumps(obj))

    async def service_login(self, request):
        assert request.query["sid"] == "mijia"
        assert "deviceId=" in request.headers.get("Cookie", "")
        return self._wrap({"_sign": "S", "qs": "%3Fsid%3Dmijia", "callback": "https://cb"})

    async def login_url(self, request):
        assert request.query["_sign"] == "S"
        return self._wrap({"code": 0, "qr": self.base + "/qr.png", "lp": self.base + "/lp",
                           "loginUrl": "https://account.xiaomi.com/xx"})

    async def qr_png(self, request):
        return web.Response(body=PNG, content_type="image/png")

    async def lp(self, request):
        self.polls += 1
        if self.expire:
            return web.Response(status=403)
        if self.polls <= self.polls_waiting:
            return self._wrap({"code": 0})
        return self._wrap({"code": 0, "passToken": "PT-secret", "userId": 12345678, "cUserId": "cu"})


async def _serve(fake):
    runner = web.AppRunner(fake.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    fake.base = f"http://127.0.0.1:{port}"
    return runner


def test_parse_cookie_with_device_id():
    d = parse_cookie_string("userId=1; passToken=abc==; deviceId=DEADBEEF; other=x")
    assert d == {"userId": "1", "passToken": "abc==", "deviceId": "DEADBEEF"}


def test_qr_session_flow():
    async def go():
        fake = FakeAccount(polls_waiting=1)
        runner = await _serve(fake)
        old = qr_login.ACCOUNT
        qr_login.ACCOUNT = fake.base
        mgr = qr_login.QRManager()
        try:
            s = mgr.start()
            code = await s.fetch_code()
            assert code and code["qr_url"].endswith("/qr.png")
            img, ctype = await s.fetch_image()
            assert img == PNG and ctype.startswith("image/png")
            r1 = await s.poll()
            assert r1["state"] == qr_login.WAITING
            r2 = await s.poll()
            assert r2["state"] == qr_login.CONFIRMED
            ck = parse_cookie_string(s.cookie())
            assert ck["userId"] == "12345678" and ck["passToken"] == "PT-secret"
            assert ck["deviceId"] == s.device_id
            await mgr.finish(s.sid)
            assert mgr.get(s.sid) is None
        finally:
            qr_login.ACCOUNT = old
            await mgr.close_all()
            await runner.cleanup()
    asyncio.run(go())


def test_qr_expired():
    async def go():
        fake = FakeAccount(expire=True)
        runner = await _serve(fake)
        old = qr_login.ACCOUNT
        qr_login.ACCOUNT = fake.base
        mgr = qr_login.QRManager()
        try:
            s = mgr.start()
            assert await s.fetch_code()
            r = await s.poll()
            assert r["state"] == qr_login.EXPIRED
        finally:
            qr_login.ACCOUNT = old
            await mgr.close_all()
            await runner.cleanup()
    asyncio.run(go())


def test_web_api_qr_saves_cookie_and_restarts():
    from miair.config import Config
    from miair.web import api

    class App:
        dlna_running = False
        renderers = {}

    async def go(conf_dir):
        fake = FakeAccount(polls_waiting=0)
        fake_runner = await _serve(fake)
        old_acc, old_restart = qr_login.ACCOUNT, api._restart_process
        restarted = []
        qr_login.ACCOUNT = fake.base
        api._restart_process = lambda: restarted.append(1)
        config = Config(conf_path=conf_dir, cookie="")
        config.save()
        web_runner = web.AppRunner(api.create_web_app(config, App()))
        await web_runner.setup()
        site = web.TCPSite(web_runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        try:
            async with aiohttp.ClientSession() as http:
                async with http.post(base + "/api/qr/start") as r:
                    start = await r.json()
                assert start["ok"] and start["sid"]
                async with http.get(base + "/api/qr/image", params={"sid": start["sid"]}) as r:
                    assert r.status == 200 and await r.read() == PNG
                async with http.post(base + "/api/qr/poll", json={"sid": "nope"}) as r:
                    assert (await r.json())["state"] == "expired"
                async with http.post(base + "/api/qr/poll", json={"sid": start["sid"]}) as r:
                    res = await r.json()
                assert res["state"] == "confirmed", res
                await asyncio.sleep(0.8)
                assert restarted, "确认后要重启进程让新凭据生效"
                saved = json.load(open(os.path.join(conf_dir, "config.json"), encoding="utf-8"))
                ck = parse_cookie_string(saved["cookie"])
                assert ck["userId"] == "12345678" and ck["passToken"] == "PT-secret" and ck["deviceId"]
                # 设置接口不能把 passToken 明文吐出来
                async with http.get(base + "/api/setting") as r:
                    st = await r.json()
                assert "PT-secret" not in json.dumps(st)
                assert "airplay_mode" in st and "airplay2_latency_offset" in st
                # 在线更新在 Docker 里拒绝（会拿上游源码覆盖 fork）
                old_docker = api._is_docker
                api._is_docker = lambda: True
                try:
                    async with http.post(base + "/api/update") as r:
                        assert r.status == 400
                finally:
                    api._is_docker = old_docker
        finally:
            qr_login.ACCOUNT, api._restart_process = old_acc, old_restart
            await web_runner.cleanup()
            await fake_runner.cleanup()

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(go(d))
