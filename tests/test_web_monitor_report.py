"""运行监控：电脑上是顶部按钮 + 弹窗；最上面有一条条人话结论（诊断）"""
import json
import os
import shutil
import subprocess
import time

BASE = os.path.join(os.path.dirname(__file__), '..', 'miair', 'web', 'static')

# 用 node 跑 monitor.js 里的 diagnose（页面元素都不存在，只拿这个函数）
HARNESS = r"""
const fs = require('fs');
global.window = globalThis;
global.document = { readyState: 'complete', getElementById: () => null, addEventListener() {}, querySelectorAll: () => [] };
global.localStorage = { getItem: () => null, setItem() {} };
eval(fs.readFileSync(process.argv[2], 'utf8'));
const d = JSON.parse(fs.readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify(window._miairMonitor.diagnose(d)));
"""


def _diag(d):
    node = shutil.which("node")
    if not node:
        print("（没有 node，跳过）")
        return None
    h = os.path.join(os.path.dirname(__file__), '_mon_harness.js')
    with open(h, 'w', encoding='utf-8') as f:
        f.write(HARNESS)
    try:
        r = subprocess.run([node, h, os.path.join(BASE, 'monitor.js')], input=json.dumps(d),
                           capture_output=True, text=True, encoding='utf-8', timeout=30)
    finally:
        os.remove(h)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _data(samples=None, events=None, counts=None, **kw):
    now = time.time()
    S = samples if samples is not None else [[now - 600 + i * 60, 30.0, 45.0, 80.0, 0, 27, 1.0, 10.0, None] for i in range(10)]
    d = {"now": now, "hours": 24, "sample_sec": 60, "threshold_mb": 80, "limit_mb": 256, "ncpu": 4,
         "current": {"shairport_mb": 30.0, "container_mb": 80.0, "miair_mb": 45.0}, "grow_mb_per_hour": None,
         "play_minutes": 0, "cpu": {"avg": 1.0, "max": 2.0}, "host_cpu": {"avg": 10.0, "max": 20.0}, "backlog": None,
         "counts": counts or {}, "labels": {}, "samples": S, "events": events or []}
    d.update(kw)
    return d


def test_all_quiet_is_ok():
    items = _diag(_data())
    if items is None:
        return
    assert items and all(x["lv"] == "ok" for x in items), items
    assert any(x["title"] == "内存正常" for x in items)


def test_crash_oom_and_login_are_problems_first():
    now = time.time()
    ev = [[now - 300, "oom", "容器内存满，被系统杀了 1 个进程"], [now - 200, "login_fail", "小米账号登录失败"]]
    items = _diag(_data(events=ev, counts={"oom": 1, "login_fail": 1}))
    if items is None:
        return
    assert items[0]["lv"] == "bad" and items[1]["lv"] == "bad", items
    assert "内存上限" in items[0]["text"] and items[0]["go"] == "ev:oom"
    assert "扫码" in items[1]["text"]


def test_stutter_blames_busy_machine():
    """卡顿那一分钟整台机器 CPU 很高：结论要说是机器太忙，不是 Wi-Fi"""
    now = time.time()
    S = [[now - 600 + i * 60, 30.0, 45.0, 80.0, 2, 27, 1.0, 85.0 if i == 5 else 10.0, 0.3] for i in range(10)]
    ev = [[now - 600 + 5 * 60 + 5, "stutter", "音箱卡了一下"]]
    items = _diag(_data(samples=S, events=ev, counts={"stutter": 1}, backlog={"avg": 0.3, "max": 0.3}))
    if items is None:
        return
    st = [x for x in items if x["title"].startswith("卡顿")]
    assert st and "机器很忙" in st[0]["text"], items
    # 机器不忙、积压也不多：说 Wi-Fi
    S2 = [[s[0], *s[1:7], 10.0, 0.3] for s in S]
    st2 = [x for x in _diag(_data(samples=S2, events=ev, counts={"stutter": 1})) if x["title"].startswith("卡顿")]
    assert "Wi-Fi" in st2[0]["text"], st2


def test_memory_near_limit_warns():
    now = time.time()
    S = [[now - 600 + i * 60, 30.0, 45.0, 230.0, 0, 27, 1.0, 10.0, None] for i in range(10)]
    items = _diag(_data(samples=S))
    if items is None:
        return
    m = [x for x in items if x["go"] == "mem"][0]
    assert m["lv"] == "warn" and "快满了" in m["text"], m


def test_desktop_button_and_modal():
    html = open(os.path.join(BASE, 'index.html'), encoding='utf-8').read()
    js = open(os.path.join(BASE, 'monitor.js'), encoding='utf-8').read()
    app = open(os.path.join(BASE, 'app.js'), encoding='utf-8').read()
    css = open(os.path.join(BASE, 'app.css'), encoding='utf-8').read()
    assert 'id="btn-monitor"' in html and 'id="modal-monitor"' in html and 'id="mon-report"' in html
    assert 'id="mon-content"' in html and 'id="mon-modal-body"' in html and 'id="mon-fold-body"' in html
    assert "matchMedia('(min-width: 880px)')" in js, '电脑 / 手机没按宽度分开'
    assert "'modal-monitor'" in app, '监控弹窗点黑底、按 Esc 关不掉'
    assert '#mon-section { display: none; }' in css and '.mon-btn { display: inline-flex; }' in css
    assert "#mon-section .mon-pane" not in js, '内容搬进弹窗后找不到图'
    assert 'onclick="openMonitorModal' not in html and "$('btn-monitor').addEventListener('click'" in js, \
        '页面 onclick 只能用 app.js 里的函数（test_web_index 盯着），监控按钮在 monitor.js 里绑'
