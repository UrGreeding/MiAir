"""小米账号认证管理"""

import asyncio
import time
import base64
import hashlib
import json
import logging
import os
import re
from urllib import parse

import aiohttp
from miservice import MiAccount, MiIOService, MiNAService

from miair.config import Config

log = logging.getLogger("miair")

APP_UA = "APP/com.xiaomi.mihome APPV/60209 iosPassportSDK/3.9.0 iOS/17.5.1"


def parse_cookie_string(cookie_str: str) -> dict:
    """解析 cookie 字符串，提取 userId、passToken（扫码登录的还有 deviceId）"""
    result = {}
    for item in cookie_str.split(";"):
        item = item.strip()
        if "=" in item:
            key, value = item.split("=", 1)
            key = key.strip()
            value = value.strip()
            if key in ("userId", "passToken", "deviceId"):
                result[key] = value
    return result


class DeviceListError(Exception):
    """取设备列表出错（不是列表为空）"""


def _is_network_error(e: BaseException) -> bool:
    """连不上、超时、断开这类网络问题"""
    return isinstance(e, (aiohttp.ClientConnectionError, aiohttp.ServerTimeoutError,
                          asyncio.TimeoutError, ConnectionError, OSError))


_PROCESS_START = time.monotonic()
# 程序起来多久之后登录失败才自动重启（防止重启一轮又失败、一直重启，网页都打不开）
AUTO_RESTART_MIN_UPTIME = 600


_ACCOUNT_LOGIN_FAILED = "小米账号登录失败（原因见上面 miservice 的日志）"


def should_restart_after_login_failure(err_code: str, err_msg: str, uptime: float) -> bool:
    """登录失败要不要自动重启：账号本身的问题（密码错、要验证码、要额外验证）重启也没用；
    别的错误（网络等）只在程序已经跑了一阵之后才重启"""
    if err_code in ("70016", "87001") or "captcha" in (err_msg or "").lower() or "userId" in (err_msg or ""):
        return False
    if _ACCOUNT_LOGIN_FAILED in (err_msg or ""):
        # miservice 的 login() 只回了 False、真正原因被它吞了（多半密码错 / 要验证码）：重启也没用
        return False
    return uptime >= AUTO_RESTART_MIN_UPTIME


async def _exchange_pass_token(session, uid, ptk, dev_id, sid="micoapi") -> dict:
    """拿 passToken 去小米换 serviceToken，成功返回 miservice 用的 token；失败抛异常"""
    headers = {"User-Agent": APP_UA}
    cookies = {"sdkVersion": "3.9", "deviceId": dev_id, "userId": str(uid), "passToken": str(ptk)}
    url = f"https://account.xiaomi.com/pass/serviceLogin?sid={sid}&_json=true"
    async with session.get(url, cookies=cookies, headers=headers) as r:
        raw = await r.read()
    text = raw.decode("utf-8", errors="ignore")
    if text.startswith("&&&START&&&"):
        text = text[11:]
    resp = json.loads(text)
    if resp.get("code") != 0:
        desc = resp.get("description") or resp.get("desc", "")
        raise Exception(f"passToken 换取小米 serviceToken 失败 (code {resp.get('code')}): {desc}")
    nonce, ssecurity = resp["nonce"], resp["ssecurity"]
    nsec = f"nonce={nonce}&{ssecurity}"
    client_sign = base64.b64encode(hashlib.sha1(nsec.encode()).digest()).decode()
    async with session.get(resp["location"] + "&clientSign=" + parse.quote(client_sign)) as r2:
        c = r2.cookies.get("serviceToken")
        if not c or not c.value:
            raise Exception("未在鉴权响应中提取到 serviceToken")
        service_token = c.value
    return {
        "userId": str(uid), "passToken": str(ptk), "deviceId": dev_id,
        "ssecurity": ssecurity, "serviceToken": service_token,
        sid: (ssecurity, service_token),
    }


class NotLoggedInError(Exception):
    """小米账号没登录上（登录失败后的退避期里），这次不调小米接口"""


