"""小米凭证（serviceToken）过期后的重登。

.10 12-29 07:39：miservice 遇到 401 会把 token 清空再调 login()。原版 login() 手里没了 passToken，
就拿空账号空密码去登录，小米回“验证码输入错误”（87001），还把本地的凭证文件删了。
扫码 / Cookie 登录时应该拿 passToken 换新的 serviceToken。
"""
import asyncio
import inspect
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair import auth  # noqa: E402


def _fake_exchange(calls):
    async def fake(session, uid, ptk, dev_id, sid="micoapi"):
        calls.append((uid, ptk, dev_id, sid))
        return {"userId": uid, "passToken": ptk, "deviceId": dev_id,
                "ssecurity": "s", "serviceToken": "new", sid: ("s", "new")}
    return fake


def test_relogin_after_401_uses_pass_token_not_password():
    calls = []
    old = auth._exchange_pass_token
    auth._exchange_pass_token = _fake_exchange(calls)
    try:
        with tempfile.TemporaryDirectory() as d:
            store = os.path.join(d, ".mi.token")
            with open(store, "w") as f:
                json.dump({"userId": "1", "passToken": "ptk", "micoapi": ["s", "old"]}, f)
            acct = auth._PassTokenAccount(None, "", "", token_store=store)
            acct.set_pass_token("1", "ptk", "DEV")

            async def never(*a, **k):
                raise AssertionError("不该走账号密码登录")
            acct._serviceLogin = never
            acct.token = None                     # miservice 遇到 401 就是这样清空再 login
            ok = asyncio.run(acct.login("micoapi"))
            assert ok, "passToken 换凭证没被用上"
            assert calls == [("1", "ptk", "DEV", "micoapi")], calls
            assert acct.token["micoapi"][1] == "new"
            assert os.path.exists(store), "凭证文件被删了"
            with open(store) as f:
                assert json.load(f)["micoapi"][1] == "new"
    finally:
        auth._exchange_pass_token = old


def test_failed_exchange_keeps_token_file():
    async def boom(*a, **k):
        raise Exception("code 70016")
    old = auth._exchange_pass_token
    auth._exchange_pass_token = boom
    try:
        with tempfile.TemporaryDirectory() as d:
            store = os.path.join(d, ".mi.token")
            with open(store, "w") as f:
                json.dump({"userId": "1", "passToken": "ptk"}, f)
            acct = auth._PassTokenAccount(None, "", "", token_store=store)
            acct.set_pass_token("1", "ptk")
            acct.token = None
            assert asyncio.run(acct.login("micoapi")) is False
            assert os.path.exists(store), "换失败时把凭证文件删了"
    finally:
        auth._exchange_pass_token = old


def test_cookie_login_uses_pass_token_account():
    src = inspect.getsource(auth.AuthManager._do_login)
    assert "_PassTokenAccount(" in src and "set_pass_token(" in src
