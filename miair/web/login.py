"""网页登录保护

管理员账号密码由环境变量给：MIAIR_ADMIN_USER（默认 admin）、MIAIR_ADMIN_PASSWORD。
没设密码就不开登录（和以前一样谁都能进，启动时警告一句）。

- 登录后发一个 Cookie：用户名 + HMAC(密钥, 用户名 + 密码指纹)。密钥随机生成存在配置目录，
  重启后仍然有效；改了密码，指纹变了，旧 Cookie 立刻失效。
- 同一来源连续错 5 次锁 2 分钟。
- 本机（127.0.0.1）来的请求不拦：容器健康检查要用 /api/status。
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
import time

from aiohttp import web

log = logging.getLogger("miair")

COOKIE_NAME = "miair_session"
COOKIE_MAX_AGE = 30 * 24 * 3600
MAX_FAILS = 5
LOCK_SEC = 120
# 登录页要显示图标；导航页（Sun-Panel 等）没登录也要能拿到网站图标
OPEN_PATHS = {"/login", "/api/login", "/static/weblogo.png", "/favicon.ico"}


LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MiAir 登录</title>
<link rel="icon" type="image/png" href="/static/weblogo.png">
<link rel="apple-touch-icon" href="/static/weblogo.png">
<style>
:root { color-scheme: light dark; --bg:#f2f2f7; --card:#fff; --fg:#1c1c1e; --sub:#6b6b72; --line:rgba(60,60,67,.14);
        --field:#f2f2f7; --acc:#0a7aff; --ring:rgba(10,122,255,.25); }
@media (prefers-color-scheme: dark) { :root { --bg:#000; --card:#1c1c1e; --fg:#f2f2f7; --sub:#a1a1a8;
        --line:rgba(84,84,88,.5); --field:#2c2c2e; --acc:#3d9bff; --ring:rgba(61,155,255,.3); } }
* { box-sizing: border-box; }
body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
       background:var(--bg); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }
form { width:min(340px, 90vw); background:var(--card); border-radius:16px; padding:28px 24px;
       box-shadow:0 1px 2px rgba(0,0,0,.04); }
.logo { width:48px; height:48px; border-radius:12px; display:block; margin-bottom:12px; }
h1 { margin:0 0 4px; font-size:22px; }
p.sub { margin:0 0 20px; color:var(--sub); font-size:14px; }
label { display:block; font-size:13px; color:var(--sub); margin:12px 0 6px; }
input { width:100%; padding:11px 12px; font-size:16px; border:1px solid var(--line); border-radius:10px;
        background:var(--field); color:var(--fg); outline:none; font-family:inherit; }
input:focus { border-color:var(--acc); box-shadow:0 0 0 3px var(--ring); }
button { width:100%; margin-top:20px; padding:12px; font-size:16px; font-weight:600; border:0; border-radius:10px;
         background:var(--acc); color:#fff; cursor:pointer; font-family:inherit; }
button:disabled { opacity:.6; }
#err { min-height:20px; margin-top:12px; color:#e5484d; font-size:14px; }
</style></head>
<body>
<form id="f">
  <img class="logo" src="./static/weblogo.png" alt="">
  <h1>MiAir</h1>
  <p class="sub">登录后才能管理</p>
  <label for="u">用户名</label>
  <input id="u" name="username" autocomplete="username" required>
  <label for="p">密码</label>
  <input id="p" name="password" type="password" autocomplete="current-password" required>
  <button id="b" type="submit">登录</button>
  <div id="err"></div>
</form>
<script>
document.getElementById('f').addEventListener('submit', async function (e) {
  e.preventDefault();
  var b = document.getElementById('b'), err = document.getElementById('err');
  b.disabled = true; err.textContent = '';
  try {
    var r = await fetch('./api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: document.getElementById('u').value, password: document.getElementById('p').value }) });
    var d = await r.json();
    if (r.ok && d.ok) { location.href = './'; return; }
    err.textContent = d.error || '登录失败';
  } catch (x) { err.textContent = '连不上服务'; }
  b.disabled = false;
});
</script>
</body></html>
"""


def _fingerprint(user: str, password: str) -> str:
    return hashlib.sha256(f"{user}\0{password}".encode()).hexdigest()


def _load_secret(conf_dir: str) -> bytes:
    path = os.path.join(conf_dir or ".", ".web_secret")
    try:
        with open(path, "rb") as f:
            data = f.read()
        if len(data) >= 32:
            return data
    except OSError:
        pass
    data = secrets.token_bytes(32)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        os.chmod(path, 0o600)
    except OSError as e:
        log.warning(f"网页登录密钥存不下来（{e}），重启后要重新登录")
    return data


