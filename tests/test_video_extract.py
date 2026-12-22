"""测试 DLNA 投视频（比如 B 站）：不再拒收，播放时只取声音

需要 ffmpeg（镜像里有）。在镜像里跑：python tests/test_video_extract.py
"""

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from miair.dlna.device_server import DeviceServer  # noqa: E402
from miair.dlna.renderer import DLNARenderer  # noqa: E402


class FakeSpeaker:
    did = "dev1"

    def __init__(self):
        self.urls = []

    async def play_url(self, url):
        self.urls.append(url)
        return True

    def __getattr__(self, name):           # 其余方法（stop / 音量 / 状态 …）都当成成功
        async def _noop(*a, **k):
            return None
        return _noop


VIDEO = "http://cdn.example.com/upgcxcode/12/34/video.mp4?deadline=1&os=bcache"
DIDL_VIDEO = ('<DIDL-Lite><item><upnp:class>object.item.videoItem</upnp:class>'
              '<res protocolInfo="http-get:*:video/mp4:*">x</res></item></DIDL-Lite>')


def make_renderer():
    sp = FakeSpeaker()
    r = DLNARenderer("uuid:test", "测试音箱", sp, 30)
    calls = {"prebuffer": 0, "extract": []}
    r.pre_buffer_func = lambda uri: calls.__setitem__("prebuffer", calls["prebuffer"] + 1)
    r.proxy_url_func = lambda uri, udn: "http://h/media/x"
    r.extract_url_func = lambda uri, udn, start=0.0: (calls["extract"].append((uri, start))
                                                      or f"http://h/extract/{len(calls['extract'])}")

    async def _seek(*a, **k):
        return "http://h/seek"
    r.seek_url_func = _seek
    return r, sp, calls


async def t_renderer_accepts_video():
    r, sp, calls = make_renderer()
    ok = await r.set_av_transport_uri(VIDEO, "")
    assert ok, "视频地址不该再被拒收"
    assert calls["prebuffer"] == 0, "视频不该预缓冲（会把整个视频读进内存）"
    assert await r.play()
    assert sp.urls[-1].startswith("http://h/extract/"), sp.urls
    assert calls["extract"][-1] == (VIDEO, 0.0)
    if r._play_check_task:
        r._play_check_task.cancel()


async def t_renderer_video_by_metadata():
    """地址看不出是视频（没有扩展名），但元数据声明是 videoItem"""
    r, sp, calls = make_renderer()
    await r.set_av_transport_uri("http://cdn.example.com/play?id=123", DIDL_VIDEO)
    assert calls["prebuffer"] == 0
    await r.play()
    assert sp.urls[-1].startswith("http://h/extract/")
    if r._play_check_task:
        r._play_check_task.cancel()


async def t_renderer_seek_video():
    r, sp, calls = make_renderer()
    await r.set_av_transport_uri(VIDEO, "")
    await r.play()
    await r.seek("REL_TIME", "00:01:30")
    assert calls["extract"][-1] == (VIDEO, 90.0), calls["extract"]
    assert sp.urls[-1].startswith("http://h/extract/")
    if r._play_check_task:
        r._play_check_task.cancel()


async def t_renderer_audio_unchanged():
    """普通音频照旧：预缓冲 + 代理"""
    r, sp, calls = make_renderer()
    await r.set_av_transport_uri("http://music.example.com/a.mp3", "")
    assert calls["prebuffer"] == 1
    await r.play()
    assert sp.urls[-1] == "http://h/media/x"
    assert calls["extract"] == []
    if r._play_check_task:
        r._play_check_task.cancel()


def make_media(tmp):
    """做一个 mp4（AAC 声音）当「视频」源；镜像里的精简 ffmpeg 不带视频编码器，只能放音轨"""
    path = os.path.join(tmp, "v.mp4")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "sine=frequency=440:duration=6:sample_rate=44100",
                    "-c:a", "alac", "-f", "mp4", path], check=True)
    return path


async def t_extract_endpoint():
    tmp = tempfile.mkdtemp()
    try:
        src = make_media(tmp)
        # 本地起一个「远端」服务器放视频
        remote = web.Application()
        remote.router.add_static("/", tmp)
        rs = TestServer(remote)
        await rs.start_server()
        remote_url = f"http://127.0.0.1:{rs.port}/v.mp4"

        ds = DeviceServer("127.0.0.1", 0)
        client = TestClient(TestServer(ds.app))
        await client.start_server()
        try:
            url = ds.create_extract_url(remote_url, "", 0.0)
            path = url.split(":", 2)[2].split("/", 1)[1]
            resp = await client.get("/" + path)
            assert resp.status == 200, resp.status
            assert resp.headers["Content-Type"] == "audio/mpeg"
            body = await resp.read()
            assert len(body) > 50_000, f"只拿到 {len(body)} 字节"          # 6s × 192k ≈ 144KB
            assert body[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2") or body[:3] == b"ID3", body[:4]

            # 从 4 秒处开始：应该只剩约 2 秒
            url2 = ds.create_extract_url(remote_url, "", 4.0)
            resp2 = await client.get("/" + url2.split(":", 2)[2].split("/", 1)[1])
            body2 = await resp2.read()
            assert 0 < len(body2) < len(body) * 0.6, (len(body2), len(body))

            # 坏地址：502，不挂住
            url3 = ds.create_extract_url(f"http://127.0.0.1:{rs.port}/missing.mp4", "", 0.0)
            resp3 = await client.get("/" + url3.split(":", 2)[2].split("/", 1)[1])
            assert resp3.status == 502, resp3.status

            # 不认识的 token：404
            resp4 = await client.get("/extract/nope")
            assert resp4.status == 404
        finally:
            await client.close()
            await rs.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_renderer_accepts_video():
    asyncio.run(t_renderer_accepts_video())


def test_renderer_video_by_metadata():
    asyncio.run(t_renderer_video_by_metadata())


def test_renderer_seek_video():
    asyncio.run(t_renderer_seek_video())


def test_renderer_audio_unchanged():
    asyncio.run(t_renderer_audio_unchanged())


def test_extract_endpoint():
    if not shutil.which("ffmpeg"):
        print("  跳过：没有 ffmpeg")
        return
    asyncio.run(t_extract_endpoint())


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAIL", name, repr(e))
    sys.exit(1 if failed else 0)
