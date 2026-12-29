"""2026-12-25 DLNA 第二轮检查：切歌后被 403、续播被查询挡住、自然播完当打断、WAV 内存、
ffmpeg 卡事件循环、分段下载不校验、半截数据快进、视频取声音停不掉、切歌旧下载不停、
GetVolume 打小米云、快进后宽限期、订阅上限、关停接口。

测试里的地址都是 127.0.0.1（本机临时起的服务）或 192.0.2.x（文档专用网段）。"""

import asyncio
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from miair.dlna import renderer as rmod  # noqa: E402

AVT = "urn:schemas-upnp-org:service:AVTransport:1"
RC = "urn:schemas-upnp-org:service:RenderingControl:1"
UDN = "uuid:t"


# ---------------------------------------------------------------- 公共

class FakeSpeaker:
    did = "1"

    def __init__(self):
        self.calls = []
        self.vol_calls = 0
        self.speaker = types.SimpleNamespace(
            hardware="LX06", _NON_LOSSLESS_HARDWARE=set(),
            needs_audio_conversion=lambda ct: False)

    async def play_url(self, url):
        self.calls.append(("play", url))
        return True

    async def stop(self, **kw):
        self.calls.append(("stop", kw))
        return True

    async def pause(self):
        self.calls.append(("pause",))
        return True

    async def set_volume(self, v):
        self.calls.append(("vol", v))
        return True

    async def get_volume(self, strict=False):
        self.vol_calls += 1
        return 30

    async def get_status(self):
        return {"status": 1, "volume": 30}


class Cfg:
    auto_resume_on_interrupt = True
    resume_delay_seconds = 30
    default_volume = 0
    follow_device_volume = True


def _setup(config=None):
    """真的 DeviceServer + 真的渲染器 + 假音箱；默认不预缓冲、代理地址用固定的"""
    from miair.dlna.device_server import DeviceServer
    srv = DeviceServer("127.0.0.1", 0, config=config)
    sp = FakeSpeaker()
    r = rmod.DLNARenderer(UDN, "测试", sp, config=config)
    srv.register_renderer(r)
    r.pre_buffer_func = None
    r.proxy_url_func = lambda uri, udn: "http://127.0.0.1:1/media/x"
    r._volume_initialized = True                     # 不要首次播放的默认音量来捣乱
    return srv, r, sp


def _done_buf(url, data, ct="audio/flac"):
    from miair.dlna.media_buffer import MediaBuffer
    b = MediaBuffer(url)
    b.data = bytearray(data)
    b.total_size = len(data)
    b.content_type = ct
    b.download_complete = True
    b._headers_event.set()
    b._complete_event.set()
    return b


def _soap(action, urn=AVT, args=""):
    body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
            f'<s:Body><u:{action} xmlns:u="{urn}"><InstanceID>0</InstanceID>{args}</u:{action}>'
            '</s:Body></s:Envelope>')
    return body, {"SOAPAction": f'"{urn}#{action}"', "Content-Type": "text/xml"}


async def _client(app):
    c = TestClient(TestServer(app))
    await c.start_server()
    return c


def _make_audio(seconds=3):
    """镜像里的 ffmpeg 只有 mp3/pcm/alac 编码器，用 mp3 当“要转码的源”"""
    d = tempfile.mkdtemp(prefix="miair_t_")
    p = os.path.join(d, "a.mp3")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={seconds}", "-ac", "2", "-ar", "44100",
                    "-c:a", "libmp3lame", p], check=True)
    with open(p, "rb") as f:
        data = f.read()
    shutil.rmtree(d, ignore_errors=True)
    return data


# ---------------------------------------------------------------- 1. 放行代理

def test_next_track_unblocks_proxy():
    """切下一首时先中止了旧连接（会把音箱加进屏蔽名单）：之后音箱来拉新歌不能被 403"""
    body = b"\xff\xfb" + b"\x00" * 3000

    async def src(req):
        return web.Response(body=body, content_type="audio/mpeg")

    async def run():
        sapp = web.Application()
        sapp.router.add_get("/b.mp3", src)
        source = await _client(sapp)
        srv, r, sp = _setup()
        r.proxy_url_func = srv.create_proxy_url
        client = await _client(srv.app)
        try:
            await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
            r.transport_state = rmod.TRANSPORT_STATE_PLAYING
            r.next_uri = str(source.make_url("/b.mp3"))
            await r.next_track()
            plays = [c[1] for c in sp.calls if c[0] == "play"]
            assert plays, sp.calls
            assert UDN not in srv._paused_proxy_udns, "切歌后音箱还在屏蔽名单里"
            from urllib.parse import urlsplit
            path = urlsplit(plays[-1]).path
            resp = await client.get(path)
            data = await resp.read()
            assert resp.status == 200, f"音箱拉新歌被拒: HTTP {resp.status}"
            assert data == body
        finally:
            await client.close()
            await source.close()
            await srv.stop()
    asyncio.run(run())


def test_previous_track_after_pause_unblocked():
    """暂停（屏蔽代理）后按上一首：要放行，不然音箱拉不到"""
    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        await r.pause()
        assert UDN in srv._paused_proxy_udns
        seen = []
        orig = sp.play_url

        async def play_url(url):
            seen.append(UDN in srv._paused_proxy_udns)
            return await orig(url)
        sp.play_url = play_url
        await r.previous_track()
        await srv.stop()
        assert seen == [False], f"上一首叫音箱放的时候还在屏蔽名单里: {seen}"
    asyncio.run(run())


def test_seek_while_paused_unblocks_then_reblocks():
    """暂停时快进：叫音箱放的那一下要放行，放完再暂停后重新屏蔽"""
    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r._track_duration = 200.0
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        r._play_start_time = time.time()
        await r.pause()

        async def seek_url(uri, pos, dur, udn):
            return "http://127.0.0.1:1/media/seek"
        r.seek_url_func = seek_url
        seen = []
        orig = sp.play_url

        async def play_url(url):
            seen.append(UDN in srv._paused_proxy_udns)
            return await orig(url)
        sp.play_url = play_url
        ok = await r.seek("REL_TIME", "00:01:00")
        await srv.stop()
        assert ok
        assert seen == [False], f"暂停时快进，叫音箱放的时候还被屏蔽: {seen}"
        assert r.transport_state == rmod.TRANSPORT_STATE_PAUSED
        assert UDN in srv._paused_proxy_udns, "快进完保持暂停，应该重新屏蔽"
    asyncio.run(run())


# ---------------------------------------------------------------- 2. 查询不算用户操作

def _paused_for_resume(r):
    r.current_uri = "http://192.0.2.1/a.mp3"
    r._track_duration = 200.0
    r._accumulated_time = 20.0
    r.transport_state = rmod.TRANSPORT_STATE_PAUSED
    r._music_volume = 48

    async def seek_url(uri, pos, dur, udn):
        return "http://127.0.0.1:1/media/seek"
    r.seek_url_func = seek_url