def _is_loopback(request: web.Request) -> bool:
    try:
        return ipaddress.ip_address(request.remote or "").is_loopback
    except ValueError:
        return False


class WebLogin:
    def __init__(self, conf_dir: str, user: str | None = None, password: str | None = None,
                 trust_loopback: bool = True):
        self.trust_loopback = trust_loopback
        self.user = (user if user is not None else os.getenv("MIAIR_ADMIN_USER", "")) or "admin"
        self.password = password if password is not None else os.getenv("MIAIR_ADMIN_PASSWORD", "")
        self.enabled = bool(self.password)
        self._secret = _load_secret(conf_dir) if self.enabled else b""
        self._fails: dict[str, tuple[int, float]] = {}   # 来源 → (连错次数, 锁到什么时候)
        if not self.enabled:
            log.warning("网页没有设置登录密码（MIAIR_ADMIN_PASSWORD），局域网里谁都能打开管理页面")

    # ---- Cookie ----

    def _token(self) -> str:
        mac = hmac.new(self._secret, _fingerprint(self.user, self.password).encode(), hashlib.sha256)
        return f"{self.user}:{mac.hexdigest()}"

    def is_logged_in(self, request: web.Request) -> bool:
        got = request.cookies.get(COOKIE_NAME, "")
        return bool(got) and hmac.compare_digest(got, self._token())

    # ---- 限流 ----

    def _locked_for(self, who: str) -> float:
        n, until = self._fails.get(who, (0, 0.0))
        return max(0.0, until - time.time())

    def _fail(self, who: str):
        n, until = self._fails.get(who, (0, 0.0))
        if until and until <= time.time():
            n = 0                      # 上一轮锁过期了，重新数
        n += 1
        self._fails[who] = (n, time.time() + LOCK_SEC if n >= MAX_FAILS else 0.0)

    # ---- 路由 ----

    async def handle_login_page(self, request: web.Request):
        if not self.enabled or self.is_logged_in(request):
            raise web.HTTPFound("./")
        return web.Response(text=LOGIN_HTML, content_type="text/html",
                            headers={"Cache-Control": "no-cache"})

    async def handle_login(self, request: web.Request):
        if not self.enabled:
            return web.json_response({"ok": True})
        who = request.remote or "?"
        wait = self._locked_for(who)
        if wait > 0:
            return web.json_response({"ok": False, "error": f"错太多次了，{int(wait) + 1} 秒后再试"}, status=429)
        try:
            body = await request.json()
        except Exception:
            body = {}
        user = str(body.get("username", ""))
        password = str(body.get("password", ""))
        ok = hmac.compare_digest(user.encode(), self.user.encode()) & \
            hmac.compare_digest(password.encode(), self.password.encode())
        if not ok:
            self._fail(who)
            log.warning(f"网页登录失败（来自 {who}）")
            return web.json_response({"ok": False, "error": "用户名或密码不对"}, status=401)
        self._fails.pop(who, None)
        resp = web.json_response({"ok": True})
        resp.set_cookie(COOKIE_NAME, self._token(), max_age=COOKIE_MAX_AGE,
                        httponly=True, samesite="Lax", path="/")
        return resp

    async def handle_logout(self, request: web.Request):
        resp = web.json_response({"ok": True})
        resp.del_cookie(COOKIE_NAME, path="/")
        return resp

    async def handle_favicon(self, request: web.Request):
        # 很多导航页 / 浏览器直接要 /favicon.ico；以前这条被转去登录页，拿到的是网页不是图
        return web.FileResponse(os.path.join(os.path.dirname(__file__), "static", "weblogo.png"),
                                headers={"Content-Type": "image/png", "Cache-Control": "max-age=86400"})

    @web.middleware
    async def middleware(self, request: web.Request, handler):
        if (not self.enabled or request.path in OPEN_PATHS
                or (self.trust_loopback and _is_loopback(request))
                or self.is_logged_in(request)):
            return await handler(request)
        if request.path.startswith("/api/"):
            return web.json_response({"ok": False, "error": "请先登录"}, status=401)
        raise web.HTTPFound("/login")

    def setup(self, web_app: web.Application):
        web_app.middlewares.append(self.middleware)
        web_app.router.add_get("/login", self.handle_login_page)
        web_app.router.add_post("/api/login", self.handle_login)
        web_app.router.add_post("/api/logout", self.handle_logout)
        web_app.router.add_get("/favicon.ico", self.handle_favicon)
