"""后台重启服务（保存设置时）出错、正在放歌、连着保存几次的情况。"""

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def _app(d):
    from miair.app import MiAir
    from miair.config import Config
    config = Config(conf_path=d, cookie="userId=1; passToken=x")
    config.mi_did = "1"
    app = MiAir.__new__(MiAir)
    MiAir.__init__(app, config)
    return app


class _Ctl:
    def __init__(self):
        self.stops = []

    async def stop(self, **kw):
        self.stops.append(kw)
        return True


def test_failed_restart_is_retried_and_reported():
    """服务没起来（登录失败、端口被占）：下次保存要再试，网页能知道失败了。
    以前先记下“已按这套设置起好”再启动，失败了再保存也不重启。"""
    async def run(d):
        app = _app(d)
        starts = []

        async def bad_start():
            starts.append(1)
            app.dlna_running = False
        app._start_dlna_services = bad_start
        await app.restart_services()
        assert starts == [1]
        assert not app.dlna_running
        assert app.last_restart_error, "失败了网页看不出来"
        assert app.needs_restart(), "失败后再保存不会再试"

        async def good_start():
            starts.append(2)
            app.dlna_running = True
        app._start_dlna_services = good_start
        await app.restart_services()
        assert starts == [1, 2]
        assert app.last_restart_error == ""
        assert not app.needs_restart()
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_restart_stops_playing_speaker_first():
    """边放歌边保存：先叫音箱停，再关服务；不然音箱拉不到流，小爱报“播放失败”。"""
    from miair.dlna.renderer import TRANSPORT_STATE_PLAYING

    async def run(d):
        app = _app(d)
        order = []
        ap_ctl, dl_ctl, idle_ctl = _Ctl(), _Ctl(), _Ctl()

        class SA:
            def __init__(self, ctl, active):
                self.controller, self._airplay_active = ctl, active

        class Mgr:
            speaker_airplays = {"1": SA(ap_ctl, True), "2": SA(idle_ctl, False)}

            async def stop(self):
                order.append(("airplay_stop", len(ap_ctl.stops)))

        class R:
            transport_state = TRANSPORT_STATE_PLAYING
            speaker = dl_ctl
            _play_check_task = None

            def close(self):
                pass

        app.airplay_manager = Mgr()
        app.renderers = {"u": R()}

        async def start():
            app.dlna_running = True
        app._start_dlna_services = start
        app._applied_key = None
        await app.restart_services()
        assert ap_ctl.stops and dl_ctl.stops, "重启前没叫正在放的音箱停"
        assert not idle_ctl.stops
        assert order == [("airplay_stop", 1)], order
        assert ap_ctl.stops[0].get("also_pause") is False
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_start_failure_cleans_up_advertising():
    """启动到一半出错：SSDP 广播要停掉，不然手机看到一个连不上的设备。"""
    async def run(d):
        app = _app(d)
        stopped = []

        class Auth:
            async def login(self):
                pass

            def is_logged_in(self):
                return True

            async def get_device_list(self):
                return [{"did": "1"}]

            async def close(self):
                pass

        class SM:
            controllers = {}

            async def init_speakers(self):
                self.controllers["1"] = object()   # 建渲染器时会出错

        class FakeSSDP:
            async def stop(self):
                stopped.append("ssdp")

        app.auth = Auth()
        app.speaker_manager = SM()
        import miair.app as appmod
        old = appmod.SSDPServer
        appmod.SSDPServer = lambda *a, **k: FakeSSDP()
        try:
            await app._start_dlna_services()
        finally:
            appmod.SSDPServer = old
        assert not app.dlna_running
        assert app.ssdp_server is None and stopped == ["ssdp"], stopped
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_restarting_flag_stays_while_second_restart_queued():
    """连着保存两次：第一次重启做完、第二次还在排队时，网页不能先看到“好了”。"""
    async def run(d):
        app = _app(d)
        gate = asyncio.Event()
        seen = []

        async def start():
            await gate.wait()
            app.dlna_running = True
        app._start_dlna_services = start
        app._applied_key = None
        app.request_restart_services()
        await asyncio.sleep(0.05)
        app.config.dlna_port = app.config.dlna_port + 1
        app.request_restart_services()
        gate.set()
        for _ in range(100):
            seen.append(app.restarting)
            if not app.restarting and app._restart_pending == 0:
                break
            await asyncio.sleep(0.01)
        # 第一次做完的那一刻，第二次还没做完：不能出现 False 之后又 True
        flips = [i for i in range(1, len(seen)) if seen[i - 1] is False and seen[i] is True]
        assert not flips, seen
        assert app._restart_pending == 0 and not app.restarting
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_stop_waits_for_background_restart():
    """关程序时后台重启还在做：要先停掉它，不然关完了它又把服务起起来。"""
    async def run(d):
        app = _app(d)
        gate = asyncio.Event()
        started = []

        async def start():
            await gate.wait()
            started.append(1)
            app.dlna_running = True
        app._start_dlna_services = start
        app._applied_key = None
        app.request_restart_services()
        await asyncio.sleep(0.05)

        class Auth:
            async def close(self):
                pass
        app.auth = Auth()
        await app.stop()
        gate.set()
        await asyncio.sleep(0.05)
        assert not started, "关程序后后台重启还把服务起起来了"
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_shairport_kill_reaps_process():
    """shairport 3 秒没退出被强杀后要等它退干净，不然留一个僵尸进程"""
    import subprocess
    from miair.airplay import shairport as sp

    calls = []

    class P:
        returncode = None

        def poll(self):
            return None

        def terminate(self):
            calls.append("term")

        def wait(self, timeout=None):
            calls.append(("wait", timeout))
            if len([c for c in calls if c[0] == "wait"]) == 1:
                raise subprocess.TimeoutExpired("x", timeout)
            return 0

        def kill(self):
            calls.append("kill")

    srv = sp.ShairportAirPlayServer.__new__(sp.ShairportAirPlayServer)
    srv._proc = P()
    srv._kill()
    assert calls[-1][0] == "wait" and "kill" in calls, calls


