"""2026-12-25 DLNA 第 4 轮检查：暂停时轮询反复通知、自然播完路径和手机新歌撞车、失败后进度带到下一次、
放着时再按播放、云端暂停失败、停了被轮询改成在放、进度超过曲长、自然播完多停一次、音量参数不合法。

测试里的地址都是 127.0.0.1（本机临时起的服务）或 192.0.2.x（文档专用网段）。"""

import asyncio
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

from miair.dlna import renderer as rmod  # noqa: E402
from test_dlna_round2 import (  # noqa: E402
    RC, UDN, Cfg, _client, _playing, _setup, _soap,
)


async def _wait_for(cond, timeout=5.0):
    """等条件成立（不靠固定睡多久）；超时就回 False"""
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        await asyncio.sleep(0.02)
    return cond()


def _count_notify(r):
    n = []

    async def notify():
        n.append(r.transport_state)
    r.notify_state_change = notify
    return n


# ---------------------------------------------------------------- 1. 暂停时轮询读到“停了”

def test_paused_and_speaker_stopped_no_flip_notify():
    """用户暂停后（LX05 暂停其实是停止，音箱报 0）：每次轮询都不能再通知手机、写状态同步日志"""
    async def run():
        srv, r, sp = _setup(Cfg())
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        r._play_start_time = time.time() - 30
        await r.pause()
        r.volume = 30                       # 和音箱报的一样：音量没变，单看状态通知
        n = _count_notify(r)
        for _ in range(3):
            await srv._sync_renderer_state(UDN, r, {"status": 0, "volume": 30})
        state = r.transport_state
        await srv.stop()
        assert state == rmod.TRANSPORT_STATE_PAUSED, state
        assert n == [], f"暂停着、音箱也停着，轮询却通知了手机 {len(n)} 次: {n}"
    asyncio.run(run())


def test_interrupt_resume_task_not_rescheduled_each_poll():
    """被小爱打断后排了续播：之后每次轮询（音箱还是停着）不能把它取消再重排，不然续播一直往后推"""
    async def run():
        srv, r, sp = _setup(Cfg())
        _playing(r, 200.0, 50.0)
        await srv._sync_renderer_state(UDN, r, {"status": 0, "volume": 30})
        t1 = srv._resume_tasks.get(UDN)
        n = _count_notify(r)
        await srv._sync_renderer_state(UDN, r, {"status": 0, "volume": 30})
        await asyncio.sleep(0)
        t2 = srv._resume_tasks.get(UDN)
        cancelled = t1.cancelled() if t1 else None
        await srv.stop()
        assert t1 is not None, "被打断没排续播"
        assert t2 is t1 and not cancelled, "第二次轮询把已经排好的续播取消重排了"
        assert n == [], f"第二次轮询又通知了手机: {n}"
    asyncio.run(run())


# ---------------------------------------------------------------- 2. 快放完自动“下一首”（没有下一首）和手机换歌撞车

def test_next_track_no_next_uri_superseded_by_new_song():
    """快放完时自动走“模拟自然播完”：等音箱停的时候手机已经换了新歌开始放，回来不能把新歌改成停止、位置放到曲末"""
    async def run():
        srv, r, sp = _setup()
        meta = '<DIDL-Lite><item><res duration="0:03:20">x</res></item></DIDL-Lite>'
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", meta)
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        r._play_start_time = time.time() - 199
        orig = sp.stop

        async def stop(**kw):
            # 停音箱的这会儿手机换了新歌、按了播放
            await r.set_av_transport_uri(
                "http://192.0.2.1/b.mp3",
                '<DIDL-Lite><item><res duration="0:04:00">x</res></item></DIDL-Lite>')
            await r.play()
            return await orig(**kw)
        sp.stop = stop
        await r.next_track()
        state, pos, uri = r.transport_state, r._accumulated_time, r.current_uri
        check = r._play_check_task
        r.close()
        await srv.stop()
        assert uri == "http://192.0.2.1/b.mp3", uri
        assert state == rmod.TRANSPORT_STATE_PLAYING, f"手机新放的歌被改成了 {state}"
        assert pos == 0.0, f"新歌的位置被改成了 {pos}"
        assert check is not None, "新歌的进度检查被取消了"
    asyncio.run(run())


