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

    async def get_volume(self):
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

        async def no_ffmpeg(data, secs, ct):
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

def test_wav_served_from_file_not_memory():
    """要转 WAV 的音箱：转好的 WAV 放临时文件发（支持 Range），内存里还是原来的数据"""
    src = _make_audio(3)

    async def run():
        srv, r, sp = _setup()
        sp.speaker.needs_audio_conversion = lambda ct: True
        # content_type 写成未知类型，让它走转 WAV（mp3/wav 类型的不转）
        buf = _done_buf("http://192.0.2.1/a.flac", src, ct="application/octet-stream")
        srv._media_buffers["b1"] = buf
        srv._url_to_buffer["http://192.0.2.1/a.flac"] = "b1"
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
            await asyncio.sleep(0.6)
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

    async def fake_ffmpeg(data, secs, ct):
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

        async def fake_ffmpeg(data, secs, ct):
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