def test_device_list_cached_and_backs_off():
    """网页拉设备列表：30 秒内重复要不再打小米云；拉失败（登录不上）一分钟内不再试"""
    async def run(d):
        app = _app(d)
        calls = []

        class Auth:
            ok = True

            async def ensure_login(self):
                calls.append("login")
                if not self.ok:
                    raise RuntimeError("登录失败")

            async def get_device_list(self, **kw):
                calls.append("list")
                return [{"miotDID": "1"}]

        app.auth = Auth()
        a = await app.get_all_devices()
        b = await app.get_all_devices()
        assert a == b == [{"miotDID": "1"}]
        assert calls.count("list") == 1, calls
        app._device_cache_at -= 31
        app.auth.ok = False
        await app.get_all_devices()          # 过期了，再拉一次（这次失败）
        n = len(calls)
        await app.get_all_devices()
        await app.get_all_devices()
        assert len(calls) == n, f"登录失败后还在一直重试: {calls}"
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_av_not_loaded_at_startup():
    """PyAV（解码库，十几到几十 MB 内存）只有内置 AirPlay 1 要用；用 AirPlay 2 时启动不该加载它"""
    import subprocess
    root = os.path.join(os.path.dirname(__file__), "..")
    code = ("import sys; import miair.app, miair.airplay.speaker_airplay, miair.airplay; "
            "print('av' in sys.modules)")
    p = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr[-500:]
    assert p.stdout.strip().splitlines()[-1] == "False", "启动就把 PyAV 加载进来了"


