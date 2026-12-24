"""网页首页：CSS / JS 拆成单独文件后，首页里的地址带内容版本号（改了就换，浏览器不会用旧缓存），
而且引用的文件都拿得到；不依赖国内经常打不开的外部字体（会卡住页面）。"""

import asyncio
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402


async def _serve(conf_dir):
    from miair.config import Config
    from miair.web import api

    class App:
        dlna_running = False
        renderers = {}

    config = Config(conf_path=conf_dir, cookie="")
    runner = web.AppRunner(api.create_web_app(config, App()))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


def test_index_assets_versioned_and_served():
    async def go(conf_dir):
        runner, base = await _serve(conf_dir)
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(base + "/") as r:
                    assert r.status == 200
                    assert "no-cache" in r.headers.get("Cache-Control", "")
                    html = await r.text()
                assert "__ASSET_VER__" not in html
                assert "fonts.googleapis.com" not in html and "fonts.gstatic.com" not in html
                refs = re.findall(r'(?:href|src)="(/static/app\.(?:css|js)\?v=([0-9a-f]{8,}))"', html)
                assert {u.split("?")[0] for u, _ in refs} == {"/static/app.css", "/static/app.js"}, refs
                assert len({v for _, v in refs}) == 1
                for url, _ in refs:
                    async with http.get(base + url) as r:
                        assert r.status == 200, url
                        body = await r.text()
                        assert len(body) > 1000, url
                async with http.get(base + "/static/app.js") as r:
                    js = await r.text()
                # 页面里 onclick 用到的函数都在 app.js 里定义
                for fn in set(re.findall(r'on(?:click|change|input)="(\w+)\(', html)):
                    assert re.search(r"(function\s+%s\b|\b%s\s*=)" % (fn, fn), js), f"app.js 里没有 {fn}"
        finally:
            await runner.cleanup()

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(go(d))


def test_every_element_the_script_uses_exists():
    """页面重画后，脚本里 getElementById 找的元素都还在（少一个，那块功能就静悄悄地坏了）"""
    static = os.path.join(os.path.dirname(__file__), "..", "miair", "web", "static")
    html = open(os.path.join(static, "index.html"), encoding="utf-8").read()
    js = open(os.path.join(static, "app.js"), encoding="utf-8").read()
    ids = set(re.findall(r"""getElementById\(['"]([\w-]+)['"]\)""", js))
    have = set(re.findall(r'id="([\w-]+)"', html))
    # 脚本自己生成的（弹窗里动态插的）不算
    missing = sorted(i for i in ids - have if f"id=\"{i}\"" not in js and f"id='{i}'" not in js)
    assert not missing, f"页面里找不到：{missing}"


def test_login_page_logo_open_without_login():
    """登录页要显示图标，图标不能也被挡在登录后面"""
    from miair.web.login import OPEN_PATHS, LOGIN_HTML
    assert "/static/weblogo.png" in OPEN_PATHS
    assert "weblogo.png" in LOGIN_HTML


def test_account_modal_shows_logged_in_state():
    """登录了小米账号时，账号窗口先显示「已登录」（以前一打开就是扫码框，像没登录）"""
    static = os.path.join(os.path.dirname(__file__), "..", "miair", "web", "static")
    html = open(os.path.join(static, "index.html"), encoding="utf-8").read()
    js = open(os.path.join(static, "app.js"), encoding="utf-8").read()
    assert 'id="account-state"' in html and 'id="account-form"' in html
    assert "renderAccountState(data)" in js          # 每次读设置都更新
    assert "setAccountView(false)" in js             # 打开窗口先看状态


def test_compat_switch_only_for_models_that_need_it():
    """兼容模式只在名单外的型号（或手动改过的）显示；不显示时保存传 null，按型号用默认命令"""
    static = os.path.join(os.path.dirname(__file__), "..", "miair", "web", "static")
    js = open(os.path.join(static, "app.js"), encoding="utf-8").read()
    assert "function compatInfo(dev)" in js
    assert "show: !known || on !== def" in js
    assert "${compat.show ?" in js                         # 开关按型号决定显不显示
    assert "compatibilityCheckbox.checked : null" in js    # 以前没开关时传 false，会把名单外型号改坏
    assert "compatibilityCheckbox.checked : false" not in js


def test_save_buttons_light_until_changed():
    """两个保存按钮没改动时浅蓝、点不了，改了才变深蓝；正在保存时保持深蓝"""
    static = os.path.join(os.path.dirname(__file__), "..", "miair", "web", "static")
    html = open(os.path.join(static, "index.html"), encoding="utf-8").read()
    js = open(os.path.join(static, "app.js"), encoding="utf-8").read()
    css = open(os.path.join(static, "app.css"), encoding="utf-8").read()
    assert 'id="btn-save" disabled' in html and 'id="btn-save-experimental" disabled' in html
    assert "function refreshSaveButtons()" in js and "btn.disabled = !dirty()" in js
    assert js.count("refreshSaveButtons();") >= 2          # 读完设置、画完音箱列表各刷新一次
    assert ".btn-primary:disabled" in css and ".btn-primary.busy:disabled" in css


def test_site_icon_reachable_without_login():
    """Sun-Panel 等导航页没登录也能拿到网站图标：登录页带 icon 链接，/favicon.ico 直接给图"""
    from miair.web import login
    assert "/favicon.ico" in login.OPEN_PATHS and "/static/weblogo.png" in login.OPEN_PATHS
    src = open(login.__file__, encoding="utf-8").read()
    assert 'rel="icon"' in src and 'add_get("/favicon.ico"' in src


def test_web_login_change_ui():
    """右上角锁形按钮打开网页登录窗口：看用户名、改用户名密码、退出登录都在里面；接口返回当前用户名"""
    static = os.path.join(os.path.dirname(__file__), "..", "miair", "web", "static")
    html = open(os.path.join(static, "index.html"), encoding="utf-8").read()
    js = open(os.path.join(static, "app.js"), encoding="utf-8").read()
    for el in ('id="btn-web-login"', 'id="modal-web-login"', 'id="input-web-current"', 'id="input-web-new2"'):
        assert el in html
    header = html[html.index('<header'):html.index('</header>')]
    assert 'id="btn-web-login"' in header and 'id="btn-logout"' not in header   # 退出挪进窗口里
    modal = html[html.index('id="modal-web-login"'):]
    assert 'id="btn-logout"' in modal and "改用户名和密码" in modal
    assert 'id="row-web-login"' not in html                                     # 左边那一组去掉了
    assert "fetch('./api/web-login'" in js and "renderWebLogin(data)" in js
    api = open(os.path.join(os.path.dirname(__file__), "..", "miair", "web", "api.py"), encoding="utf-8").read()
    assert '"login_user"' in api
