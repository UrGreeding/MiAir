"""手机搜不到音箱：广播没注册成功时自动重新广播。

.10 上 2026-12-23 20:35：网页保存设置后程序自动重启，shairport 的广播一直停在
「group is registering」，没有「successfully added」，手机怎么都搜不到；docker 重启一次才好。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from miair.airplay import shairport as sp  # noqa: E402


def _srv(visible_seq, avahi_ok=True):
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    srv._running = True
    seq = list(visible_seq)
    actions = []
    srv.mdns_visible = lambda: (actions.append("check"), seq.pop(0) if seq else seq_last[0])[1]
    seq_last = [visible_seq[-1]]
    srv._respawn = lambda: (actions.append("respawn"), True)[1]   # 真的重启了
    srv.restart_avahi = lambda: (actions.append("avahi"), avahi_ok)[1]
    return srv, actions


def _fast(fn):
    old = sp.MDNS_RETRY_SEC
    sp.MDNS_RETRY_SEC = 0.01
    try:
        return fn()
    finally:
        sp.MDNS_RETRY_SEC = old


def test_visible_does_nothing():
    srv, actions = _srv([True])
    assert _fast(srv._mdns_check_once) is True
    assert actions == ["check"]


def test_invisible_respawns_shairport():
    srv, actions = _srv([False, True])
    assert _fast(srv._mdns_check_once) is True
    assert actions == ["check", "respawn", "check"], actions


def test_still_invisible_restarts_avahi():
    srv, actions = _srv([False, False, True])
    assert _fast(srv._mdns_check_once) is True
    assert actions == ["check", "respawn", "check", "avahi", "respawn", "check"], actions


def test_gives_up_without_looping():
    srv, actions = _srv([False], avahi_ok=False)
    assert _fast(srv._mdns_check_once) is False
    assert actions == ["check", "respawn", "check", "avahi"], actions


def test_cannot_query_counts_as_visible():
    srv, actions = _srv([None])
    assert _fast(srv._mdns_check_once) is True
    assert actions == ["check"]


def test_loop_checks_after_start():
    srv, actions = _srv([True])
    old = (sp.MDNS_FIRST_CHECK_SEC, sp.MDNS_CHECK_EVERY_SEC)
    sp.MDNS_FIRST_CHECK_SEC, sp.MDNS_CHECK_EVERY_SEC = 0.05, 0.05
    import threading
    import time
    try:
        t = threading.Thread(target=srv._mdns_loop, daemon=True)
        t.start()
        time.sleep(0.4)
        srv._running = False
        t.join(2)
    finally:
        sp.MDNS_FIRST_CHECK_SEC, sp.MDNS_CHECK_EVERY_SEC = old
    assert not t.is_alive(), "停服务后检查线程没退出"
    assert actions.count("check") >= 2, actions


def test_no_respawn_while_playing():
    """播放中查不到广播（慢机器忙、组播丢一次包）不能重启 shairport：会把正在放的掐断"""
    srv, actions = _srv([False, False, False])
    srv._playing = True
    assert _fast(srv._mdns_check_once) is True
    assert "respawn" not in actions and "avahi" not in actions, actions


def test_nqptp_restarted_when_it_dies():
    """nqptp（AirPlay 2 对时）中途退出（内存紧被杀、崩了）：以前没人管，手机能搜到但连不上，
    要等容器重启。应该：看守线程发现没了就拉起来；刚拉过的一分钟内不重复拉"""
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    srv._running = True
    srv._nqptp_expected = True             # 启动时 nqptp 在跑
    started = []

    class P:
        def __init__(self, args, **kw):
            started.append(args)

        def poll(self):
            return None
    old = (sp.nqptp_running, sp.shutil.which, sp.subprocess.Popen)
    sp.nqptp_running = lambda *a: False
    sp.shutil.which = lambda name: "/usr/local/bin/" + name
    sp.subprocess.Popen = P
    try:
        srv._nqptp_check(1000.0)
        srv._nqptp_check(1010.0)          # 一分钟内不再拉
        n1 = len(started)
        srv._nqptp_check(1100.0)          # 过了一阵还是没有，再拉
        n2 = len(started)
        sp.nqptp_running = lambda *a: True
        srv._nqptp_check(1300.0)          # 在跑了，不动
        n3 = len(started)
    finally:
        sp.nqptp_running, sp.shutil.which, sp.subprocess.Popen = old
    assert n1 == 1 and started[0][0].endswith("nqptp"), started
    assert n2 == 2 and n3 == 2, (n1, n2, n3)
