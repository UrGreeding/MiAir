"""网页弹窗：点外面黑底 / 按 Esc / 右上角 × 关闭，填了没保存先问；页面禁止缩放
（脚本部分要 node；镜像里没有就跳过）。"""

import json
import os
import re
import shutil
import subprocess
import tempfile

HERE = os.path.dirname(__file__)
STATIC = os.path.join(HERE, "..", "miair", "web", "static")
APP_JS = os.path.join(STATIC, "app.js")
INDEX = os.path.join(STATIC, "index.html")
LOGIN_PY = os.path.join(HERE, "..", "miair", "web", "login.py")

MODALS = ("modal-account", "modal-web-login", "modal-update")

_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const els = {}, docL = {};
function mkEl(id) {
  let v = '';
  const L = {};
  const active = new Set(['active']);
  const e = { id, checked: false, hidden: false, disabled: false, innerHTML: '', textContent: '', className: '',
    style: {}, dataset: {}, _L: L, removed: 0,
    classList: { add(c){ active.add(c); }, remove(c){ if (c === 'active') e.removed++; active.delete(c); },
                 toggle(){}, contains(c){ return active.has(c); } },
    querySelector(){ return null; }, querySelectorAll(){ return []; }, addEventListener(t, f){ (L[t] = L[t] || []).push(f); },
    setAttribute(){}, removeAttribute(){}, focus(){} };
  Object.defineProperty(e, 'value', { get: () => v, set: (x) => { v = String(x); } });
  return e;
}
function el(id) { return els[id] || (els[id] = mkEl(id)); }
const overlays = %MODALS%.map(id => el(id));
const ctx = { console, URL, setInterval: () => 0, setTimeout: (f) => 0, clearTimeout(){},
  confirm: () => ctx._confirm, _confirm: true,
  fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
  document: {
    addEventListener(t, f){ (docL[t] = docL[t] || []).push(f); },
    getElementById: el,
    querySelectorAll: (sel) => sel === '.modal-overlay' ? overlays
      : sel === '.modal-overlay.active' ? overlays.filter(o => o.classList.contains('active')) : [],
    querySelector: (sel) => { const m = /^#([\w-]+) \.modal-close$/.exec(sel); return m ? el(m[1] + '-x') : null; } },
  location: { pathname: '/', reload() {} } };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
const fire = (L, t, ev) => (L[t] || []).forEach(f => f(ev));
function clickOn(ov, target) { fire(ov._L, 'pointerdown', { target }); fire(ov._L, 'click', { target }); }
const out = {};
"""

_CASES = {
    "overlay": r"""
const ov = el('modal-account');
el('account-form').hidden = true;
clickOn(ov, {});                         // 点在框里
out.insideClosed = ov.removed;
clickOn(ov, ov);                         // 点黑底
out.outsideClosed = ov.removed;
const w = el('modal-web-login');
fire(w._L, 'pointerdown', { target: {} }); fire(w._L, 'click', { target: w });   // 框里按下、外面松开
out.dragClosed = w.removed;
""",
    "dirty": r"""
const w = el('modal-web-login');
vm.runInContext('_webLoginForm = true', ctx);
el('input-web-user').value = 'admin';
el('input-web-new').value = 'abc123';    // 填了新密码还没保存
ctx._confirm = false; clickOn(w, w); out.keptWhenNo = w.removed;
ctx._confirm = true;  clickOn(w, w); out.closedWhenYes = w.removed;
""",
    "escape": r"""
el('modal-account').classList.remove('active'); el('modal-account').removed = 0;
el('modal-update').classList.remove('active');  el('modal-update').removed = 0;
const w = el('modal-web-login'); w.removed = 0;
vm.runInContext('_webLoginForm = false', ctx);
fire(docL, 'keydown', { key: 'Escape' });
out.escClosed = w.removed;
""",
    "update_busy": r"""
const u = el('modal-update');
el('modal-update-x').disabled = true;    // 正在更新
clickOn(u, u); out.busyClosed = u.removed;
""",
    "zoom": r"""
let prevented = 0; const ev = (n) => ({ touches: { length: n }, preventDefault(){ prevented++; } });
fire(docL, 'gesturestart', ev(2)); fire(docL, 'gesturechange', ev(2));
fire(docL, 'touchmove', ev(2)); fire(docL, 'touchmove', ev(1));
out.prevented = prevented;
""",
}


def _run(case):
    node = shutil.which("node")
    if not node:
        return None
    src = _HARNESS.replace("%MODALS%", json.dumps(list(MODALS))) + _CASES[case] + "\nconsole.log(JSON.stringify(out));"
    with tempfile.TemporaryDirectory() as d:
        h = os.path.join(d, "h.js")
        open(h, "w", encoding="utf-8").write(src)
        p = subprocess.run([node, h, APP_JS], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr[-800:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_click_outside_closes_modal():
    r = _run("overlay")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["insideClosed"] == 0, "点在弹窗里面也把弹窗关了"
    assert r["outsideClosed"] == 1, "点弹窗外面的黑底关不掉弹窗"
    assert r["dragClosed"] == 0, "在框里按下、拖到外面松开（选字）不该关"


def test_dirty_form_asks_before_closing():
    r = _run("dirty")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["keptWhenNo"] == 0, "填了新密码没保存，点外面直接关了，没先问"
    assert r["closedWhenYes"] == 1, "问了“放弃修改？”选是，还是没关"


def test_escape_closes_modal():
    r = _run("escape")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["escClosed"] == 1, "按 Esc 关不掉弹窗"


def test_update_modal_not_closed_while_updating():
    r = _run("update_busy")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["busyClosed"] == 0, "正在更新时点外面把更新窗口关了"


def test_pinch_zoom_blocked():
    r = _run("zoom")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["prevented"] == 3, f"双指缩放没拦住（拦了 {r['prevented']} 次，应 3 次：两次捏合 + 一次双指移动）"


def test_viewport_disallows_zoom():
    for path in (INDEX, LOGIN_PY):
        m = re.search(r'name="viewport" content="([^"]*)"', open(path, encoding="utf-8").read())
        assert m, path
        c = m.group(1).replace(" ", "")
        assert "maximum-scale=1" in c and "user-scalable=no" in c, f"{os.path.basename(path)} 还能缩放: {m.group(1)}"


def test_close_button_top_right_in_every_modal():
    html = open(INDEX, encoding="utf-8").read()
    for mid in MODALS:
        i = html.index(f'id="{mid}"')
        j = html.find('class="modal-overlay', i + 1)
        block = html[i:j if j > 0 else len(html)]
        header = block[block.index('class="modal-header"'):block.index('</div>\n            </div>', block.index('class="modal-header"'))]
        assert 'class="modal-close"' in block and block.index('class="modal-close"') < block.index('class="modal-footer"'), \
            f"{mid} 右上角没有关闭按钮"
        footer = block[block.index('class="modal-footer"'):]
        assert not re.search(r'>\s*(取消|关闭|稍后更新)\s*<', footer), f"{mid} 底下还留着关闭/取消按钮"