# ---------------------------------------------------------------- 3. 失败后旧的开始时间带到下一次播放

def test_failed_next_track_then_play_starts_from_zero():
    """切下一首叫音箱放失败（状态停止）：过一会手机再按播放，不能把失败前那首放了多久加进续播位置"""
    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        r._play_start_time = time.time() - 120
        r.next_uri = "http://192.0.2.1/b.mp3"
        seeks = []

        async def seek_url(uri, pos, dur, udn):
            seeks.append(pos)
            return "http://127.0.0.1:1/media/seek"
        r.seek_url_func = seek_url
        orig = sp.play_url
        fail = [True]

        async def play_url(url):
            if fail[0]:
                return False
            return await orig(url)
        sp.play_url = play_url
        ok1 = await r.next_track()
        st1 = r.transport_state
        fail[0] = False
        ok2 = await r.play()
        r.close()
        await srv.stop()
        assert not ok1 and st1 == rmod.TRANSPORT_STATE_STOPPED, (ok1, st1)
        assert ok2
        assert seeks == [], f"新歌从 {seeks} 秒开始放（把上一首失败前放的时间算进去了）"
    asyncio.run(run())


def test_failed_play_resets_start_time():
    """各条失败路径（播放、快进、上一首）把状态改成停止时，开始时间也要清零"""
    async def run():
        srv, r, sp = _setup()

        async def bad(url):
            return False
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")

        async def seek_url(uri, pos, dur, udn):
            return "http://127.0.0.1:1/media/seek"
        r.seek_url_func = seek_url
        sp.play_url = bad
        out = {}
        # 快进失败
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        r._play_start_time = time.time() - 60
        await r.seek("REL_TIME", "00:00:10")
        out["seek"] = (r.transport_state, r._play_start_time)
        # 上一首失败
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        r._play_start_time = time.time() - 60
        await r.previous_track()
        out["previous"] = (r.transport_state, r._play_start_time)
        r.close()
        await srv.stop()
        for k, (st, t) in out.items():
            assert st == rmod.TRANSPORT_STATE_STOPPED, (k, st)
            assert t == 0.0, f"{k} 失败后开始时间没清零: {t}"
    asyncio.run(run())


# ---------------------------------------------------------------- 4. 放着时再按播放

def test_play_while_playing_does_nothing():
    """已经在放、也没有新歌要放：手机再按一次播放不能快进重放（以前会按已放的时间快进再叫音箱放一遍）"""
    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        seeks = []

        async def seek_url(uri, pos, dur, udn):
            seeks.append(pos)
            return "http://127.0.0.1:1/media/seek"
        r.seek_url_func = seek_url
        assert await r.play()
        r._play_start_time = time.time() - 40        # 已经放了 40 秒
        n_calls = len(sp.calls)
        ok = await r.play()
        state = r.transport_state
        r.close()
        await srv.stop()
        assert ok
        assert state == rmod.TRANSPORT_STATE_PLAYING, state
        assert seeks == [] and len(sp.calls) == n_calls, f"在放时再按播放又快进重放了: {seeks} {sp.calls[n_calls:]}"
    asyncio.run(run())


# ---------------------------------------------------------------- 5. 小米云暂停/停止失败

def test_pause_cloud_failure_still_no_auto_resume():
    """手机按暂停但小米云那一下失败了（代理已经断了，音箱随后停下）：不能被当成小爱打断自动续播"""
    async def run():
        srv, r, sp = _setup(Cfg())
        _playing(r, 200.0, 50.0)

        async def bad():
            return False
        sp.pause = bad
        await r.pause()
        st, us = r.transport_state, r._user_stopped
        await srv._sync_renderer_state(UDN, r, {"status": 0, "volume": 30})
        queued = UDN in srv._resume_tasks
        r.close()
        await srv.stop()
        assert us, "暂停失败没记下“用户要暂停”"
        assert st == rmod.TRANSPORT_STATE_PAUSED, st
        assert not queued, "用户按了暂停，却排了自动续播"
    asyncio.run(run())


