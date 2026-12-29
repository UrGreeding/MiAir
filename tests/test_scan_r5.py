"""2026-12-29 扫代码（4 路并行 + 复查）：登录退避、重启、监控、DLNA 下一首 / 暂停、
AirPlay 2 切歌 / 起进程 / 同名音箱、AirPlay 1 大断档 / SDP、网页。

测试里的地址都是 127.0.0.1（本机）或 192.0.2.x（文档专用网段）。"""

import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

from miair import auth  # noqa: E402


# ---------------------------------------------------------------- 登录退避

def test_require_login_raises_during_backoff():
    """凭证坏了、登录在退避：音箱指令不能再调小米（以前 miservice 每次请求自己去登录）"""
    class C:
        conf_path = tempfile.mkdtemp()
    a = auth.AuthManager(C())
    a._logged_in = False
    a.mina_service = object()
    a._login_retry_at = time.monotonic() + 600

    async def run():
        try:
            await a.require_login()
        except auth.NotLoggedInError:
            return True
        return False
    assert asyncio.run(run()), "退避中也放行了"


def test_miservice_relogin_blocked_during_backoff():
    """miservice 遇到 401 自己调 login()：退避中直接返回失败，不去小米"""
    calls = []

    async def fake(*a, **k):
        calls.append(1)
        raise Exception("不该去换")
    old = auth._exchange_pass_token
    auth._exchange_pass_token = fake
    try:
        class C:
            conf_path = tempfile.mkdtemp()
        g = auth.AuthManager(C())
        g._logged_in = False
        g._login_retry_at = time.monotonic() + 600
        acct = auth._PassTokenAccount(None, "", "", token_store=None)
        acct.set_pass_token("1", "ptk")
        acct.gate = g
        acct.token = None
        assert asyncio.run(acct.login("micoapi")) is False
        assert calls == [], "退避中还去小米换凭证了"
    finally:
        auth._exchange_pass_token = old


def test_failed_pass_token_relogin_starts_backoff():
    async def boom(*a, **k):
        raise Exception("70016")
    old = auth._exchange_pass_token
    auth._exchange_pass_token = boom
    try:
        class C:
            conf_path = tempfile.mkdtemp()
        g = auth.AuthManager(C())
        g._logged_in = True
        acct = auth._PassTokenAccount(None, "", "", token_store=None)
        acct.set_pass_token("1", "ptk")
        acct.gate = g
        g.account = acct
        assert asyncio.run(acct.login("micoapi")) is False
        assert g._logged_in is False and g._login_retry_at > time.monotonic(), "失败没记进退避"
    finally:
        auth._exchange_pass_token = old


def test_password_login_false_is_not_success():
    """miservice 的 login() 失败只返回 False：以前不看返回值，记成“登录成功”"""
    from miservice import MiAccount
    old = MiAccount.login

    async def fail(self, sid):
        return False
    MiAccount.login = fail
    try:
        d = tempfile.mkdtemp()

        class C:
            conf_path = d
            mi_token_home = os.path.join(d, ".mi.token")
            cookie = ""
            account = "someone"
            password = "wrong"
            mi_did = ""
            auto_restart = False

        a = auth.AuthManager(C())

        async def run():
            try:
                await a._do_login()
            except Exception:
                pass
            ok = a._logged_in
            if a.session:
                await a.session.close()
            return ok
        assert asyncio.run(run()) is False, "登录失败被记成了成功"
    finally:
        MiAccount.login = old


# ---------------------------------------------------------------- 重启 / 设备检查 / 监控

def test_restart_key_strips_did_spaces():
    import miair.app as appmod
    from miair.config import Config
    c = Config()
    c.mi_did = "111, 222"
    app = appmod.MiAir.__new__(appmod.MiAir)
    app.config = c
    names = app.restart_key()[-1]
    assert [d for d, _ in names] == ["111", "222"], names