def test_auto_resume_not_blocked_by_queries():
    """被小爱打断后等着续播：手机每秒查进度/状态/音量、续订事件，都不能算“用户操作过”"""
    async def run():
        srv, r, sp = _setup()
        _paused_for_resume(r)
        client = await _client(srv.app)
        stop = asyncio.Event()

        async def poller():
            while not stop.is_set():
                for a, urn in (("GetPositionInfo", AVT), ("GetTransportInfo", AVT), ("GetVolume", RC)):
                    body, h = _soap(a, urn, "<Channel>Master</Channel>" if urn == RC else "")
                    svc = "AVTransport" if urn == AVT else "RenderingControl"
                    resp = await client.post(f"/device/{UDN}/{svc}/control", data=body, headers=h)
                    await resp.read()
                resp = await client.request("SUBSCRIBE", f"/device/{UDN}/AVTransport/event",
                                            headers={"SID": "uuid:x", "TIMEOUT": "Second-300"})
                await resp.read()
                await asyncio.sleep(0.05)
        pt = asyncio.create_task(poller())
        try:
            await srv._auto_resume_after_delay(UDN, 0.4)
            await asyncio.sleep(0.2)
        finally:
            stop.set()
            await pt
            await client.close()
            await srv.stop()
        assert any(c[0] == "play" for c in sp.calls), f"手机只是在查询，续播却没触发: {sp.calls}"
        assert ("vol", 48) in sp.calls, f"续播后没把音量设回 48: {sp.calls}"
    asyncio.run(run())


def test_auto_resume_skipped_after_user_pause_soap():
    """等续播时手机真的按了暂停：不能续播"""
    async def run():
        srv, r, sp = _setup()
        _paused_for_resume(r)
        client = await _client(srv.app)
        try:
            t = asyncio.create_task(srv._auto_resume_after_delay(UDN, 0.4))
            await asyncio.sleep(0.1)
            body, h = _soap("Pause")
            resp = await client.post(f"/device/{UDN}/AVTransport/control", data=body, headers=h)
            await resp.read()
            await t
        finally:
            await client.close()
            await srv.stop()
        assert not any(c[0] == "play" for c in sp.calls), f"按了暂停还是续播了: {sp.calls}"
    asyncio.run(run())


def test_auto_resume_skipped_after_user_set_volume():
    """等续播时手机调了音量（用户操作）：以手机为准，不自动续播"""
    async def run():
        srv, r, sp = _setup()
        _paused_for_resume(r)
        client = await _client(srv.app)
        try:
            t = asyncio.create_task(srv._auto_resume_after_delay(UDN, 0.4))
            await asyncio.sleep(0.1)
            body, h = _soap("SetVolume", RC, "<Channel>Master</Channel><DesiredVolume>20</DesiredVolume>")
            resp = await client.post(f"/device/{UDN}/RenderingControl/control", data=body, headers=h)
            await resp.read()
            await t
        finally:
            await client.close()
            await srv.stop()
        assert not any(c[0] == "play" for c in sp.calls), f"调了音量还是续播了: {sp.calls}"
    asyncio.run(run())


# ---------------------------------------------------------------- 3. 自然播完 / 不知道曲长

def _playing(r, duration, elapsed):
    r.current_uri = "http://192.0.2.1/a.mp3"
    r._track_duration = duration
    r._accumulated_time = 0.0
    r._play_start_time = time.time() - elapsed
    r._play_grace_until = 0.0
    r.transport_state = rmod.TRANSPORT_STATE_PLAYING


def test_natural_end_not_treated_as_interrupt():
    """放到曲末音箱自己停了：报 STOPPED、位置在曲末、不排续播（以前当成被打断，又从头放）"""
    async def run():
        srv, r, sp = _setup(Cfg())
        _playing(r, 200.0, 198.5)
        await srv._sync_renderer_state(UDN, r, {"status": 0})
        state, pos, queued = r.transport_state, r._get_elapsed_time(), UDN in srv._resume_tasks
        await srv.stop()
        assert state == rmod.TRANSPORT_STATE_STOPPED, f"自然播完却报 {state}"
        assert not queued, "自然播完还排了自动续播"
        assert pos >= 199.0, f"位置应在曲末，现在 {pos:.1f}"
    asyncio.run(run())


def test_early_stop_still_interrupt():
    """曲子才放到一半音箱停了：还是当被打断，保持位置、排续播"""
    async def run():
        srv, r, sp = _setup(Cfg())
        _playing(r, 200.0, 50.0)
        await srv._sync_renderer_state(UDN, r, {"status": 0})
        state, queued = r.transport_state, UDN in srv._resume_tasks
        await srv.stop()
        assert state == rmod.TRANSPORT_STATE_PAUSED, state
        assert queued, "被打断没排续播"
    asyncio.run(run())


def test_unknown_duration_natural_end():
    """不知道曲长、一直正常在放，音箱停了：当自然结束，不能当打断（否则续播从头再放，永远循环）"""
    async def run():
        srv, r, sp = _setup(Cfg())
        _playing(r, 0.0, 120.0)
        await srv._sync_renderer_state(UDN, r, {"status": 0})
        state, queued = r.transport_state, UDN in srv._resume_tasks
        await srv.stop()
        assert state == rmod.TRANSPORT_STATE_STOPPED, state
        assert not queued
    asyncio.run(run())


def test_natural_end_with_next_uri_plays_next():
    """自然播完、手机预设了下一首：直接切下一首"""
    async def run():
        srv, r, sp = _setup(Cfg())
        _playing(r, 200.0, 199.0)
        r.next_uri = "http://192.0.2.1/b.mp3"
        await srv._sync_renderer_state(UDN, r, {"status": 0})
        await asyncio.sleep(1.6)                       # next_track 里要等音箱停 1 秒
        cur = r.current_uri
        await srv.stop()
        assert cur == "http://192.0.2.1/b.mp3", f"没切到下一首: {cur}"
        assert any(c[0] == "play" for c in sp.calls), sp.calls
    asyncio.run(run())


def test_play_unknown_duration_no_ratio_seek():
    """不知道曲长时续播：不能按 3600 秒算比例去截（从错误位置放），ffmpeg 不行就从头放"""
    async def run():
        srv, r, sp = _setup()
        a = "http://192.0.2.1/a.flac"
        srv._media_buffers["b1"] = _done_buf(a, b"fLaC" + b"\x00" * 5000)
        srv._url_to_buffer[a] = "b1"
        ratio_calls = []

        async def no_ffmpeg(data, secs, ct, room=None):
            return None

        def ratio(data, r_, ct):
            ratio_calls.append(r_)
            return bytearray(b"\x01" * 100)
        srv._ffmpeg_seek = no_ffmpeg
        srv._format_seek = ratio
        await r.set_av_transport_uri(a, "")            # 元数据里没有曲长
        r._accumulated_time = 30.0
        ok = await r.play()
        pos = r._get_elapsed_time()
        await srv.stop()
        assert ok
        assert not ratio_calls, f"不知道曲长还按比例截了: {ratio_calls}"
        assert ("play", "http://127.0.0.1:1/media/x") in sp.calls, sp.calls
        assert pos < 2.0, f"从头放了位置却是 {pos:.1f}"
    asyncio.run(run())


# ---------------------------------------------------------------- 4. WAV 不放内存

def _make_alac(seconds=3):
    """要转码的格式（ALAC 的 m4a；镜像里的 ffmpeg 能编 ALAC）。代理按文件头认格式，
    拿 mp3 冒充“未知类型”会被认出来、不转"""
    d = tempfile.mkdtemp(prefix="miair_t_")
    p = os.path.join(d, "a.m4a")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={seconds}", "-ac", "2", "-ar", "44100",
                    "-c:a", "alac", p], check=True)
    with open(p, "rb") as f:
        data = f.read()
    shutil.rmtree(d, ignore_errors=True)
    return data


