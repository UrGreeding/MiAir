"""AirPlay 2 这边几处“出一次错就再也起不来 / 卡很久”的问题（2026-12-25 代码检查查出来的）"""

import asyncio
import os
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair.airplay import audio_stream as asm  # noqa: E402
from miair.airplay import shairport as sp  # noqa: E402


class FakeProc:
    def __init__(self, alive=True):
        self.alive = alive
        self.returncode = None if alive else 1

    def poll(self):
        return None if self.alive else 1

    def terminate(self):
        self.alive = False
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.terminate()


def _srv():
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    srv._running = True
    return srv


def _run_watch(srv, sec):
    t = threading.Thread(target=srv._watch_loop, daemon=True)
    t.start()
    time.sleep(sec)
    srv._running = False
    t.join(3)


def test_respawn_spawn_failure_recovered_by_watchdog():
    """重新广播时 shairport 起不来（写配置失败、内存不够）：以后要接着试，不能一直没有 AirPlay"""
    srv = _srv()
    srv._proc = FakeProc()
    calls = []

    def spawn():
        calls.append(time.time())
        if len(calls) == 1:
            raise OSError("模拟起不来")
        srv._proc = FakeProc()

    srv._spawn = spawn
    sp.RESTART_BACKOFF_SEC = 0.1
    try:
        srv._respawn()
    except OSError:
        pass                                    # 旧代码异常直接抛出来（广播检查线程就此退出）
    assert srv._proc is None
    _run_watch(srv, 2.5)
    assert len(calls) >= 2, "shairport 起不来之后再也没有重启"
    assert srv._proc is not None and srv._proc.poll() is None


def test_watchdog_and_respawn_do_not_double_spawn():
    """shairport 崩了，看守线程等着重启的时候广播检查先重启了：看守线程不能再起一个"""
    srv = _srv()
    srv._proc = FakeProc(alive=False)
    spawned = []

    def spawn():
        p = FakeProc()
        spawned.append(p)
        srv._proc = p

    srv._spawn = spawn
    sp.RESTART_BACKOFF_SEC = 1.0
    t = threading.Thread(target=srv._watch_loop, daemon=True)
    t.start()
    time.sleep(1.5)                             # 看守线程 1 秒时发现退出，正在等 1 秒
    srv._respawn()                              # 广播检查这时重启了
    time.sleep(2.0)
    srv._running = False
    t.join(3)
    alive = [p for p in spawned if p.poll() is None]
    assert len(alive) == 1, f"同时活着 {len(alive)} 个 shairport（起了 {len(spawned)} 次）"


def test_mdns_loop_survives_error():
    """广播检查里出一次错，线程不能就此退出"""
    srv = _srv()
    n = []

    def check():
        n.append(1)
        if len(n) == 1:
            raise RuntimeError("模拟出错")
        return True

    srv._mdns_check_once = check
    old = (sp.MDNS_FIRST_CHECK_SEC, sp.MDNS_CHECK_EVERY_SEC)
    sp.MDNS_FIRST_CHECK_SEC, sp.MDNS_CHECK_EVERY_SEC = 0.05, 0.05
    try:
        t = threading.Thread(target=srv._mdns_loop, daemon=True)
        t.start()
        time.sleep(1.0)
        srv._running = False
        t.join(3)
    finally:
        sp.MDNS_FIRST_CHECK_SEC, sp.MDNS_CHECK_EVERY_SEC = old
    assert len(n) >= 2, "广播检查出错一次后线程就退出了"


def _item(code: str) -> bytes:
    return ("<item><type>%s</type><code>%s</code><length>0</length></item>\n"
            % (b"ssnc".hex(), code.encode().hex())).encode()


def test_meta_thread_survives_handler_error():
    """处理一条元数据出错（比如开线程失败），后面的开始/结束/音量还要接着收"""
    srv = _srv()
    path = os.path.join(tempfile.mkdtemp(), "meta")
    with open(path, "wb") as f:
        f.write(_item("pbeg") + _item("pend"))
    srv._meta_pipe = path
    seen = []

    def handle(typ, code, payload):
        seen.append(code)
        if code == "pbeg":
            raise RuntimeError("can't start new thread")

    srv.handle_metadata = handle
    t = threading.Thread(target=srv._meta_loop, daemon=True)
    t.start()
    time.sleep(0.5)
    srv._running = False
    t.join(3)
    assert "pend" in seen, f"一条出错后元数据线程就停了: {seen}"


def test_stop_calls_cloud_once():
    """AirPlay 结束只叫一次停止：以前 stop() 后面又跟一次 pause（这个型号也是 player_stop），下一首要多等"""
    from miair import speaker as spk

    class Mina:
        def __init__(self):
            self.calls = []

        async def player_stop(self, did):
            self.calls.append("stop")
            return {"code": 0}

        async def player_pause(self, did):
            self.calls.append("pause")
            return {"code": 0}

    class Auth:
        def __init__(self):
            self.mina_service = Mina()

        async def ensure_login(self):
            return True
        require_login = ensure_login      # 音箱指令现在调这个（没登录上就不调小米）

    class Sp:
        device_id = "d"
        did = "1"
        hardware = "LX05"

        def get_dlna_name(self):
            return "假音箱"

    auth = Auth()
    ctrl = spk.SpeakerController(Sp(), auth)
    ctrl._should_use_music_api = lambda: True

    from miair.airplay import speaker_airplay as sa

    class Cfg:
        airplay_mode = "ap2"

    s = sa.SpeakerAirPlay("127.0.0.1", ctrl, config=Cfg())

    async def run():
        s._loop = asyncio.get_running_loop()
        await s._stop_speaker()

    asyncio.run(run())
    assert auth.mina_service.calls == ["stop"], f"AirPlay 停止叫了小米云 {auth.mina_service.calls}"


def test_dead_speaker_connection_times_out():
    """音箱突然断电、不收数据也不断开：不能一直当它还连着（以前要等十几分钟系统超时）"""
    async def run():
        old = getattr(asm, "_WRITE_TIMEOUT_SEC", None)
        asm._WRITE_TIMEOUT_SEC = 1.0
        srv = asm.AudioStreamServer("127.0.0.1", 0)
        await srv.start()
        srv.start_streaming()
        stop = threading.Event()

        def feed():
            while not stop.is_set():
                srv.write_pcm(b"\x01\x00" * 2816)
                time.sleep(0.016)               # 两倍实时速度，缓冲很快就塞满

        threading.Thread(target=feed, daemon=True).start()
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        s.connect(("127.0.0.1", srv.port))
        s.sendall(b"GET /airplay/stream.wav HTTP/1.1\r\nHost: x\r\n\r\n")
        try:
            t0 = time.time()
            while time.time() - t0 < 2 and srv._clients == 0:
                await asyncio.sleep(0.05)
            assert srv._clients == 1, "音箱没连上"
            t0 = time.time()                    # 之后再也不读
            while time.time() - t0 < 10 and srv._clients:
                await asyncio.sleep(0.1)
            return srv._clients, time.time() - t0
        finally:
            stop.set()
            s.close()
            srv.stop_streaming()
            await srv.stop()
            if old is not None:
                asm._WRITE_TIMEOUT_SEC = old

    clients, took = asyncio.run(run())
    assert clients == 0, f"音箱 10 秒不收数据还当它连着（clients={clients}）"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("通过")
