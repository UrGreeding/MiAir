"""2026-12-28 扫代码第 2 轮：DLNA 播放和媒体代理（计时、文件类型、缓冲清理、下载超时、转码、快进、估曲长）。

测试里的地址都是 127.0.0.1（本机临时起的服务）或 192.0.2.x（文档专用网段）。"""

import asyncio
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

from aiohttp import web  # noqa: E402

from miair.dlna import renderer as rmod  # noqa: E402
from test_dlna_round2 import UDN, _client, _done_buf, _setup  # noqa: E402


# ---------------------------------------------------------------- 1. 从开始发数据算进度

def test_progress_starts_when_proxy_starts_sending():
    """play_url 一返回就开始计时，但音箱要等下载完才出声：大文件慢几秒，计时比声音快，
    快放完时“提前切歌”把歌尾切掉。应该从代理开始给音箱发数据时算"""
    body = b"\xff\xfb" + b"\x00" * 3000

    async def src(req):
        await asyncio.sleep(1.0)                      # 下载慢 1 秒
        return web.Response(body=body, content_type="audio/mpeg")

    async def run():
        sapp = web.Application()
        sapp.router.add_get("/a.mp3", src)
        source = await _client(sapp)
        srv, r, sp = _setup()
        r.proxy_url_func = srv.create_proxy_url
        client = await _client(srv.app)
        try:
            await r.set_av_transport_uri(str(source.make_url("/a.mp3")), "")
            ok = await r.play()
            assert ok
            t0 = r._play_start_time
            plays = [c[1] for c in sp.calls if c[0] == "play"]
            from urllib.parse import urlsplit
            resp = await client.get(urlsplit(plays[-1]).path)      # 音箱来拉：要等下载
            await resp.read()
            return t0, r._play_start_time
        finally:
            r.close()
            await client.close()
            await source.close()
            await srv.stop()
    t0, t1 = asyncio.run(run())
    assert t1 - t0 >= 0.7, f"计时起点没挪到开始发数据的时候（只挪了 {t1 - t0:.2f}s）"


# ---------------------------------------------------------------- 2. 服务器拒绝 HEAD

def test_content_type_from_get_when_head_rejected():
    """带签名的地址常常拒绝 HEAD：以前类型一直是默认的 audio/mpeg（FLAC 被当 mp3 发）"""
    from miair.dlna.media_buffer import MediaBuffer
    import aiohttp

    async def get(req):
        return web.Response(body=b"fLaC" + b"\x00" * 2000, content_type="audio/flac")

    async def head(req):
        return web.Response(status=403)

    async def run():
        app = web.Application()
        app.router.add_get("/a", get, allow_head=False)
        app.router.add_route("HEAD", "/a", head)
        c = await _client(app)
        try:
            b = MediaBuffer(str(c.make_url("/a")))
            async with aiohttp.ClientSession() as s:
                await b.start_download(s)
                await b.wait_for_completion(5)
            return b.content_type, b.download_complete, b.error
        finally:
            await c.close()
    ct, done, err = asyncio.run(run())
    assert done and not err, err
    assert ct == "audio/flac", f"HEAD 被拒后类型是 {ct}"


def test_proxy_sniffs_format_after_download():
    """服务器什么类型都没给（默认 audio/mpeg）：下完按文件头认出是 FLAC，发给音箱时标对"""
    async def run():
        srv, r, sp = _setup()
        client = await _client(srv.app)
        try:
            url = "http://192.0.2.1/a"
            buf = _done_buf(url, b"fLaC" + b"\x00" * 2000, ct="audio/mpeg")
            srv._media_buffers["b1"] = buf
            srv._url_to_buffer[url] = "b1"
            srv._buffer_created_time["b1"] = time.time()
            srv._proxy_tokens["t1"] = ("b1", 0, "")
            resp = await client.get("/media/t1")
            await resp.read()
            return resp.headers.get("Content-Type", "")
        finally:
            r.close()
            await client.close()
            await srv.stop()
    ct = asyncio.run(run())
    assert ct.startswith("audio/flac"), f"FLAC 被标成了 {ct}"


# ---------------------------------------------------------------- 3. 正在放的快进结果不被定时清理删

def test_periodic_cleanup_keeps_playing_seek_buffer():
    """快进后音箱慢慢拉那份快进结果：以前过 2 分钟定时清理就把它删了，音箱重连 404，歌断掉"""
    async def run():
        srv, r, sp = _setup()
        try:
            url = "http://192.0.2.1/a.flac"
            r.current_uri = url
            old = time.time() - 300
            srv._media_buffers["orig"] = _done_buf(url, b"\x00" * 1000)
            srv._url_to_buffer[url] = "orig"
            srv._buffer_created_time["orig"] = old
            srv._media_buffers["seek"] = _done_buf(url, b"\x00" * 500)
            srv._buffer_created_time["seek"] = old
            srv._buffer_last_accessed["seek"] = old
            srv._proxy_tokens["ts"] = ("seek", 0, UDN)
            srv._cleanup_once(time.time())
            return "seek" in srv._media_buffers
        finally:
            r.close()
            await srv.stop()
    assert asyncio.run(run()), "正在放的快进结果被定时清理删了"


