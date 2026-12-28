"""用最坏数据（break-ui）查网页后修的几处：

- 音箱名字平时显示成能换行的文字，点一下才变输入框（以前长名字在输入框里后半截被切掉，看不出没显示完）
- 型号代码空着时不在后面挂个孤零零的「·」
- 状态栏后台没给音箱数时不显示「undefined 台」
- 监控标签下的小字（容器 2222M）不截数字；手机上事件说明挪到第二行
- 音箱名字前后端都限 20 个字 / 63 字节（AirPlay 用 mDNS 广播名字，一段最多 63 字节）
"""
import asyncio
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile

STATIC = pathlib.Path(__file__).resolve().parent.parent / "miair" / "web" / "static"
APP_JS = str(STATIC / "app.js")
CSS = (STATIC / "app.css").read_text(encoding="utf-8")

_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const els = {};
function el(id) {
  if (!els[id]) els[id] = { id, value: '', checked: false, innerHTML: '', textContent: '', hidden: false, className: '',
    style: {}, dataset: {}, classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
    querySelector(){ return null; }, querySelectorAll(){ return []; }, addEventListener(){} };
  return els[id];
}
const ctx = { console, setTimeout: () => 0, setInterval: () => 0, URL,
  fetch: async () => ({ status: 200, ok: true, json: async () => ({}) }),
  document: { addEventListener(){}, getElementById: el, querySelectorAll: () => [], querySelector: () => null },
  window: { fetch: async () => ({ status: 200, json: async () => ({}) }) }, location: { pathname: '/' } };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
const r = {};
ctx.__devs = [{ miotDID: '1', name: '小爱音箱Play（客厅北侧靠窗那个，别挪）', hardware: 'LX05' },
              { miotDID: '5', name: 'kitchen-speaker', hardware: '' }];