def test_device_check_no_restart_on_empty_list():
    """小米云正常回了空列表（音箱解绑了）：重启变不出设备，以前每 6 分钟重启一次"""
    import test_scan_r1 as r1

    class EmptyAuth(r1._FakeAuth):
        async def get_device_list(self, raise_errors=False):
            return []
    old = r1._FakeAuth
    r1._FakeAuth = lambda li: EmptyAuth(li)
    try:
        assert r1._run_device_check(logged_in=True, playing=False) == 0
    finally:
        r1._FakeAuth = old


def test_process_restart_runs_shutdown_first():
    """重启进程前先正常关（写监控、叫音箱停）；以前直接退出"""
    import miair.web.api as api
    order = []

    async def hook():
        order.append("stop")
    old_now, old_flag = api._restart_now, api._restarting
    api._restart_now = lambda: order.append("exit")
    api._restarting = False
    api.set_shutdown_hook(hook)
    try:
        async def run():
            api._restart_process()
            for _ in range(20):
                await asyncio.sleep(0.01)
        asyncio.run(run())
        assert order == ["stop", "exit"], order
    finally:
        api._restart_now, api._restarting = old_now, old_flag
        api.set_shutdown_hook(None)


def test_event_cap_drops_noisy_errors_before_crash():
    from miair import monitor as m
    ev = [[1.0, "crash", "shairport 退出"], [2.0, "start", "启动"]]
    ev += [[3.0 + i, "cloud_fail", "get_status 失败"] for i in range(m.MAX_EVENTS)]
    kept = m._cap_events(ev)
    kinds = {e[1] for e in kept}
    assert "crash" in kinds and "start" in kinds, "刷屏的小米云出错把崩溃、启动挤掉了"
    assert len(kept) == m.MAX_EVENTS


# ---------------------------------------------------------------- DLNA

def _dlna():
    from miair.dlna import renderer as rmod
    from test_dlna_round2 import Cfg, _setup
    return rmod, Cfg, _setup


