"""手机控制中心拖音量条：一秒内连发好几次 pvol。

.10 上 2026-12-23 20:21:31 的日志：9 次音量同时发给小米云，
到达顺序乱了（31、26、33、28、24、27、32、22、23），最后停在哪个音量看运气；
请求挤在一起还把接口挤超时（101「远程控制超时」）。
应该：同一时间只发一个，没发完时来的新音量只留最新的，最后一定停在松手的位置。
"""

import asyncio
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from miair.airplay import speaker_airplay as sa  # noqa: E402


class FakeSpeaker:
    hardware = "LX05"
    did = "1"   # 真的音箱配置都有 did（AirPlay 端口按它分）

    def get_dlna_name(self):
        return "假音箱"


class FakeController:
    def __init__(self, fail_first=False):
        self.speaker = FakeSpeaker()
        self.sent = []
        self.busy = 0
        self.max_busy = 0
        self.fail_first = fail_first

    async def set_volume(self, volume):
        self.busy += 1
        self.max_busy = max(self.max_busy, self.busy)
        await asyncio.sleep(random.uniform(0.05, 0.25))   # 小米云回得有快有慢
        self.busy -= 1
        self.sent.append(volume)
        if self.fail_first:
            self.fail_first = False
            return False
        return True


class Cfg:
    airplay_mode = "ap2"


def _speaker(ctrl):
    return sa.SpeakerAirPlay("127.0.0.1", ctrl, config=Cfg())


def _db(pct):
    return (pct + 0.5 - 6) / 94.0 * 28.125 - 28.125   # +0.5：换算回来取整正好是 pct


def _drag(s, pcts):
    for p in pcts:                      # 回调从 shairport 线程来
        s._on_volume_change(_db(p))


def test_drag_ends_at_last_volume():
    async def run():
        ctrl = FakeController()
        s = _speaker(ctrl)
        s._loop = asyncio.get_running_loop()
        await asyncio.to_thread(_drag, s, [31, 29, 28, 27, 26, 24, 23, 22, 21])
        await asyncio.sleep(1.5)
        return ctrl
    ctrl = asyncio.run(run())
    assert ctrl.sent, "一次都没发"
    assert ctrl.sent[-1] == 21, f"最后停的不是松手的位置: {ctrl.sent}"
    assert ctrl.max_busy == 1, f"同时发了 {ctrl.max_busy} 个请求"
    assert len(ctrl.sent) <= 3, f"拖一下发了 {len(ctrl.sent)} 次: {ctrl.sent}"


def test_single_change_sent_at_once():
    async def run():
        ctrl = FakeController()
        s = _speaker(ctrl)
        s._loop = asyncio.get_running_loop()
        await asyncio.to_thread(_drag, s, [50])
        await asyncio.sleep(0.4)
        return ctrl.sent
    assert asyncio.run(run()) == [50]


def test_failed_volume_retried():
    async def run():
        ctrl = FakeController(fail_first=True)
        s = _speaker(ctrl)
        s._loop = asyncio.get_running_loop()
        old = sa.VOLUME_RETRY_WAIT
        sa.VOLUME_RETRY_WAIT = 0.1
        try:
            await asyncio.to_thread(_drag, s, [40])
            await asyncio.sleep(1.0)
        finally:
            sa.VOLUME_RETRY_WAIT = old
        return ctrl.sent
    assert asyncio.run(run()) == [40, 40], "设音量失败（101）后没有重试"


class FakeServer:
    def __init__(self, began_ago):
        import time as _t
        self.last_begin_at = _t.time() - began_ago


class FollowCfg(Cfg):
    follow_device_volume = True


def _run_with(cfg, began_ago, pcts, wait=0.4):
    async def run():
        ctrl = FakeController()
        s = sa.SpeakerAirPlay("127.0.0.1", ctrl, config=cfg())
        s._loop = asyncio.get_running_loop()
        s.airplay_server = FakeServer(began_ago)
        await asyncio.to_thread(_drag, s, pcts)
        await asyncio.sleep(wait)
        return ctrl.sent
    return asyncio.run(run())


def test_start_volume_ignored_when_following_device():
    """23:16 实测：开始播放时 iPhone 发来它记着的 19%，把音箱从 44 拉到 19"""
    assert _run_with(FollowCfg, 0.5, [19]) == []


def test_drag_after_start_still_sent_when_following_device():
    assert _run_with(FollowCfg, 10, [44]) == [44]


def test_start_volume_repeated_still_ignored():
    """开头 iPhone 把记着的 19% 连发好几次（07:44:55 发了 4 次），都不用"""
    assert _run_with(FollowCfg, 0.5, [19, 19, 19, 19]) == []


def test_user_volume_keys_during_start_window_sent():
    """.10 12-29 07:44:57：开头 3 秒里从 19 按到 38，以前全丢了，音箱还是 19"""
    sent = _run_with(FollowCfg, 0.5, [19, 19, 24, 29, 32, 34, 36, 38], wait=1.5)
    assert sent and sent[-1] == 38 and 19 not in sent, sent


def test_start_volume_sent_when_not_following():
    assert _run_with(Cfg, 0.5, [19]) == [19]