# ---------------------------------------------------------------- 4. 音箱等不到下载完不删缓冲

def test_wait_timeout_keeps_download_going():
    """音箱来拉时等了 120 秒还没下完：以前把还在下的删掉、全部 502，下一次从 0 重下。
    应该回来就行，下载接着下"""
    from miair.dlna.media_buffer import MediaBuffer

    async def run():
        b = MediaBuffer("http://192.0.2.1/a")
        b.data = bytearray(b"\x00" * 100)

        async def forever():
            await asyncio.sleep(10)
        b._download_task = asyncio.create_task(forever())
        await b.wait_for_completion(timeout=0.1, abort=False)
        alive = not b._download_task.done()
        b._download_task.cancel()
        return b.error, len(b.data), alive
    err, n, alive = asyncio.run(run())
    assert not err and n == 100 and alive, f"等不到就删了: error={err} data={n} 下载还在={alive}"


# ---------------------------------------------------------------- 5. 转码事件要清

def test_second_request_waits_for_new_conversion():
    """上次转码被打断（事件还亮着），这次再转时同时来的第二个请求：以前不等就走，发没转的 FLAC"""
    async def run():
        srv, r, sp = _setup()
        try:
            buf = _done_buf("http://192.0.2.1/a.flac", b"fLaC" + b"\x00" * 1000)
            buf._convert_event.set()                   # 上次没转成
            gate = asyncio.Event()

            async def slow_ffmpeg(*a, **k):
                await gate.wait()
                return False
            orig_create = asyncio.create_subprocess_exec

            class P:
                returncode = 0

                async def communicate(self):
                    await gate.wait()
                    return b"", b""

                async def wait(self):
                    return 0

                def kill(self):
                    pass

            async def fake_exec(*a, **k):
                return P()
            asyncio.create_subprocess_exec = fake_exec
            try:
                first = asyncio.create_task(srv._convert_buffer_to_wav(buf))
                await asyncio.sleep(0.05)
                second = asyncio.create_task(srv._convert_buffer_to_wav(buf))
                await asyncio.sleep(0.1)
                waited = not second.done()
                gate.set()
                await asyncio.gather(first, second, return_exceptions=True)
            finally:
                asyncio.create_subprocess_exec = orig_create
            return waited
        finally:
            r.close()
            await srv.stop()
    assert asyncio.run(run()), "第二个请求没等正在做的转码"


# ---------------------------------------------------------------- 6. 停止时快进

def test_seek_from_stopped_clears_user_stopped():
    """按过停止后再快进（等于开始放）：以前“用户停了”没清，之后被小爱打断不续播，也没有快放完的检查"""
    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r._track_duration = 200.0
        r._user_stopped = True
        r.transport_state = rmod.TRANSPORT_STATE_STOPPED

        async def seek_url(uri, pos, dur, udn):
            return "http://127.0.0.1:1/media/seek"
        r.seek_url_func = seek_url
        ok = await r.seek("REL_TIME", "00:01:00")
        res = (ok, r.transport_state, r._user_stopped,
               r._play_check_task is not None and not r._play_check_task.done())
        r.close()
        await srv.stop()
        return res
    ok, state, us, checking = asyncio.run(run())
    assert ok and state == rmod.TRANSPORT_STATE_PLAYING
    assert not us, "快进开始放了，“用户停了”还在"
    assert checking, "快进开始放了，没有快放完的检查"


# ---------------------------------------------------------------- 7. 下载失败不留半截数据

def test_failed_download_frees_partial_data():
    """下到一半断了：以前下了一半的数据一直留着，占着缓冲内存上限"""
    from miair.dlna.media_buffer import MediaBuffer
    import aiohttp

    async def half(req):
        resp = web.StreamResponse(headers={"Content-Type": "audio/mpeg", "Content-Length": "100000"})
        await resp.prepare(req)
        await resp.write(b"\x00" * 20000)
        req.transport.close()                       # 下到一半断开
        return resp

    async def head(req):                            # HEAD 正常（只是 GET 下到一半断）
        return web.Response(status=200, content_type="audio/mpeg")

    async def run():
        app = web.Application()
        app.router.add_get("/a", half, allow_head=False)
        app.router.add_route("HEAD", "/a", head)
        c = await _client(app)
        try:
            b = MediaBuffer(str(c.make_url("/a")))
            async with aiohttp.ClientSession() as s:
                await b.start_download(s)
                await b.wait_for_completion(5)
            return b.error, len(b.data)
        finally:
            await c.close()
    err, n = asyncio.run(run())
    assert err, "断开了却没报失败"
    assert n == 0, f"失败后还留着 {n} 字节"


