"""第 2 轮：
1. 环境变量里的小米账号密码、自动识别出来的本机地址，以前一保存就写进 config.json，
   之后换网段、改环境变量都不再生效，密码也落了盘。
2. 扫码登录的会话：过期了 get 只返回 None 不清理，连着的 HTTP 会话一直挂着；
   请求小米没有总超时（默认 5 分钟）。
"""

import asyncio
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair.config import Config  # noqa: E402
from miair import qr_login  # noqa: E402


def test_env_and_detected_values_not_saved():
    with tempfile.TemporaryDirectory() as d:
        old = {k: os.environ.get(k) for k in ("MI_USER", "MI_PASS", "MIAIR_HOSTNAME")}
        os.environ["MI_USER"] = "env-user"
        os.environ["MI_PASS"] = "env-pass"
        os.environ["MIAIR_HOSTNAME"] = "192.0.2.7"
        try:
            c = Config(conf_path=d)
            assert c.account == "env-user" and c.hostname == "192.0.2.7"
            c.default_volume = 40
            c.save()
            data = json.load(open(c.config_file, encoding="utf-8"))
            assert data["account"] == "" and data["password"] == "", "环境变量里的账号密码被写进了配置文件"
            assert data["hostname"] == "", "环境变量/自动识别的地址被写进了配置文件"
            assert data["default_volume"] == 40
            # 网页上真改了账号，那就要存
            c.account = "web-user"
            c.save()
            assert json.load(open(c.config_file, encoding="utf-8"))["account"] == "web-user"
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_detected_hostname_not_saved():
    with tempfile.TemporaryDirectory() as d:
        old = os.environ.pop("MIAIR_HOSTNAME", None)
        orig = Config.__dict__["_detect_local_ip"]      # 原样的 staticmethod，还原时不能变成普通方法
        Config._detect_local_ip = staticmethod(lambda: "192.0.2.9")
        try:
            c = Config(conf_path=d)
            assert c.hostname == "192.0.2.9"
            c.save()
            assert json.load(open(c.config_file, encoding="utf-8"))["hostname"] == ""
        finally:
            Config._detect_local_ip = orig
            if old is not None:
                os.environ["MIAIR_HOSTNAME"] = old


def test_qr_expired_session_closed_and_timeout_set():
    async def run():
        m = qr_login.QRManager(ttl=1)
        s = m.start()
        assert s._session.timeout.total and s._session.timeout.total <= 20, "请求小米没有总超时"
        s.created_at = time.time() - 5
        assert m.get(s.sid) is None
        await asyncio.sleep(0.05)
        assert s.sid not in m._sessions, "过期的扫码会话没清掉"
        assert s._session.closed, "过期的扫码会话没关"
        await m.close_all()
    asyncio.run(run())
