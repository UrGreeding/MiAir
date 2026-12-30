"""2026-12-28 扫代码第 1 轮：老模块（DLNA 轮询 / 事件 / SSDP、启动停止、配置、网页登录、AirPlay 推流和续播）。

测试里的地址都是 127.0.0.1（本机）或 192.0.2.x / 2001:db8::（文档专用网段）。"""

import asyncio
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)


# ---------------------------------------------------------------- DLNA 轮询

def _dlna():
    from miair.dlna import renderer as rmod
    from test_dlna_round2 import UDN, Cfg, _setup
    return rmod, UDN, Cfg, _setup


def test_stopped_idle_with_subscriber_polls_slowly():
    """歌自然放完（停止、不是用户按的）、手机 App 挂在后台一直续订：
    以前一直每 5 秒查一次小米云（一天 1.7 万次）。停着超过 1 分钟后 30 秒查一次就够"""
    rmod, UDN, Cfg, _setup = _dlna()

    async def run():
        srv, r, sp = _setup(Cfg())
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_STOPPED
        r._user_stopped = False
        r._last_control_time = time.time()
        r.event_manager.subscribe("http://192.0.2.9:1/cb", 1800)
        # 轮询已经看到它停了 2 分钟
        r._poll_seen_state = rmod.TRANSPORT_STATE_STOPPED
        r._poll_seen_since = time.monotonic() - 120
        n = [0]

        async def status():
            n[0] += 1
            return {"status": 0, "volume": 30}
        sp.get_status = status
        for _ in range(6):                    # 相当于 30 秒里轮询 6 次
            await srv._poll_one(UDN, r)
        r.close()
        await srv.stop()
        return n[0]
    calls = asyncio.run(run())
    assert calls <= 1, f"停了 2 分钟、手机还订着：30 秒内查了 {calls} 次小米云"


def test_just_paused_by_interrupt_still_polls_fast():
    """刚被小爱打断（暂停、不是用户按的）：要接着每次都查，才能及时排续播"""
    rmod, UDN, Cfg, _setup = _dlna()

    async def run():
        srv, r, sp = _setup(Cfg())
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PAUSED
        r._user_stopped = False
        n = [0]

        async def status():
            n[0] += 1
            return {"status": 2, "volume": 30}
        sp.get_status = status
        for _ in range(4):
            await srv._poll_one(UDN, r)
        r.close()
        await srv.stop()
        return n[0]
    assert asyncio.run(run()) == 4


def test_stopped_not_flipped_to_paused_by_poll():
    """暂停着 A 时手机换了 B（渲染器变成停止），轮询还读到音箱“暂停”：不能改成暂停
    （B 根本没放过；接着读到 0 还会排一次用户没要的自动续播）"""
    rmod, UDN, Cfg, _setup = _dlna()

    async def run():
        srv, r, sp = _setup(Cfg())
        await r.set_av_transport_uri("http://192.0.2.1/b.mp3", "")
        r.volume = 30
        n = []

        async def notify():
            n.append(r.transport_state)
        r.notify_state_change = notify
        await srv._sync_renderer_state(UDN, r, {"status": 2, "volume": 30})
        state = r.transport_state
        r.close()
        await srv.stop()
        assert state == rmod.TRANSPORT_STATE_STOPPED, f"停止被轮询改成了 {state}"
        assert n == [], n
    asyncio.run(run())


# ---------------------------------------------------------------- SSDP

def test_msearch_with_bare_lf_gets_reply():
    """有的手机 / 盒子发的搜索只用 \\n 换行：以前按 \\r\\n 拆，找不到 ST，一声不吭，手机搜不到"""
    from miair.dlna.ssdp import SSDPServer

    async def run():
        s = SSDPServer("127.0.0.1", 5002)
        sent = []

        class T:
            def sendto(self, data, addr):
                sent.append((data, addr))
        s._transport = T()
        s.renderers = {"uuid:x": object()}
        s._get_search_targets = lambda udn: [("upnp:rootdevice", "uuid:x::upnp:rootdevice")]
        s._build_msearch_response = lambda st, usn, udn: b"HTTP/1.1 200 OK\r\n\r\n"
        msg = ('M-SEARCH * HTTP/1.1\nHOST: 239.255.255.250:1900\nMAN: "ssdp:discover"\n'
               'MX: 0\nST: ssdp:all\n\n').encode()
        s.handle_msearch(msg, ("192.0.2.5", 50000))
        await asyncio.sleep(0.05)
        return sent
    assert asyncio.run(run()), "只用 \\n 换行的搜索没回"


