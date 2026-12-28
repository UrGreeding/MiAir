"""网页第二轮：保存出错如实说、后台重启没起来要提示、不冲掉另一块没保存的改动、
改名不单独保存、不每 5 秒去小米云拉设备列表（要 node；镜像里没有就跳过）。"""

import json
import os
import shutil
import subprocess
import tempfile

APP_JS = os.path.join(os.path.dirname(__file__), "..", "miair", "web", "static", "app.js")

_BASE = r"""
const fs = require('fs'), vm = require('vm');
const els = {};
function el(id) {
  if (!els[id]) {
    let v = '';
    els[id] = { id, checked: false, innerHTML: '', textContent: '', className: '',
      style: {}, dataset: {}, classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
      querySelector(){ return null; }, querySelectorAll(){ return []; }, addEventListener(){}, setAttribute(){}, removeAttribute(){} };
    // 和浏览器一样：value 读出来永远是字符串
    Object.defineProperty(els[id], 'value', { get: () => v, set: (x) => { v = String(x); } });
  }
  return els[id];
}
const r = { statusPolls: 0, posts: 0, deviceListFetches: 0, timers: [] };
const json = (o, status = 200) => ({ status, ok: status >= 200 && status < 300, json: async () => o });
let handler = async () => json({});
const ctx = { console, URL, setInterval: (f, ms) => { r.timers.push(f); return 0; }, setTimeout: (f) => setImmediate(f),
  fetch: async (url, opt) => {
    if (String(url).includes('need_device_list=true')) r.deviceListFetches++;
    return handler(String(url), opt);
  },
  document: { addEventListener(){}, getElementById: el, querySelectorAll: () => [], querySelector: () => null },
  location: { pathname: '/', reload() {} } };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
function fillForm() {
  el('input-dlna-port').value = '8200'; el('input-web-port').value = '8300';
  el('input-resume-delay').value = '5'; el('input-default-volume').value = '38';
  el('input-airplay2-offset').value = '0'; el('input-airplay-mode').value = 'auto';
}
"""

_CASES = {
    # 服务器回 500：不能说“已保存”
    "server_error": r"""
fillForm(); vm.runInContext('loadFormData({})', ctx);
el('chk-auto-resume').checked = true;
handler = async (url, opt) => (opt && opt.method === 'POST') ? json({ error: '写不进去' }, 500) : json({});
(async () => { await vm.runInContext('saveExperimental()', ctx);
  console.log(JSON.stringify({ tip: el('tip-experimental').textContent })); })();
""",
    # 后台重启做完但服务没起来：要说没起来
    "restart_failed": r"""
fillForm(); vm.runInContext('loadFormData({})', ctx);
el('input-airplay-mode').value = 'ap2';
handler = async (url, opt) => {
  if (url === './api/status') { r.statusPolls++; return json({ restarting: r.statusPolls < 2, restart_error: '小米账号登录失败' }); }
  if (opt && opt.method === 'POST') return json({ ok: true, restart: 'services' });
  return json({ airplay_mode: 'ap2' });
};
(async () => { await vm.runInContext('saveExperimental()', ctx);
  console.log(JSON.stringify({ tip: el('tip-experimental').textContent })); })();
""",
    # 保存音箱后读回设置：另一块（实验设置）没保存的改动不能被冲掉
    "keep_other_section": r"""
fillForm(); vm.runInContext('loadFormData({ dlna_port: 8200 })', ctx);
el('input-dlna-port').value = '8211';          // 改了还没保存
handler = async (url, opt) => {
  if (opt && opt.method === 'POST') return json({ ok: true, restart: false });
  return json({ dlna_port: 8200 });
};
(async () => {
  await vm.runInContext('(async () => afterSave(await fetch("./api/setting", {method:"POST"}), document.getElementById("btn-save"), document.getElementById("tip-save"), "保存音箱"))()', ctx);
  console.log(JSON.stringify({ port: el('input-dlna-port').value }));
})();
""",
    # 打开页面后，没有音箱可显示时，不能每 5 秒都去小米云拉设备列表
    "device_list_polling": r"""
handler = async () => json({ has_account: true, renderers_count: 0, device_list: [] });
(async () => {
  await vm.runInContext('init()', ctx);
  const before = r.deviceListFetches;
  for (let i = 0; i < 6; i++) { for (const f of r.timers) f(); await new Promise(res => setImmediate(res)); }
  console.log(JSON.stringify({ initial: before, after30s: r.deviceListFetches - before }));
})();
""",
    # 保存音箱后：要按存好的设置重画列表、更新改动基准（不然按钮一直深蓝、提示不消失）
    "selection_saved_rebaseline": r"""
vm.runInContext("renderDeviceList([{miotDID: '1', hardware: 'LX05', name: 'a'}], '1')", ctx);
const dirtyBefore = vm.runInContext('selectionDirty()', ctx);   // 页面上取消了勾选（查不到选中项）
handler = async (url, opt) => {
  if (opt && opt.method === 'POST') return json({ ok: true, restart: false });
  return json({ mi_did: '', device_list: [{ miotDID: '1', hardware: 'LX05', name: 'a' }] });
};
(async () => {
  await vm.runInContext('(async () => afterSave(await fetch("./api/setting", {method:"POST"}), document.getElementById("btn-save"), document.getElementById("tip-save"), "保存音箱"))()', ctx);
  console.log(JSON.stringify({ dirtyBefore, dirtyAfter: vm.runInContext('selectionDirty()', ctx) }));
})();
""",
    # 保存音箱后读回设置失败（网络抖了）：改动基准不能一直空着，不然之后怎么改按钮都不亮
    "selection_saved_refresh_failed": r"""
vm.runInContext("renderDeviceList([{miotDID: '1', hardware: 'LX05', name: 'a'}], '1')", ctx);
handler = async (url, opt) => {
  if (opt && opt.method === 'POST') return json({ ok: true, restart: false });
  throw new Error('网络断了');
};
(async () => {
  await vm.runInContext('(async () => afterSave(await fetch("./api/setting", {method:"POST"}), document.getElementById("btn-save"), document.getElementById("tip-save"), "保存音箱"))()', ctx);
  const dirtySaved = vm.runInContext('selectionDirty()', ctx);
  // 之后又勾上了一台
  ctx.document.querySelectorAll = (sel) => sel === '.device-item.selected' ? [{ dataset: { did: '1' } }] : [];
  console.log(JSON.stringify({ dirtySaved, dirtyAfterChange: vm.runInContext('selectionDirty()', ctx) }));
})();
""",
    # 上一条提示的“5 秒后收起”定时器，不能把后来那条一直要显示的提示收掉
    "tip_timer": r"""
const pending = []; let nextId = 1;
ctx.setTimeout = (f, ms) => { const id = nextId++; pending.push({ id, f }); return id; };
ctx.clearTimeout = (id) => { const i = pending.findIndex(p => p.id === id); if (i >= 0) pending.splice(i, 1); };
const tip = el('tip-x'); let removed = 0;
tip.classList = { add(){}, remove(){ removed++; }, toggle(){}, contains(){ return false; } };
vm.runInContext("showTip(document.getElementById('tip-x'), '没有变更', 'info', 5000)", ctx);
vm.runInContext("showTip(document.getElementById('tip-x'), '正在后台重启服务…', 'info', 0)", ctx);
for (const p of pending.splice(0)) p.f();      // 5 秒到了
console.log(JSON.stringify({ removed, text: tip.textContent }));
""",
}