def test_wav_served_from_file_not_memory():
    """要转 WAV 的音箱：转好的 WAV 放临时文件发（支持 Range），内存里还是原来的数据"""
    src = _make_alac(3)

    async def run():
        srv, r, sp = _setup()
        sp.speaker.needs_audio_conversion = lambda ct: True
        # 服务器没给类型：按文件头认出是 m4a，要转 WAV（mp3/wav 的不转）
        buf = _done_buf("http://192.0.2.1/a.m4a", src, ct="application/octet-stream")
        srv._media_buffers["b1"] = buf
        srv._url_to_buffer["http://192.0.2.1/a.m4a"] = "b1"
        srv._proxy_tokens["tok"] = ("b1", 0, UDN)
        client = await _client(srv.app)
        try:
            resp = await client.get("/media/tok")
            wav = await resp.read()
            assert resp.status == 200, resp.status
            assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE", wav[:16]
            assert len(wav) > 3 * 44100 * 4 * 0.9, len(wav)
            assert bytes(buf.data) == src, "转好的 WAV 被整个放进内存了"
            resp = await client.get("/media/tok", headers={"Range": "bytes=100-199"})
            part = await resp.read()
            assert resp.status == 206, resp.status
            assert part == wav[100:200]
            path = getattr(buf, "_wav_path", None)
            assert path and os.path.exists(path), path
            srv._remove_buffer("b1")
            assert not os.path.exists(path), "缓冲清掉后临时 WAV 没删"
        finally:
            await client.close()
            await srv.stop()
    asyncio.run(run())


# ---------------------------------------------------------------- 5. ffmpeg 快进的读写不卡事件循环

def test_ffmpeg_seek_file_io_off_loop():
    """快进时写/读最多 40MB 的临时文件要放到线程里做，不能卡住事件循环"""
    src = _make_audio(3)
    from miair.dlna.transcode import TranscodeMixin

    async def run():
        srv, r, sp = _setup()
        threads = []

        def w(path, data):
            threads.append(threading.current_thread() is threading.main_thread())
            return TranscodeMixin._write_file(path, data)

        def rd(path):
            threads.append(threading.current_thread() is threading.main_thread())
            return TranscodeMixin._read_file(path)
        srv._write_file = w
        srv._read_file = rd
        out = await srv._ffmpeg_seek(bytearray(src), 1.0, "audio/mpeg")
        await srv.stop()
        assert out and len(out) < len(src), "ffmpeg 快进没出结果"
        assert len(threads) == 2 and not any(threads), f"临时文件读写在事件循环线程里做: {threads}"
    asyncio.run(run())


# ---------------------------------------------------------------- 6/7. 分段下载

_BIG = 6 * 1024 * 1024 + 123


def _range_app(body, mode, delay0=0.0):
    """mode: ignore=不管 Range 都回 200 整个；wrong=回 206 但总从 0 开始；good=正常"""
    async def h(req):
        rng = req.headers.get("Range")
        if req.method == "HEAD" or not rng:
            return web.Response(body=body, content_type="audio/flac", headers={"Accept-Ranges": "bytes"})
        a, b = rng.split("=")[1].split("-")
        a, b = int(a), int(b)
        if mode == "ignore":
            return web.Response(body=body, content_type="audio/flac")
        if mode == "wrong":
            n = b - a + 1
            return web.Response(status=206, body=body[:n], content_type="audio/flac",
                                headers={"Content-Range": f"bytes 0-{n - 1}/{len(body)}"})
        if a == 0 and delay0:
            await asyncio.sleep(delay0)
        return web.Response(status=206, body=body[a:b + 1], content_type="audio/flac",
                            headers={"Content-Range": f"bytes {a}-{b}/{len(body)}"})
    app = web.Application()
    app.router.add_get("/f", h)
    return app


def _download(mode):
    import aiohttp
    from miair.dlna.media_buffer import MediaBuffer
    body = os.urandom(_BIG)

    async def run():
        source = await _client(_range_app(body, mode))
        session = aiohttp.ClientSession()
        try:
            buf = MediaBuffer(str(source.make_url("/f")))
            await buf.start_download(session)
            await buf.wait_for_completion(timeout=30)
            return buf
        finally:
            await session.close()
            await source.close()
    buf = asyncio.run(run())
    return buf, body


def test_multi_download_rejects_200_full_body():
    """分段下载时服务器不管 Range 回 200 整个文件：不能接（以前切片赋值把缓冲撑大、数据乱）"""
    buf, body = _download("ignore")
    assert buf.download_complete and not buf.error, buf.error
    assert len(buf.data) == len(body), f"缓冲大小不对: {len(buf.data)} != {len(body)}"
    assert bytes(buf.data) == body, "数据乱了"


def test_multi_download_rejects_wrong_content_range():
    """回 206 但 Content-Range 起点不对：不能接，退回单线程"""
    buf, body = _download("wrong")
    assert buf.download_complete and not buf.error, buf.error
    assert bytes(buf.data) == body, "按错的位置写进去了"


def test_multi_download_ok_and_prefix_tracked():
    """正常分段下载结果正确；第一段慢的时候，已下载的连续前缀是 0（预分配的不能算）"""
    import aiohttp
    from miair.dlna.media_buffer import MediaBuffer
    body = os.urandom(_BIG)

    async def run():
        source = await _client(_range_app(body, "good", delay0=1.0))
        session = aiohttp.ClientSession()
        try:
            buf = MediaBuffer(str(source.make_url("/f")))
            await buf.start_download(session)
            # 等预分配好（分段已经发出去、第一段还卡着 1 秒）再看；以前固定等 0.6 秒，机器忙时还没分配
            for _ in range(500):
                if len(buf.data) == len(body):
                    break
                await asyncio.sleep(0.01)
            mid = (len(buf.data), buf.contiguous_bytes)
            await buf.wait_for_completion(timeout=30)
            return buf, mid
        finally:
            await session.close()
            await source.close()
    buf, mid = asyncio.run(run())
    assert mid[0] == len(body) and mid[1] == 0, f"第一段还没下好，连续前缀却是 {mid[1]}"
    assert buf.download_complete and bytes(buf.data) == body
    assert buf.contiguous_bytes == len(body)


def _seek_srv():
    srv, r, sp = _setup()
    got = []

    async def fake_ffmpeg(data, secs, ct, room=None):
        got.append(len(data))
        return b"\x01" * 300
    srv._ffmpeg_seek = fake_ffmpeg
    return srv, got


def _short_seek_wait(fn):
    """快进等下载的上限临时改成 0.2 秒，跑完改回（别影响别的测试）"""
    from miair.dlna import media_proxy

    def wrapped():
        old = getattr(media_proxy, "_SEEK_WAIT", None)
        media_proxy._SEEK_WAIT = 0.2
        try:
            fn()
        finally:
            if old is None:
                del media_proxy._SEEK_WAIT
            else:
                media_proxy._SEEK_WAIT = old
    wrapped.__name__ = fn.__name__
    wrapped.__doc__ = fn.__doc__
    return wrapped


