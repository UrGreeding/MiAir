"""网页登录保护

管理员账号密码由环境变量给：MIAIR_ADMIN_USER（默认 admin）、MIAIR_ADMIN_PASSWORD。
没设密码就不开登录（和以前一样谁都能进，启动时警告一句）。

- 登录后发一个 Cookie：用户名 + HMAC(密钥, 用户名 + 密码指纹)。密钥随机生成存在配置目录，
  重启后仍然有效；改了密码，指纹变了，旧 Cookie 立刻失效。
- 同一来源连续错 5 次锁 2 分钟。
- 本机（127.0.0.1）来的请求不拦：容器健康检查要用 /api/status。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from aiohttp import web

log = logging.getLogger("miair")

COOKIE_NAME = "miair_session"
COOKIE_MAX_AGE = 30 * 24 * 3600
MAX_FAILS = 5
LOCK_SEC = 120
MAX_FAIL_KEYS = 1024              # 失败记录最多留这么多条（换着地址试也涨不上去）


def client_key(remote: str | None) -> str:
    """限流按什么算“同一个来源”：IPv4 按地址；IPv6 按 /64 网段（一个网段里地址能随便换）"""
    remote = remote or "?"
    try:
        ip = ipaddress.ip_address(remote)
    except ValueError:
        return remote
    if ip.version == 6:
        if ip.ipv4_mapped:                    # ::ffff:192.0.2.7 当 IPv4 算
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)
REVOKED_FILE = ".web_revoked"     # 按过"退出"的登录，到原本过期时间前都不认
MAX_CHECKING = 4                  # 同时最多验几个密码（每个来源最多 1 个）
# 算密码专用一个线程：PBKDF2 很费 CPU，挤进默认线程池会拖慢别的读写
_CHECK_POOL = ThreadPoolExecutor(1, thread_name_prefix="miair-login")
# 登录页要显示图标；导航页（Sun-Panel 等）没登录也要能拿到网站图标
OPEN_PATHS = {"/login", "/api/login", "/static/weblogo.png", "/favicon.ico"}
# 本机来的请求只放行健康检查（容器自己 curl 这个）。以前本机来的一律不用登录：
# 网络是 host 模式，同一台机器上的反向代理、别的容器都能直接改设置
LOOPBACK_OPEN = {("GET", "/api/status"), ("HEAD", "/api/status")}


def _cross_site(request: web.Request) -> bool:
    """改东西的请求（POST 等）是不是别的网页发来的：Origin 跟自己不是同一个地址（端口不同也算）。
    浏览器从别的网页发表单 / fetch 都会带 Origin；没带的（curl 之类）不算。"""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return False
    if request.headers.get("Sec-Fetch-Site", "") == "cross-site":
        return True
    origin = request.headers.get("Origin")
    if not origin:
        return False
    if origin == "null":
        return True
    return urlsplit(origin).netloc.lower() != (request.host or "").lower()


LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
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


CRED_FILE = "web_login.json"     # 网页上改过的用户名密码存这里（只存加盐哈希）；删掉就回到 .env 里的
PBKDF2_ROUNDS = 200_000


def _hash_pw(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS).hex()


def _load_cred(conf_dir: str) -> dict | None:
    try:
        with open(os.path.join(conf_dir or ".", CRED_FILE), encoding="utf-8") as f:
            d = json.load(f)
        if d.get("user") and d.get("salt") and d.get("hash"):
            return d
    except (OSError, ValueError):
        pass
    return None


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
        self.conf_dir = conf_dir
        self.user = (user if user is not None else os.getenv("MIAIR_ADMIN_USER", "")) or "admin"
        self.password = password if password is not None else os.getenv("MIAIR_ADMIN_PASSWORD", "")
        self._cred = _load_cred(conf_dir)       # 网页上改过的，优先用
        if self._cred:
            self.user = self._cred["user"]
        self.source = "web" if self._cred else ("env" if self.password else "none")
        self.enabled = bool(self._cred or self.password)
        self._secret = _load_secret(conf_dir) if self.enabled else b""
        self._fails: dict[str, tuple[int, float]] = {}   # 来源 → (连错次数, 锁到什么时候)
        self._checking: dict[str, int] = {}               # 来源 → 正在验的密码个数
        self._revoked = self._load_revoked()               # 签名 → 原本过期时间
        if not self.enabled:
            log.warning("网页没有设置登录密码（MIAIR_ADMIN_PASSWORD），局域网里谁都能打开管理页面")

    def _check_password(self, password: str) -> bool:
        if self._cred:
            got = _hash_pw(password, bytes.fromhex(self._cred["salt"]))
            return hmac.compare_digest(got, self._cred["hash"])
        return hmac.compare_digest(password.encode(), self.password.encode())

    def _check(self, user: str, password: str) -> bool:
        return hmac.compare_digest(user.encode(), self.user.encode()) & self._check_password(password)

    # ---- Cookie ----

    def _mac(self, issued: int, nonce: str) -> str:
        # 用户名密码一改，指纹就变，别的设备上的登录随之失效
        fp = self._cred["hash"] + self.user if self._cred else _fingerprint(self.user, self.password)
        return hmac.new(self._secret, f"{fp}|{issued}|{nonce}".encode(), hashlib.sha256).hexdigest()

    def _token(self, issued: int | None = None) -> str:
        """Cookie：用户名:签发时间:随机串:签名。签发时间也签进去，过期了不认；
        随机串让同一秒登录的两台设备拿到不同的 Cookie，退出一台不连累另一台"""
        issued = int(time.time()) if issued is None else issued
        nonce = secrets.token_hex(8)
        return f"{self.user}:{issued}:{nonce}:{self._mac(issued, nonce)}"

    def _verify(self, token: str) -> int | None:
        """对的话返回签发时间，不对返回 None"""
        parts = token.rsplit(":", 3)
        if len(parts) != 4 or parts[0] != self.user:
            return None
        try:
            issued = int(parts[1])
        except ValueError:
            return None
        now = time.time()
        if not (now - COOKIE_MAX_AGE < issued <= now + 60):
            return None
        if not hmac.compare_digest(parts[3], self._mac(issued, parts[2])):
            return None
        if parts[3] in self._revoked:
            return None
        return issued

    def is_logged_in(self, request: web.Request) -> bool:
        got = request.cookies.get(COOKIE_NAME, "")
        return bool(got) and self._verify(got) is not None

    # ---- 退出过的登录 ----

    def _revoked_path(self) -> str:
        return os.path.join(self.conf_dir or ".", REVOKED_FILE)

    def _load_revoked(self) -> dict[str, float]:
        try:
            with open(self._revoked_path(), encoding="utf-8") as f:
                d = json.load(f)
            now = time.time()
            return {k: float(v) for k, v in d.items() if float(v) > now}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def _revoke(self, token: str):
        issued = self._verify(token)
        if issued is None:
            return
        now = time.time()
        self._revoked = {k: v for k, v in self._revoked.items() if v > now}
        self._revoked[token.rsplit(":", 1)[1]] = issued + COOKIE_MAX_AGE
        try:
            tmp = self._revoked_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._revoked, f)
            os.replace(tmp, self._revoked_path())
        except OSError as e:
            log.warning(f"退出记录存不下来（{e}），重启后这次退出的登录会恢复有效")

    # ---- 限流 ----

    def _locked_for(self, who: str) -> float:
        n, until = self._fails.get(who, (0, 0.0))
        return max(0.0, until - time.time())

    async def _guarded_check(self, who: str, fn, *args) -> bool | None:
        """验密码。同一来源同时只验一个、全局最多 MAX_CHECKING 个；排不上返回 None。
        并发时以前每个请求都在"锁没锁"查完后才去算，一下能试很多次"""
        if self._checking.get(who) or sum(self._checking.values()) >= MAX_CHECKING:
            return None
        self._checking[who] = 1
        try:
            return await asyncio.get_running_loop().run_in_executor(_CHECK_POOL, fn, *args)
        finally:
            self._checking.pop(who, None)

    def _fail(self, who: str):
        n, until = self._fails.get(who, (0, 0.0))
        if until and until <= time.time():
            n = 0                      # 上一轮锁过期了，重新数
        n += 1
        self._fails[who] = (n, time.time() + LOCK_SEC if n >= MAX_FAILS else 0.0)
        if len(self._fails) > MAX_FAIL_KEYS:
            # 先清没在锁着的，还多就清最老的（dict 按加入顺序）
            now = time.time()
            for k in [k for k, (_, u) in self._fails.items() if u <= now and k != who]:
                del self._fails[k]
                if len(self._fails) <= MAX_FAIL_KEYS // 2:
                    break
            while len(self._fails) > MAX_FAIL_KEYS:
                del self._fails[next(iter(self._fails))]

    # ---- 路由 ----

    async def handle_login_page(self, request: web.Request):
        if not self.enabled or self.is_logged_in(request):
            raise web.HTTPFound("./")
        return web.Response(text=LOGIN_HTML, content_type="text/html",
                            headers={"Cache-Control": "no-cache"})

    async def handle_login(self, request: web.Request):
        if not self.enabled:
            return web.json_response({"ok": True})
        who = client_key(request.remote)
        wait = self._locked_for(who)
        if wait > 0:
            return web.json_response({"ok": False, "error": f"错太多次了，{int(wait) + 1} 秒后再试"}, status=429)
        try:
            body = await request.json()
        except Exception:
            body = {}
        user = str(body.get("username", ""))
        password = str(body.get("password", ""))
        # PBKDF2 20 万轮在慢 ARM 上要几百毫秒，放到专用线程里算，别卡住整个程序（AirPlay 声音会顿）
        ok = await self._guarded_check(who, self._check, user, password)
        if ok is None:
            return web.json_response({"ok": False, "error": "正在验证上一次，稍等再试"}, status=429)
        if not ok:
            self._fail(who)
            log.warning(f"网页登录失败（来自 {who}）")
            return web.json_response({"ok": False, "error": "用户名或密码不对"}, status=401)
        self._fails.pop(who, None)
        resp = web.json_response({"ok": True})
        resp.set_cookie(COOKIE_NAME, self._token(), max_age=COOKIE_MAX_AGE,
                        httponly=True, samesite="Lax", path="/")
        return resp

    def set_credentials(self, user: str, password: str):
        """存网页上改的用户名密码（加盐哈希，文件只有自己能读），立刻生效"""
        salt = secrets.token_bytes(16)
        cred = {"user": user, "salt": salt.hex(), "hash": _hash_pw(password, salt)}
        path = os.path.join(self.conf_dir or ".", CRED_FILE)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cred, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        self._cred, self.user, self.source = cred, user, "web"
        if not self.enabled:
            self._secret = _load_secret(self.conf_dir)
            self.enabled = True

    async def handle_change(self, request: web.Request):
        """改网页登录的用户名密码。已经有密码时要先输对现在的密码（连错照样会锁）"""
        who = client_key(request.remote)
        wait = self._locked_for(who)
        if wait > 0:
            return web.json_response({"ok": False, "error": f"错太多次了，{int(wait) + 1} 秒后再试"}, status=429)
        try:
            body = await request.json()
        except Exception:
            body = {}
        current = str(body.get("current_password", ""))
        user = str(body.get("username", "")).strip()
        new = str(body.get("new_password", ""))
        if self.enabled:
            ok = await self._guarded_check(who, self._check_password, current)
            if ok is None:
                return web.json_response({"ok": False, "error": "正在验证上一次，稍等再试"}, status=429)
        if self.enabled and not ok:
            self._fail(who)
            log.warning(f"改网页密码时现在的密码不对（来自 {who}）")
            return web.json_response({"ok": False, "error": "现在的密码不对"}, status=401)
        if not user or len(user) > 32 or any(c in user for c in ":\r\n"):
            return web.json_response({"ok": False, "error": "用户名不能空着，最多 32 个字，不能有冒号"}, status=400)
        if len(new) < 6:
            return web.json_response({"ok": False, "error": "新密码至少 6 位"}, status=400)
        self._fails.pop(who, None)
        try:
            await asyncio.to_thread(self.set_credentials, user, new)
        except OSError as e:
            return web.json_response({"ok": False, "error": f"存不下来：{e}"}, status=500)
        log.info(f"网页登录的用户名密码改了（用户名 {user}），别的设备要重新登录")
        resp = web.json_response({"ok": True, "user": user})
        resp.set_cookie(COOKIE_NAME, self._token(), max_age=COOKIE_MAX_AGE,   # 自己这台不用重新登录
                        httponly=True, samesite="Lax", path="/")
        return resp

    async def handle_logout(self, request: web.Request):
        got = request.cookies.get(COOKIE_NAME, "")
        if got:
            self._revoke(got)       # 只作废这一份，别的设备不受影响
        resp = web.json_response({"ok": True})
        resp.del_cookie(COOKIE_NAME, path="/")
        return resp

    async def handle_favicon(self, request: web.Request):
        # 很多导航页 / 浏览器直接要 /favicon.ico；以前这条被转去登录页，拿到的是网页不是图
        return web.FileResponse(os.path.join(os.path.dirname(__file__), "static", "weblogo.png"),
                                headers={"Content-Type": "image/png", "Cache-Control": "max-age=86400"})

    @web.middleware
    async def middleware(self, request: web.Request, handler):
        if _cross_site(request):
            log.warning(f"拒绝别的网页发来的 {request.method} {request.path}"
                        f"（Origin {request.headers.get('Origin', '?')}）")
            return web.json_response({"ok": False, "error": "不接受别的网页发来的请求"}, status=403)
        if (not self.enabled or request.path in OPEN_PATHS
                or (self.trust_loopback and (request.method, request.path) in LOOPBACK_OPEN
                    and _is_loopback(request))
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
        web_app.router.add_post("/api/web-login", self.handle_change)
        web_app.router.add_get("/favicon.ico", self.handle_favicon)