def test_next_track_not_marked_playing_after_new_song_chosen():
    """自动切下一首，等小米云回话时手机选了别的歌：不能标成“在放”"""
    rmod, Cfg, _setup = _dlna()

    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        await r.set_next_av_transport_uri("http://192.0.2.1/b.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING

        async def play_url(url):
            await r.set_av_transport_uri("http://192.0.2.1/new.mp3", "")
            return True
        sp.play_url = play_url
        await r.next_track(already_stopped=True)
        st, uri = r.transport_state, r.current_uri
        r.close()
        await srv.stop()
        return st, uri
    st, uri = asyncio.run(run())
    assert st != rmod.TRANSPORT_STATE_PLAYING, f"选了新歌后状态还是 {st}"
    assert uri.endswith("new.mp3")


def test_pause_marks_user_stopped_before_cloud_call():
    """暂停：等小米云回话时轮询读到“停了”不能当成小爱打断"""
    rmod, Cfg, _setup = _dlna()
    seen = []

    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING

        async def pause():
            seen.append(r._user_stopped)
            return True
        sp.pause = pause
        await r.pause()
        r.close()
        await srv.stop()
    asyncio.run(run())
    assert seen == [True], "叫小米云暂停时还没记“用户暂停”"


def test_next_track_while_paused_clears_pause_flags():
    rmod, Cfg, _setup = _dlna()

    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        await r.set_next_av_transport_uri("http://192.0.2.1/b.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PAUSED
        r._user_stopped = True
        r._stuck_paused_since = time.time() - 100
        await r.next_track(already_stopped=True)
        res = (r.transport_state, r._user_stopped, r._stuck_paused_since)
        r.close()
        await srv.stop()
        return res
    st, us, sps = asyncio.run(run())
    assert st == rmod.TRANSPORT_STATE_PLAYING
    assert us is False and sps == 0.0, f"暂停标记没清：{us}, {sps}"


# ---------------------------------------------------------------- AirPlay 2

def test_track_switch_titles_cleared_at_session_end():
    """切歌时 pend 和 pbeg 之间到的歌名：会话结束时要照常清掉，下次 B 站别带着上次的专辑"""
    from miair.airplay import shairport as sp
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    srv._playing = True
    srv.handle_metadata("ssnc", "pend", b"")
    srv.handle_metadata("core", "minm", "晴天".encode())
    srv.handle_metadata("core", "asal", "叶惠美".encode())
    srv.handle_metadata("ssnc", "pbeg", b"")
    with srv._lock:
        srv._end_session("测试")
    assert not getattr(srv, "now_album", ""), "会话结束了专辑名还留着"
    srv.handle_metadata("core", "minm", "某个视频标题【测试】".encode())
    assert srv.source_label().startswith("看视频"), srv.source_label()


def test_spawn_safe_kills_process_when_thread_fails():
    from miair.airplay import shairport as sp
    srv = sp.ShairportAirPlayServer("127.0.0.1", "T")
    killed = []

    class P:
        def poll(self):
            return None

        def kill(self):
            killed.append(1)

        def wait(self, timeout=None):
            return 0

    def spawn():
        srv._proc = P()
        raise RuntimeError("can't start new thread")
    srv._spawn = spawn
    srv._spawn_safe()
    assert srv._proc is None and killed == [1], "读线程起不来时 shairport 没被杀掉"


def test_same_name_speakers_get_own_id_and_files():
    from miair.airplay import shairport as sp
    a = sp.ShairportAirPlayServer("127.0.0.1", "小米AI音箱", key="111")
    b = sp.ShairportAirPlayServer("127.0.0.1", "小米AI音箱", key="222", id_seed="小米AI音箱#222")
    assert a._meta_pipe != b._meta_pipe, "同名音箱共用一个元数据管道"
    assert a.device_id != b.device_id, "同名音箱广播同一个设备号"
    assert a.device_id == sp.device_id_for("小米AI音箱"), "第一台的设备号变了（手机上会当成新设备）"


# ---------------------------------------------------------------- AirPlay 1

def test_jitter_gap_longer_than_buffer_skips_ahead():
    """断档比缓冲还长（Wi-Fi 断 4 秒多、序号跳了）：以前一直卡着没声音"""
    from test_rtp_reorder import Env
    from miair.airplay.rtp import RtpReorderer
    e = Env()
    for s in range(5):
        e.feed(s)
    for s in range(700, 760):
        e.feed(s)
    for _ in range(4):
        e.tick(RtpReorderer.GIVE_UP_TIME + 0.1)
    assert 700 in e.seqs() and e.seqs()[-1] == 759, f"大断档后没接着放: {e.seqs()[-5:]}"


def test_sdp_zero_sample_rate_ignored():
    from miair.airplay.server import AirPlayServer
    s = AirPlayServer.__new__(AirPlayServer)
    s._init_decoder = lambda: None
    s._client_name = ""
    sdp = ("v=0\r\na=rtpmap:96 AppleLossless\r\n"
           "a=fmtp:96 352 0 16 40 10 14 2 255 0 0 0\r\n")
    try:
        s._handle_announce(None, {}, sdp.encode(), "1")
    except Exception:
        pass
    assert s._sample_rate == 44100, f"采样率 0 被用上了: {s._sample_rate}"


# ---------------------------------------------------------------- 网页

def _app_js():
    with open(os.path.join(HERE, "..", "miair", "web", "static", "app.js"), encoding="utf-8") as f:
        return f.read()


def _func(src, name):
    i = src.index(f"function {name}(")
    depth, j = 0, src.index("{", i)
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise ValueError(name)


def test_markdown_link_with_underscores_kept():
    node = shutil.which("node")
    if not node:
        print("（没有 node，跳过）")
        return
    src = _app_js()
    js = (_func(src, "escapeHtml") + "\n" + _func(src, "inlineMd") +
          "\nprocess.stdout.write(inlineMd('看 [说明](https://example.com/my_repo/a_b.md) 和 [二](https://example.com/x_y) _强调_'));")
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30).stdout
    assert 'href="https://example.com/my_repo/a_b.md"' in out, out
    assert 'href="https://example.com/x_y"' in out and 'target="_blank"' in out, out
    assert "<em>强调</em>" in out, out


def test_restore_experimental_refreshes_dependent_rows():
    body = _func(_app_js(), "restoreExperimental")
    for f in ("toggleBarkRows()", "toggleDefaultVolume()", "updateFoldHints()"):
        assert f in body, f"恢复未保存的设置后没重算 {f}"


def test_renderers_cleared_when_services_stopped():
    src = _app_js()
    assert re.search(r"if \(data\.dlna_running\) fetchRenderers\(\);\s*else renderRenderers\(\[\]\)", src), \
        "服务停了还留着“正在播放”"


# ---------------------------------------------------------------- 第 5 轮复查补的

def test_account_login_failure_does_not_auto_restart():
    """账号密码登录只回了 False（原因被 miservice 吞了，多半密码错）：重启没用，不能每 15 分钟重启再登"""
    assert auth.should_restart_after_login_failure("", auth._ACCOUNT_LOGIN_FAILED, 10_000) is False
    assert auth.should_restart_after_login_failure("", "网络不通", 10_000) is True


def test_concurrent_401_relogin_exchanges_once():
    """凭证过期时几个请求同时 401：只换一次凭证，不算成好几次失败"""
    calls = []

    async def fake(session, uid, ptk, dev_id, sid="micoapi"):
        calls.append(1)
        await asyncio.sleep(0.05)
        return {"userId": uid, "passToken": ptk, "deviceId": dev_id, sid: ("s", "new")}
    old = auth._exchange_pass_token
    auth._exchange_pass_token = fake
    try:
        acct = auth._PassTokenAccount(None, "", "", token_store=None)
        acct.set_pass_token("1", "ptk")
        acct.token = None

        async def run():
            return await asyncio.gather(*(acct.login("micoapi") for _ in range(3)))
        res = asyncio.run(run())
        assert res == [True, True, True] and calls == [1], (res, calls)
    finally:
        auth._exchange_pass_token = old


def test_stale_account_failure_not_counted():
    """新登录已经换了账号对象：旧对象上在路上的请求失败，不能把刚登录好的标成没登录"""
    class C:
        conf_path = tempfile.mkdtemp()
    g = auth.AuthManager(C())
    g._logged_in = True
    old_acct = auth._PassTokenAccount(None, "", "", token_store=None)
    old_acct.gate = g
    g.account = auth._PassTokenAccount(None, "", "", token_store=None)
    old_acct._note(False)
    assert g._logged_in is True and g._login_fail_n == 0


def test_next_track_superseded_without_state_change_not_stuck_transitioning():
    """下一首等小米云时手机按了快进、快进拿不到地址直接返回（没改状态）：不能一直卡在“切换中”"""
    rmod, Cfg, _setup = _dlna()

    async def run():
        srv, r, sp = _setup()
        await r.set_av_transport_uri("http://192.0.2.1/a.mp3", "")
        await r.set_next_av_transport_uri("http://192.0.2.1/b.mp3", "")
        r.transport_state = rmod.TRANSPORT_STATE_PLAYING

        async def play_url(url):
            r._op_seq += 1          # 快进进来加了序号，拿不到地址就返回了
            return True
        sp.play_url = play_url
        await r.next_track(already_stopped=True)
        st = r.transport_state
        r.close()
        await srv.stop()
        return st
    st = asyncio.run(run())
    assert st != rmod.TRANSPORT_STATE_TRANSITIONING, "卡在切换中"