# ---------------------------------------------------------------- 事件订阅按服务发

def test_events_sent_per_service():
    """音量订阅（RenderingControl）要收到 RCS 命名空间的音量；连接管理订阅不收 LastChange；
    播放控制订阅照旧收 AVT 的状态"""
    from miair.dlna.eventing import EventManager

    async def run():
        em = EventManager()
        got = {}

        async def send(sub, xml):
            got.setdefault(sub.service, []).append(xml)
        em._send_notify = send
        em.subscribe("http://192.0.2.9:1/a", 1800, service="AVTransport")
        em.subscribe("http://192.0.2.9:1/r", 1800, service="RenderingControl")
        em.subscribe("http://192.0.2.9:1/c", 1800, service="ConnectionManager")
        await em.notify_all(transport_state="PLAYING", volume=37)
        await asyncio.sleep(0.05)
        await em.stop()
        return got
    got = asyncio.run(run())
    avt, rcs = got.get("AVTransport", []), got.get("RenderingControl", [])
    assert len(avt) == 1 and "AVT/" in avt[0] and "TransportState" in avt[0], avt
    assert len(rcs) == 1 and "RCS/" in rcs[0] and "Volume" in rcs[0], rcs
    assert "TransportState" not in rcs[0], "音量订阅收到了播放状态"
    assert not got.get("ConnectionManager"), "连接管理订阅收到了 LastChange"


# ---------------------------------------------------------------- 定时检查设备列表

class _FakeAuth:
    def __init__(self, logged_in):
        self._li = logged_in

    def is_logged_in(self):
        return self._li

    async def get_device_list(self, raise_errors=False):
        raise RuntimeError("未登录" if not self._li else "网络不通")


def _run_device_check(logged_in, playing, rounds=20):
    """定时检查跑 rounds 轮（每轮当过了 60 秒），回重启了几次"""
    import miair.app as appmod
    import miair.web.api as api

    class C:
        auto_restart = True
        account = "x"
        cookie = ""

    app = appmod.MiAir.__new__(appmod.MiAir)
    app.config = C()
    app.auth = _FakeAuth(logged_in)
    app._retry_start_if_down = lambda now: None
    app.any_playing = lambda: playing
    restarts = []
    old_restart, old_sleep, old_time = api._restart_process, asyncio.sleep, time.time
    clock = [old_time()]
    max_rounds = rounds
    rounds = [0]

    async def fast_sleep(d):
        clock[0] += d
        rounds[0] += 1
        if rounds[0] > max_rounds:
            raise asyncio.CancelledError
        await old_sleep(0)
    api._restart_process = lambda: restarts.append(1)
    asyncio.sleep = fast_sleep
    time.time = lambda: clock[0]
    try:
        async def run():
            try:
                await app._periodic_device_check()
            except asyncio.CancelledError:
                pass
            await old_sleep(0)
        asyncio.run(run())
    finally:
        api._restart_process, asyncio.sleep, time.time = old_restart, old_sleep, old_time
    return len(restarts)


def test_device_check_no_restart_when_login_failed():
    """密码错 / 要验证码：登录本来就有自己的规矩（不重启）。以前定时检查把“未登录”也算出错，
    开了自动重启就每 8 分钟重启一次容器、每次再拿错密码去登录，招小米风控"""
    assert _run_device_check(logged_in=False, playing=False) == 0