def test_stop_dlna_services_closes_renderers():
    """重启服务时要关掉旧渲染器：不然正在等地址的播放、快进回来后还会叫音箱放"""
    async def run(d):
        app = _app(d)
        closed = []

        class R:
            _play_check_task = None

            def close(self):
                closed.append(1)
        app.renderers = {"u": R()}
        await app._stop_dlna_services()
        assert closed == [1], "旧渲染器没关"
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_save_during_startup_does_not_start_twice():
    """容器刚起来、还在登录拉设备时网页点了保存：不能和启动同时再起一套服务"""
    async def run(d):
        app = _app(d)
        gate = asyncio.Event()
        starts = []

        async def start():
            starts.append(1)
            await gate.wait()
            app.dlna_running = True
        app._start_dlna_services = start
        t = asyncio.get_running_loop().create_task(app._start_initial_services())
        await asyncio.sleep(0.05)
        app.request_restart_services()          # 设置没变，只是点了保存
        await asyncio.sleep(0.05)
        gate.set()
        await t
        for _ in range(50):
            if not app.restarting:
                break
            await asyncio.sleep(0.02)
        assert starts == [1], f"起了 {len(starts)} 套服务"
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_rename_during_restart_not_lost():
    """后台重启还在做时又改了音箱名字：这次改名要再重启一次生效，不能被当成已经生效"""
    async def run(d):
        app = _app(d)
        sp = app.config.get_speaker("1")
        sp.dlna_name = "客厅"
        gate = asyncio.Event()
        names_started = []

        class R:
            transport_state = "STOPPED"

            def __init__(self, name):
                self.friendly_name = name
                self._play_check_task = None

            def close(self):
                pass

        async def start():
            name = app.config.get_speaker("1").get_dlna_name()
            names_started.append(name)
            if len(names_started) == 1:
                await gate.wait()
            app.renderers = {"u1": R(name)}
            app._did_to_udn = {"1": "u1"}
            app.dlna_running = True
        app._start_dlna_services = start
        app._applied_key = None
        app.request_restart_services()
        await asyncio.sleep(0.05)
        sp.dlna_name = "卧室"                    # 重启做到一半，又改了名字并保存
        if app.needs_restart():
            app.request_restart_services()
        gate.set()
        for _ in range(100):
            if not app.restarting and app._restart_pending == 0:
                break
            await asyncio.sleep(0.02)
        assert names_started[-1] == "卧室", f"新名字没生效: {names_started}"
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_airplay_start_failure_releases_resources():
    """AirPlay 起到一半失败：要把已经占的音频端口、端口槽都还回来"""
    from miair.airplay import speaker_airplay as sa

    async def run():
        stopped = []

        class SA:
            def __init__(self, *a, **k):
                pass

            async def start(self):
                raise RuntimeError("起 shairport 失败")

            async def stop(self):
                stopped.append(1)

        old = sa.SpeakerAirPlay
        sa.SpeakerAirPlay = SA
        try:
            mgr = sa.AirPlayManager("h", config=None)
            mgr._shared_zeroconf = object()       # 不让它去建 zeroconf

            class Ctl:
                speaker = type("S", (), {"get_dlna_name": lambda self: "x"})()
            await mgr.start_for_speakers({"1": Ctl()})
        finally:
            sa.SpeakerAirPlay = old
        assert stopped == [1], "起失败后没清理"
    asyncio.run(run())


def test_shairport_start_survives_spawn_failure():
    """起 shairport 那一下出错（写配置失败等）：不能让整个 start 抛错留下占着的端口，交给看守线程再试"""
    import inspect
    from miair.airplay import shairport as sp
    src = inspect.getsource(sp.ShairportAirPlayServer.start)
    assert "self._spawn_safe()" in src


def test_airplay_stop_cancels_inflight_work():
    """停 AirPlay 服务（后台重启）时：在途的“叫音箱播放”要作废、发音量的任务要停"""
    from miair.airplay import speaker_airplay as sa

    async def run():
        obj = sa.SpeakerAirPlay.__new__(sa.SpeakerAirPlay)
        obj._airplay_active = True
        obj._poll_task = None
        obj.airplay_server = None
        obj._port_key = "did:1"
        obj._gen = 5
        obj._vol_task = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        obj.device_name = "x"
        await obj.stop()
        await asyncio.sleep(0)
        return obj._gen, obj._vol_task
    gen, vt = asyncio.run(run())
    assert gen != 5, "停服务后在途的播放还会叫音箱放旧地址"
    assert vt is None or vt.cancelled(), "发音量的任务还在跑"


def test_nqptp_zombie_not_counted_as_running():
    """nqptp 崩了变成僵尸（状态 Z），名字还在：不能当成“在跑”，不然该有的警告就没了"""
    from miair.airplay import shairport as sp
    with tempfile.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, "77"))
        open(os.path.join(d, "77", "comm"), "w").write("nqptp\n")
        open(os.path.join(d, "77", "stat"), "w").write("77 (nqptp) Z 1 77 77 0 -1\n")
        assert not sp.nqptp_running(d)
        open(os.path.join(d, "77", "stat"), "w").write("77 (nqptp) S 1 77 77 0 -1\n")
        assert sp.nqptp_running(d)


def test_entrypoint_uses_image_pyc_and_detaches_daemons():
    """启动脚本：不把编译缓存改到数据目录（镜像里预编译好的才用得上）；
    avahi、nqptp 两次 fork 挂到 tini 名下，退出了有人收"""
    src = open(os.path.join(os.path.dirname(__file__), "..", "docker", "entrypoint.sh"), encoding="utf-8").read()
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    assert "PYTHONPYCACHEPREFIX" not in code
    assert "unset PYTHONDONTWRITEBYTECODE" not in code
    assert "( avahi-daemon" in code and "( nqptp" in code