def _run(case):
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.TemporaryDirectory() as d:
        h = os.path.join(d, "h.js")
        open(h, "w", encoding="utf-8").write(_BASE + _CASES[case])
        p = subprocess.run([node, h, APP_JS], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr[-800:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_server_error_not_shown_as_saved():
    r = _run("server_error")
    if r is None:
        return print("（没有 node，跳过）")
    assert "已保存" not in r["tip"] and r["tip"], f"服务器出错还说已保存: {r['tip']!r}"


def test_failed_background_restart_is_reported():
    r = _run("restart_failed")
    if r is None:
        return print("（没有 node，跳过）")
    assert "没起来" in r["tip"] and "登录失败" in r["tip"], f"重启没起来却没说: {r['tip']!r}"


def test_reload_keeps_unsaved_other_section():
    r = _run("keep_other_section")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["port"] == "8211", f"保存音箱后，实验设置里没保存的改动被冲掉了: {r}"


def test_device_list_not_polled_every_5s():
    r = _run("device_list_polling")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["initial"] >= 1
    assert r["after30s"] == 0, f"30 秒里又去小米云拉了 {r['after30s']} 次设备列表"


def test_rename_not_saved_on_blur():
    """改名框失焦就单独保存：之后保存一个无关的设置会意外重启服务；名字要跟“保存音箱”一起存"""
    src = open(APP_JS, encoding="utf-8").read()
    assert 'onblur="renameDevice' not in src


def test_selection_rebaselined_after_save():
    r = _run("selection_saved_rebaseline")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["dirtyBefore"] is True
    assert r["dirtyAfter"] is False, "保存音箱后还算“有改动”，按钮一直深蓝"


def test_selection_baseline_kept_when_refresh_fails():
    r = _run("selection_saved_refresh_failed")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["dirtySaved"] is False
    assert r["dirtyAfterChange"] is True, "保存后读回失败，之后再改也不算改动"


def test_old_tip_timer_does_not_hide_new_tip():
    r = _run("tip_timer")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["removed"] == 0, "上一条提示的定时器把“正在后台重启服务…”提前收掉了"