@_short_seek_wait
def test_seek_partial_download_target_not_ready():
    """下载没完、预分配了整块但前面还是空的：快进不能拿全是 0 的数据去截"""
    from miair.dlna.media_buffer import MediaBuffer

    async def run():
        srv, got = _seek_srv()
        a = "http://192.0.2.1/a.flac"
        buf = MediaBuffer(a)
        buf.total_size = 10 * 1024 * 1024
        buf.data = bytearray(buf.total_size)            # 分段下载一开始就整块预分配
        buf._chunks = [(0, buf.total_size - 1)]         # 分段下载的记账：这一段还一个字节都没下
        buf._chunk_done = [0]
        buf._headers_event.set()
        srv._media_buffers["b1"] = buf
        srv._url_to_buffer[a] = "b1"
        url = await srv.create_seek_url(a, 50.0, 100.0, UDN)
        await srv.stop()
        assert url is None and not got, f"拿空洞数据做了快进: {got}"
    asyncio.run(run())


@_short_seek_wait
def test_seek_partial_download_target_ready():
    """下载没完，但目标位置已经在连续下好的范围里：可以用，且只用下好的那段"""
    from miair.dlna.media_buffer import MediaBuffer

    async def run():
        srv, got = _seek_srv()
        a = "http://192.0.2.1/a.flac"
        buf = MediaBuffer(a)
        buf.total_size = 10 * 1024 * 1024
        buf.data = bytearray(b"\x02" * (4 * 1024 * 1024))   # 单线程下了前 4MB
        buf._headers_event.set()
        srv._media_buffers["b1"] = buf
        srv._url_to_buffer[a] = "b1"
        url = await srv.create_seek_url(a, 10.0, 100.0, UDN)
        await srv.stop()
        assert url and got == [4 * 1024 * 1024], (url, got)
    asyncio.run(run())


# ---------------------------------------------------------------- 8. 视频取声音能被中止

def test_extract_registered_and_aborted():
    """视频取声音的 ffmpeg：暂停/停止时要能中止（以前没登记，ffmpeg 一直跑）"""
    async def run():
        srv, r, sp = _setup()
        srv.extract_cmd = lambda ff, url, start: ["sh", "-c", "exec cat /dev/zero"]
        procs = []
        orig = asyncio.create_subprocess_exec

        async def wrap(*a, **k):
            p = await orig(*a, **k)
            procs.append((p, k))
            return p
        asyncio.create_subprocess_exec = wrap
        client = await _client(srv.app)
        try:
            url = srv.create_extract_url("http://192.0.2.1/v.mp4", UDN, 0)
            resp = await client.get("/extract/" + url.rsplit("/", 1)[1])
            first = await resp.content.read(65536)
            assert first and procs
            assert srv._active_proxy_tasks.get(UDN), "取声音的连接没登记，暂停时中止不了"
            srv.abort_proxy_for_renderer(UDN)
            for _ in range(30):
                if procs[0][0].returncode is not None:
                    break
                await asyncio.sleep(0.1)
            alive = procs[0][0].returncode is None
            resp.close()
        finally:
            asyncio.create_subprocess_exec = orig
            await client.close()
            for p, _ in procs:
                if p.returncode is None:
                    p.kill()
                    await p.wait()
            await srv.stop()
        assert not alive, "中止后 ffmpeg 还在跑"
    asyncio.run(run())


# ---------------------------------------------------------------- 9. 切歌时旧下载停掉 / 单线程内存上限

def test_new_uri_cancels_stale_download():
    """快速切歌：上一首还没下完的缓冲要删掉、下载要停（以前一直下，内存叠加）"""
    from miair.dlna import media_proxy
    from miair.dlna.media_buffer import MediaBuffer

    class HangBuf(MediaBuffer):
        async def start_download(self, session):
            self._download_task = asyncio.create_task(asyncio.sleep(3600))

    async def run():
        old = media_proxy.MediaBuffer
        media_proxy.MediaBuffer = HangBuf
        srv, r, sp = _setup()
        r.pre_buffer_func = srv.start_buffering
        try:
            await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
            await asyncio.sleep(0.05)
            bid = srv._url_to_buffer["http://192.0.2.1/a.mp3"]
            a_buf = srv._media_buffers[bid]
            await r.set_av_transport_uri("http://192.0.2.1/b.mp3", "")
            await asyncio.sleep(0.05)
            gone = bid not in srv._media_buffers
            cancelled = a_buf._download_task.cancelled() or a_buf._download_task.done()
        finally:
            media_proxy.MediaBuffer = old
            await srv.stop()
        assert gone, "上一首没下完的缓冲还留着"
        assert cancelled, "上一首的下载还在跑"
    asyncio.run(run())


def test_single_download_memory_cap():
    """不报大小的单线程下载：每块写进去前也查总内存上限，超了就不缓冲（让音箱直接拉原地址）"""
    from miair.dlna.media_buffer import TOO_BIG

    async def src(req):
        resp = web.StreamResponse()
        resp.content_type = "audio/mpeg"
        resp.enable_chunked_encoding()
        await resp.prepare(req)
        if req.method != "HEAD":
            for _ in range(48):
                await resp.write(b"\x02" * 65536)
        await resp.write_eof()
        return resp

    async def run():
        sapp = web.Application()
        sapp.router.add_get("/s.mp3", src)
        source = await _client(sapp)
        srv, r, sp = _setup()
        srv._max_buffer_memory = 1024 * 1024
        url = str(source.make_url("/s.mp3"))
        r.current_uri = url
        try:
            srv.start_buffering(url)
            await asyncio.sleep(0.05)
            buf = srv._media_buffers[srv._url_to_buffer[url]]
            await buf.wait_for_completion(timeout=20)
            return buf.error, len(buf.data)
        finally:
            await source.close()
            await srv.stop()
    err, size = asyncio.run(run())
    assert err == TOO_BIG and size == 0, f"超过总内存上限还在下: error={err} size={size}"


# ---------------------------------------------------------------- 10. 音量 / 日志

def test_get_volume_no_cloud_call():
    """手机查音量直接回记着的音量，不每次打小米云"""
    from miair.dlna.soap_handler import handle_soap_request

    async def run():
        srv, r, sp = _setup()
        r.volume = 42
        r._volume_at = time.time()       # 刚从音箱读过（旧了会在后台读一次，见下一个测试）
        xml, code = await handle_soap_request(r, RC, "GetVolume", {"InstanceID": "0"})
        await srv.stop()
        return xml, code, sp.vol_calls
    xml, code, calls = asyncio.run(run())
    assert code == 200 and "42" in xml, xml
    assert calls == 0, f"查一次音量打了 {calls} 次小米云"


def test_poll_updates_volume():
    """状态轮询拿到的音量顺手记下来（放歌时也记成放歌音量）"""
    async def run():
        srv, r, sp = _setup()
        _playing(r, 200.0, 10.0)
        r.volume = 50
        await srv._sync_renderer_state(UDN, r, {"status": 1, "volume": 37})
        v, mv = r.volume, r._music_volume
        r.transport_state = rmod.TRANSPORT_STATE_PAUSED
        await srv._sync_renderer_state(UDN, r, {"status": 2, "volume": 25})
        v2, mv2 = r.volume, r._music_volume
        await srv.stop()
        assert v == 37 and mv == 37, (v, mv)
        assert v2 == 25 and mv2 == 37, f"不在放歌时读到的不能算放歌音量: {(v2, mv2)}"
    asyncio.run(run())


