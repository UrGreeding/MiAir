"""切歌：AirPlay 2 切歌时 shairport 同一毫秒发 pend + pbeg。

.10 上 2026-12-23 19:00–19:02 的日志：每次切歌都是
  pend → 停止音箱（异步）、pbeg → 推送播放（异步），停止指令落在播放之后，
  音箱刚开始拉新流就被停掉（「音箱断开 WAV 音频流连接」），或者 play_url 直接返回 101 失败；
  之后没人再推，队列一直满着丢（「音箱拉流跟不上，丢弃约 830ms」），一点声音都没有。
"""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from miair.airplay import shairport as sp  # noqa: E402
from miair.airplay import speaker_airplay as sa  # noqa: E402


# ---- shairport 这层：pend 紧跟 pbeg 是切歌，不该停了再开 ----

def _srv():
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    events = []
    srv.on_play_start = lambda url: events.append("start")
    srv.on_play_stop = lambda: events.append("stop")
    return srv, events


def test_track_switch_keeps_session():
    srv, events = _srv()
    srv.handle_metadata("ssnc", "pbeg", b"")
    srv.handle_metadata("ssnc", "pend", b"")
    srv.handle_metadata("ssnc", "pbeg", b"")     # 同一毫秒：切歌
    srv.handle_metadata("ssnc", "pfls", b"")
    srv.handle_metadata("ssnc", "prsm", b"")
    srv._idle_check(time.time() + sp.END_GRACE_SEC + 1)
    assert srv.is_playing
    assert events == ["start"], f"切歌不该让音箱停了再开: {events}"


def test_pend_alone_ends_after_grace():
    srv, events = _srv()
    srv.handle_metadata("ssnc", "pbeg", b"")
    srv.handle_metadata("ssnc", "pend", b"")
    srv._idle_check(time.time() + sp.END_GRACE_SEC + 0.5)
    assert not srv.is_playing
    assert events == ["start", "stop"], events
    srv._on_pcm(b"\x10\x27" * 4000, time.time())          # pend 之后的声音不接
    assert not srv.is_playing



def test_pbeg_right_when_pend_grace_expires():
    """pend 的 2 秒等待刚好到期、看守线程正在结束会话时来了 pbeg：新歌不能被停掉。

    以前看守线程先把 _pending_end 清掉、再去结束会话，中间没加锁；pbeg 落在这个空当里
    看到「没在等结束」又「还在播」，什么都不做，随后会话被结束，一直没声音。"""
    import threading
    srv, events = _srv()
    srv.handle_metadata("ssnc", "pbeg", b"")
    srv.handle_metadata("ssnc", "pend", b"")
    orig_end = srv._end_session

    def slow_end(*a, **k):          # 把「清掉等待」和「真正结束」之间的空当拉长
        time.sleep(0.3)
        return orig_end(*a, **k)
    srv._end_session = slow_end
    t = threading.Thread(target=srv._idle_check, args=(time.time() + sp.END_GRACE_SEC + 1,))
    t.start()
    time.sleep(0.1)
    srv.handle_metadata("ssnc", "pbeg", b"")     # 落在空当里
    t.join()
    assert srv.is_playing, f"新歌被停掉了: {events}"
    assert srv._stream_server._active, "音频流被关了"


# ---- 音箱这层：停止指令不能落在后来的播放之后；播放失败要重试 ----

class FakeSpeaker:
    hardware = "LX05"
    did = "1"   # 真的音箱配置都有 did（AirPlay 端口按它分）

    def get_dlna_name(self):
        return "假音箱"


class FakeController:
    def __init__(self, play_results=None):
        self.speaker = FakeSpeaker()
        self.calls = []
        self.play_results = list(play_results or [])

    async def play_url(self, url):
        self.calls.append("play")
        await asyncio.sleep(0.05)
        return self.play_results.pop(0) if self.play_results else True

    async def stop(self, **kw):
        await asyncio.sleep(0.3)          # 真机两次 API 调用，比 play 慢
        self.calls.append("stop")
        return True

    async def get_volume(self, strict=False):
        return 30

    async def set_volume(self, v):
        return True

    async def get_status(self):
        return {"status": 1}


class Cfg:
    default_volume = 0
    follow_device_volume = False
    auto_resume_on_interrupt = False
    resume_delay_seconds = 1


def _speaker(ctrl):
    s = sa.SpeakerAirPlay("127.0.0.1", ctrl, config=Cfg())
    return s


