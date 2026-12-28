"""出了重要的事推到手机（Bark，可选）。

只推这些（运行监控收到的事件里挑）：
- shairport 意外退出 / 容器内存满被系统杀进程（正在放的会断）
- 手机搜不到、自动恢复也不行
- 小米账号登录失败
- 10 分钟内小米云出错 3 次以上、卡顿 3 次以上
同一种 30 分钟内只推一次，免得刷屏。发送在单独线程里，发不出去只记日志，不影响播放。
"""

import json
import logging
import queue
import threading
import time
import urllib.request
from typing import Callable

log = logging.getLogger("miair")

COOLDOWN_SEC = 30 * 60
BURST_WINDOW_SEC = 10 * 60
BURST_COUNT = 3
SEND_TIMEOUT = 10

# 种类 → (标题, 要不要看原文里有这句才推)
IMMEDIATE = {
    "crash": "shairport 意外退出",
    "oom": "容器内存满，被系统杀了进程",
    "login_fail": "小米账号登录失败",
}
# 种类 → 标题；10 分钟内到 3 次才推
BURST = {
    "cloud_fail": "小米云连续出错",
    "stutter": "播放频繁卡顿",
}
# 只有原文里有这句才推（mdns 里前两步还在自动修，最后修不好才推）
MDNS_GIVE_UP = "广播恢复不了"


def bark_url(server: str) -> str:
    server = (server or "").strip().rstrip("/") or "https://api.day.app"
    if not server.startswith(("http://", "https://")):
        server = "https://" + server
    return server + "/push"


def send_bark(server: str, key: str, title: str, body: str, timeout: float = SEND_TIMEOUT) -> tuple[bool, str]:
    """发一条，返回 (成功没有, 说明)"""
    if not key:
        return False, "没填设备 Key"
    payload = json.dumps({"device_key": key, "title": title, "body": body,
                          "group": "miair", "level": "active"}).encode()
    req = urllib.request.Request(bark_url(server), data=payload, method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            resp = json.loads(r.read().decode() or "{}")
    except Exception as e:
        return False, f"发不出去: {e}"
    if resp.get("code") == 200:
        return True, "已发送"
    return False, f"Bark 回复: {resp.get('message') or resp}"


class Notifier:
    def __init__(self, config, sender: Callable[[str, str, str, str], tuple[bool, str]] = send_bark,
                 device_name: Callable[[], str] | None = None):
        self.config = config
        self.sender = sender
        self.device_name = device_name or (lambda: "")
        self._last_sent: dict[str, float] = {}
        self._recent: dict[str, list[float]] = {}
        self._q: queue.Queue = queue.Queue(maxsize=20)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def enabled(self) -> bool:
        return bool(getattr(self.config, "bark_enabled", False) and getattr(self.config, "bark_key", ""))

    def on_event(self, kind: str, text: str, t: float | None = None):
        """运行监控每收到一条事件就调一次（可能在别的线程里）"""
        if not self.enabled():
            return
        t = t or time.time()
        title = None
        with self._lock:
            if kind in IMMEDIATE:
                title = IMMEDIATE[kind]
            elif kind == "mdns" and MDNS_GIVE_UP in text:
                title = "手机搜不到音箱，自动恢复失败"
            elif kind in BURST:
                lst = [x for x in self._recent.get(kind, []) if t - x <= BURST_WINDOW_SEC]
                lst.append(t)
                self._recent[kind] = lst
                if len(lst) >= BURST_COUNT:
                    title = f"{BURST[kind]}（10 分钟 {len(lst)} 次）"
            if title is None:
                return
            last = self._last_sent.get(kind)
            if last is not None and t - last < COOLDOWN_SEC:
                return
            self._last_sent[kind] = t
        name = self.device_name()
        body = (f"{name}：" if name else "") + text[:150]
        self._enqueue("miair · " + title, body, kind, t)

    def _release(self, kind, t):
        """没发出去：撤掉这次占的冷却（以前发送失败也占 30 分钟，这期间再出事也不推）"""
        if kind is None:
            return
        with self._lock:
            if self._last_sent.get(kind) == t:
                del self._last_sent[kind]

    def _enqueue(self, title: str, body: str, kind=None, t=None):
        try:
            self._q.put_nowait((title, body, kind, t))
        except queue.Full:
            self._release(kind, t)
            return
        # 发送线程起一次就一直等着（以前空闲 30 秒就退：退的那一刻放进来的一条会卡在队列里没人发）
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._worker, name="bark", daemon=True)
                self._thread.start()

    def _worker(self):
        while True:
            title, body, kind, t = self._q.get()
            try:
                ok, msg = self.sender(self.config.bark_server, self.config.bark_key, title, body)
            except Exception as e:
                ok, msg = False, repr(e)
            if not ok:
                self._release(kind, t)
                # 用 info：不能让这句又被当成“出错”事件，再触发通知
                log.info(f"Bark 通知没发成（{msg}）")