def test_query_soap_logged_at_debug():
    """手机每秒的查询不打 INFO 日志；其他的元数据截短"""
    from miair.dlna.soap_handler import handle_soap_request
    recs = []

    class H(logging.Handler):
        def emit(self, rec):
            recs.append(rec)
    lg = logging.getLogger("miair")
    h = H(level=logging.INFO)
    old_level = lg.level
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)

    async def run():
        srv, r, sp = _setup()
        await handle_soap_request(r, AVT, "GetPositionInfo", {"InstanceID": "0"})
        await handle_soap_request(r, AVT, "GetTransportInfo", {"InstanceID": "0"})
        n_query = len([x for x in recs if "SOAP" in x.getMessage()])
        await handle_soap_request(r, AVT, "SetAVTransportURI", {
            "InstanceID": "0", "CurrentURI": "http://192.0.2.1/a.mp3",
            "CurrentURIMetaData": "<DIDL>" + "x" * 5000 + "</DIDL>"})
        await srv.stop()
        return n_query
    try:
        n_query = asyncio.run(run())
    finally:
        lg.removeHandler(h)
        lg.setLevel(old_level)
    assert n_query == 0, f"查询打了 {n_query} 条 INFO 日志"
    soap = [x.getMessage() for x in recs if "SOAP" in x.getMessage()]
    assert soap and all(len(m) < 800 for m in soap), [len(m) for m in soap]


# ---------------------------------------------------------------- 11. 快进/切歌后的宽限期

def test_seek_and_next_set_grace():
    """快进、切歌成功后要有宽限期（音箱还在加载时轮询别误判停了）；快进前只停一次不暂停"""
    async def run():
        srv, r, sp = _setup()
        _playing(r, 200.0, 10.0)

        async def seek_url(uri, pos, dur, udn):
            return "http://127.0.0.1:1/media/seek"
        r.seek_url_func = seek_url
        assert await r.seek("REL_TIME", "00:01:00")
        stops = [c for c in sp.calls if c[0] == "stop"]
        g1 = r._play_grace_until - time.time()
        r._play_grace_until = 0.0
        r.next_uri = "http://192.0.2.1/b.mp3"
        await r.next_track()
        g2 = r._play_grace_until - time.time()
        await srv.stop()
        assert stops == [("stop", {"also_pause": False})], stops
        assert g1 > 5, f"快进后没有宽限期: {g1:.1f}"
        assert g2 > 5, f"切歌后没有宽限期: {g2:.1f}"
    asyncio.run(run())


# ---------------------------------------------------------------- 12. 订阅上限 / 删没用的

def test_subscribe_timeout_capped():
    from miair.dlna.upnp_handlers import UpnpHandlersMixin
    assert UpnpHandlersMixin._parse_timeout("Second-999999") == 1800
    assert UpnpHandlersMixin._parse_timeout("Second-infinite") == 1800
    assert UpnpHandlersMixin._parse_timeout("Second-60") == 60


def test_subscriptions_capped():
    from miair.dlna.eventing import EventManager
    em = EventManager()
    sids = [em.subscribe(f"http://192.0.2.1:{1000 + i}/cb", 300) for i in range(40)]
    assert len(em._subscriptions) <= 32, len(em._subscriptions)
    assert sids[0] not in em._subscriptions and sids[-1] in em._subscriptions


def test_unused_convert_to_mp3_removed():
    from miair.dlna.media_buffer import MediaBuffer
    assert not hasattr(MediaBuffer, "convert_to_mp3")


# ---------------------------------------------------------------- 13. 关停接口

def test_renderer_close_aborts_pending_play():
    """服务关停时 close()：正在准备的播放拿到快进地址后不再叫音箱，之后的操作直接失败"""
    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r._track_duration = 200.0
        r._accumulated_time = 10.0

        async def slow(uri, pos, dur, udn):
            await asyncio.sleep(0.3)
            return "http://127.0.0.1:1/media/seek"
        r.seek_url_func = slow
        t = asyncio.create_task(r.play())
        await asyncio.sleep(0.1)
        r.close()
        ok = await t
        r.next_uri = "http://192.0.2.1/b.mp3"
        n = await r.next_track()
        s = await r.seek("REL_TIME", "00:00:20")
        p = await r.previous_track()
        p2 = await r.play()
        await srv.stop()
        assert ok is False, ok
        assert not sp.calls, f"关了还在叫音箱: {sp.calls}"
        assert n is False and s is False and p is False and p2 is False, (n, s, p, p2)
        assert r._play_check_task is None
    asyncio.run(run())


def test_device_server_stopped_refuses():
    """DeviceServer.stop() 之后不再建 session、缓冲、代理地址"""
    async def run():
        srv, r, sp = _setup()
        await srv.stop()
        a = srv.create_proxy_url("http://192.0.2.1/a.mp3", UDN)
        b = await srv.create_seek_url("http://192.0.2.1/a.mp3", 10.0, 100.0, UDN)
        srv.start_buffering("http://192.0.2.1/a.mp3")
        s = srv._get_proxy_session()
        return a, b, len(srv._media_buffers), s, srv._proxy_session
    a, b, n, s, ps = asyncio.run(run())
    assert a is None and b is None and n == 0, (a, b, n)
    assert s is None and ps is None, "停了还新建下载 session"


if __name__ == "__main__":
    import traceback
    ok = fail = 0
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            try:
                f()
                ok += 1
                print("通过", n)
            except Exception as e:
                fail += 1
                print("失败", n, type(e).__name__, str(e)[:300])
    print(f"通过 {ok}，失败 {fail}")


# ---------------------------------------------------------------- 第 1 轮检查补的

def test_previous_track_updates_state_like_next():
    """暂停后按上一首：音箱真的放了，手机也要看到“在放”；要有宽限期、要起进度检查"""
    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        await r.pause()
        assert r._user_stopped
        ok = await r.previous_track()
        state, stopped = r.transport_state, r._user_stopped
        grace = r._play_grace_until - time.time()
        has_check = r._play_check_task is not None
        r.close()
        await srv.stop()
        assert ok
        assert state == rmod.TRANSPORT_STATE_PLAYING, f"上一首放了，状态还是 {state}"
        assert not stopped, "还记着“用户暂停”，轮询不会把状态改回在放"
        assert grace > 5, "没有宽限期，音箱加载那几秒会被当成被打断"
        assert has_check, "没起进度检查"
    asyncio.run(run())


def test_previous_track_aborted_by_newer_op():
    """上一首叫音箱放的时候手机按了停止：回来后不能再改成“在放”"""
    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        orig = sp.play_url

        async def play_url(url):
            r._op_seq += 1                       # 等音箱回话时来了新操作（停止）
            r.transport_state = rmod.TRANSPORT_STATE_STOPPED
            return await orig(url)
        sp.play_url = play_url
        await r.previous_track()
        state = r.transport_state
        r.close()
        await srv.stop()
        assert state == rmod.TRANSPORT_STATE_STOPPED, f"新操作之后又被改成了 {state}"
    asyncio.run(run())