def test_device_check_no_restart_while_playing():
    """外网断一会儿：音箱放的是本机的流，照样能放。以前连错 3 次就重启进程，正放着的歌断掉"""
    assert _run_device_check(logged_in=True, playing=True) == 0


def test_device_check_playing_skip_is_capped():
    """“在放”只是本机以为的：小米云坏了可能一直显示在放。最多跳过 30 分钟，之后照常检查、重启"""
    assert _run_device_check(logged_in=True, playing=True, rounds=45) >= 1


def test_device_check_still_restarts_when_idle():
    """登录着、没在放、一直出错：照旧重启（保留原来的作用）"""
    assert _run_device_check(logged_in=True, playing=False) >= 1


# ---------------------------------------------------------------- 关闭时等正在做的后台重启

def test_stop_waits_for_running_restart():
    """连着保存两次（A 正在重启、B 排着）时收到关闭：以前只取消 B，A 接着把 AirPlay 起起来，
    关完了 shairport 还在跑没人管"""
    import miair.app as appmod

    class Mgr:
        stopped = False

        async def stop(self):
            Mgr.stopped = True

    async def run():
        app = appmod.MiAir.__new__(appmod.MiAir)
        app._restart_lock = asyncio.Lock()
        app._stopping = False
        app._device_check_task = None
        app.airplay_manager = None
        app._web_runner = None
        app.monitor = None

        async def nothing():
            pass
        app._stop_dlna_services = nothing

        class A:
            async def close(self):
                pass
        app.auth = A()

        async def restart_a():               # 已经拿到锁、正在起服务
            async with app._restart_lock:
                await asyncio.sleep(0.2)
                app.airplay_manager = Mgr()

        async def restart_b():               # 排在后面
            async with app._restart_lock:
                if app._stopping:
                    return
        ta = asyncio.create_task(restart_a())
        await asyncio.sleep(0.01)
        app._restart_task = asyncio.create_task(restart_b())
        await asyncio.sleep(0.01)
        await app.stop()
        await asyncio.gather(ta, return_exceptions=True)
        return Mgr.stopped, app.airplay_manager
    stopped, left = asyncio.run(run())
    assert stopped and left is None, "关闭后后台重启又起了 AirPlay，没被关掉"


def test_stop_cancels_the_restart_holding_the_lock():
    """正在做的重启卡住（拿着锁不放）、后面还排着一个：等 4 秒后要取消正拿着锁的那个，
    不是最后排的那个，然后关掉；整个关闭不能超过 Docker 给的 10 秒"""
    import miair.app as appmod

    async def run():
        app = appmod.MiAir.__new__(appmod.MiAir)
        app._restart_lock = asyncio.Lock()
        app._stopping = False
        app._device_check_task = None
        app.airplay_manager = None
        app._web_runner = None
        app.monitor = None

        async def nothing():
            pass
        app._stop_dlna_services = nothing

        class A:
            async def close(self):
                pass
        app.auth = A()
        started = []

        async def holder():
            async with app._restart_lock:
                app._restart_holder = asyncio.current_task()
                await asyncio.sleep(30)            # 卡住
                started.append("airplay")

        async def queued():
            async with app._restart_lock:
                app._restart_holder = asyncio.current_task()
                if app._stopping:
                    return
                started.append("queued")
        h = asyncio.create_task(holder())
        await asyncio.sleep(0.01)
        app._restart_task = asyncio.create_task(queued())
        await asyncio.sleep(0.01)
        t0 = time.monotonic()
        await app.stop()
        took = time.monotonic() - t0
        await asyncio.gather(h, app._restart_task, return_exceptions=True)
        return took, h.cancelled(), started
    took, cancelled, started = asyncio.run(run())
    assert took < 6, f"关闭用了 {took:.1f}s"
    assert cancelled, "卡住的那个重启没被取消"
    assert started == [], f"关闭后还起了服务: {started}"


# ---------------------------------------------------------------- 配置里多出来的音箱字段

