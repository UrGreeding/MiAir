"""2026-12-24 代码检查的第二批：DLNA 抢先后、自动续播、状态轮询、cookie 打码、ffmpeg、RTP 回绕。"""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair.dlna import renderer as rmod  # noqa: E402


class FakeSpeaker:
    did = "1"

    def __init__(self):
        self.calls = []

    async def play_url(self, url):
        self.calls.append(("play", url))
        return True

    async def stop(self, **kw):
        self.calls.append(("stop",))
        return True

    async def pause(self):
        self.calls.append(("pause",))
        return True


def _renderer():
    sp = FakeSpeaker()
    r = rmod.DLNARenderer("uuid:t", "测试", sp)
    return r, sp


def test_stop_during_slow_play_wins():
    """点播放后马上点停止：播放还在准备（seek 要等缓冲）时停止先执行完，播放之后不能再让音箱响"""
    async def run():
        r, sp = _renderer()
        await r.set_av_transport_uri("http://192.0.2.1/a.flac", "")
        r._accumulated_time = 10.0                    # 从 10 秒继续 → 要 seek

        async def slow_seek(uri, pos, dur, udn):
            await asyncio.sleep(0.3)
            return "http://seek"
        r.seek_url_func = slow_seek
        t = asyncio.create_task(r.play())
        await asyncio.sleep(0.1)
        await r.stop()
        await t
        assert ("play", "http://seek") not in sp.calls, f"按了停止，音箱还是被叫去播放: {sp.calls}"
        assert r.transport_state == rmod.TRANSPORT_STATE_STOPPED, r.transport_state
    asyncio.run(run())


def test_next_track_does_not_override_new_uri():
    """自动切下一首等音箱停的那 1 秒里，手机自己发来了新歌：不能被旧的「下一首」盖掉"""
    async def run():
        r, sp = _renderer()
        await r.set_av_transport_uri("http://192.0.2.1/a.flac", "")
        r.next_uri = "http://192.0.2.1/b.flac"
        t = asyncio.create_task(r.next_track())
        await asyncio.sleep(0.3)
        await r.set_av_transport_uri("http://192.0.2.1/c.flac", "")   # 手机端自己切到了 c
        await t
        assert r.current_uri == "http://192.0.2.1/c.flac", f"新歌被旧的下一首盖掉了: {r.current_uri}"
        assert not any(c[0] == "play" and "b.flac" in c[1] for c in sp.calls), sp.calls
    asyncio.run(run())


def test_auto_resume_respects_user_pause():
    """被小爱打断后等着自动续播的那几秒里，你在手机上按了暂停：到点不能又放起来"""
    from miair.dlna.device_server import DeviceServer

    async def run():
        srv = DeviceServer("127.0.0.1", 0)
        played = []

        class R:
            friendly_name = "测试"
            transport_state = rmod.TRANSPORT_STATE_PAUSED
            _last_control_time = 0.0

            async def play(self):
                played.append(1)
        r = R()
        srv.renderers = {"u": r}
        t = asyncio.create_task(srv._auto_resume_after_delay("u", 0.3))
        await asyncio.sleep(0.1)
        # 手机按了暂停：改变状态的指令会记 _last_user_op_time（手机的查询只刷新
        # _last_control_time，不算用户操作，见 test_dlna_round2）
        r._last_user_op_time = time.time()
        await t
        assert not played, "你按了暂停，到点还是自动续播了"
    asyncio.run(run())


def test_poll_survives_renderer_error():
    """状态轮询里某个渲染器出错，整个轮询不能悄悄停掉（之后手机端状态就不再更新）"""
    from miair.dlna.device_server import DeviceServer

    async def run():
        srv = DeviceServer("127.0.0.1", 0)
        calls = []

        class R:
            friendly_name = "测试"
            speaker = object()
            current_uri = "http://192.0.2.1/a.flac"
            transport_state = rmod.TRANSPORT_STATE_PAUSED
            _stuck_paused_since = 1.0                    # 很久以前就卡在暂停
            _user_stopped = False
            _last_control_time = 0.0
            event_manager = None

            async def reset_to_idle(self):
                calls.append(1)
                raise RuntimeError("模拟出错")
        srv.renderers = {"u": R()}
        t = asyncio.create_task(srv._poll_speaker_states())
        await asyncio.sleep(5.6)                         # 每 5 秒一轮
        alive = not t.done()
        t.cancel()
        try:
            await t
        except BaseException:
            pass
        assert calls and alive, f"出一次错轮询就停了: 调用 {len(calls)} 次, 还活着 {alive}"
    asyncio.run(run())


def test_cookie_mask_hides_other_tokens():
    """手动粘贴整串浏览器 cookie 时，serviceToken 之类也要打码，不能原样从接口返回"""
    from miair.web import api
    c = "userId=123456789; passToken=abc; serviceToken=SECRET1; ssecurity=SECRET2; deviceId=d1"
    out = api._mask_cookie(c)
    assert "SECRET1" not in out and "SECRET2" not in out and "abc" not in out, out
    assert "deviceId=d1" in out


def test_ffmpeg_only_network_inputs():
    """视频地址原样交给 ffmpeg：局域网里任何人都能发 file:// 让它读本机文件。只许网络协议"""
    from miair.dlna.transcode import TranscodeMixin
    cmd = TranscodeMixin.extract_cmd("ffmpeg", "http://192.0.2.1/v.mp4", 0)
    assert "-protocol_whitelist" in cmd, cmd
    wl = cmd[cmd.index("-protocol_whitelist") + 1]
    assert "file" not in wl.split(","), wl
    assert cmd.index("-protocol_whitelist") < cmd.index("-i")


def test_rtp_timestamp_wraparound():
    """RTP 时间戳 32 位会回绕（约 27 小时一次）：回绕后算出负数，锚点和漂移不再更新"""
    from miair.airplay import rtp
    assert rtp.rtp_diff(5, 0xFFFFFFF0) == 21
    assert rtp.rtp_diff(0xFFFFFFF0, 5) == -21
    assert rtp.rtp_diff(1000, 400) == 600


def test_dlna_resume_restores_music_volume():
    """DLNA 放歌时叫了小爱：自动续播后音箱停在小爱的音量，要设回放歌时的音量"""
    from miair.dlna.device_server import DeviceServer

    async def run():
        r, sp = _renderer()
        vols = []

        async def set_volume(v):
            vols.append(v)
            return True

        async def get_volume():
            return 30                                   # 小爱说完话后音箱的音量
        sp.set_volume = set_volume
        sp.get_volume = get_volume
        await r.set_av_transport_uri("http://192.0.2.1/a.flac", "")
        await r.play()
        await asyncio.sleep(0.7)                        # 首次播放的默认音量先应用完
        await r.set_volume(48)                          # 放歌时调到 48
        r.transport_state = rmod.TRANSPORT_STATE_PAUSED  # 被小爱打断
        await r.get_volume()                            # 等的时候手机来查音量，读到小爱的 30
        vols.clear()
        srv = DeviceServer("127.0.0.1", 0)
        srv.renderers = {"u": r}
        await srv._auto_resume_after_delay("u", 0.1)
        await asyncio.sleep(1.0)
        return vols, r.volume
    vols, vol = asyncio.run(run())
    assert vols and vols[-1] == 48, f"续播后没把音量设回 48: {vols}"
    assert vol == 48, vol


if __name__ == "__main__":
    import traceback
    ok = fail = 0
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            try:
                f(); ok += 1; print("ok", n)
            except Exception as e:
                fail += 1; print("FAIL", n, type(e).__name__, str(e)[:200])
    print(f"通过 {ok}，失败 {fail}")
