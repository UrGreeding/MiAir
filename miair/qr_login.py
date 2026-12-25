"""小米扫码登录：协议直连 account.xiaomi.com 长轮询。

照搬 ranqingwen/miair-new 的 backend/app/xiaomi/qr.py（同一套流程），换到的 passToken / userId
写进 config.cookie，后面照原来的 cookie 登录走（auth.py 用 passToken 换 micoapi serviceToken）。

流程
  1. GET /pass/serviceLogin?sid=mijia  取 _sign / qs / callback
  2. GET /longPolling/loginUrl         取 qr(二维码图地址) / lp(长轮询地址)
  3. GET lp                            米家 App 确认后返回 passToken + userId
  4. 拼成 cookie 存进配置，重启后由 AuthManager 换 serviceToken
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import quote

import aiohttp

log = logging.getLogger("miair")

ACCOUNT = "https://account.xiaomi.com"
QR_SID = "mijia"
UA_TMPL = "Android-7.1.1-1.0.0-ONEPLUS A3010-136-%s APP/xiaomi.smarthome APPV/62830"

WAITING, CONFIRMED, EXPIRED, FAILED = "waiting", "confirmed", "expired", "failed"


def _strip(body: str) -> str:
    return body.replace("&&&START&&&", "").strip()


def _s(obj: dict, key: str, default: str = "") -> str:
    v = obj.get(key)
    if v is None:
        return default
    return str(int(v)) if isinstance(v, (int, float)) else str(v)


class QRSession:
    def __init__(self) -> None:
        self.sid = secrets.token_urlsafe(12)
        self.device_id = secrets.token_hex(16)
        self.ua = UA_TMPL % self.device_id
        self.state = WAITING
        self.poll_url = ""
        self.qr_url = ""
        self.created_at = time.time()
        self.pass_token = ""
        self.user_id = ""
        self.c_user_id = ""
        # 默认没有总超时（5 分钟），小米那边卡住时网页会一直转圈
        self._session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True),
                                              timeout=aiohttp.ClientTimeout(total=15))

    async def fetch_code(self) -> dict | None:
        headers = {"User-Agent": self.ua,
                   "Cookie": f"sdkVersion=3.8.6; deviceId={self.device_id}"}
        async with self._session.get(
            f"{ACCOUNT}/pass/serviceLogin?sid={QR_SID}&_json=true", headers=headers
        ) as r:
            data = json.loads(_strip(await r.text()))

        sign, qs, callback = _s(data, "_sign"), _s(data, "qs"), _s(data, "callback")
        if not (sign and qs and callback):
            return None

        params = "&".join([
            "_qrsize=240", f"qs={quote(qs)}", f"sid={QR_SID}",
            f"_sign={quote(sign)}", f"callback={quote(callback)}", "_json=true",
            f"_dc={int(time.time() * 1000)}",
        ])
        async with self._session.get(
            f"{ACCOUNT}/longPolling/loginUrl?{params}",
            headers={"User-Agent": self.ua},
        ) as r:
            code = json.loads(_strip(await r.text()))

        if int(code.get("code", 0)) != 0:
            log.warning("二维码获取失败: %s", code.get("desc"))
            return None
        lp = _s(code, "lp")
        if not lp:
            return None
        self.poll_url = lp
        self.qr_url = _s(code, "qr") or _s(code, "loginUrl")
        return {"sid": self.sid,
                "qr_url": self.qr_url,
                "login_url": _s(code, "loginUrl")}

    async def fetch_image(self) -> tuple[bytes, str]:
        """把二维码图片抓回来给浏览器。

        小米返回的图地址对 referer / cookie 敏感，直接让 <img> 去拉经常裂图，
        所以统一由服务端代理一次（顺带避免浏览器直连小米）。
        """
        if not self.qr_url:
            raise RuntimeError("二维码地址为空")
        async with self._session.get(
            self.qr_url,
            headers={"User-Agent": self.ua, "Referer": ACCOUNT},
        ) as r:
            if r.status >= 400:
                raise RuntimeError(f"取二维码图片失败: HTTP {r.status}")
            data = await r.read()
            ctype = r.headers.get("Content-Type", "image/png")
        if not data:
            raise RuntimeError("二维码图片为空")
        return data, ctype

    async def poll(self) -> dict[str, Any]:
        if not self.poll_url:
            return {"state": FAILED, "message": "尚未获取二维码"}
        try:
            async with self._session.get(
                self.poll_url,
                headers={"User-Agent": self.ua},
                timeout=aiohttp.ClientTimeout(total=35),
            ) as r:
                if r.status == 403:
                    self.state = EXPIRED
                    return {"state": EXPIRED, "message": "二维码已过期"}
                if r.status >= 400:
                    return {"state": FAILED, "message": f"HTTP {r.status}"}
                data = json.loads(_strip(await r.text()))
        except asyncio.TimeoutError:
            return {"state": WAITING, "message": "等待扫码"}
        except Exception as exc:
            return {"state": FAILED, "message": f"轮询异常: {exc}"}

        if int(data.get("code", 0)) != 0:
            self.state = EXPIRED
            return {"state": EXPIRED, "message": f"二维码失效: {data.get('desc')}"}

        pass_token, user_id = _s(data, "passToken"), _s(data, "userId")
        if not (pass_token and user_id):
            return {"state": WAITING, "message": "已扫码，请在手机上确认"}

        self.pass_token, self.user_id, self.state = pass_token, user_id, CONFIRMED
        # cUserId 是换 serviceToken 时小米要看的另一个 cookie，有就带上
        self.c_user_id = _s(data, "cUserId")
        return {"state": CONFIRMED, "message": "登录成功", "user_id": user_id}

    def cookie(self) -> str:
        """存进 config.cookie 的格式（auth.parse_cookie_string 认得）"""
        return f"userId={self.user_id}; passToken={self.pass_token}; deviceId={self.device_id}"

    async def close(self) -> None:
        try:
            await self._session.close()
        except Exception:
            pass


class QRManager:
    def __init__(self, ttl: int = 300) -> None:
        self._sessions: dict[str, QRSession] = {}
        self.ttl = ttl

    def start(self) -> QRSession:
        self._gc()
        s = QRSession()
        self._sessions[s.sid] = s
        return s

    def get(self, sid: str) -> QRSession | None:
        self._gc()          # 过期的顺手关掉，不然一直挂着连接
        return self._sessions.get(sid)

    async def finish(self, sid: str) -> None:
        s = self._sessions.pop(sid, None)
        if s:
            await s.close()

    def _gc(self) -> None:
        now = time.time()
        for sid in [k for k, v in self._sessions.items() if now - v.created_at > self.ttl]:
            s = self._sessions.pop(sid, None)
            if s:
                asyncio.create_task(s.close())

    async def close_all(self) -> None:
        for s in list(self._sessions.values()):
            await s.close()
        self._sessions.clear()