def test_next_track_marks_transitioning_while_stopping():
    """切下一首那 1 秒（先停音箱再放）：状态先改成切换中，轮询不会再判一次“自然播完”又切一次"""
    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        await r.set_next_av_transport_uri("http://192.0.2.1/b.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        seen = []
        orig = sp.stop

        async def stop(**kw):
            seen.append(r.transport_state)
            return await orig(**kw)
        sp.stop = stop
        await r.next_track()
        r.close()
        await srv.stop()
        assert seen and seen[0] == rmod.TRANSPORT_STATE_TRANSITIONING, seen
    asyncio.run(run())


def test_get_volume_reads_real_volume_once():
    """手机刚连上就查音量：先回记着的，同时在后台从音箱读一次真的；30 秒内不再读"""
    from miair.dlna.soap_handler import handle_soap_request

    async def run():
        srv, r, sp = _setup()
        r.volume = 50                         # 配置里的默认值，不是音箱真实音量（假音箱是 30）
        await handle_soap_request(r, RC, "GetVolume", {"InstanceID": "0"})
        await asyncio.sleep(0.05)
        v1 = r.volume
        for _ in range(5):
            await handle_soap_request(r, RC, "GetVolume", {"InstanceID": "0"})
        await asyncio.sleep(0.05)
        calls = sp.vol_calls
        r.close()
        await srv.stop()
        return v1, calls
    v1, calls = asyncio.run(run())
    assert v1 == 30, f"一直回默认音量 {v1}，不是音箱真实的 30"
    assert calls == 1, f"读了 {calls} 次小米云"


def test_repeated_seek_keeps_one_seek_buffer_and_respects_cap():
    """连着快进：同一首歌旧的快进结果要先删掉；放不下就不快进（以前快进结果不算进总内存上限）"""
    from miair.dlna.media_buffer import MediaBuffer

    async def run():
        srv, r, sp = _setup()
        size = 3 * 1024 * 1024

        async def fake_ffmpeg(data, secs, ct, room=None):
            return b"\x01" * (size - 1000)
        srv._ffmpeg_seek = fake_ffmpeg
        a = "http://192.0.2.1/a.flac"
        r.current_uri = a                                 # 原曲正在用，不能删
        buf = MediaBuffer(a)
        buf.data = bytearray(b"\x02" * size)
        buf.total_size = size
        buf.download_complete = True
        buf._complete_event.set()
        srv._media_buffers["b1"] = buf
        srv._url_to_buffer[a] = "b1"
        srv._max_buffer_memory = 7 * 1024 * 1024          # 原曲 + 一份快进结果放得下，两份放不下
        u1 = await srv.create_seek_url(a, 10.0, 100.0, UDN)
        u2 = await srv.create_seek_url(a, 20.0, 100.0, UDN)
        n_seek = sum(1 for bid, b in srv._media_buffers.items() if b.remote_url == a and bid != "b1")
        total = srv._total_buffer_memory()
        srv._max_buffer_memory = 4 * 1024 * 1024          # 连一份快进结果都放不下了
        u3 = await srv.create_seek_url(a, 30.0, 100.0, UDN)
        total3 = srv._total_buffer_memory()
        r.close()
        await srv.stop()
        return u1, u2, n_seek, total, u3, total3
    u1, u2, n_seek, total, u3, total3 = asyncio.run(run())
    assert u1 and u2
    assert n_seek == 1, f"同一首歌留着 {n_seek} 份快进结果"
    assert total <= 7 * 1024 * 1024, total
    assert u3 is None and total3 <= 4 * 1024 * 1024 + 3 * 1024 * 1024, (u3, total3)


def test_device_server_stop_aborts_active_streams():
    """关 DLNA 服务时先断开正在推流的连接（取声音的 ffmpeg 一直在推，等网页框架关要超时）"""
    async def run():
        srv, r, sp = _setup()
        t = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        srv._active_proxy_tasks.setdefault(UDN, set()).add(t)
        r.close()
        await srv.stop()
        await asyncio.sleep(0)
        return t.cancelled()
    assert asyncio.run(run()), "关服务时没断开正在推流的连接"


def test_extract_cancel_propagates():
    """取声音的连接被中止：杀掉 ffmpeg 后要把“取消”传出去，不能当成正常结束回一个没准备好的响应"""
    import inspect
    from miair.dlna import transcode
    src = inspect.getsource(transcode)
    assert "except (ConnectionError, asyncio.CancelledError):" not in src


def test_unknown_duration_estimated_from_buffer():
    """手机没给曲长：歌下好后用 ffmpeg 从文件头读出曲长；放到一半被小爱打断照样续播"""
    from miair.dlna.media_buffer import MediaBuffer

    async def run():
        srv, r, sp = _setup(Cfg())
        _playing(r, 0.0, 15.0)                          # 不知道曲长，放了 15 秒
        buf = MediaBuffer(r.current_uri)
        buf.data = bytearray(_make_audio(30))
        buf.total_size = len(buf.data)
        buf.download_complete = True
        buf._complete_event.set()
        srv._media_buffers["b1"] = buf
        srv._url_to_buffer[r.current_uri] = "b1"
        await srv._sync_renderer_state(UDN, r, {"status": 0})
        dur, queued = r._track_duration, UDN in srv._resume_tasks
        r.close()
        await srv.stop()
        return dur, queued
    dur, queued = asyncio.run(run())
    assert 28 <= dur <= 32, f"没读出曲长: {dur}"
    assert queued, "放到一半被打断，却当成放完了，没续播"


# ---------------------------------------------------------------- 第 2 轮检查补充

def test_next_track_gives_up_not_stuck_transitioning():
    """切下一首等音箱停的那 1 秒里手机又发了新的“下一首”：放弃自动切歌时不能一直卡在“切换中”
    （轮询碰到切换中直接跳过，以后再也不更新状态）"""
    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        await r.set_next_av_transport_uri("http://192.0.2.1/b.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING
        orig = sp.stop

        async def stop(**kw):
            await r.set_next_av_transport_uri("http://192.0.2.1/c.mp3", "")
            return await orig(**kw)
        sp.stop = stop
        ok = await r.next_track()
        state = r.transport_state
        r.close()
        await srv.stop()
        return ok, state
    ok, state = asyncio.run(run())
    assert ok is False
    assert state == rmod.TRANSPORT_STATE_STOPPED, f"放弃切歌后状态卡在 {state}"


def test_seek_big_flac_allowed_by_remaining_size():
    """CD 音质 FLAC 30MB（超过总上限 48MB 的一半）：快进到一半，结果只有剩下那一半，放得下就要能快进
    （以前按整首大小估，原曲又删不掉，24~40MB 的歌都快进不了）"""
    from miair.dlna.media_buffer import MediaBuffer

    async def run():
        srv, r, sp = _setup()
        size = 30 * 1024 * 1024
        got = []

        async def fake_ffmpeg(data, secs, ct, room=None):
            got.append(secs)
            return b"\x01" * (size // 2)
        srv._ffmpeg_seek = fake_ffmpeg
        a = "http://192.0.2.1/big.flac"
        r.current_uri = a                                 # 原曲正在用，不能删
        buf = MediaBuffer(a)
        buf.data = bytearray(size)
        buf.total_size = size
        buf.download_complete = True
        buf._complete_event.set()
        srv._media_buffers["b1"] = buf
        srv._url_to_buffer[a] = "b1"
        srv._max_buffer_memory = 48 * 1024 * 1024
        url = await srv.create_seek_url(a, 50.0, 100.0, UDN)
        r.close()
        await srv.stop()
        return url, got
    url, got = asyncio.run(run())
    assert url and got == [50.0], (url, got)


def _seek_two_udn_srv():
    from miair.dlna.media_buffer import MediaBuffer
    srv, r, sp = _setup()
    a = "http://192.0.2.1/a.flac"
    r.current_uri = a
    buf = MediaBuffer(a)
    buf.data = bytearray(b"\x02" * 1000)
    buf.total_size = 1000
    buf.download_complete = True
    buf._complete_event.set()
    srv._media_buffers["b1"] = buf
    srv._url_to_buffer[a] = "b1"
    return srv, r, a


def _seek_bid(srv, url):
    token = url.rsplit("/", 1)[1]
    return srv._proxy_tokens[token][0]


def test_seek_other_speaker_keeps_its_seek_buffer():
    """两台音箱放同一首歌：B 快进不能把 A 正在放的快进结果删掉"""
    async def run():
        srv, r, a = _seek_two_udn_srv()

        async def fake_ffmpeg(data, secs, ct, room=None):
            return b"\x01" * 300
        srv._ffmpeg_seek = fake_ffmpeg
        ua = await srv.create_seek_url(a, 10.0, 100.0, "uuid:a")
        bid_a = _seek_bid(srv, ua)
        ub = await srv.create_seek_url(a, 20.0, 100.0, "uuid:b")
        alive = bid_a in srv._media_buffers and len(srv._media_buffers[bid_a].data) == 300
        ua2 = await srv.create_seek_url(a, 30.0, 100.0, "uuid:a")
        replaced = bid_a not in srv._media_buffers
        r.close()
        await srv.stop()
        return ub, alive, ua2, replaced
    ub, alive, ua2, replaced = asyncio.run(run())
    assert ub and alive, "B 快进把 A 正在放的快进结果删了"
    assert ua2 and replaced, "A 自己再快进，旧的快进结果应换掉"


def test_failed_seek_keeps_old_seek_buffer():
    """快进失败（ffmpeg 不行、也截不出来）：音箱可能还在放上次的快进结果，不能先删掉"""
    async def run():
        srv, r, a = _seek_two_udn_srv()
        results = [b"\x01" * 300]

        async def fake_ffmpeg(data, secs, ct, room=None):
            return results.pop(0) if results else None
        srv._ffmpeg_seek = fake_ffmpeg
        srv._format_seek = lambda data, ratio, ct: None
        u1 = await srv.create_seek_url(a, 10.0, 100.0, UDN)
        bid1 = _seek_bid(srv, u1)
        u2 = await srv.create_seek_url(a, 20.0, 100.0, UDN)
        alive = bid1 in srv._media_buffers and len(srv._media_buffers[bid1].data) == 300
        r.close()
        await srv.stop()
        return u1, u2, alive
    u1, u2, alive = asyncio.run(run())
    assert u1 and u2 is None
    assert alive, "快进失败时把正在放的旧快进结果删了"


def test_refresh_volume_not_overwrite_newer_set():
    """后台读音量期间手机设了新音量：读回来的旧值不能盖掉新设的"""
    async def run():
        srv, r, sp = _setup()
        r.volume = 50
        gate = asyncio.Event()

        async def slow_get_volume(**kw):
            await gate.wait()
            return 30
        sp.get_volume = slow_get_volume
        await r.get_volume()                       # 记着的旧了，后台去读
        await asyncio.sleep(0.01)
        await r.set_volume(70)                     # 读的过程中手机设了 70
        gate.set()
        await asyncio.sleep(0.05)
        v = r.volume
        r.close()
        await srv.stop()
        return v
    v = asyncio.run(run())
    assert v == 70, f"手机设的 70 被读回来的旧值 {v} 盖掉了"


def test_refresh_volume_ignores_failed_read():
    """读音量失败（网络抖一下）：不能拿上次记着的/默认 50 当真音量写进去、还通知手机"""
    from miair.speaker import SpeakerController

    class BadMina:
        async def player_get_status(self, did):
            raise ConnectionError("网络断了")

    class Auth:
        mina_service = BadMina()

        async def ensure_login(self):
            return True
        require_login = ensure_login

    ctrl = SpeakerController(types.SimpleNamespace(device_id="d1", did="1"), Auth())

    async def run():
        srv, r, sp = _setup()
        r.volume = 30
        notified = []

        async def notify():
            notified.append(1)
        r.notify_state_change = notify
        sp.get_volume = ctrl.get_volume
        await r.get_volume()
        await asyncio.sleep(0.05)
        v = r.volume
        r.close()
        await srv.stop()
        return v, notified
    v, notified = asyncio.run(run())
    assert v == 30 and not notified, f"读失败却写成了 {v}，通知了 {len(notified)} 次"
    # 别的地方（AirPlay）照旧：失败回上次记着的
    assert asyncio.run(ctrl.get_volume()) == 50


def _vbr_mp3_no_xing(seconds):
    d = tempfile.mkdtemp(prefix="miair_t_")
    p = os.path.join(d, "v.mp3")
    # 前一半静音、后一半正弦的 VBR：头几帧码率很低，按码率估的曲长差很远（20 秒估成 30 多秒）
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                    "-af", f"volume=enable='lt(t,{seconds / 2})':volume=0",
                    "-c:a", "libmp3lame", "-q:a", "0", "-write_xing", "0", p], check=True)
    with open(p, "rb") as f:
        data = f.read()
    shutil.rmtree(d, ignore_errors=True)
    return data


def test_estimate_duration_ignores_bitrate_guess():
    """VBR MP3 没有 Xing 头：ffmpeg 只能按码率估曲长（差几十秒），不能拿来用
    （按错的曲长判断放没放完，放完的歌会被当成被打断又续播）"""
    from miair.dlna.media_buffer import MediaBuffer

    async def run():
        srv, r, sp = _setup()
        a = "http://192.0.2.1/v.mp3"
        buf = MediaBuffer(a)
        buf.data = bytearray(_vbr_mp3_no_xing(20))
        buf.total_size = len(buf.data)
        buf.download_complete = True
        buf._complete_event.set()
        srv._media_buffers["b1"] = buf
        srv._url_to_buffer[a] = "b1"
        est = await srv._estimate_duration(a)
        r.close()
        await srv.stop()
        return est
    est = asyncio.run(run())
    assert est == 0.0, f"用了按码率估的曲长 {est}"


class _HangProc:
    def __init__(self):
        self.killed = False
        self._done = asyncio.Event()

    async def communicate(self):
        await self._done.wait()
        return b"", b""

    def kill(self):
        self.killed = True
        self._done.set()

    async def wait(self):
        await self._done.wait()
        return -9


def _probe_srv(proc):
    from miair.dlna.media_buffer import MediaBuffer
    srv, r, sp = _setup()
    a = "http://192.0.2.1/p.mp3"
    buf = MediaBuffer(a)
    buf.data = bytearray(b"\x00" * 100)
    buf.total_size = 100
    buf.download_complete = True
    buf._complete_event.set()
    srv._media_buffers["b1"] = buf
    srv._url_to_buffer[a] = "b1"

    async def fake_exec(*args, **kw):
        return proc
    return srv, r, a, fake_exec


def test_estimate_duration_short_timeout():
    """读曲长在状态轮询里跑：ffmpeg 卡住最多等 3 秒（以前 10 秒，别的音箱的轮询都被卡住）"""
    async def run():
        proc = _HangProc()
        srv, r, a, fake_exec = _probe_srv(proc)
        old = asyncio.create_subprocess_exec
        asyncio.create_subprocess_exec = fake_exec
        try:
            t0 = time.monotonic()
            est = await asyncio.wait_for(srv._estimate_duration(a), timeout=6)
            took = time.monotonic() - t0
        except asyncio.TimeoutError:
            est, took = None, 99.0
        finally:
            asyncio.create_subprocess_exec = old
        r.close()
        await srv.stop()
        return est, took, proc.killed
    est, took, killed = asyncio.run(run())
    assert took <= 3.5, f"等了 {took:.1f} 秒"
    assert est == 0.0 and killed


def test_estimate_duration_cancel_kills_ffmpeg():
    """读曲长时轮询任务被取消（关服务）：ffmpeg 要杀掉，不能留在后台"""
    async def run():
        proc = _HangProc()
        srv, r, a, fake_exec = _probe_srv(proc)
        started = asyncio.Event()

        async def exec_and_mark(*args, **kw):
            p = await fake_exec(*args, **kw)
            started.set()
            return p
        old = asyncio.create_subprocess_exec
        asyncio.create_subprocess_exec = exec_and_mark
        try:
            t = asyncio.get_running_loop().create_task(srv._estimate_duration(a))
            # 等 ffmpeg 真起来了再取消（以前固定等 0.1 秒，机器忙时写临时文件还没完，时好时坏）
            await asyncio.wait_for(started.wait(), 10)
            await asyncio.sleep(0.01)
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        finally:
            asyncio.create_subprocess_exec = old
        r.close()
        await srv.stop()
        return proc.killed
    assert asyncio.run(run()), "取消后 ffmpeg 没被杀掉"


def test_subscribe_multiple_callback_urls():
    """SUBSCRIBE 的 CALLBACK 带好几个地址 <http://a><http://b>：用第一个（以前拼成一个坏地址，通知发不出去）"""
    async def run():
        srv, r, sp = _setup()
        client = await _client(srv.app)
        try:
            resp = await client.request(
                "SUBSCRIBE", f"/device/{UDN}/AVTransport/event",
                headers={"CALLBACK": "<http://192.0.2.5:4000/cb1><http://192.0.2.5:4000/cb2>",
                         "NT": "upnp:event", "TIMEOUT": "Second-300"})
            status = resp.status
            urls = [s.callback_url for em in srv.event_managers.values()
                    for s in em._subscriptions.values()]
        finally:
            await client.close()
            r.close()
            await srv.stop()
        return status, urls
    status, urls = asyncio.run(run())
    assert status == 200, status
    assert urls == ["http://192.0.2.5:4000/cb1"], urls


def test_seek_memory_tight_drops_own_old_seek_not_other_speakers():
    """内存紧时 A 再快进：先删 A 自己上次的快进结果，不能先挤掉 B 正在放的那份
    （以前按“快进结果从老到新”删，B 的更老就先被删，B 断流）"""
    async def run():
        srv, r, a = _seek_two_udn_srv()
        srv._max_buffer_memory = 1000 + 300 + 300 + 100

        async def fake_ffmpeg(data, secs, ct, room=None):
            return b"\x01" * 300
        srv._ffmpeg_seek = fake_ffmpeg
        ub = await srv.create_seek_url(a, 80.0, 100.0, "uuid:b")      # B 先快进（更老），估 200 字节
        bid_b = _seek_bid(srv, ub)
        ua = await srv.create_seek_url(a, 80.0, 100.0, "uuid:a")
        bid_a = _seek_bid(srv, ua)
        ua2 = await srv.create_seek_url(a, 80.0, 100.0, "uuid:a")      # 估 200 字节，放不下
        b_alive = bid_b in srv._media_buffers and len(srv._media_buffers[bid_b].data) == 300
        a_old_gone = bid_a not in srv._media_buffers
        r.close()
        await srv.stop()
        return ua2, b_alive, a_old_gone
    ua2, b_alive, a_old_gone = asyncio.run(run())
    assert ua2 and a_old_gone
    assert b_alive, "A 快进挤掉了 B 正在放的快进结果"


def test_seek_that_cannot_fit_keeps_playing_seek_buffer():
    """内存紧、这次快进放不下（或 ffmpeg 失败）：这台音箱正在放的上次快进结果不能先被删
    （以前先删它腾地方，结果还是放不下，音箱手里的地址失效，这首歌断掉）"""
    async def run():
        srv, r, a = _seek_two_udn_srv()
        srv._max_buffer_memory = 1000 + 300 + 50
        sizes = [300, 1200]

        async def fake_ffmpeg(data, secs, ct, room=None):
            return b"\x01" * sizes.pop(0)
        srv._ffmpeg_seek = fake_ffmpeg
        u1 = await srv.create_seek_url(a, 80.0, 100.0, UDN)          # 正在放这份
        bid1 = _seek_bid(srv, u1)
        u_big = await srv.create_seek_url(a, 10.0, 100.0, UDN)       # 估 900，放不下
        alive1 = bid1 in srv._media_buffers
        u_big2 = await srv.create_seek_url(a, 70.0, 100.0, UDN)      # 估得下，ffmpeg 出来 1200 放不下
        alive2 = bid1 in srv._media_buffers
        r.close()
        await srv.stop()
        return u1, u_big, alive1, u_big2, alive2
    u1, u_big, alive1, u_big2, alive2 = asyncio.run(run())
    assert u1 and u_big is None and u_big2 is None
    assert alive1, "估算放不下时把正在放的快进结果删了"
    assert alive2, "ffmpeg 结果放不下时把正在放的快进结果删了"


def test_seek_peak_memory_stays_under_cap():
    """快进：ffmpeg 出来的结果读进内存时，这台音箱上次的快进结果要已经删了，
    不然原曲 + 旧 + 新三份同时在内存，超过上限（128MB 容器里容易撑爆）"""
    async def run():
        srv, r, a = _seek_two_udn_srv()
        srv._max_buffer_memory = 1000 + 300 + 50
        peaks = []

        async def fake_ffmpeg(data, secs, ct, room=None):
            size = 300
            if room is not None and not room(size):
                return None
            peaks.append(srv._total_buffer_memory() + size)   # 这时读进内存
            return b"\x01" * size
        srv._ffmpeg_seek = fake_ffmpeg
        u1 = await srv.create_seek_url(a, 80.0, 100.0, UDN)
        u2 = await srv.create_seek_url(a, 70.0, 100.0, UDN)
        r.close()
        await srv.stop()
        return u1, u2, peaks, srv._max_buffer_memory
    u1, u2, peaks, cap = asyncio.run(run())
    assert u1 and u2
    assert max(peaks) <= cap, f"读进快进结果时内存到了 {max(peaks)}，上限 {cap}"


def test_seek_partial_copy_counted_in_memory_cap():
    """下载没完就快进：会把下好的那段复制一份给 ffmpeg，这份也占内存，要算进上限"""
    from miair.dlna.media_buffer import MediaBuffer
    MB = 1024 * 1024

    async def run():
        srv, got = _seek_srv()
        a = "http://192.0.2.1/a.flac"
        buf = MediaBuffer(a)
        buf.total_size = 10 * MB
        buf.data = bytearray(b"\x02" * (4 * MB))      # 单线程下了前 4MB
        buf._headers_event.set()
        srv._media_buffers["b1"] = buf
        srv._url_to_buffer[a] = "b1"
        srv._max_buffer_memory = 7 * MB
        peaks = []

        async def fake_ffmpeg(data, secs, ct, room=None):
            size = int(2.8 * MB)
            if room is not None and not room(size):
                return None
            peaks.append(srv._total_buffer_memory() + len(data) + size)
            return b"\x01" * size
        srv._ffmpeg_seek = fake_ffmpeg
        await srv.create_seek_url(a, 30.0, 100.0, UDN)
        await srv.stop()
        return peaks, srv._max_buffer_memory
    peaks, cap = asyncio.run(run())
    assert not peaks or max(peaks) <= cap, f"原曲 + 复制的半截 + 结果到了 {max(peaks)}，上限 {cap}"