class _GatedAccount(MiAccount):
    """miservice 每个请求发现没凭证或遇到 401 都会自己调 login()，绕过 AuthManager 的退避：
    凭证坏了时 AirPlay 每 3 秒、DLNA 每 5 秒查一次状态，每次都去小米登录，招风控。
    这里登录前先问 AuthManager 是不是在退避，失败也记进它的退避"""

    gate: "AuthManager | None" = None
    _relogin_lock: asyncio.Lock | None = None

    def _blocked(self) -> bool:
        g = self.gate
        return bool(g and g._in_login_backoff())

    def _note(self, ok: bool):
        g = self.gate
        # 已经被新登录换掉的旧账号（还有请求在路上）：它的结果不算，不能把刚登录好的标成没登录
        if g is None or g.account is not self:
            return
        g._logged_in = ok
        g._after_login_attempt()

    def _lock(self) -> asyncio.Lock:
        if self._relogin_lock is None:
            self._relogin_lock = asyncio.Lock()
        return self._relogin_lock

    async def login(self, sid):
        # 凭证过期时几个请求（AirPlay、DLNA 轮询、调音量）同时 401：一次只登一个，
        # 排到的看到别人已经登好就直接用，不然一次过期算成好几次失败、退避一下拉长
        async with self._lock():
            if self.token and sid in self.token:
                return True
            return await self._login_once(sid)

    async def _login_once(self, sid):
        if self._blocked():
            return False
        # 401 后 miservice 把 token 清成空，原版 login() 会随机一个新设备号：每次都像新手机登录
        if not self.token and getattr(self, "_last_dev_id", None):
            self.token = {"deviceId": self._last_dev_id}
        ok = await super().login(sid)
        if ok and self.token:
            self._last_dev_id = self.token.get("deviceId")
        self._note(ok)
        return ok


class _PassTokenAccount(_GatedAccount):
    """扫码 / Cookie 登录用的账号。miservice 遇到 401 会把 token 清空再调 login()：
    原版 login() 没了 passToken，就拿空账号空密码去登录（.10 12-29 07:39 小米回“验证码输入错误”），
    还把本地的凭证文件删了。这里改成拿 passToken 换新的 serviceToken"""

    def set_pass_token(self, uid, ptk, dev_id=None):
        self._uid, self._ptk = str(uid), str(ptk)
        self._dev_id = dev_id or hashlib.md5(f"miair_{uid}".encode()).hexdigest()[:16].upper()

    async def _login_once(self, sid):
        if self._blocked():
            return False
        try:
            tok = await _exchange_pass_token(self.session, self._uid, self._ptk, self._dev_id, sid)
        except Exception as e:
            log.warning(f"小米凭证失效，用 passToken 换新凭证没成功: {e}")
            self._note(False)
            return False
        self.token = tok
        if self.token_store:
            self.token_store.save_token(tok)
        log.info("小米凭证失效，已用 passToken 换到新的 serviceToken")
        self._note(True)
        return True


