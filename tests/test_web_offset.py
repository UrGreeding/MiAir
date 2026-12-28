"""「声音提前」网页上显示正数（提前几秒），存的还是负数（shairport 要往前挪）。
用户 2026-12-28：负号看着别扭，去掉，用说明讲清楚。"""
import json
import os
import shutil
import subprocess
import tempfile

ROOT = os.path.join(os.path.dirname(__file__), "..")
APP_JS = os.path.join(ROOT, "miair", "web", "static", "app.js")
INDEX = os.path.join(ROOT, "miair", "web", "static", "index.html")

_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const els = {};
function el(id) {
  if (!els[id]) els[id] = { id, value: '', checked: false, innerHTML: '', textContent: '', className: '',
    style: {}, dataset: {}, classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
    querySelector(){ return null; }, querySelectorAll(){ return []; }, addEventListener(){}, setAttribute(){}, removeAttribute(){} };
  return els[id];
}
const ctx = { console, URL, setInterval: () => 0, setTimeout: () => 0, fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
  document: { addEventListener(){}, getElementById: el, querySelectorAll: () => [], querySelector: () => null },
  location: { pathname: '/' } };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
const out = {};
vm.runInContext("loadFormData({ airplay2_latency_offset: -0.3, airplay_mode: 'ap2' })", ctx);
out.shown = el('input-airplay2-offset').value;
out.saved = vm.runInContext('experimentalValues().airplay2_latency_offset', ctx);
vm.runInContext("loadFormData({ airplay2_latency_offset: 0 })", ctx);
out.zero = el('input-airplay2-offset').value;
el('input-airplay2-offset').value = '0.5';
out.saved5 = vm.runInContext('experimentalValues().airplay2_latency_offset', ctx);
console.log(JSON.stringify(out));
"""


def test_offset_shown_positive_saved_negative():
    node = shutil.which("node")
    if not node:
        return print("（没有 node，跳过）")
    with tempfile.TemporaryDirectory() as d:
        h = os.path.join(d, "h.js")
        open(h, "w", encoding="utf-8").write(_HARNESS)
        p = subprocess.run([node, h, APP_JS], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr[-800:]
    r = json.loads(p.stdout.strip().splitlines()[-1])
    assert r["shown"] == "0.3", f"存的 -0.3 应显示成 0.3: {r}"
    assert r["saved"] == -0.3 and r["saved5"] == -0.5, f"存的时候要换回负数: {r}"
    assert r["zero"] == "0", f"0 应显示 0（不是 -0）: {r}"


def test_offset_field_has_no_minus_range():
    html = open(INDEX, encoding="utf-8").read()
    assert 'id="input-airplay2-offset" step="0.1" min="0" max="0.5"' in html, "范围应是 0～0.5"
    assert "-0.5" not in html, "页面上不该再出现负号"


if __name__ == "__main__":
    test_offset_shown_positive_saved_negative()
    test_offset_field_has_no_minus_range()
    print("通过")
