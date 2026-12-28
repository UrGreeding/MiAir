"""第 3 轮扫代码：AirPlay 1（备用模式）的会话、对时、收请求。"""
import os
import socket
import sys
import threading
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair.airplay import rtp as rtpmod  # noqa: E402
from miair.airplay import rtsp_handler as rh  # noqa: E402
from miair.airplay.rtp import PlaybackPacer  # noqa: E402


class _Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def perf(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def _with_clock(fn):
    c = _Clock()
    old_p, old_s = rtpmod.time.perf_counter, rtpmod.time.sleep
    rtpmod.time.perf_counter, rtpmod.time.sleep = c.perf, c.sleep
    try:
        return fn(c)
    finally:
        rtpmod.time.perf_counter, rtpmod.time.sleep = old_p, old_s


def test_pacer_drift_stays_near_one():
    """手机每秒发一个同步包，时钟和本机一样快：速度比例应该一直在 1 附近。
    以前拿带 0.2 秒预留的锚点量，每次少算 0.2 秒，比例往 0.8 走，节奏被压快"""
    def run(c):
        p = PlaybackPacer(44100)
        ts = 0
        for _ in range(60):
            p.update_anchor(0, 0.0, ts)
            ts += 44100
            c.t += 1.0
        return p._drift_rate
    rate = _with_clock(run)
    assert 0.97 < rate < 1.03, rate


def test_wait_for_frame_never_sleeps_long():
    """时间戳跳到很远以后（乱来的同步包）：以前照着睡几小时，解码线程卡死"""
    def run(c):
        p = PlaybackPacer(44100)
        p.update_anchor(0, 0.0, 0)
        assert p.wait_for_frame(44100 * 3600)       # 一小时以后的帧
        return max(c.slept)
    longest = _with_clock(run)
    assert longest <= 1.0, longest


class _Stream:
    stream_url = "http://127.0.0.1/x"

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append(name)


class _Srv(rh.RtspHandlerMixin):
    def __init__(self):
        self._running = True
        self._flush_flag = threading.Event()
        self._flush_point = None
        self._active_session = None
        self._active_sock = None
        self._is_playing = False
        self._client_name = ""
        self._rtsp_client_addr = None
        self._stream_server = _Stream()
        self.stops = []
        self.on_play_start = None

    def _handle_announce(self, sock, headers, body, cseq):
        self._send_rtsp_response(sock, 200, cseq)

    def _safe_call_on_play_stop(self):
        self.stops.append(time.time())


def _tcp_pair():
    """本机一对 TCP 连接（socketpair 是 Unix 套接字，设不了 TCP_NODELAY）"""
    ls = socket.socket()
    ls.bind(("127.0.0.1", 0))
    ls.listen(1)
    b = socket.create_connection(ls.getsockname())
    a, _ = ls.accept()
    ls.close()
    return a, b


def _conn(srv, addr):
    a, b = _tcp_pair()
    t = threading.Thread(target=srv._handle_rtsp_client, args=(a, addr), daemon=True)
    t.start()
    b.settimeout(3)
    return b, t


def _req(sock, method, cseq, extra=b""):
    sock.sendall(f"{method} rtsp://x/1 RTSP/1.0\r\nCSeq: {cseq}\r\n\r\n".encode() + extra)


def _read_reply(sock):
    data = b""
    while b"\r\n\r\n" not in data:
        data += sock.recv(4096)
    return data


def test_new_session_clears_stale_flush():
    """上次暂停留下的 FLUSH：新的连接一来要清掉，不然按旧位置扔包，静音几分钟"""
    srv = _Srv()
    srv._flush_flag.set()
    srv._flush_point = (100, 12345)
    c, t = _conn(srv, ("192.0.2.5", 50000))
    _req(c, "ANNOUNCE", 1)
    _read_reply(c)
    assert not srv._flush_flag.is_set() and srv._flush_point is None
    c.close()
    t.join(3)


def test_probe_connection_does_not_stop_playback():
    """正在放的时候别的连接问一下就断开（/info、探测）：以前它一断就把正在放的停了，地址也被改了"""
    srv = _Srv()
    a, ta = _conn(srv, ("192.0.2.5", 50000))
    _req(a, "ANNOUNCE", 1)
    _read_reply(a)
    p, tp = _conn(srv, ("192.0.2.9", 50001))
    _req(p, "OPTIONS", 1)
    _read_reply(p)
    p.close()
    tp.join(3)
    assert srv.stops == [], "探测连接断开把正在放的停了"
    assert srv._is_playing
    assert srv._rtsp_client_addr == ("192.0.2.5", 50000), srv._rtsp_client_addr
    a.close()
    ta.join(3)
    assert len(srv.stops) == 1, "正在放的那条断开要停"


def test_new_connection_takes_over_old_one():
    """手机断网重连：新连接接管，旧连接被断开；旧连接断开时不能把新会话停了"""
    srv = _Srv()
    a, ta = _conn(srv, ("192.0.2.5", 50000))
    _req(a, "ANNOUNCE", 1)
    _read_reply(a)
    b, tb = _conn(srv, ("192.0.2.5", 50002))
    _req(b, "ANNOUNCE", 1)
    _read_reply(b)
    ta.join(3)
    assert not ta.is_alive(), "旧连接没被断开"
    assert srv.stops == [] and srv._is_playing, srv.stops
    _req(b, "TEARDOWN", 2)
    _read_reply(b)
    tb.join(3)
    assert len(srv.stops) == 1


def test_header_too_big_disconnects():
    """一直发不带结尾的请求头：以前全攒在内存里一直等"""
    srv = _Srv()
    c, t = _conn(srv, ("192.0.2.5", 50000))
    try:
        c.sendall(b"OPTIONS rtsp://x/1 RTSP/1.0\r\nX: " + b"a" * 40000)
    except OSError:
        pass
    t.join(3)
    assert not t.is_alive(), "请求头 40KB 还在等"
    c.close()


def test_two_requests_in_one_packet_both_answered():
    """两个请求挤在一个包里来：以前第二个被扔掉，永远没回应"""
    srv = _Srv()
    c, t = _conn(srv, ("192.0.2.5", 50000))
    c.sendall(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\nOPTIONS * RTSP/1.0\r\nCSeq: 2\r\n\r\n")
    got = b""
    deadline = time.time() + 3
    while got.count(b"CSeq") < 2 and time.time() < deadline:
        try:
            got += c.recv(4096)
        except socket.timeout:
            break
    assert b"CSeq: 2" in got, got
    c.close()
    t.join(3)


def test_record_sets_last_begin_at():
    """RECORD 时记下开始时间（跟随音箱音量要用）；以前 AirPlay 1 没有这个，读的时候报错"""
    srv = _Srv()
    srv._last_rtp_seq = 0
    srv._last_rtp_timestamp = 0
    a, b = _tcp_pair()
    srv._handle_record(a, "1")
    assert time.time() - getattr(srv, "last_begin_at", 0) < 5
    a.close()
    b.close()


def test_rsa_aes_key_uses_oaep():
    """发送端用 OAEP 加密 AES 密钥：要解得出来（以前按 v1.5 解，失败就用全 0 密钥，放出来是噪音）"""
    from Crypto.Cipher import PKCS1_OAEP
    from Crypto.PublicKey import RSA
    key = RSA.import_key(rh.AIRPORT_PRIVATE_KEY)
    aes = bytes(range(16))
    enc = PKCS1_OAEP.new(key.publickey()).encrypt(aes)
    assert _Srv()._decrypt_rsa_aes_key(enc) == aes


def test_accept_loop_survives_oserror():
    """accept 偶尔出错（句柄一时用完）：以前循环直接退出，手机看得到却连不上"""
    from miair.airplay import server as sv
    srv = sv.AirPlayServer.__new__(sv.AirPlayServer)
    srv._running = True
    srv._client_slots = threading.BoundedSemaphore(16)
    calls = []

    class _Sock:
        def accept(self):
            calls.append(1)
            if len(calls) == 1:
                raise OSError(24, "Too many open files")
            srv._running = False
            raise OSError(9, "closed")

    srv._rtsp_socket = _Sock()
    old = sv.time.sleep if hasattr(sv, "time") else None
    if old:
        sv.time.sleep = lambda s: None
    try:
        t = threading.Thread(target=srv._rtsp_loop, daemon=True)
        t.start()
        t.join(3)
    finally:
        if old:
            sv.time.sleep = old
    assert len(calls) == 2, f"出一次错就退出了: {calls}"


if __name__ == "__main__":
    ok = fail = 0
    for name in sorted(n for n in dir() if n.startswith("test_")):
        try:
            globals()[name]()
            ok += 1
            print("PASS", name)
        except Exception as e:  # noqa: BLE001
            fail += 1
            print("FAIL", name, repr(e)[:300])
    print(f"通过 {ok}，失败 {fail}")