def test_get_speaker_ignores_unknown_keys():
    """config.json 里音箱多了不认识的字段（退回旧版、手改过）：以前 Speaker(**dict) 直接报错，
    启动失败、容器反复重启，网页都打不开没法改"""
    from miair.config import Config
    c = Config()
    c.speakers = {"123": {"did": "123", "name": "客厅", "future_field": 1}}
    sp = c.get_speaker("123")
    assert sp.did == "123"


# ---------------------------------------------------------------- AirPlay 1 停止不卡事件循环

def test_ap1_stop_does_not_block_loop():
    """AirPlay 1 模式重启服务时，mDNS 注销是同步的（等广播、等线程，约 1 秒多），
    以前直接在事件循环里做，这段时间网页、监控全卡住"""
    from miair.airplay import server as srvmod

    class M:
        def stop(self):
            time.sleep(0.5)

    class S:
        async def stop(self):
            pass

    async def run():
        s = srvmod.AirPlayServer.__new__(srvmod.AirPlayServer)
        s._running = True
        s._rtsp_socket = None
        s._mdns = M()
        s._stream_server = S()
        ticks = [0]

        async def tick():
            while True:
                await asyncio.sleep(0.05)
                ticks[0] += 1
        t = asyncio.create_task(tick())
        await asyncio.sleep(0)
        await s.stop()
        t.cancel()
        return ticks[0]
    assert asyncio.run(run()) >= 4, "AirPlay 1 停止时事件循环被卡住"


# ---------------------------------------------------------------- 网页登录限流

def test_login_ipv6_same_64_shares_lockout():
    """IPv6 一个网段里能随便换地址：以前每个地址各给 5 次，换着地址就能一直试"""
    from miair.web import login as lg
    with tempfile.TemporaryDirectory() as d:
        w = lg.WebLogin(d, "admin", "pw1")
        for i in range(lg.MAX_FAILS):
            w._fail(lg.client_key(f"2001:db8:1:2::{i + 1}"))
        assert w._locked_for(lg.client_key("2001:db8:1:2::abcd")) > 0
        assert w._locked_for(lg.client_key("2001:db8:1:3::1")) == 0, "别的网段不该被锁"
        assert lg.client_key("192.0.2.7") == "192.0.2.7"


def test_login_fail_map_bounded():
    """错一次就记一条、只有登对才删：换着地址试，记录一直涨"""
    from miair.web import login as lg
    with tempfile.TemporaryDirectory() as d:
        w = lg.WebLogin(d, "admin", "pw1")
        for i in range(3000):
            w._fail(f"192.0.2.{i % 250}-{i}")
        assert len(w._fails) <= 1024, f"失败记录涨到了 {len(w._fails)} 条"


# ---------------------------------------------------------------- AirPlay 补静音

def test_gap_fill_after_stall_skips_ahead():
    """没声音时音箱卡了 8 秒（不拉流），回来后以前一口气补 8 秒静音（2.6MB），
    这截不在队列里，加速、扔旧都管不到，之后声音一直晚 8 秒"""
    from miair.airplay import audio_stream as asm
    bps, frame = 176400, 4
    n, upto = asm.gap_fill_span(now=108.3, last_rx=100.0, filled_upto=100.3, bps=bps, frame=frame)
    assert n <= int(0.5 * bps), f"一次补了 {n / bps:.2f}s 静音"
    assert upto >= 108.3 - 0.01
    # 平常断档：照旧补到现在
    n, upto = asm.gap_fill_span(now=100.27, last_rx=100.0, filled_upto=None, bps=bps, frame=frame)
    assert abs(n / bps - 0.27) < 0.001 and n % frame == 0
    n2, upto2 = asm.gap_fill_span(now=100.29, last_rx=100.0, filled_upto=upto, bps=bps, frame=frame)
    assert abs(n2 / bps - 0.02) < 0.001
    # 音箱一阵一阵拉（两次隔 1.2 秒）：照常补满，不能只补 0.25 秒（音箱会断粮）
    n3, _ = asm.gap_fill_span(now=101.5, last_rx=100.0, filled_upto=100.3, bps=bps, frame=frame)
    assert abs(n3 / bps - 1.2) < 0.001, f"隔 1.2 秒只补了 {n3 / bps:.2f}s"