vm.runInContext('renderDeviceList(__devs, "1")', ctx);
r.devices = el('device-list').innerHTML;
vm.runInContext('updateStatusBar({ dlna_running: true })', ctx);
r.statusNoCount = el('status-text').textContent;
vm.runInContext('updateStatusBar({ dlna_running: true, renderers_count: 2 })', ctx);
r.statusCount = el('status-text').textContent;
// 点名字 → 变输入框；回车 / 点别处 → 变回文字；Esc、清空 → 不改
function fakePair(name) {
  const h = {};
  const inp = { value: name, hidden: true, focused: 0, selected: 0,
    focus(){ this.focused++; }, select(){ this.selected++; }, blur(){ h.blur && h.blur(); },
    addEventListener(t, f){ h[t] = f; }, removeEventListener(t, f){ if (h[t] === f) delete h[t]; } };
  const btn = { hidden: false, textContent: name, attrs: {}, nextElementSibling: inp, focus(){},
    setAttribute(k, v){ this.attrs[k] = v; } };
  return { btn, inp, h };
}
if (vm.runInContext('typeof editDeviceName', ctx) === 'function') {
ctx.refreshSaveButtons = () => {};
let p = fakePair('客厅'); ctx.__b = p.btn;
vm.runInContext('editDeviceName(__b)', ctx);
r.editing = { inputShown: !p.inp.hidden, btnHidden: p.btn.hidden, focused: p.inp.focused, selected: p.inp.selected };
p.inp.value = '  书房音箱 '; p.h.keydown({ key: 'Enter', preventDefault(){}, stopPropagation(){} });
r.afterEnter = { text: p.btn.textContent, value: p.inp.value, inputHidden: p.inp.hidden, btnShown: !p.btn.hidden, label: p.btn.attrs['aria-label'] };
p = fakePair('客厅'); ctx.__b = p.btn;
vm.runInContext('editDeviceName(__b)', ctx);
p.inp.value = '乱改'; p.h.keydown({ key: 'Escape', preventDefault(){}, stopPropagation(){} });
r.afterEsc = { text: p.btn.textContent, value: p.inp.value, inputHidden: p.inp.hidden };
p = fakePair('客厅'); ctx.__b = p.btn;
vm.runInContext('editDeviceName(__b)', ctx);
p.inp.value = '   '; p.h.blur();
r.afterEmpty = { text: p.btn.textContent, value: p.inp.value };
}
console.log(JSON.stringify(r));
"""


def _run_node():
    node = shutil.which("node")
    if not node:
        print("（没有 node，跳过）")
        return None
    with tempfile.TemporaryDirectory() as d:
        h = os.path.join(d, "h.js")
        with open(h, "w", encoding="utf-8") as f:
            f.write(_HARNESS)
        p = subprocess.run([node, h, APP_JS], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr[-1500:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_device_name_is_text_until_clicked():
    """名字是一个能换行的按钮（读屏也能点），输入框默认藏着、限 20 字。"""
    r = _run_node()
    if r is None:
        return
    html = r["devices"]
    assert re.search(r'<button type="button" class="device-name"[^>]*>小爱音箱Play（客厅北侧靠窗那个，别挪）</button>', html), html[:600]
    inp = re.search(r'<input type="text" class="device-name-input"[^>]*>', html)
    assert inp and " hidden" in inp.group(0) and 'maxlength="20"' in inp.group(0), inp and inp.group(0)
    css = CSS[CSS.index(".device-name {"):]
    css = css[:css.index("}")]
    assert "overflow-wrap: anywhere" in css, "长名字要能换行"
    assert re.search(r"\.device-name\[hidden\]\s*\{\s*display:\s*none", CSS), "display:block 会盖掉 hidden"


def test_device_name_edit_flow():
    """点一下变输入框并选中；回车保存（去掉首尾空格）；Esc 放弃；清空当没改。"""
    r = _run_node()
    if r is None:
        return
    assert "editing" in r, "没有 editDeviceName：名字还是一直是输入框"
    assert r["editing"] == {"inputShown": True, "btnHidden": True, "focused": 1, "selected": 1}, r["editing"]
    assert r["afterEnter"] == {"text": "书房音箱", "value": "书房音箱", "inputHidden": True, "btnShown": True,
                               "label": "改名：书房音箱"}, r["afterEnter"]
    assert r["afterEsc"] == {"text": "客厅", "value": "客厅", "inputHidden": True}, r["afterEsc"]
    assert r["afterEmpty"] == {"text": "客厅", "value": "客厅"}, r["afterEmpty"]


def test_no_dangling_dot_and_no_undefined():
    r = _run_node()
    if r is None:
        return
    html = r["devices"]
    assert "小爱音箱Play (2019款) · LX05" in html, "有型号代码时照旧写"
    assert not re.search(r"· </span>|·\s*</span>", html), "型号代码空着还挂了个「·」"
    assert r["statusNoCount"] == "运行中", r["statusNoCount"]
    assert r["statusCount"] == "运行中 · 2 台音箱可以投送", r["statusCount"]


def test_monitor_numbers_not_cut_and_phone_event_two_lines():
    rule = re.search(r"\.mon-tab \.s \{([^}]*)\}", CSS).group(1)
    assert "ellipsis" not in rule and "nowrap" not in rule, f"标签小字会把数字截掉: {rule}"
    phone = CSS[CSS.index(".mon-events .ev-full { margin-left: 0; }") - 40:]
    phone = phone[:phone.index("\n}") + 2]
    assert "@media (max-width: 480px)" in phone and "flex-wrap: wrap" in phone, phone
    assert re.search(r"\.mon-events \.ev \.ev-line \.dt \{ flex-basis: 100%; \}", phone), \
        "手机上说明要单独一行（选择器要比后面的 flex: 1 1 auto 更具体才盖得住）"


# ---------------------------------------------------------------- 后台：名字长度

async def _serve_web(conf_dir):
    from aiohttp import web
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
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}", config


def test_speaker_name_length_checked_on_save_and_rename():
    """太长、全是空格：400 + 中文错误，什么都不存；20 个字刚好能存，首尾空格去掉。"""
    import aiohttp
    from miair.web import api

    long_cn = "客" * 21
    emoji = "🎵" * 16          # 16 个字，但 64 字节
    ok20 = "小爱音箱Play客厅北侧靠窗那个别挪呀呀"   # 正好 20 个字、52 字节
    assert len(ok20) == 20 and len(ok20.encode()) <= 63

    async def run(d):
        old = api._restart_process
        api._restart_process = lambda: None
        runner, base, config = await _serve_web(d)
        try:
            async with aiohttp.ClientSession() as s:
                for bad in (long_cn, emoji, "   "):
                    body = {"dlna_port": 8210, "mi_did": "1", "speakers": {"1": {"dlna_name": bad}}}
                    async with s.post(base + "/api/setting", json=body) as r:
                        txt = await r.text()
                        assert r.status == 400, f"{bad!r} 应该被拒: {r.status} {txt[:200]}"
                        assert "音箱名字" in json.loads(txt)["error"], txt
                    assert config.dlna_port == 8200, "名字不合法时别的项也不能存"
                    assert not os.path.exists(os.path.join(d, "config.json")), f"{bad!r} 不合法还存盘了"
                    async with s.post(base + "/api/speakers/1/rename", json={"dlna_name": bad}) as r:
                        assert r.status == 400, f"改名接口 {bad!r} 应该被拒: {r.status}"
                async with s.post(base + "/api/setting", json={"mi_did": "1", "speakers": {"1": {"dlna_name": "  " + ok20 + " "}}}) as r:
                    assert r.status == 200, await r.text()
                assert config.get_speaker("1").dlna_name == ok20
                async with s.post(base + "/api/speakers/1/rename", json={"dlna_name": " 书房 "}) as r:
                    assert r.status == 200, await r.text()
                assert config.get_speaker("1").dlna_name == "书房"
        finally:
            api._restart_process = old
            await runner.cleanup()

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))


if __name__ == "__main__":
    ok = fail = 0
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            try:
                f(); ok += 1; print("通过", n)
            except Exception as e:      # noqa: BLE001
                fail += 1; print("FAIL", n, repr(e)[:400])
    print(f"通过 {ok}，失败 {fail}")