def test_login_failure_auto_restart_limited():
    """开了“出问题自动重启”、密码填错：以前每次登录失败都重启容器，网页只能开几秒，改不回来。
    账号本身的问题（密码错、要验证码）重启也没用，不重启；别的错误程序刚起来 10 分钟内也不重启"""
    from miair import auth
    assert not auth.should_restart_after_login_failure("70016", "", uptime=3600)
    assert not auth.should_restart_after_login_failure("87001", "", uptime=3600)
    assert not auth.should_restart_after_login_failure("", "missing userId", uptime=3600)
    assert not auth.should_restart_after_login_failure("", "timeout", uptime=30)
    assert auth.should_restart_after_login_failure("", "timeout", uptime=3600)


def test_concurrent_device_list_requests_share_one_call():
    """刚启动开了几个页面：同时来的取设备列表请求只打一次小米云"""
    async def run(d):
        app = _app(d)
        calls = []

        class Auth:
            async def ensure_login(self):
                pass

            async def get_device_list(self, **kw):
                calls.append(1)
                await asyncio.sleep(0.1)
                return [{"miotDID": "1"}]
        app.auth = Auth()
        res = await asyncio.gather(*(app.get_all_devices() for _ in range(4)))
        assert all(r == [{"miotDID": "1"}] for r in res), res
        assert len(calls) == 1, f"同时 4 个请求打了 {len(calls)} 次小米云"
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


def test_services_retried_when_start_failed_at_boot():
    """开机时网络还没通，登录 / 拿设备列表失败：要在程序里隔一阵再试（1、2、4… 分钟，最长 10 分钟），
    不能等用户去网页点保存；起好了就不再试"""
    async def run(d):
        app = _app(d)
        app.dlna_running = False
        reqs = []
        app.request_restart_services = lambda: reqs.append(1)
        t0 = 1000.0
        app._retry_start_if_down(t0)            # 第一次检查：马上试
        app._retry_start_if_down(t0 + 30)       # 不到 1 分钟：不试
        app._retry_start_if_down(t0 + 61)       # 1 分钟后：再试
        app._retry_start_if_down(t0 + 61 + 100) # 退避到 2 分钟，100 秒时不试
        app._retry_start_if_down(t0 + 61 + 121)
        n = len(reqs)
        app.dlna_running = True
        app._retry_start_if_down(t0 + 10000)
        return n, len(reqs), app._start_retry_n
    with tempfile.TemporaryDirectory() as d:
        n, n2, retry_n = asyncio.run(run(d))
    assert n == 3, f"试了 {n} 次"
    assert n2 == 3 and retry_n == 0, "起好了还在试 / 计数没清"


def test_login_failure_backs_off():
    """登录失败后一段时间内不再向小米云登录（手机还在投歌时每 5 秒查状态，以前每次都完整登录几次，
    账号密码模式很容易被小米风控）；成功后清零"""
    from miair.auth import AuthManager
    from miair.config import Config

    async def run(d):
        a = AuthManager(Config(conf_path=d, cookie="userId=1; passToken=x"))
        tries = []

        async def fail():
            tries.append(1)
            a._logged_in = False
        a._do_login = fail
        await a.ensure_login()
        await a.ensure_login()
        await a.login()
        n1 = len(tries)
        a._login_retry_at = 0           # 退避时间到了
        await a.ensure_login()
        n2 = len(tries)

        async def ok():
            tries.append(1)
            a._logged_in = True
            a.mina_service = object()
        a._do_login = ok
        a._login_retry_at = 0
        await a.ensure_login()
        return n1, n2, a._login_fail_n
    with tempfile.TemporaryDirectory() as d:
        n1, n2, fails = asyncio.run(run(d))
    assert n1 == 1, f"失败后马上又登录了 {n1} 次"
    assert n2 == 2
    assert fails == 0, "登录成功后失败计数没清"


def test_speaker_login_failure_restart_respects_settings():
    """音箱命令连着登录失败：没开“自动重启”、或者程序刚起来，都不能重启进程"""
    from miair import speaker as spk
    from miair.web import api
    restarted = []
    old = api._restart_process
    api._restart_process = lambda: restarted.append(1)
    old_n = spk.SpeakerController._consecutive_login_failures
    try:
        spk.SpeakerController._consecutive_login_failures = 99
        spk.SpeakerController._check_and_trigger_restart(auto_restart=False, uptime=99999)
        spk.SpeakerController._check_and_trigger_restart(auto_restart=True, uptime=10)
        assert not restarted, "没开自动重启 / 刚启动也重启了"
        spk.SpeakerController._check_and_trigger_restart(auto_restart=True, uptime=99999)
        assert restarted == [1]
    finally:
        api._restart_process = old
        spk.SpeakerController._consecutive_login_failures = old_n