# ---------------------------------------------------------------- AirPlay 续播

def test_airplay_resume_skipped_when_new_session_started():
    """续播等的那几秒里换了一次会话（旧的停、新的开始推）：以前醒来照样再推一次，
    和新会话撞车（小米云报 101）或者音箱刚开始放就断一下"""
    from miair.airplay import speaker_airplay as sa

    class Spk:
        hardware = "LX05"
        did = "1"

        def get_dlna_name(self):
            return "假音箱"

    class Ctl:
        def __init__(self):
            self.speaker = Spk()
            self.played = []

        async def get_status(self):
            return {"status": 0}

        async def play_url(self, url):
            self.played.append(url)
            return True

    class Cfg:
        airplay_mode = "ap2"
        auto_resume_on_interrupt = True
        resume_delay_seconds = 0.5

    async def run():
        ctl = Ctl()
        s = sa.SpeakerAirPlay("127.0.0.1", ctl, config=Cfg())
        s._airplay_active = True
        s._stream_url = "http://127.0.0.1:5011/stream.wav"
        s.airplay_server = None
        s._play_grace_until = 0
        task = asyncio.create_task(s._poll_speaker_state())
        await asyncio.sleep(3.2)              # 轮询查到停了，开始等续播
        s._gen += 1                           # 这时新会话开始推了
        s._play_grace_until = time.time() + 10
        await asyncio.sleep(0.6)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return ctl.played
    played = asyncio.run(run())
    assert played == [], f"新会话已经开始了，旧的续播还是推了: {played}"


def test_follow_device_volume_ignores_failed_read():
    """跟随音箱音量时读音量失败：以前拿记着的值（刚启动是 50）当真音量，
    被小爱打断续播后音箱从 20 一下跳到 50"""
    from miair.airplay import speaker_airplay as sa

    class Spk:
        hardware = "LX05"
        did = "1"

        def get_dlna_name(self):
            return "假音箱"

    class Ctl:
        speaker = Spk()

        async def get_volume(self, strict=False):
            return None if strict else 50

    class Cfg:
        airplay_mode = "ap2"

    async def run():
        s = sa.SpeakerAirPlay("127.0.0.1", Ctl(), config=Cfg())
        s._music_volume = None
        await s._follow_device_volume()
        return s._music_volume
    assert asyncio.run(run()) is None


def test_follow_device_volume_retries_after_failed_read():
    """12-30 22:49、23:23、23:59 三次刚开始播放读音量都碰上小米接口 101（音箱刚切换在忙），
    一次就放弃“这次不跟随”。隔一会再读一次就读到了"""
    from miair.airplay import speaker_airplay as sa

    class Spk:
        hardware = "LX05"
        did = "1"

        def get_dlna_name(self):
            return "假音箱"

    calls = []

    class Ctl:
        speaker = Spk()

        async def get_volume(self, strict=False):
            calls.append(strict)
            return None if len(calls) == 1 else 23

    class Cfg:
        airplay_mode = "ap2"

    async def run():
        old = sa.FOLLOW_VOLUME_RETRY_DELAY if hasattr(sa, "FOLLOW_VOLUME_RETRY_DELAY") else None
        sa.FOLLOW_VOLUME_RETRY_DELAY = 0
        try:
            s = sa.SpeakerAirPlay("127.0.0.1", Ctl(), config=Cfg())
            s._music_volume = None
            await s._follow_device_volume()
            return s._music_volume
        finally:
            if old is not None:
                sa.FOLLOW_VOLUME_RETRY_DELAY = old
    assert asyncio.run(run()) == 23, calls
    assert calls == [True, True], calls


if __name__ == "__main__":
    ok = fail = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                ok += 1
                print("ok", name)
            except Exception as e:
                fail += 1
                print("FAIL", name, repr(e)[:300])
    print(f"通过 {ok}，失败 {fail}")
