"""网页秒数框：− / + 调（接着放之前等、声音提前量）。脚本部分要 node，没有就跳过。"""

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

_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const docL = {};
global.Event = class { constructor(t) { this.type = t; } };
function mkStepper(attrs) {
  const st = { cls: 'stepper' };
  const inp = Object.assign({ classList: { contains: c => c === 'stepper-input' }, events: [],
    dispatchEvent(e) { this.events.push(e.type); } }, attrs);
  const mk = (s) => ({ dataset: { step: s }, disabled: false, parentElement: st,
    closest: (sel) => sel === '.stepper-btn' ? btns[s] : null });
  const btns = { '-1': mk('-1'), '1': mk('1') };
  st.querySelector = () => inp;
  st.querySelectorAll = () => [btns['-1'], btns['1']];
  return { st, inp, minus: btns['-1'], plus: btns['1'] };
}
const steppers = [];
const ctx = { console, URL, Event, setInterval: () => 0, setTimeout: () => 0, clearTimeout(){},
  fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
  document: { addEventListener(t, f) { (docL[t] = docL[t] || []).push(f); },
    getElementById: () => ({ classList: { add(){}, remove(){}, contains(){ return false; } }, style: {}, dataset: {},
      addEventListener(){}, querySelector(){ return null; } }),
    querySelectorAll: (sel) => sel === '.stepper' ? steppers.map(s => s.st) : [], querySelector: () => null },
  location: { pathname: '/', reload() {} } };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
const click = (b) => (docL.click || []).forEach(f => f({ target: b }));
const out = {};
"""

_CASES = {
    "resume": r"""
const s = mkStepper({ value: '5', step: '1', min: '1', max: '15' }); steppers.push(s);
click(s.plus); out.afterPlus = s.inp.value; out.events = s.inp.events.join(',');
s.inp.value = '14'; click(s.plus); click(s.plus); out.atMax = s.inp.value; out.plusDisabled = s.plus.disabled;
s.inp.value = '2'; click(s.minus); click(s.minus); out.atMin = s.inp.value; out.minusDisabled = s.minus.disabled;
""",
    "offset": r"""
const s = mkStepper({ value: '0', step: '0.1', min: '-0.5', max: '0' }); steppers.push(s);
click(s.minus); out.one = s.inp.value;
for (let i = 0; i < 3; i++) click(s.minus); out.four = s.inp.value;
for (let i = 0; i < 4; i++) click(s.minus); out.floor = s.inp.value;
for (let i = 0; i < 5; i++) click(s.plus); out.back = s.inp.value;
""",
}


def _run(case):
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.TemporaryDirectory() as d:
        h = os.path.join(d, "h.js")
        open(h, "w", encoding="utf-8").write(_HARNESS + _CASES[case] + "\nconsole.log(JSON.stringify(out));")
        p = subprocess.run([node, h, APP_JS], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr[-800:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_resume_delay_plus_minus_and_limits():
    r = _run("resume")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["afterPlus"] == "6", f"点 + 没从 5 变成 6: {r['afterPlus']}"
    assert "input" in r["events"] and "change" in r["events"], "改了数没通知页面（保存按钮不会亮）"
    assert r["atMax"] == "15" and r["plusDisabled"], f"超过 15 了或 + 没变灰: {r}"
    assert r["atMin"] == "1" and r["minusDisabled"], f"低于 1 了或 − 没变灰: {r}"


def test_offset_steps_by_tenth_without_float_noise():
    r = _run("offset")
    if r is None:
        return print("（没有 node，跳过）")
    assert r["one"] == "-0.1" and r["four"] == "-0.4", f"0.1 一格加减不对: {r}"
    assert r["floor"] == "-0.5", f"低于 -0.5 了: {r}"
    assert r["back"] == "0", f"加回去应显示 0（不是 -0.0 或 1e-17 之类）: {r}"


def test_both_second_fields_have_steppers():
    html = open(INDEX, encoding="utf-8").read()
    for fid in ("input-resume-delay", "input-airplay2-offset"):
        m = re.search(r'<div class="stepper">\s*<button[^>]*data-step="-1"[^>]*>.*?</button>\s*<input[^>]*id="%s"[^>]*>\s*'
                      r'<button[^>]*data-step="1"' % fid, html, re.S)
        assert m, f"{fid} 没有做成 − 数字 + 的样子"