def test_cookie_mode_device_list_relogins_once():
    """Cookie（扫码）登录的 serviceToken 过期：取设备列表要用 passToken 重新换一次再试，
    以前只记一句“Cookie 可能过期”就失败，网页音箱列表一直是空的"""
    from miair.auth import AuthManager
    from miair.config import Config

    async def run(d):
        a = AuthManager(Config(conf_path=d, cookie="userId=1; passToken=x"))
        calls = []

        class Mina:
            async def device_list(self):
                calls.append("list")
                if len(calls) == 1:
                    raise Exception("Error 401: token expired")
                return [{"miotDID": "1"}]
        a.mina_service = Mina()
        a._logged_in = True
        logins = []

        async def relogin():
            logins.append(1)
            a._logged_in = True
        a._do_login = relogin
        return await a.get_device_list(), logins
    with tempfile.TemporaryDirectory() as d:
        devs, logins = asyncio.run(run(d))
    assert devs == [{"miotDID": "1"}] and logins == [1], (devs, logins)


def test_cookie_mode_relogin_skips_cached_service_token():
    """Cookie 模式的 serviceToken 在小米那边失效了：重新登录要用 passToken 去换新的，
    以前又读回本地缓存里同一个旧凭证，标成“登录成功”，之后照样失败、退避也被清零"""
    import json as _json
    from miair.auth import AuthManager
    from miair.config import Config

    async def run(d):
        cfg = Config(conf_path=d, cookie="userId=1; passToken=x")
        with open(cfg.mi_token_home, "w", encoding="utf-8") as f:
            _json.dump({"userId": "1", "passToken": "x", "micoapi": ["s", "t"]}, f)
        a = AuthManager(cfg)
        urls = []

        class Sess:
            closed = False

            def get(self, url, **kw):
                urls.append(url)
                raise RuntimeError("换凭证的请求")

            async def close(self):
                pass
        a.session = Sess()

        class Mina:
            async def device_list(self):
                raise Exception("Error 401: token expired")
        a.mina_service = Mina()
        a._logged_in = True
        await a.get_device_list()
        return urls
    with tempfile.TemporaryDirectory() as d:
        urls = asyncio.run(run(d))
    assert any("serviceLogin" in u for u in urls), "重新登录又用了本地缓存的旧凭证，没去换新的"


def test_speaker_login_failed_relogin_skips_cache_and_waiters():
    """放歌时小米回 Login failed（Cookie 模式 serviceToken 失效）：重登要去换新的，
    不能读回本地缓存的旧凭证；两处同时失败时，排在后面的那个也不能直接用别人刚读回的旧缓存"""
    import json as _json
    from miair.auth import AuthManager
    from miair.config import Config

    async def run(d):
        cfg = Config(conf_path=d, cookie="userId=1; passToken=x")
        with open(cfg.mi_token_home, "w", encoding="utf-8") as f:
            _json.dump({"userId": "1", "passToken": "x", "micoapi": ["s", "t"]}, f)
        a = AuthManager(cfg)
        urls = []

        class Sess:
            closed = False

            def get(self, url, **kw):
                urls.append(url)
                raise RuntimeError("换凭证的请求")

            async def close(self):
                pass
        a.session = Sess()
        # 别人正拿着登录锁、从本地缓存登录（读回的正是失效的那份）；这时又有一处遇到 Login failed 排队要重登
        await a._login_lock.acquire()
        waiter = asyncio.create_task(a.relogin_fresh())
        await asyncio.sleep(0)
        await a._do_login()
        from_cache = a._logged_in and a._last_login_from_cache
        a._login_count += 1
        a._login_lock.release()
        await waiter
        assert from_cache, "测试前提不对：别人那次应该是从缓存登录成功的"
        return urls
    with tempfile.TemporaryDirectory() as d:
        urls = asyncio.run(run(d))
    assert any("serviceLogin" in u for u in urls), "排队的重登看到别人刚从缓存登录成功就跳过了，没去换新凭证"


def test_speaker_commands_use_fresh_relogin():
    """音箱各命令遇到 Login failed 都走 relogin_fresh（以前 6 处各自标未登录再 login，读回旧缓存）"""
    src = open(os.path.join(os.path.dirname(__file__), "..", "miair", "speaker.py"), encoding="utf-8").read()
    assert "self.auth._logged_in = False" not in src
    assert src.count("relogin_fresh()") >= 6