def test_stop_cloud_failure_still_no_auto_resume():
    """手机按停止但小米云那一下失败了：也要记下用户要停，不能续播"""
    async def run():
        srv, r, sp = _setup(Cfg())
        _playing(r, 200.0, 50.0)

        async def bad(**kw):
            return False
        sp.stop = bad
        await r.stop()
        st, us = r.transport_state, r._user_stopped
        await srv._sync_renderer_state(UDN, r, {"status": 0, "volume": 30})
        queued = UDN in srv._resume_tasks
        r.close()
        await srv.stop()
        assert us, "停止失败没记下“用户要停”"
        assert st == rmod.TRANSPORT_STATE_STOPPED, st
        assert not queued, "用户按了停止，却排了自动续播"
    asyncio.run(run())


# ---------------------------------------------------------------- 6. 停止时轮询读到音箱在放

def test_stopped_not_flipped_to_playing_by_poll():
    """渲染器是停止（比如手机按了停止、播放失败），轮询读到音箱在放：不能改成“在放”（进度不走，假在放）"""
    async def run():
        srv, r, sp = _setup(Cfg())
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r.volume = 30                       # 和音箱报的一样：音量没变，单看状态通知
        n = _count_notify(r)
        await srv._sync_renderer_state(UDN, r, {"status": 1, "volume": 30})
        state = r.transport_state
        await srv.stop()
        assert state == rmod.TRANSPORT_STATE_STOPPED, f"停止被轮询改成了 {state}"
        assert n == [], n
    asyncio.run(run())


# ---------------------------------------------------------------- 7. 进度不超过曲长

def test_position_capped_at_duration():
    """计时比音箱快（或快放完还没切）：报给手机的进度不能超过曲长"""
    async def run():
        srv, r, sp = _setup()
        meta = '<DIDL-Lite><item><res duration="0:01:40">x</res></item></DIDL-Lite>'
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", meta)
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        r._play_start_time = time.time() - 150
        info = r.get_position_info()
        r.close()
        await srv.stop()
        assert info["TrackDuration"] == "00:01:40", info
        assert info["RelTime"] == "00:01:40", f"进度超过了曲长: {info['RelTime']}"
        assert info["AbsTime"] == "00:01:40", info
    asyncio.run(run())


# ---------------------------------------------------------------- 8. 自然播完后切下一首不再停一次

def test_natural_end_next_track_skips_stop():
    """轮询发现音箱自己放完了、手机预设了下一首：音箱已经停了，不要再叫一次停止（LX05 上是两次小米云）"""
    async def run():
        srv, r, sp = _setup(Cfg())
        _playing(r, 200.0, 199.0)
        r.next_uri = "http://192.0.2.1/b.mp3"
        await srv._sync_renderer_state(UDN, r, {"status": 0})
        played = await _wait_for(lambda: any(c[0] == "play" for c in sp.calls))
        calls = list(sp.calls)
        r.close()
        await srv.stop()
        assert played, f"没切到下一首: {calls}"
        assert not any(c[0] in ("stop", "pause") for c in calls), f"音箱已经停了还叫了停止: {calls}"
    asyncio.run(run())


# ---------------------------------------------------------------- 11. 音量参数不合法

def test_set_volume_bad_arg_soap_fault():
    """SetVolume 的音量是空的或带小数：回 UPnP 402 参数错误，而不是直接 500 崩掉"""
    async def run():
        srv, r, sp = _setup()
        client = await _client(srv.app)
        out = []
        try:
            for v in ("", "50.5", "abc"):
                body, h = _soap("SetVolume", RC,
                                f"<Channel>Master</Channel><DesiredVolume>{v}</DesiredVolume>")
                resp = await client.post(f"/device/{UDN}/RenderingControl/control", data=body, headers=h)
                out.append((v, resp.status, await resp.text()))
        finally:
            await client.close()
            await srv.stop()
        for v, status, text in out:
            assert "<errorCode>402</errorCode>" in text, f"音量 {v!r} 没回 402: HTTP {status} {text[:200]}"
        assert not any(c[0] == "vol" for c in sp.calls), sp.calls
    asyncio.run(run())