# ---------------------------------------------------------------- 8. 估曲长只写开头

def test_estimate_duration_writes_head_only():
    """读曲长以前把整首（几十 MB）写进临时文件；FLAC / MP3 的曲长在开头，写 2MB 就够"""
    async def run():
        srv, r, sp = _setup()
        url = "http://192.0.2.1/a.flac"
        # 正经的 FLAC 开头：STREAMINFO 一块（34 字节，标着“最后一块”），后面是 10MB 声音
        head = b"fLaC" + bytes([0x80, 0, 0, 34]) + b"\x00" * 34
        srv._media_buffers["b"] = _done_buf(url, head + b"\x00" * (10 * 1024 * 1024))
        srv._url_to_buffer[url] = "b"
        sizes = []
        orig = asyncio.create_subprocess_exec

        class P:
            returncode = 0

            async def communicate(self):
                return b"", b"Duration: 00:03:20.00, start"

        async def fake_exec(*args, **k):
            sizes.append(os.path.getsize(args[args.index("-i") + 1]))
            return P()
        asyncio.create_subprocess_exec = fake_exec
        try:
            d = await srv._estimate_duration(url)
        finally:
            asyncio.create_subprocess_exec = orig
            r.close()
            await srv.stop()
        return d, sizes
    d, sizes = asyncio.run(run())
    assert abs(d - 200.0) < 0.1, d
    assert sizes and sizes[0] <= 2 * 1024 * 1024 + 1024, f"写了 {sizes[0] // 1024}KB 到临时文件"


def test_probe_head_skips_cover_art():
    """MP3 开头的 ID3 标签常带几 MB 封面：只写开头 2MB 的话里面全是封面、读不出曲长"""
    from miair.dlna.media_proxy import _probe_head_len, _PROBE_HEAD_BYTES
    tag = 3 * 1024 * 1024
    ss = bytes([(tag >> 21) & 0x7F, (tag >> 14) & 0x7F, (tag >> 7) & 0x7F, tag & 0x7F])
    mp3 = b"ID3\x04\x00\x00" + ss + b"\x00" * (tag + 100)
    assert _probe_head_len(mp3) >= tag + 10 + _PROBE_HEAD_BYTES
    # FLAC：STREAMINFO(34) + 3MB 的封面块（最后一块）
    pic = 3 * 1024 * 1024
    flac = (b"fLaC" + b"\x00" + (34).to_bytes(3, "big") + b"\x00" * 34
            + b"\x86" + pic.to_bytes(3, "big") + b"\x00" * pic)
    assert _probe_head_len(flac) >= 4 + 38 + 4 + pic + _PROBE_HEAD_BYTES
    assert _probe_head_len(b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 100) == 0, "m4a 要写整首"


def test_generic_content_type_from_get_ignored():
    """HEAD 被拒、GET 回的是笼统的“二进制文件”：不拿来当类型（下完按文件头再认）"""
    from miair.dlna.media_buffer import MediaBuffer
    import aiohttp

    async def get(req):
        return web.Response(body=b"\xff\xfb" + b"\x00" * 2000, content_type="application/octet-stream")

    async def head(req):
        return web.Response(status=405)

    async def run():
        app = web.Application()
        app.router.add_get("/a", get, allow_head=False)
        app.router.add_route("HEAD", "/a", head)
        c = await _client(app)
        try:
            b = MediaBuffer(str(c.make_url("/a")))
            async with aiohttp.ClientSession() as s:
                await b.start_download(s)
                await b.wait_for_completion(5)
            return b.content_type
        finally:
            await c.close()
    assert asyncio.run(run()) == "audio/mpeg"


def test_late_request_for_previous_song_does_not_move_timer():
    """切到 B 以后音箱才来拉 A 的地址：不能把 B 的计时挪了"""
    async def run():
        srv, r, sp = _setup()
        try:
            a, b = "http://192.0.2.1/a.mp3", "http://192.0.2.1/b.mp3"
            srv._media_buffers["ba"] = _done_buf(a, b"\x00" * 100)
            srv._proxy_tokens["ta"] = ("ba", 0, UDN)
            r.current_uri = b
            r.transport_state = rmod.TRANSPORT_STATE_PLAYING
            r._play_start_time = t0 = time.time() - 5
            srv._note_media_started("ta", UDN)
            return t0, r._play_start_time
        finally:
            r.close()
            await srv.stop()
    t0, t1 = asyncio.run(run())
    assert t1 == t0, "上一首的请求把新歌的计时挪了"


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