def test_stale_stop_skipped_on_track_switch():
    async def run():
        ctrl = FakeController()
        s = _speaker(ctrl)
        s._loop = asyncio.get_running_loop()
        s._on_play_start("http://x/stream.wav?sid=1")
        await asyncio.sleep(0.2)
        # 切歌：先停、紧接着开（回调从 shairport 线程来）
        await asyncio.to_thread(s._on_play_stop)
        await asyncio.to_thread(s._on_play_start, "http://x/stream.wav?sid=2")
        await asyncio.sleep(1.0)
        return ctrl.calls
    calls = asyncio.run(run())
    assert calls[-1] == "play", f"停止指令落在播放之后，音箱被停掉: {calls}"


def test_real_stop_still_stops():
    async def run():
        ctrl = FakeController()
        s = _speaker(ctrl)
        s._loop = asyncio.get_running_loop()
        s._on_play_start("http://x/stream.wav?sid=1")
        await asyncio.sleep(0.2)
        await asyncio.to_thread(s._on_play_stop)
        await asyncio.sleep(0.6)
        return ctrl.calls
    assert asyncio.run(run()) == ["play", "stop"]


def test_play_url_failure_retried():
    async def run():
        ctrl = FakeController(play_results=[False, True])
        s = _speaker(ctrl)
        s._loop = asyncio.get_running_loop()
        old = sa.PLAY_RETRY_WAIT
        sa.PLAY_RETRY_WAIT = 0.1
        try:
            s._on_play_start("http://x/stream.wav?sid=1")
            await asyncio.sleep(0.6)
        finally:
            sa.PLAY_RETRY_WAIT = old
        return ctrl.calls
    assert asyncio.run(run()) == ["play", "play"], "play_url 返回失败（101）后没有重试"


def test_stream_closed_after_speaker_stop():
    """切走时先叫音箱停，过几秒再关音频流。

    以前先关流、再经小米云叫音箱停（要 1 秒左右）：音箱先发现流断了，小爱就报“播放失败”。"""
    srv, events = _srv()
    seen = {}
    srv.on_play_stop = lambda: seen.setdefault("active_at_stop", srv._stream_server._active)
    old = sp.STREAM_CLOSE_MAX
    sp.STREAM_CLOSE_MAX = 0.3            # 一直没等到“音箱已停”的保底关流
    try:
        srv.handle_metadata("ssnc", "pbeg", b"")
        srv.handle_metadata("ssnc", "pend", b"")
        srv._idle_check(time.time() + sp.END_GRACE_SEC + 0.5)
        assert seen.get("active_at_stop") is True, "叫音箱停的时候音频流已经关了"
        assert srv._stream_server._active, "音频流关得太早"
        time.sleep(0.5)
        assert not srv._stream_server._active, "过了几秒音频流还没关"

        # 关流之前又开始放：新的流不能被这次延后的关闭掐掉
        srv.handle_metadata("ssnc", "pbeg", b"")
        srv.handle_metadata("ssnc", "pend", b"")
        srv._idle_check(time.time() + sp.END_GRACE_SEC + 0.5)
        srv.handle_metadata("ssnc", "pbeg", b"")
        time.sleep(0.5)
        assert srv.is_playing and srv._stream_server._active, "新开始的流被之前延后的关闭掐掉了"
    finally:
        sp.STREAM_CLOSE_MAX = old


def test_stream_kept_until_speaker_really_stopped():
    """小米云叫停很慢、甚至超时：音箱确认停了才关流，不能按固定几秒关。

    .10 上 04:14:26 切走，小米云 4 秒后回“request timed out”；固定 3 秒就关了流，
    04:14:31 音箱回来拉流拿到 404，小爱报“播放失败”。"""
    srv, events = _srv()
    srv.handle_metadata("ssnc", "pbeg", b"")
    srv.handle_metadata("ssnc", "pend", b"")
    srv._idle_check(time.time() + sp.END_GRACE_SEC + 0.5)
    time.sleep(3.6)                      # 叫停还没回来（比旧的固定 3 秒长）
    assert srv._stream_server._active, "音箱还没停住，音频流就关了"
    stopped = getattr(srv, "speaker_stopped", None)
    assert stopped, "没有“音箱已停”的通知入口"
    stopped()
    time.sleep(sp.STREAM_CLOSE_AFTER_STOP + 0.4)
    assert not srv._stream_server._active, "音箱停了之后音频流还没关"

    # 停住通知来晚了：中间又开始放，新流不能被关掉
    srv.handle_metadata("ssnc", "pbeg", b"")
    srv.handle_metadata("ssnc", "pend", b"")
    srv._idle_check(time.time() + sp.END_GRACE_SEC + 0.5)
    srv.handle_metadata("ssnc", "pbeg", b"")
    srv.speaker_stopped()
    time.sleep(sp.STREAM_CLOSE_AFTER_STOP + 0.4)
    assert srv.is_playing and srv._stream_server._active, "新开始的流被之前的停住通知关掉了"
