"""网页省性能的几处（12-28 扫代码）：

- 网页在后台（切到别的标签、手机锁屏）时不再每 5 秒拉一次设置；回到前台马上刷一次
- 监控收着时每分钟只拉摘要（brief=1），不带几千个点和事件列表；展开才拉全的
- 找离某个时刻最近的点用二分（鼠标每动一下、每条卡顿都要找）
"""
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from miair import monitor as mon  # noqa: E402

BASE = os.path.join(os.path.dirname(__file__), "..", "miair", "web", "static")


def _node(harness, *args, stdin=""):
    node = shutil.which("node")
    if not node:
        print("（没有 node，跳过）")
        return None
    with tempfile.TemporaryDirectory() as d:
        h = os.path.join(d, "h.js")
        with open(h, "w", encoding="utf-8") as f:
            f.write(harness)
        r = subprocess.run([node, h, *args], input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-1500:]
    return json.loads(r.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------- 后台：摘要

def test_report_brief_has_no_samples_or_events():
    m = mon.Monitor(tempfile.mkdtemp())
    now = time.time()
    m.samples = [[now - 600 + i * 60, 30.0 + i, 45.0, 80.0, 0, 27, 1.0, 10.0, None] for i in range(10)]
    m.events = [[now - 100, "stutter", "卡了"], [now - 50, "crash", "退出"]]
    full = m.report(24, 80)
    brief = m.report(24, 80, brief=True)
    assert brief["brief"] is True and full["brief"] is False
    assert brief["samples"] == [] and brief["events"] == []
    assert len(full["samples"]) == 10 and len(full["events"]) == 2
    for k in ("counts", "current", "cpu", "host_cpu", "hours", "threshold_mb"):
        assert brief[k] == full[k], k
    assert len(json.dumps(brief)) < len(json.dumps(full))


# ---------------------------------------------------------------- 网页：监控收着只拉摘要

_MON_HARNESS = r"""
const fs = require('fs');
const urls = [];
const fold = { open: false, addEventListener() {} };
global.window = globalThis;
global.document = { readyState: 'complete', hidden: false, addEventListener() {}, querySelectorAll: () => [],
  getElementById: (id) => id === 'mon-fold' ? fold : id === 'mon-section' ? null : (els[id] = els[id] || fake()) };
// 其它元素给个假的：展开后会去画图，这里只看请求的地址，画图出错被 load 自己接住
const els = {};
function fake() { return { innerHTML: '', textContent: '', title: '', hidden: false, style: {}, dataset: {},
  classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } }, querySelector: () => null,
  querySelectorAll: () => [], addEventListener() {}, setAttribute() {}, getBoundingClientRect: () => ({ width: 300, height: 100, left: 0, top: 0 }) }; }
global.localStorage = { getItem: () => null, setItem() {} };
global.fetch = async (u) => { urls.push(u); return { ok: true, json: async () => ({ brief: u.includes('brief=1'), counts: {}, current: {}, hours: 24, samples: [], events: [] }) }; };
eval(fs.readFileSync(process.argv[2], 'utf8'));
(async () => {
  await window._miairMonitor.load();
  fold.open = true;
  await window._miairMonitor.load();
  const S = JSON.parse(fs.readFileSync(0, 'utf8'));
  const near = typeof window._miairMonitor.nearest === 'function'
    ? S.queries.map((t) => { const s = window._miairMonitor.nearest(S.samples, t); return s ? s[0] : null; }) : null;
  console.log(JSON.stringify({ urls, near }));
})();
"""


def _brute(samples, t):
    best = None
    for s in samples:
        if best is None or abs(s[0] - t) < abs(best[0] - t):
            best = s
    return best[0] if best else None


def test_monitor_closed_loads_brief_and_nearest_is_right():
    rnd = random.Random(7)
    t = 1_000_000.0
    samples = []
    for _ in range(500):
        t += rnd.choice([60, 60, 60, 61, 59, 180, 600])     # 有断档（重启、关机）
        samples.append([t, 1, 2, 3, 0, 1, 0, 0, None])
    queries = [samples[0][0] - 500, samples[-1][0] + 500] + [rnd.uniform(samples[0][0], samples[-1][0]) for _ in range(300)] \
        + [s[0] for s in samples[::37]] + [(a[0] + b[0]) / 2 for a, b in zip(samples[::50], samples[1::50])]
    r = _node(_MON_HARNESS, os.path.join(BASE, "monitor.js"), stdin=json.dumps({"samples": samples, "queries": queries}))
    if r is None:
        return
    assert "brief=1" in r["urls"][0], f"收着时该只拉摘要: {r['urls']}"
    assert "brief=1" not in r["urls"][1], f"展开了要拉全的: {r['urls']}"
    assert r["near"] is not None, "没有 nearest（还是从头比到尾）"
    want = [_brute(samples, q) for q in queries]
    bad = [(q, g, w) for q, g, w in zip(queries, r["near"], want) if abs(g - q) != abs(w - q)]
    assert not bad, f"二分找的不是最近的: {bad[:5]}"


# ---------------------------------------------------------------- 网页：后台不轮询

_APP_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const els = {};
function el(id) {
  if (!els[id]) els[id] = { id, value: '', checked: false, innerHTML: '', textContent: '', hidden: false, className: '',
    style: {}, dataset: {}, classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
    querySelector(){ return null; }, querySelectorAll(){ return []; }, addEventListener(){}, setAttribute(){}, removeAttribute(){} };
  return els[id];
}
const gets = [], ticks = [], docL = {};
const doc = { hidden: false, readyState: 'complete', addEventListener(t, f){ (docL[t] = docL[t] || []).push(f); },
  getElementById: el, querySelectorAll: () => [], querySelector: () => null };
const ctx = { console, setTimeout: () => 0, setInterval: (f, ms) => { ticks.push([f, ms]); return 1; }, URL,
  fetch: async (u) => { gets.push(String(u)); return { status: 200, ok: true, json: async () => ({}) }; },
  document: doc, window: { fetch: async () => ({ status: 200, json: async () => ({}) }) }, location: { pathname: '/' } };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
(async () => {
  await vm.runInContext('init()', ctx);
  const poll = ticks.find(([f, ms]) => ms === 5000);
  const n = () => gets.filter((u) => u.includes('api/setting')).length;
  const r = { hasPoll: !!poll };
  const n0 = n();
  doc.hidden = true; poll[0](); await new Promise((res) => setImmediate(res));
  r.whileHidden = n() - n0;
  doc.hidden = false;
  const n1 = n();
  for (const f of docL.visibilitychange || []) f();
  await new Promise((res) => setImmediate(res));
  r.onVisible = n() - n1;
  const n2 = n();
  poll[0](); await new Promise((res) => setImmediate(res));
  r.whileShown = n() - n2;
  console.log(JSON.stringify(r));
})();
"""


def test_no_polling_while_page_hidden():
    r = _node(_APP_HARNESS, os.path.join(BASE, "app.js"))
    if r is None:
        return
    assert r["hasPoll"], r
    assert r["whileHidden"] == 0, f"网页在后台还在每 5 秒拉设置: {r}"
    assert r["onVisible"] >= 1, f"回到前台没马上刷新: {r}"
    assert r["whileShown"] >= 1, f"前台时照常刷新: {r}"


if __name__ == "__main__":
    ok = fail = 0
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            try:
                f(); ok += 1; print("通过", n)
            except Exception as e:      # noqa: BLE001
                fail += 1; print("FAIL", n, repr(e)[:500])
    print(f"通过 {ok}，失败 {fail}")
