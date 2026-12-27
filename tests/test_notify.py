"""Bark 通知：只推重要的、同一种 30 分钟一次、连续出错才推、发不出去不影响别的"""
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from miair import notify as nt  # noqa: E402


class Cfg:
    bark_enabled = True
    bark_server = "https://bark.example"
    bark_key = "KEY123"


def _notifier(cfg=None):
    sent = []
    done = threading.Event()

    def sender(server, key, title, body):
        sent.append((server, key, title, body))
        done.set()
        return True, "ok"
    n = nt.Notifier(cfg or Cfg(), sender=sender, device_name=lambda: "小爱音箱Play")
    return n, sent, done


def _wait(sent, n, sec=3.0):
    end = time.time() + sec
    while len(sent) < n and time.time() < end:
        time.sleep(0.02)
    return sent


def test_immediate_kinds_sent_once_per_cooldown():
    n, sent, _ = _notifier()
    t = 1000.0
    n.on_event("crash", "shairport-sync 退出 (code=-9)，2s 后重启", t)
    _wait(sent, 1)
    assert len(sent) == 1
    server, key, title, body = sent[0]
    assert key == "KEY123" and "shairport 意外退出" in title and body.startswith("小爱音箱Play：")
    n.on_event("crash", "shairport-sync 退出 (code=-9)，2s 后重启", t + 60)
    n.on_event("crash", "再一次", t + nt.COOLDOWN_SEC - 1)
    time.sleep(0.2)
    assert len(sent) == 1, "30 分钟内同一种只推一次"
    n.on_event("crash", "过了冷却", t + nt.COOLDOWN_SEC + 1)
    assert len(_wait(sent, 2)) == 2


def test_unimportant_kinds_not_sent():
    n, sent, _ = _notifier()
    for kind in ("play_start", "play_stop", "silence", "catchup", "mem_restart", "start", "error", "nqptp"):
        n.on_event(kind, "x", 1000.0)
    n.on_event("mdns", "AirPlay 2: 局域网里搜不到「小爱音箱Play」，重启 shairport 重新广播", 1000.0)
    time.sleep(0.2)
    assert sent == [], f"不重要的、还在自动修的不该推: {sent}"
    n.on_event("mdns", "AirPlay 2: 广播恢复不了，手机会搜不到；重启容器试试", 1000.0)
    assert len(_wait(sent, 1)) == 1 and "搜不到" in sent[0][2]


def test_burst_kinds_need_three_in_ten_minutes():
    n, sent, _ = _notifier()
    t = 1000.0
    n.on_event("cloud_fail", "play_url 失败: 101", t)
    n.on_event("cloud_fail", "play_url 失败: 101", t + nt.BURST_WINDOW_SEC + 5)   # 第一次已经过了 10 分钟
    n.on_event("stutter", "音箱卡了一下", t)
    n.on_event("stutter", "音箱卡了一下", t + 30)
    time.sleep(0.2)
    assert sent == []
    n.on_event("cloud_fail", "play_url 失败: 101", t + nt.BURST_WINDOW_SEC + 30)
    n.on_event("cloud_fail", "play_url 失败: 101", t + nt.BURST_WINDOW_SEC + 40)
    _wait(sent, 1)
    assert len(sent) == 1 and "小米云连续出错" in sent[0][2] and "3 次" in sent[0][2]


def test_disabled_or_no_key_sends_nothing():
    class Off(Cfg):
        bark_enabled = False

    class NoKey(Cfg):
        bark_key = ""
    for cfg in (Off(), NoKey()):
        n, sent, _ = _notifier(cfg)
        n.on_event("crash", "x", 1000.0)
        time.sleep(0.2)
        assert sent == []


