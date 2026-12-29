"""MiAir 主应用编排器"""

import asyncio
import logging
import os
import sys

from aiohttp import web

from miair.auth import AuthManager
from miair.config import Config
from miair.const import TRANSPORT_STATE_PLAYING
from miair.dlna.device_server import DeviceServer
from miair.dlna.renderer import DLNARenderer
from miair.dlna.ssdp import SSDPServer
from miair.speaker import SpeakerManager
from miair.web.api import create_web_app
from miair.airplay.speaker_airplay import AirPlayManager
from miair.monitor import Monitor
from miair.notify import Notifier

log = logging.getLogger("miair")



def make_log_file_handler(path: str, max_bytes: int = 500 * 1024):
    """日志文件：超过 max_bytes 换到 .1（只留这一份旧的），总共最多两倍大小。

    以前 backupCount=0：RotatingFileHandler 这时只是关了再追加打开，并不清空，
    文件一直变大，而且超限后每写一行都要关、开一次文件。"""
    from logging.handlers import RotatingFileHandler
    return RotatingFileHandler(path, maxBytes=max_bytes, backupCount=1, encoding="utf-8")

class MiAir:
    """MiAir 主应用"""

    def __init__(self, config: Config):
        self.config = config
        self.auth = AuthManager(config)
        self.speaker_manager = SpeakerManager(config, self.auth)
        self.renderers: dict[str, DLNARenderer] = {}  # udn -> DLNARenderer
        self._did_to_udn: dict[str, str] = {}  # did -> udn
        self.ssdp_server: SSDPServer | None = None
        self.device_server: DeviceServer | None = None
        self._web_runner: web.AppRunner | None = None
        self.dlna_running = False
        self.airplay_manager: AirPlayManager | None = None
        self.monitor: Monitor | None = None   # 网页「运行监控」的数据
        # 网页保存设置后在程序里重启服务用：当前跑着的服务是按哪套设置起的
        self._applied_key: tuple | None = None
        self._running_web_port: int | None = None
        self._restart_lock = asyncio.Lock()
        self._restart_task: asyncio.Task | None = None
        self._restart_pending = 0          # 还没做完的后台重启（连着保存几次会排队）
        self.restarting = False
        self.last_restart_error = ""       # 上次后台重启没起来的原因，网页显示
        self.last_start_error = ""
        self._stopping = False
        self._start_retry_n = 0
        self._start_retry_at = 0.0

    def restart_key(self) -> tuple:
        """改了就要重启 DLNA / AirPlay 服务才生效的设置。

        其它设置（自动接着放、等几秒、跟随音量、默认音量、自动重启、兼容模式）
        程序每次用到时才读，保存后马上生效，不用重启。"""
        c = self.config
        names = tuple((did, c.get_speaker(did).get_dlna_name())
                      for did in sorted(c.get_did_list()))   # 去掉空格：“111, 222”以前每次保存都重启
        return (c.account, c.password, c.cookie, c.mi_did, c.dlna_port,
                c.airplay_mode, c.airplay2_latency_offset, names)

    def _should_run(self) -> bool:
        return bool((self.config.account or self.config.cookie) and self.config.mi_did)

    def needs_restart(self) -> bool:
        """保存后要不要后台重启：要重启的设置改了，或者上次服务没起来（再保存一次就再试）"""
        if self.restart_key() != self._applied_key:
            return True
        return self._should_run() and not self.dlna_running

    def request_restart_services(self, force: bool = False) -> None:
        """在后台重启 DLNA / AirPlay（网页、广播、对时都不动）；连着保存几次只按最后的设置重启。
        force：网页上点“重启服务”，设置没变也重启（放着没反应时用）"""
        self._restart_pending += 1
        self.restarting = True              # 网页马上就能看到“正在重启”
        self._restart_task = asyncio.get_running_loop().create_task(self._restart_queued(force))

    async def _restart_queued(self, force: bool = False):
        try:
            await self.restart_services(force=force)
        finally:
            # 后面还有排着的就一直算“正在重启”，网页不会先看到“好了”
            self._restart_pending = max(0, self._restart_pending - 1)
            self.restarting = self._restart_pending > 0

    async def _stop_playing_speakers(self):
        """重启服务前先叫正在放的音箱停：流先断了的话小爱会报“播放失败”"""
        ctls = []
        if self.airplay_manager:
            for sa in list(self.airplay_manager.speaker_airplays.values()):
                if getattr(sa, "_airplay_active", False):
                    ctls.append(sa.controller)
        for r in list(self.renderers.values()):
            if r.transport_state == TRANSPORT_STATE_PLAYING:
                ctls.append(r.speaker)

        async def one(c):
            try:
                await asyncio.wait_for(c.stop(also_pause=False), timeout=6)
            except Exception as e:
                log.warning(f"重启服务前叫音箱停没成功: {e!r}")
        if ctls:
            await asyncio.gather(*(one(c) for c in ctls))

    async def restart_services(self, force: bool = False):
        async with self._restart_lock:
            self._restart_holder = asyncio.current_task()
            if self._stopping:
                return
            key = self.restart_key()
            if not force and not self.needs_restart():
                return
            # 手动重启：连小米登录也重新来一遍（放着没反应多半是这头出了问题）
            old = None if force else self._applied_key
            self.restarting = True
            log.info("手动重启服务：在后台重启 DLNA / AirPlay（网页不动）..." if force
                     else "设置改了，在后台重启 DLNA / AirPlay 服务（网页不动）...")
            try:
                await self._stop_playing_speakers()
                if self.airplay_manager:
                    await self.airplay_manager.stop()
                    self.airplay_manager = None
                await self._stop_dlna_services()
                if old is None or old[:3] != key[:3]:
                    # 换了账号：重新登录
                    await self.auth.close()
                    self.auth = AuthManager(self.config)
                    # 设备列表缓存是旧登录的结果（改错密码时缓存了空列表），换了登录就作废
                    self._device_cache = None
                    self._device_fetch = None
                # 重启服务本身已经按间隔来了（或者是用户点了保存）：登录退避清掉，这次马上登录
                self.auth._login_retry_at = 0.0
                self.speaker_manager = SpeakerManager(self.config, self.auth)
                if self._should_run() and not self._stopping:
                    await self._start_dlna_services()
                self._applied_key = self._key_after_start(key)
                if self._should_run() and not self.dlna_running:
                    self.last_restart_error = self.last_start_error or "服务没起来，看日志"
                    log.warning(f"后台重启服务没起来: {self.last_restart_error}")
                else:
                    self.last_restart_error = ""
                    log.info("后台重启服务完成")
            except Exception as e:
                self.last_restart_error = f"后台重启出错: {e}"
                log.error(f"后台重启服务出错: {e!r}")
            finally:
                self.restarting = self._restart_pending > 0

    async def _start_initial_services(self):
        """程序刚启动时起 DLNA / AirPlay。拿着重启锁：网页先开起来了，这时点保存，
        后台重启要等启动做完再看要不要重启，不能两套一起起（抢端口，旧的那套没人管）"""
        async with self._restart_lock:
            self._restart_holder = asyncio.current_task()
            key = self.restart_key()
            if self._should_run():
                await self._start_dlna_services()
            else:
                if not self.config.account and not self.config.cookie:
                    log.info("未配置小米账号，请打开 Web 管理界面进行配置")
                elif not self.config.mi_did:
                    log.info("未选择音箱设备，请打开 Web 管理界面选择设备")
                log.info(f"请访问 http://{self.config.hostname}:{self.config.web_port} 进行配置")
            self._applied_key = self._key_after_start(key)

    def _key_after_start(self, key: tuple) -> tuple:
        """已生效的设置：名字取实际起好的服务用的名字（启动时会从小米云把名字填进来；
        重启中途又改了名字的话，配置里是新名字、服务还是旧的，下次保存要能看出来再重启）"""
        if not self.dlna_running:
            return key
        started = dict(key[-1])
        for did, udn in self._did_to_udn.items():
            r = self.renderers.get(udn)
            if r is not None:
                started[did] = r.friendly_name
        return key[:-1] + (tuple(sorted(started.items())),)

    def get_renderer_by_did(self, did: str) -> DLNARenderer | None:
        """根据 DID 获取渲染器"""
        udn = self._did_to_udn.get(did)
        if udn:
            return self.renderers.get(udn)
        return None

    # 网页拉设备列表：拉到了 30 秒内直接用；拉失败（登录不上、网络断）60 秒内不再试
    _DEVICE_CACHE_SEC = 30
    _DEVICE_FAIL_BACKOFF_SEC = 60

    async def get_all_devices(self) -> list[dict]:
        """获取小米账号下所有设备列表（有短缓存，网页刷新、开几个页面不会一直打小米云）"""
        import time
        if not self.config.account and not self.config.cookie:
            return []
        now = time.monotonic()
        cache = getattr(self, "_device_cache", None)
        at = getattr(self, "_device_cache_at", -1e9)
        key = (self.config.account, self.config.password, self.config.cookie)
        if cache is not None and getattr(self, "_device_cache_key", None) == key:
            if cache and now - at < self._DEVICE_CACHE_SEC:
                return cache
            if not cache and now - at < self._DEVICE_FAIL_BACKOFF_SEC:
                return cache
        # 已经有一个请求在等小米云了（刚启动开了几个页面）：等它的结果，不再打一次
        pending = getattr(self, "_device_fetch", None)
        if pending is not None and not pending.done() and getattr(self, "_device_fetch_key", None) == key:
            return await asyncio.shield(pending)

        async def fetch():
            try:
                await self.auth.ensure_login()
                devices = await self.auth.get_device_list() or []
            except Exception as e:
                log.warning(f"获取设备列表失败: {e}")
                devices = []
            self._device_cache, self._device_cache_at, self._device_cache_key = devices, time.monotonic(), key
            return devices
        self._device_fetch = asyncio.ensure_future(fetch())
        self._device_fetch_key = key
        return await asyncio.shield(self._device_fetch)

    # 取设备列表连续出错几次才重启（网络抖一下不重启）
    _DEVICE_CHECK_MAX_ERRORS = 3
    # 正在放时最多跳过定时检查多久
    _PLAYING_SKIP_MAX_SEC = 1800

    async def _periodic_device_check(self):
        """每分钟自主检查设备列表：启动超过 5 分钟后，列表真的空了就重启；
        请求出错（网络抖动、超时）要连续 3 次才重启。以前出错也返回 []，一抖就重启"""
        import time
        start_time = time.time()
        errors = 0
        playing_since = 0.0     # 从什么时候起一直“在放”（跳过检查）
        empty_warned = False
        while True:
            await asyncio.sleep(60)

            # 服务该跑却没跑（开机时网络还没通、登录失败）：在程序里隔一阵再试，不重启容器
            try:
                self._retry_start_if_down(time.time())
            except Exception as e:
                log.warning(f"重试起服务出错: {e!r}")

            # 如果没有开启自动重启，不执行此逻辑
            if not self.config.auto_restart:
                continue

            # 如果没有配置账号密码，不检查
            if not self.config.account and not self.config.cookie:
                continue
            
            uptime = time.time() - start_time
            if uptime < 300:
                continue
            # 正在放：外网断一会儿音箱照样能放本机的流，重启反而把歌断了。
            # 但“在放”只是本机以为的：小米云坏了的话可能一直显示在放，最多跳过 30 分钟
            if self.any_playing():
                if not playing_since:
                    playing_since = time.time()
                if time.time() - playing_since < self._PLAYING_SKIP_MAX_SEC:
                    errors = 0
                    continue
            else:
                playing_since = 0.0

            reason = ""
            try:
                devices = await self.auth.get_device_list(raise_errors=True)
                errors = 0
                if not devices:
                    # 小米云正常回了空列表：音箱从账号解绑了，重启也变不出来。
                    # 以前每 6 分钟重启一次、每次重新登录，一直循环
                    if not empty_warned:
                        log.warning("定期检查：小米账号下没有设备（音箱被解绑了？），不重启")
                        empty_warned = True
                    continue
                empty_warned = False
            except Exception as e:      # DeviceListError（请求出错）或别的意外
                # 是因为没登录上（密码错、要验证码）：登录有自己的规矩（这类错不重启），不算出错。
                # 以前开了自动重启就每 8 分钟重启一次、每次拿错密码再登，招风控
                if not self.auth.is_logged_in():
                    errors = 0
                    continue
                errors += 1
                log.warning(f"定期检查设备列表出错（连续第 {errors} 次）: {e}")
                if errors >= self._DEVICE_CHECK_MAX_ERRORS:
                    reason = f"定期检查设备列表连续 {errors} 次出错，触发自动重启以恢复服务..."
            if reason:
                log.error(reason)
                errors = 0
                from miair.web.api import _restart_process
                try:
                    asyncio.get_running_loop().call_soon(_restart_process)
                except RuntimeError:
                    _restart_process()

    # 服务没起来时隔多久再试：1、2、4、8 分钟，最长 10 分钟
    _START_RETRY_MAX_SEC = 600

    def _retry_start_if_down(self, now: float):
        """该跑的服务没跑（开机时网络还没通、登录失败）就在后台重启一次服务，越试越稀；
        起好了就清零。以前靠重启整个进程一直试，现在刚启动 10 分钟内不重启进程，靠这里"""
        if not self._should_run() or self.dlna_running:
            self._start_retry_n = 0
            self._start_retry_at = 0.0
            return
        if self.restarting or now < getattr(self, "_start_retry_at", 0.0):
            return
        self._start_retry_n = getattr(self, "_start_retry_n", 0) + 1
        wait = min(self._START_RETRY_MAX_SEC, 60 * 2 ** (self._start_retry_n - 1))
        self._start_retry_at = now + wait
        log.info(f"DLNA / AirPlay 服务没在跑，第 {self._start_retry_n} 次重新起（下次最早 {wait // 60} 分钟后）")
        self.request_restart_services()

    async def start(self):
        """启动所有服务"""
        self._setup_logging()

        log.info("MiAir 启动中...")
        log.info(f"主机名: {self.config.hostname}")
        log.info(f"DLNA 端口: {self.config.dlna_port}")
        log.info(f"Web 端口: {self.config.web_port}")

        from miair.web.api import set_shutdown_hook
        set_shutdown_hook(self.stop)      # 进程重启（自动重启、改网页端口）前先正常关一遍

        # 运行监控：先挂上，后面启动过程里的重启、出错也能记到
        try:
            self.notifier = Notifier(self.config, device_name=self._speaker_names)
            self.monitor = Monitor(self.config.conf_path, playing=self.playing_kind, backlog=self.backlog_peak_sec,
                                   notify=self.notifier.on_event, source=self.playing_source)
            await self.monitor.start()
        except Exception as e:
            self.monitor = None
            log.warning(f"运行监控没起来（不影响播放）: {e!r}")

        # 1. 先启动 Web 管理界面 (始终启动)
        web_app = create_web_app(self.config, self)
        self._web_runner = web.AppRunner(web_app, access_log=None)
        await self._web_runner.setup()
        web_site = web.TCPSite(self._web_runner, "0.0.0.0", self.config.web_port)
        await web_site.start()
        self._running_web_port = self.config.web_port
        log.info(f"Web 管理界面: http://{self.config.hostname}:{self.config.web_port}")

        # 2. 如果已有账号和设备配置，启动 DLNA 和 AirPlay 服务
        await self._start_initial_services()

        self._device_check_task = asyncio.create_task(self._periodic_device_check())

    async def _start_dlna_services(self):
        """启动 DLNA 相关服务 (登录、初始化音箱、SSDP、HTTP)"""
        self.last_start_error = ""
        try:
            # 登录小米
            await self.auth.login()

            # 检查登录状态
            if not self.auth.is_logged_in():
                self.last_start_error = "小米账号登录失败"
                log.warning("没登录上小米账号，DLNA 服务先不启动")   # 别以「登录失败」开头：auth 已记过一条，监控会数成两次
                # 清空渲染器和控制器，避免显示旧设备
                self.renderers.clear()
                self._did_to_udn.clear()
                if hasattr(self, 'speaker_manager'):
                    self.speaker_manager.controllers.clear()
                return

            # 获取设备列表，确保能正常获取新账号的设备
            device_list = await self.auth.get_device_list()
            if not device_list:
                self.last_start_error = "没拿到小米账号下的设备列表"
                log.warning("未获取到设备列表，无法启动 DLNA 服务")
                # 清空渲染器和控制器，避免显示旧设备
                self.renderers.clear()
                self._did_to_udn.clear()
                if hasattr(self, 'speaker_manager'):
                    self.speaker_manager.controllers.clear()

                # 如果开启了自动重启，则尝试重启（程序刚起来 10 分钟内不重启：网络不通时会一直重启）
                from miair.auth import AUTO_RESTART_MIN_UPTIME, _PROCESS_START
                import time as _t
                if self.config.auto_restart and _t.monotonic() - _PROCESS_START >= AUTO_RESTART_MIN_UPTIME:
                    log.warning("未获取到设备列表，正在尝试自动重启程序...")
                    from miair.web.api import _restart_process
                    asyncio.get_running_loop().call_later(5, _restart_process)
                return

            # 初始化音箱
            await self.speaker_manager.init_speakers()
            if not self.speaker_manager.controllers:
                self.last_start_error = "选的音箱不在账号下，请重新选择"
                log.warning("没有可用的音箱，请检查配置或重新选择设备")
                # 清空渲染器和控制器，避免显示旧设备
                self.renderers.clear()
                self._did_to_udn.clear()
                return

            # 为每个音箱创建 DLNA 渲染器
            self.ssdp_server = SSDPServer(self.config.hostname, self.config.dlna_port)
            self.device_server = DeviceServer(self.config.hostname, self.config.dlna_port, self.config)

            for did, controller in self.speaker_manager.controllers.items():
                speaker = controller.speaker
                udn = speaker.udn
                friendly_name = speaker.get_dlna_name()

                renderer = DLNARenderer(udn, friendly_name, controller, self.config.default_volume, config=self.config)
                self.renderers[udn] = renderer
                self._did_to_udn[did] = udn

                self.ssdp_server.register_renderer(udn, friendly_name)
                self.device_server.register_renderer(renderer)
                log.info(f"已创建渲染器: {friendly_name} (udn={udn})")

            # 启动 SSDP
            await self.ssdp_server.start()

            # 启动 DLNA HTTP 服务
            await self.device_server.start()

            self.dlna_running = True
            self.config.save()

            # 启动 AirPlay 服务 - 每个音箱一个
            await self._start_airplay_for_speakers()

            log.info(f"MiAir 服务启动完成! 共 {len(self.renderers)} 个音箱")
            log.info("手机 DLNA / AirPlay 现在应该能发现这些设备了")

        except Exception as e:
            self.last_start_error = f"启动 DLNA 服务失败: {e}"
            log.error(f"启动 DLNA 服务失败: {e}")
            # 起到一半出错：已经开始的广播、AirPlay 都要停掉，不然手机看到一个连不上的设备
            try:
                if self.airplay_manager:
                    await self.airplay_manager.stop()
                    self.airplay_manager = None
            except Exception as e2:
                log.warning(f"清理 AirPlay 出错: {e2!r}")
            try:
                await self._stop_dlna_services()
            except Exception as e2:
                log.warning(f"清理 DLNA 出错: {e2!r}")
            # 确保 dlna_running 为 False
            self.dlna_running = False
            # 清空渲染器和控制器，避免显示旧设备
            self.renderers.clear()
            self._did_to_udn.clear()
            if hasattr(self, 'speaker_manager'):
                self.speaker_manager.controllers.clear()

    async def _start_airplay_for_speakers(self):
        """为每个音箱启动独立的 AirPlay 接收服务"""
        try:
            if not self.speaker_manager.controllers:
                log.warning("没有可用的音箱，无法启动 AirPlay 服务")
                return

            self.airplay_manager = AirPlayManager(self.config.hostname, config=self.config)
            await self.airplay_manager.start_for_speakers(self.speaker_manager.controllers)
        except Exception as e:
            log.error(f"启动 AirPlay 服务失败: {e}")

    async def _stop_dlna_services(self):
        """停止 DLNA 服务"""
        for r in self.renderers.values():
            # 关掉旧渲染器（连同它的进度检查、还没做完的播放 / 快进），不然重启服务后旧的还在跑
            try:
                r.close()
            except Exception as e:
                log.warning(f"关渲染器出错: {e!r}")
            t = getattr(r, "_play_check_task", None)
            if t:
                t.cancel()
        ssdp, self.ssdp_server = self.ssdp_server, None
        dev, self.device_server = self.device_server, None
        if ssdp:
            try:
                await ssdp.stop()
            except Exception as e:
                log.warning(f"停 SSDP 出错: {e!r}")
        if dev:
            try:
                await dev.stop()
            except Exception as e:
                log.warning(f"停 DLNA 网页服务出错: {e!r}")
        self.renderers.clear()
        self._did_to_udn.clear()
        self.dlna_running = False

    def playing_kind(self) -> int:
        """监控用：2＝AirPlay 在放，1＝只有 DLNA 在放，0＝没在放"""
        mgr = self.airplay_manager
        if mgr is not None:
            for sa in list(mgr.speaker_airplays.values()):
                srv = getattr(sa, "airplay_server", None)
                if srv is not None and srv.is_playing:
                    return 2
        return 1 if any(r.transport_state == TRANSPORT_STATE_PLAYING for r in list(self.renderers.values())) else 0

    def any_playing(self) -> bool:
        """AirPlay 或 DLNA 有没有在放"""
        return self.playing_kind() > 0

    def _speaker_names(self) -> str:
        """通知里写上是哪个音箱"""
        try:
            return "、".join(self.config.get_speaker(d).get_dlna_name() for d in self.config.get_did_list())
        except Exception:
            return ""

    def playing_source(self) -> str:
        """正在 AirPlay 2 放的是什么（「听歌 · 晴天 - 周杰伦」「看视频」）；没在放或不知道时空串"""
        if not self.airplay_manager:
            return ""
        for sap in list(self.airplay_manager.speaker_airplays.values()):
            srv = getattr(sap, "airplay_server", None)
            if srv is not None and getattr(srv, "is_playing", False) and hasattr(srv, "source_label"):
                return srv.source_label()
        return ""

    def backlog_peak_sec(self) -> float | None:
        """这一分钟里 AirPlay 推给音箱的声音最多积压了几秒（几个音箱取最大）；都没在推流返回 None"""
        mgr = self.airplay_manager
        if mgr is None:
            return None
        best = None
        for sa in list(mgr.speaker_airplays.values()):
            stream = getattr(getattr(sa, "airplay_server", None), "_stream_server", None)
            fn = getattr(stream, "backlog_peak_sec", None)
            if fn is None:
                continue
            v = fn()          # 每个都要读：读的同时从现在重新算
            if v is not None and (best is None or v > best):
                best = v
        return best

    async def stop(self):
        """停止所有服务"""
        log.info("MiAir 正在关闭...")

        if hasattr(self, '_device_check_task') and self._device_check_task:
            self._device_check_task.cancel()
        # 后台重启还在做：等它做完再关（排着的看到 _stopping 自己退出）。以前只取消最后排的那个，
        # 正在做的那个关完后又把 AirPlay 起起来，shairport 没人管。等太久（卡住）才取消
        self._stopping = True
        got = False
        try:
            # Docker 停容器只给 10 秒，后面还要关广播、网页、写监控：最多等 4 秒
            await asyncio.wait_for(self._restart_lock.acquire(), timeout=4.0)
            got = True
        except asyncio.TimeoutError:
            log.warning("后台重启 4 秒还没做完，取消它直接关")
            # 取消正拿着锁的那个（不一定是最后排的那个）；排着的看到 _stopping 自己退出
            for t in {getattr(self, "_restart_holder", None), self._restart_task}:
                if t and not t.done() and t is not asyncio.current_task():
                    t.cancel()
                    try:
                        await t
                    except (asyncio.CancelledError, Exception):
                        pass
        try:
            # 先叫正在放的音箱停，再关流：以前直接关，docker stop / 更新部署时小爱报“播放失败”
            # （后台重启早就这样做了）。Docker 只给 10 秒，这步最多 3 秒
            try:
                await asyncio.wait_for(self._stop_playing_speakers(), timeout=3.0)
            except (asyncio.TimeoutError, Exception) as e:
                log.warning(f"关闭前叫音箱停没做完: {e!r}")
            await self._stop_dlna_services()
            if self.airplay_manager:
                await self.airplay_manager.stop()
                self.airplay_manager = None
        finally:
            if got:
                self._restart_lock.release()
        if self.monitor:
            self.monitor.save()             # 先写一次盘：后面关网页可能卡几秒，被重启的超时打断也不丢
        if self._web_runner:
            # 添加超时，避免卡住
            try:
                await asyncio.wait_for(self._web_runner.cleanup(), timeout=3.0)
            except asyncio.TimeoutError:
                log.warning("Web 服务关闭超时")
        await self.auth.close()

        log.info("MiAir 已关闭")
        if self.monitor:
            await self.monitor.stop()       # 最后写一次盘，“已关闭”也记进去
            self.monitor = None

    async def run_forever(self):
        """运行直到收到终止信号"""
        await self.start()
        try:
            while True:
                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass
        finally:
            await self.stop()

    def _setup_logging(self):
        """配置日志"""
        logger = logging.getLogger("miair")
        logger.setLevel(logging.DEBUG if self.config.verbose else logging.INFO)
        # airplay/utils.py 给根日志也挂了控制台输出；不断开的话每行打两遍（带 "[miair]:" 那份）
        logger.propagate = False

        # 抑制 asyncio / aiohttp 内部的连接断开噪音日志
        logging.getLogger("asyncio").setLevel(logging.CRITICAL)
        logging.getLogger("aiohttp.server").setLevel(logging.WARNING)

        if logger.handlers:
            return

        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(filename)s:%(lineno)d: %(message)s",
            datefmt="[%Y-%m-%d %H:%M:%S]",
        )

        # 控制台 - Windows 下用 UTF-8 流避免 GBK 编码异常
        if sys.platform == "win32":
            import io
            stream = io.TextIOWrapper(
                sys.stderr.buffer, encoding="utf-8", errors="replace",
                line_buffering=True,
            )
            console = logging.StreamHandler(stream)
        else:
            console = logging.StreamHandler()
        console.setFormatter(formatter)
        logger.addHandler(console)

        # 文件 — 每次启动清空，大小上限 500KB（超过自动清空重写）
        if self.config.log_file:
            log_dir = os.path.dirname(self.config.log_file)
            if log_dir:
                os.makedirs(log_dir, exist_ok=True)
            # 启动时清空旧日志
            try:
                open(self.config.log_file, "w", encoding="utf-8").close()
            except OSError:
                pass
            file_handler = make_log_file_handler(self.config.log_file)
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