def test_resume_after_xiaoai_restores_music_volume():
    """放歌时叫了小爱：自动续播后音箱停在小爱自己的音量。续播成功后要把放歌的音量设回去
    （.10 2026-12-25 00:27 实测：续播后音量不对，只好在手机上又调了一遍）"""
    async def run():
        ctrl = FakeController()
        calls = {"status": 0}

        async def get_status():
            calls["status"] += 1
            return {"status": 0 if calls["status"] == 1 else 1}   # 第一次：被小爱打断

        async def play_url(url):
            return True

        async def get_volume():
            return 30                                  # 小爱说完话后音箱的音量
        ctrl.get_status = get_status
        ctrl.play_url = play_url
        ctrl.get_volume = get_volume

        class Srv:
            is_playing = True
            _last_volume_db = 0.0

        class C(Cfg):
            auto_resume_on_interrupt = True
            resume_delay_seconds = 0
        s = sa.SpeakerAirPlay("127.0.0.1", ctrl, config=C())
        s._loop = asyncio.get_running_loop()
        s.airplay_server = Srv()
        await asyncio.to_thread(_drag, s, [48])        # 放歌时调到 48
        await asyncio.sleep(0.4)
        ctrl.sent.clear()
        s._stream_url = "http://127.0.0.1:1/airplay/stream.wav"
        s._airplay_active = True
        s._play_grace_until = 0
        task = asyncio.create_task(s._poll_speaker_state())
        await asyncio.sleep(4.5)                       # 一轮轮询 3 秒
        s._airplay_active = False
        await asyncio.sleep(0.1)
        task.cancel()
        return ctrl.sent
    sent = asyncio.run(run())
    assert sent and sent[-1] == 48, f"续播后没把音量设回 48: {sent}"


def test_stop_retried_and_stream_closed_after_speaker_stopped():
    """小米云叫停超时：再叫一次；确认停了才通知关音频流。"""
    class StopCtrl(FakeController):
        def __init__(self):
            super().__init__()
            self.stops = 0

        async def stop(self, **kw):
            self.stops += 1
            await asyncio.sleep(0.05)
            return self.stops >= 2          # 第一次超时失败

    class Srv:
        def __init__(self):
            self.notified = []

        def speaker_stopped(self):
            self.notified.append(ctrl.stops)

    async def run():
        s = _speaker(ctrl)
        s._loop = asyncio.get_running_loop()
        s.airplay_server = srv
        await s._stop_speaker()

    ctrl = StopCtrl()
    srv = Srv()
    asyncio.run(run())
    assert ctrl.stops == 2, f"叫停失败后没有再叫一次（叫了 {ctrl.stops} 次）"
    assert srv.notified == [2], f"关流通知不对: {srv.notified}"


def test_play_grace_starts_after_successful_push():
    """推送失败重试了几次（每次小米云 1~4 秒）才成功：10 秒宽限期要从成功那一刻算。
    以前从第一次推送开始算，重试完宽限期已过，音箱还在连流就被当成“被打断”，又重推一次"""
    import time as _t
    real = _t.time
    clock = [0.0]

    class Ctrl(FakeController):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def play_url(self, url):
            self.calls += 1
            clock[0] += 6.0                 # 每次推送花 6 秒
            return self.calls >= 3

    async def run():
        ctrl = Ctrl()
        s = _speaker(ctrl)
        s._start_poll = lambda: None
        old_wait = sa.PLAY_RETRY_WAIT
        sa.PLAY_RETRY_WAIT = 0
        _t.time = lambda: real() + clock[0]
        try:
            await s._play_locked("http://127.0.0.1/x.wav", None)
            return s._play_grace_until - _t.time()
        finally:
            _t.time = real
            sa.PLAY_RETRY_WAIT = old_wait
    left = asyncio.run(run())
    assert left > 9, f"推送成功后只剩 {left:.1f}s 宽限期"


def test_airplay_push_landing_after_stop_stops_speaker():
    """AirPlay：推送还在等小米云回话时服务被后台重启停掉（会话号变了），
    回来后音箱在拉已经停掉的流，要补叫一次停，也不再设音量"""
    class Ctrl(FakeController):
        def __init__(self):
            super().__init__()
            self.stops = 0

        async def play_url(self, url):
            s._gen += 1                       # 等回话期间 stop() 了
            return True

        async def stop(self, **kw):
            self.stops += 1
            return True

    async def run():
        global s
        ctrl = Ctrl()
        s = _speaker(ctrl)
        s._start_poll = lambda: None
        await s._play_locked("http://127.0.0.1/x.wav", s._gen)
        return ctrl
    ctrl = asyncio.run(run())
    assert ctrl.stops == 1, f"停掉后才落地的推送没补叫停（{ctrl.stops} 次）"
    assert not ctrl.sent, f"已经作废的推送还去设了音量: {ctrl.sent}"


def test_old_connection_callbacks_ignored_after_stop():
    """后台重启：stop() 之后，旧 AirPlay 1 连接收尾时还会从 RTSP 线程调旧回调，
    不能再去叫音箱停 / 播放 / 设音量（新服务可能已经在放了）"""
    class Ctrl(FakeController):
        def __init__(self):
            super().__init__()
            self.stops = 0
            self.plays = 0

        async def play_url(self, url):
            self.plays += 1
            return True

        async def stop(self, **kw):
            self.stops += 1
            return True

    async def run():
        ctrl = Ctrl()
        s = _speaker(ctrl)
        s._start_poll = lambda: None
        s._loop = asyncio.get_running_loop()
        await s.stop()
        import threading
        def rtsp_thread():                    # 旧连接收尾
            s._on_play_start("http://127.0.0.1/old.wav")
            s._on_volume_change(_db(50))
            s._on_play_stop()
        t = threading.Thread(target=rtsp_thread)
        t.start()
        t.join()
        await asyncio.sleep(1.5)
        return ctrl
    ctrl = asyncio.run(run())
    assert ctrl.stops == 0 and ctrl.plays == 0 and not ctrl.sent, \
        f"服务停了旧连接还在指挥音箱：停 {ctrl.stops} 次，播 {ctrl.plays} 次，音量 {ctrl.sent}"