def test_send_failure_logged_as_info_not_error():
    """发不出去记 info：记成 error 会被监控当成“出错”事件，又触发通知，转圈"""
    import logging
    records = []

    class H(logging.Handler):
        def emit(self, r):
            records.append(r)
    h = H()
    lg = logging.getLogger("miair")
    lg.addHandler(h)
    old = lg.level
    lg.setLevel(logging.DEBUG)
    try:
        n = nt.Notifier(Cfg(), sender=lambda *a: (False, "发不出去: timeout"))
        n.on_event("oom", "容器内存满", 1000.0)
        end = time.time() + 3
        while not any("Bark" in r.getMessage() for r in records) and time.time() < end:
            time.sleep(0.02)
    finally:
        lg.removeHandler(h)
        lg.setLevel(old)
    bark = [r for r in records if "Bark" in r.getMessage()]
    assert bark and all(r.levelno < logging.WARNING for r in bark), [(r.levelname, r.getMessage()) for r in bark]
    from miair import monitor as mon
    m = mon.Monitor.__new__(mon.Monitor)
    for _, pat in mon.EVENT_RULES:
        assert not pat.search(bark[0].getMessage()), "通知失败的日志不能被认成事件"


def test_send_bark_request_shape():
    """真的发：POST 到 <服务器>/push，JSON 里带 device_key / title / body"""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    got = {}

    class Hd(BaseHTTPRequestHandler):
        def do_POST(self):
            got["path"] = self.path
            got["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            out = json.dumps({"code": 200, "message": "success"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), Hd)
    th = threading.Thread(target=srv.handle_request, daemon=True)
    th.start()
    ok, msg = nt.send_bark(f"http://127.0.0.1:{srv.server_port}/", "K1", "标题", "内容")
    th.join(3)
    srv.server_close()
    assert ok, msg
    assert got["path"] == "/push"
    assert got["body"]["device_key"] == "K1" and got["body"]["title"] == "标题" and got["body"]["body"] == "内容"
    assert nt.send_bark("http://127.0.0.1:9", "", "t", "b")[0] is False
    ok, msg = nt.send_bark("http://127.0.0.1:9", "K", "t", "b", timeout=1)
    assert ok is False and "发不出去" in msg


def test_bark_url():
    assert nt.bark_url("") == "https://api.day.app/push"
    assert nt.bark_url("bark.example.com/") == "https://bark.example.com/push"
    assert nt.bark_url("http://192.0.2.5:8080") == "http://192.0.2.5:8080/push"


def test_monitor_events_reach_notifier():
    import tempfile
    from miair import monitor as mon
    got = []
    m = mon.Monitor(tempfile.mkdtemp(), notify=lambda k, txt, t: got.append(k))
    import logging
    m.on_log(logging.WARNING, "小米账号登录失败（连续 3 次），5 分钟内不再登录", time.time())
    m.on_log(logging.INFO, "shairport-sync 退出 (code=-9)，2s 后重启", time.time())
    assert got == ["login_fail", "crash"]
    m2 = mon.Monitor(tempfile.mkdtemp(), notify=lambda *a: 1 / 0)
    m2.add_event("crash", "x")       # 通知出错不影响记事件
    assert m2.events[-1][1] == "crash"


def test_web_key_masking():
    src = open(os.path.join(os.path.dirname(__file__), "..", "miair", "web", "api.py"), encoding="utf-8").read()
    ns = {}
    # 只取打码的两个小函数来测（导入 api.py 要 aiohttp）
    start = src.index("def _mask_key")
    end = src.index("def _unmask_cookie")
    exec("MASKED_TOKEN = '********'\n" + src[start:end], ns)
    assert ns["_mask_key"]("abcdefgh1234") == "********1234"
    assert ns["_mask_key"]("") == ""
    assert ns["_mask_key"]("abc") == "********"
    assert ns["_unmask_key"]("********1234", "abcdefgh1234") == "abcdefgh1234", "没改就保留原来的"
    assert ns["_unmask_key"]("  NEWKEY ", "old") == "NEWKEY"
    assert ns["_unmask_key"]("", "old") == "", "清空就是不要了"