class AuthManager:
    """管理小米账号认证和设备服务"""

    def __init__(self, config: Config):
        self.config = config
        self.session: aiohttp.ClientSession | None = None
        self.account: MiAccount | None = None
        self.mina_service: MiNAService | None = None
        self.miio_service: MiIOService | None = None
        self._logged_in = False
        # 登录一次只让一个协程做：以前几个协程（放歌、查状态、取设备列表）同时发现掉线，
        # 各自登录，互相覆盖 account / session
        self._login_lock = asyncio.Lock()
        self._login_count = 0          # 每登录完一次加一，用来判断排队期间别人是不是刚登录过
        # 登录失败后退避：1、2、4… 分钟内不再向小米云登录（最长 10 分钟），成功清零。
        # 手机投着歌时每 5 秒查一次状态，以前每次都完整登录几次，账号密码模式容易被风控
        self._login_fail_n = 0
        self._skip_token_cache = False   # 下一次登录不用本地缓存的 serviceToken（它刚被小米判失效）
        self._last_login_from_cache = False   # 最近一次登录用的是不是本地缓存的 serviceToken
        self._login_retry_at = 0.0

    async def login(self):
        """登录小米账号并初始化服务（加锁；排队期间别人刚登录成功就不再重复登录）"""
        seen = self._login_count
        async with self._login_lock:
            if self._login_count != seen and self._logged_in and self.mina_service is not None:
                log.debug("等登录锁期间已有别的协程登录成功，跳过")
                return
            if self._in_login_backoff():
                return
            try:
                await self._do_login()
            finally:
                self._login_count += 1
                self._after_login_attempt()

    async def relogin_fresh(self):
        """小米说凭证失效（Login failed、401 之类）后重登：Cookie 模式不用本地缓存的
        serviceToken（就是失效的那份），拿 passToken 去换新的。
        排队期间别人已经登录过：那次换的是新凭证就不再登，读的是缓存就照样自己换"""
        seen = self._login_count
        async with self._login_lock:
            if (self._login_count != seen and self._logged_in and self.mina_service is not None
                    and not self._last_login_from_cache):
                return
            if self._in_login_backoff():
                return
            self._logged_in = False
            self._skip_token_cache = True
            try:
                await self._do_login()
            finally:
                self._skip_token_cache = False
                self._login_count += 1
                self._after_login_attempt()

    def _in_login_backoff(self) -> bool:
        if self._logged_in or time.monotonic() >= self._login_retry_at:
            return False
        log.debug(f"登录失败退避中，{self._login_retry_at - time.monotonic():.0f}s 后再试")
        return True

    def _after_login_attempt(self):
        if self._logged_in:
            self._login_fail_n = 0
            self._login_retry_at = 0.0
        else:
            self._login_fail_n += 1
            wait = min(600, 60 * 2 ** (self._login_fail_n - 1))
            self._login_retry_at = time.monotonic() + wait
            log.warning(f"小米账号登录失败（连续 {self._login_fail_n} 次），{wait // 60} 分钟内不再登录")

    async def _do_login(self):
        """真正的登录过程（调用方持有 _login_lock）"""
        self._last_login_from_cache = False
        os.makedirs(self.config.conf_path, exist_ok=True)

        # 创建 aiohttp session（必须设置超时，否则 miservice HTTP 调用可能无限挂起导致卡死）
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15, connect=5, sock_read=10)
            )

        token_store = self.config.mi_token_home

        # 如果有 cookie，使用 cookie 中的信息创建 MiAccount
        token_data = {}
        if self.config.cookie:
            token_data = parse_cookie_string(self.config.cookie)

        uid = token_data.get("userId")
        ptk = token_data.get("passToken")

        # 创建 MiAccount，如果使用 cookie 登录，传入空的账号密码
        if uid and ptk:
            self.account = _PassTokenAccount(
                self.session,
                "",  # 空账号
                "",  # 空密码
                token_store=token_store,
            )
            self.account.set_pass_token(uid, ptk, token_data.get("deviceId"))
            self.account.now_ua = APP_UA

            # 1. 优先检查本地缓存是否已有针对该 uid/ptk 的有效 serviceToken
            cached = self.account.token_store.load_token() if self.account.token_store else None
            # 小米那边说凭证失效后的重登：本地缓存的就是那个失效的，这次不用它，直接拿 passToken 去换
            skip_cache, self._skip_token_cache = self._skip_token_cache, False
            if (
                not skip_cache
                and cached
                and str(cached.get("userId")) == str(uid)
                and cached.get("passToken") == ptk
                and "micoapi" in cached
            ):
                self.account.token = cached
                self._logged_in = True
                self._last_login_from_cache = True
                log.info("使用本地缓存的 micoapi serviceToken 登录成功")
            else:
                # 2. 使用 passToken 通过米家 SDK 接口换取真正的长期有效 serviceToken
                # 扫码登录拿到的 passToken 跟扫码时用的 deviceId 绑在一起，有就沿用
                dev_id = token_data.get("deviceId") or hashlib.md5(f"miair_{uid}".encode()).hexdigest()[:16].upper()
                try:
                    self.account.token = await _exchange_pass_token(self.session, uid, ptk, dev_id)
                    if self.account.token_store:
                        self.account.token_store.save_token(self.account.token)
                    self._logged_in = True
                    log.info("使用 passToken 成功换取 micoapi serviceToken 并持久化缓存")
                except Exception as e:
                    self._logged_in = False
                    log.error(f"通过 Cookie/passToken 换取小米凭据异常: {e}")
        else:
            # 使用账号密码登录
            self.account = _GatedAccount(
                self.session,
                self.config.account,
                self.config.password,
                token_store=token_store,
            )
            self.account.now_ua = APP_UA

            if not hasattr(self.account, 'token') or self.account.token is None:
                self.account.token = {"deviceId": hashlib.md5(b"miair").hexdigest()[:16].upper()}

            try:
                # miservice 的 login() 出错不抛异常、只返回 False：以前不看返回值，登录失败也记成成功
                # 直接登录（不走“别人刚登好就用”的那条：本地缓存的旧凭证会被当成刚登好的）
                if not await self.account._login_once("micoapi"):
                    raise Exception(_ACCOUNT_LOGIN_FAILED)
                self._logged_in = True
                log.info("小米账号登录成功")
            except Exception as e:
                self._logged_in = False
                if not hasattr(self.account, 'token') or self.account.token is None:
                    self.account.token = {"deviceId": hashlib.md5(b"miair").hexdigest()[:16].upper()}
                err_msg = str(e)
                err_code = self._extract_error_code(err_msg)
                if err_code == "87001" or "captcha" in err_msg.lower():
                    log.error(
                        "登录需要验证码! 请在浏览器访问 https://account.xiaomi.com 完成验证后重试，"
                        "或使用 cookie 方式登录"
                    )
                elif err_code == "70016":
                    log.error(
                        "登录验证失败! 可能原因：密码错误、需要关闭二次验证、"
                        "或需要在 https://www.mi.com 完成人机验证。"
                        "建议使用 cookie 方式登录。"
                    )
                elif "userId" in err_msg:
                    log.error(
                        "登录失败(缺少userId)! 小米账号可能需要额外验证。"
                        "请尝试以下方法：\n"
                        "  1. 在浏览器登录 https://account.xiaomi.com 完成验证\n"
                        "  2. 使用 cookie 方式登录（在设置中填入 cookie）\n"
                        "  3. 确保关闭了代理/VPN"
                    )
                else:
                    log.error(f"登录失败: {e}")

                if self.config.auto_restart and should_restart_after_login_failure(
                        err_code, err_msg, time.monotonic() - _PROCESS_START):
                    log.warning("检测到登录失败，正在尝试自动重启程序以恢复服务...")
                    from miair.web.api import _restart_process
                    try:
                        loop = asyncio.get_running_loop()
                        loop.call_later(5, _restart_process)
                    except RuntimeError:
                        _restart_process()

        # 以后 miservice 自己重登（凭证过期、401）也要守退避
        if isinstance(self.account, _GatedAccount):
            self.account.gate = self
        # 无论是否登录成功，都设置 service
        self.mina_service = MiNAService(self.account)
        self.miio_service = MiIOService(self.account)

    async def ensure_login(self):
        """确保已登录，未登录则尝试登录（拿到锁后再看一次，别人刚登录好就不再登录）"""
        if self.mina_service is not None and self._logged_in:
            return
        seen = self._login_count
        async with self._login_lock:
            # 排队期间别人已经登录过（不管成没成功）就不再重复：失败时也不让几个协程轮流各失败一次
            if (self.mina_service is not None and self._logged_in) or self._login_count != seen:
                return
            if self._in_login_backoff():
                return
            try:
                await self._do_login()
            finally:
                self._login_count += 1
                self._after_login_attempt()

    async def require_login(self):
        """调小米接口前用：没登录上（退避中）就直接报错，不让 miservice 自己再去登录"""
        await self.ensure_login()
        if not (self._logged_in and self.mina_service is not None):
            raise NotLoggedInError("小米账号没登录上，等登录恢复后再试")

    @staticmethod
    def _extract_error_code(err_msg: str) -> str:
        """从异常消息中提取数字错误码"""
        m = re.search(r'\b(\d{4,6})\b', err_msg)
        return m.group(1) if m else ""

    async def get_device_list(self, raise_errors: bool = False) -> list[dict]:
        """获取账号下所有设备列表。

        出错时默认返回 []；raise_errors=True 时抛 DeviceListError，
        让调用方分得清“列表真的是空的”和“请求出错了”（定期检查靠这个决定要不要重启）。"""
        def fail(msg):
            if raise_errors:
                raise DeviceListError(msg)
            return []

        await self.ensure_login()
        if not self._logged_in:
            log.warning("未成功登录，无法获取设备列表")
            return fail("未登录")
        try:
            if self.account:
                self.account.now_ua = APP_UA
            devices = await self.mina_service.device_list()
            return devices or []
        except Exception as e:
            log.warning(f"获取设备列表失败: {e}")
            if _is_network_error(e):
                # 网络抖动：重新登录也没用，更不能关掉连接（放歌、查状态的请求也在用它）
                return fail(f"网络出错: {e}")
            # 可能是凭证过期，重新登录一次再试（Cookie 模式用 passToken 重新换 serviceToken，
            # 账号密码模式重新登录；都有失败退避，不会一直打小米云）。
            # 以前先 close() 把共享的 session 关了，别的协程正在用的请求跟着失败；
            # 现在只标记未登录、在原 session 上重新登录（login 有锁，不会和别人撞）
            await self.relogin_fresh()
            if not self._logged_in:
                return fail("重新登录失败")
            try:
                devices = await self.mina_service.device_list()
                return devices or []
            except Exception as e2:
                log.error(f"重新登录后仍然失败: {e2}")
                return fail(str(e2))

    async def update_speakers_info(self):
        """从云端获取设备信息，更新 speakers 配置"""
        devices = await self.get_device_list()
        did_list = self.config.get_did_list()

        for device in devices:
            miot_did = device.get("miotDID", "")
            if miot_did in did_list:
                speaker = self.config.get_speaker(miot_did)
                speaker.device_id = device.get("deviceID", "")
                speaker.hardware = device.get("hardware", "")
                if not speaker.name:
                    speaker.name = device.get("name", "")
                speaker.ensure_udn()
                log.info(
                    f"已更新设备信息: {speaker.name} "
                    f"(did={miot_did}, device_id={speaker.device_id}, "
                    f"hardware={speaker.hardware})"
                )

    def is_logged_in(self) -> bool:
        """是否已成功登录"""
        return self._logged_in

    async def close(self):
        """关闭 session"""
        if self.session and not self.session.closed:
            await self.session.close()
        self.session = None
        self.account = None
        self.mina_service = None
        self.miio_service = None
        self._logged_in = False
