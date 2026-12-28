// 运行监控：读 /api/monitor 画内存、CPU、声音积压三张图（同一条时间轴）和事件列表。
// 每分钟刷新一次，页面藏起来时不刷。
(function () {
    // 采样各列，和 miair/monitor.py 的 F_* 一致
    const F = { T: 0, SP: 1, ME: 2, CG: 3, PLAY: 4, PID: 5, CPU: 6, HOST: 7, LAG: 8 };
    const KIND_COLOR = {
        crash: 'var(--mon-bad)', oom: 'var(--mon-bad)', error: 'var(--mon-bad)', cloud_fail: 'var(--mon-bad)', login_fail: 'var(--mon-bad)',
        mem_restart: 'var(--mon-info)', start: 'var(--mon-info)', nqptp: 'var(--mon-info)', mdns: 'var(--mon-warn)',
        stutter: 'var(--mon-warn)', silence: 'var(--text-muted)', catchup: 'var(--text-muted)',
        play_start: 'var(--text-muted)', play_stop: 'var(--text-muted)', now: 'var(--text-muted)',
    };
    // 内存图底部打点的种类（其余只在列表里）
    const MARK_KINDS = ['crash', 'oom', 'error', 'cloud_fail', 'login_fail', 'mem_restart', 'start', 'nqptp', 'mdns', 'stutter'];
    // 列表默认不显示的（太多太碎）；「手机没送声音」.10 上实测每首歌换歌时都有一次（3 秒），不是毛病
    const QUIET_KINDS = ['play_start', 'play_stop', 'catchup', 'silence', 'now'];
    const LIST_STEP = 20;

    // 三张图：各自的线、纵轴
    const CHARTS = [
        {
            id: 'mem', unit: 'M', minMax: (d) => d.threshold_mb * 1.25, marks: true,
            lines: [
                { idx: F.CG, color: 'var(--mon-s2)', name: '整个容器' },
                { idx: F.SP, color: 'var(--mon-s1)', name: 'shairport', breakOnPid: true },
            ],
            refs: (d) => [{ v: d.threshold_mb, name: d.threshold_mb + 'M 重启线' }],
        },
        {
            id: 'cpu', unit: '%', minMax: () => 20, cap: 100,
            lines: [
                { idx: F.HOST, color: 'var(--mon-host)', name: '整台机器' },
                { idx: F.CPU, color: 'var(--mon-s2)', name: 'miair 容器' },
            ],
            refs: () => [],
        },
        {
            id: 'lag', unit: 's', minMax: () => 2,
            lines: [{ idx: F.LAG, color: 'var(--mon-s3)', name: '积压（每分钟最多）' }],
            refs: () => [],
        },
    ];

    // 上面四个数字也是标签：点哪个下面就看哪个
    const TABS = ['mem', 'cpu', 'lag', 'ev'];
    // 算「事件」里问题的种类（自动重启内存是正常保养，单独写）
    const PROBLEM_KINDS = ['crash', 'oom', 'stutter', 'login_fail', 'cloud_fail', 'mdns', 'nqptp', 'error'];
    const CHIP_NAMES = { crash: '意外退出', oom: '被系统杀', stutter: '卡顿', login_fail: '登录失败', cloud_fail: '小米云出错', mdns: '搜不到', nqptp: '对时重启', error: '其他出错', mem_restart: '内存大自动重启' };
    let tab = 'mem';
    try { if (TABS.includes(localStorage.getItem('miair-mon-tab'))) tab = localStorage.getItem('miair-mon-tab'); } catch (e) { /* 无痕模式 */ }
    let hours = 24;
    let data = null;
    let showAll = false;
    let onlyKind = null;           // 点了上面某个小标签：列表只看这一种
    const openEv = new Set();      // 点开看全文的那几条（按时间+种类认）
    let listN = LIST_STEP;
    let timer = null;
    const geos = {};

    const $ = (id) => document.getElementById(id);
    const esc = (v) => (typeof escapeHtml === 'function' ? escapeHtml(v) : String(v == null ? '' : v));
    const pad = (n) => String(n).padStart(2, '0');
    function fmtTime(t, withDate) {
        const d = new Date(t * 1000);
        const hm = pad(d.getHours()) + ':' + pad(d.getMinutes());
        return withDate ? (pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + hm) : hm;
    }
    const num = (v) => (v >= 100 ? Math.round(v) : Math.round(v * 10) / 10);
    const mb = (v) => (v == null ? '—' : num(v) + 'M');
    const pct = (v) => (v == null ? '—' : num(v) + '%');
    const sec = (v) => (v == null ? '—' : (Math.round(v * 10) / 10) + 's');

    let loadSeq = 0;
    async function load() {
        const seq = ++loadSeq;     // 连点时间范围：先发的请求后回来不能盖掉后发的
        try {
            const r = await fetch('./api/monitor?hours=' + hours);
            if (!r.ok) throw new Error('HTTP ' + r.status);
            const j = await r.json();
            if (seq !== loadSeq) return;
            data = j;
        } catch (e) {
            if (seq !== loadSeq) return;
            $('mon-tabs').innerHTML = '<div class="empty">监控数据读不到（' + esc(e.message) + '）</div>';
            if ($('hint-mon')) $('hint-mon').textContent = '读不到';
            return;
        }
        // 画图出错和接口读不到分开说，不然看着像接口坏了
        try {
            renderHint();
            if (isOpen()) render();   // 收着时不画：看不见，宽度也是 0
        } catch (e) {
            $('mon-tabs').innerHTML = '<div class="empty">监控画图出错（' + esc(e.message) + '）</div>';
        }
    }

    const isOpen = () => { const f = $('mon-fold'); return !f || f.open; };

    // 收起时标题右边：shairport 内存 + 这段时间出过的事
    function renderHint() {
        const el = $('hint-mon');
        if (!el || !data) return;
        const n = data.counts || {}, c = data.current || {};
        const killed = (n.crash || 0) + (n.oom || 0);
        const bits = [];
        if (killed) bits.push('被杀 ' + killed);
        if (n.stutter) bits.push('卡顿 ' + n.stutter);
        if (n.login_fail) bits.push('登录失败 ' + n.login_fail);
        if (n.cloud_fail) bits.push('云出错 ' + n.cloud_fail);
        if (n.mdns) bits.push('搜不到 ' + n.mdns);
        const span = data.hours >= 72 ? '3 天' : data.hours + ' 小时';
        el.textContent = 'shairport ' + mb(c.shairport_mb) + ' · ' + (bits.length ? bits.slice(0, 2).join(' · ') + (bits.length > 2 ? ' 等' : '') : '一切正常');
        el.title = '近 ' + span + '：' + (bits.length ? bits.join('，') : '一切正常');
        el.classList.toggle('bad', killed > 0);
        const dot = $('dot-mon');
        if (dot) { dot.classList.toggle('bad', bits.length > 0); dot.classList.toggle('ok', !bits.length); }
    }

    function render() {
        renderTiles();
        for (const p of document.querySelectorAll('#mon-section .mon-pane')) p.hidden = p.dataset.tab !== tab;
        hideHover();
        const c = CHARTS.find((x) => x.id === tab);
        if (c) { renderLegend(c); renderChart(c); renderSub(c.id); }
        else { renderChips(); renderEvents(); }
    }

    // ---- 上面的数字 ----
    function problems(n) { return PROBLEM_KINDS.reduce((a, k) => a + (n[k] || 0), 0); }
    function renderTiles() {
        const d = data, c = d.current || {}, n = d.counts || {};
        const over = c.shairport_mb != null && c.shairport_mb >= d.threshold_mb;
        const killed = (n.crash || 0) + (n.oom || 0), bad = problems(n);
        const cpu = d.cpu, host = d.host_cpu, lag = d.backlog;
        const span = d.hours >= 72 ? '3 天' : d.hours + ' 小时';
        const t = (id, k, v, sub, cls) => '<button type="button" role="tab" class="mon-tab' + (tab === id ? ' on' : '') + '" data-tab="' + id + '" aria-selected="' + (tab === id) + '">' +
            '<span class="k">' + esc(k) + '</span><span class="v' + (cls ? ' ' + cls : '') + '">' + v + '</span><span class="s">' + esc(sub) + '</span></button>';
        $('mon-tabs').innerHTML =
            t('mem', 'shairport', mb(c.shairport_mb), '容器 ' + mb(c.container_mb), over ? 'bad' : '') +
            t('cpu', 'CPU', pct(cpu && cpu.avg), '整台 ' + pct(host && host.avg)) +
            t('lag', '积压', sec(lag && lag.avg), lag ? '最多 ' + sec(lag.max) : '没在放') +
            t('ev', '事件', String(bad), bad ? '近 ' + span : '近 ' + span + '没有', killed ? 'bad' : (bad ? 'warn' : ''));
    }
    // 每张图下面一句说明
    function renderSub(id) {
        const d = data, c = d.current || {}, el = $('mon-sub-' + id);
        if (!el) return;
        if (id === 'mem') {
            const grow = d.grow_mb_per_hour == null ? '播放时涨速要放满 10 分钟才算（这段放了 ' + d.play_minutes + ' 分钟）'
                : '播放时 shairport 每小时涨 ' + d.grow_mb_per_hour + 'M（按放的 ' + d.play_minutes + ' 分钟算）';
            el.textContent = '容器 ' + mb(c.container_mb) + (d.limit_mb ? ' / ' + mb(d.limit_mb) : '') + '，主程序 ' + mb(c.miair_mb) +
                '。' + grow + '；没在放时超过 ' + d.threshold_mb + 'M 会自动重启。';
        } else if (id === 'cpu') {
            const cpu = d.cpu, host = d.host_cpu;
            el.textContent = 'miair 平均 ' + pct(cpu && cpu.avg) + '、最高 ' + pct(cpu && cpu.max) + '；整台机器平均 ' + pct(host && host.avg) +
                '（' + (d.ncpu || '?') + ' 核，全满算 100%）。卡顿时看看那会儿整台机器是不是很忙。';
        } else if (id === 'lag') {
            const lag = d.backlog;
            el.textContent = (lag ? '播放时平均 ' + sec(lag.avg) + '、最多 ' + sec(lag.max) + '。' : '这段时间没在播放。') +
                'miair 手里还没送到音箱的声音，越多声音越晚；音箱自己还会再缓冲 2～3 秒，这里看不到。';
        }
    }
    // 「事件」标签：各种各几次
    function renderChips() {
        const n = data.counts || {};
        const kinds = PROBLEM_KINDS.concat(['mem_restart']).filter((k) => n[k]);
        $('mon-chips').innerHTML = kinds.length ? kinds.map((k) =>
            '<button type="button" class="mon-chip' + (onlyKind === k ? ' on' : '') + '" data-kind="' + k + '" style="--mon-c:' + (KIND_COLOR[k] || 'var(--text-muted)') + '">' + esc(CHIP_NAMES[k] || k) + ' <b>' + n[k] + '</b></button>').join('')
            : '<span class="mon-chip ok">这段时间一切正常</span>';
    }

    function renderLegend(c) {
        let h = c.lines.slice().reverse().map((l) => '<span><i style="background:' + l.color + '"></i>' + esc(l.name) + '</span>').join('');
        for (const r of c.refs(data)) h += '<span><i class="dash"></i>' + esc(r.name) + '</span>';
        h += '<span><i class="band"></i>在播放</span>';
        if (c.marks) {
            h += '<span><i class="dot" style="background:var(--mon-bad)"></i>退出 / 被杀 / 出错</span>' +
                '<span><i class="dot" style="background:var(--mon-info)"></i>重启</span>' +
                '<span><i class="dot" style="background:var(--mon-warn)"></i>卡顿 / 搜不到</span>';
        }
        $('mon-legend-' + c.id).innerHTML = h;
    }

    // ---- 图 ----
    function renderChart(c) {
        const box = $('mon-chart-' + c.id);
        const W = Math.max(280, box.clientWidth), H = box.clientHeight || 120;
        const L = 34, R = 8, T = 6, B = c.marks ? 34 : 20;     // 内存图底下留出事件点
        const pw = W - L - R, ph = H - T - B;
        const d = data, S = d.samples;
        const t1 = d.now, t0 = t1 - d.hours * 3600;
        let ymax = c.minMax(d);
        for (const s of S) for (const l of c.lines) if (s[l.idx] != null) ymax = Math.max(ymax, s[l.idx] * 1.1);
        for (const r of c.refs(d)) ymax = Math.max(ymax, r.v * 1.1);
        if (c.cap) ymax = Math.min(ymax, c.cap);
        const step = niceStep(ymax);
        ymax = Math.ceil(ymax / step - 1e-9) * step;
        const x = (t) => L + (t - t0) / (t1 - t0) * pw;
        const y = (v) => T + ph - Math.min(v, ymax) / ymax * ph;
        geos[c.id] = { L, pw, t0, t1, x, y, W };

        let g = '';
        // 播放时段：每个点代表它前面这一分钟；连着的并成一块（一分钟一块叠起来颜色会发深）
        const bands = [];
        for (const s of S) {
            if (!s[F.PLAY]) continue;
            const a = s[F.T] - d.sample_sec, last = bands[bands.length - 1];
            if (last && a - last[1] <= d.sample_sec * 0.5) last[1] = s[F.T];
            else bands.push([a, s[F.T]]);
        }
        for (const [a, b] of bands) {
            const xa = Math.max(L, x(a)), xb = x(b);
            g += '<rect x="' + xa.toFixed(1) + '" y="' + T + '" width="' + Math.max(1.5, xb - xa).toFixed(1) + '" height="' + ph + '" fill="var(--mon-play)"/>';
        }
        // 横线和刻度（矮图只标一半的刻度）
        const every = ph < 80 ? 2 : 1;
        const nStep = Math.round(ymax / step);
        for (let i = 0; i <= nStep; i++) {
            if (i % every && i !== nStep) continue;
            const v = i * step;
            g += '<line class="grid" x1="' + L + '" x2="' + (L + pw) + '" y1="' + y(v).toFixed(1) + '" y2="' + y(v).toFixed(1) + '"/>';
            g += '<text class="ax" x="' + (L - 5) + '" y="' + (y(v) + 3.5).toFixed(1) + '" text-anchor="end">' + num(v) + c.unit + '</text>';
        }
        for (const r of c.refs(d)) {
            g += '<line x1="' + L + '" x2="' + (L + pw) + '" y1="' + y(r.v).toFixed(1) + '" y2="' + y(r.v).toFixed(1) +
                '" stroke="var(--text-muted)" stroke-width="1.5" stroke-dasharray="4 4"/>';
        }
        for (const l of c.lines) g += path(S, l, x, y);
        // 时间刻度
        const tickH = d.hours <= 6 ? 1 : d.hours <= 24 ? 4 : 12;
        // 按本地时间对齐（直接按秒数取整是世界时：北京时间 3 天图只会出 08:00 / 20:00，看不到日期）
        const off = new Date(t0 * 1000).getTimezoneOffset() * 60;
        const first = Math.ceil((t0 - off) / 3600 / tickH) * tickH * 3600 + off;
        for (let t = first; t <= t1; t += tickH * 3600) {
            const dd = new Date(t * 1000);
            const lab = (dd.getHours() === 0 && d.hours > 24) ? (pad(dd.getMonth() + 1) + '-' + pad(dd.getDate())) : (pad(dd.getHours()) + ':00');
            g += '<text class="ax" x="' + x(t).toFixed(1) + '" y="' + (H - 4) + '" text-anchor="middle">' + lab + '</text>';
        }
        if (c.marks) {
            const ey = T + ph + 11;
            for (const e of d.events) {
                if (!MARK_KINDS.includes(e[1]) || e[0] < t0) continue;
                g += '<circle cx="' + x(e[0]).toFixed(1) + '" cy="' + ey + '" r="4" fill="' + KIND_COLOR[e[1]] + '" stroke="var(--surface-solid)" stroke-width="2"/>';
            }
        }
        let hv = '<g class="mon-hover" style="display:none"><line class="hx" y1="' + T + '" y2="' + (T + ph) + '" stroke="var(--text-muted)" stroke-width="1"/>';
        c.lines.forEach((l, i) => { hv += '<circle class="hd' + i + '" r="4" fill="' + l.color + '" stroke="var(--surface-solid)" stroke-width="2"/>'; });
        hv += '</g>';
        const has = S.some((s) => c.lines.some((l) => s[l.idx] != null));
        const empty = has ? '' : '<text class="ax" x="' + (L + pw / 2) + '" y="' + (T + ph / 2 + 4) + '" text-anchor="middle">' +
            (c.id === 'lag' ? '这段没在推流' : '还没有数据（每分钟记一次）') + '</text>';
        box.innerHTML = '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="' + esc(c.id) + '">' + g + hv + empty + '</svg><div class="mon-tip" hidden></div>';
    }

    function niceStep(max) {
        const raw = max / 4, p = Math.pow(10, Math.floor(Math.log10(raw)));
        for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= raw) return m * p;
        return 10 * p;
    }

    function path(S, l, x, y) {
        let dstr = '', prev = null;
        for (const s of S) {
            const v = s[l.idx];
            const brk = !prev || prev[l.idx] == null || s[F.T] - prev[F.T] > data.sample_sec * 3 ||
                (l.breakOnPid && prev[F.PID] !== s[F.PID]);
            if (v != null) dstr += (brk ? 'M' : 'L') + x(s[F.T]).toFixed(1) + ' ' + y(v).toFixed(1);
            prev = s;
        }
        return '<path d="' + dstr + '" fill="none" stroke="' + l.color + '" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>';
    }

    // ---- 悬停：哪张图上都行，提示里给这一分钟的全部数字 ----
    function onHover(c, ev) {
        const geo = geos[c.id];
        if (!data || !geo || !data.samples.length) return;
        const box = $('mon-chart-' + c.id);
        const rect = box.getBoundingClientRect();
        const px = (ev.touches ? ev.touches[0].clientX : ev.clientX) - rect.left;
        const t = geo.t0 + (px / rect.width * geo.W - geo.L) / geo.pw * (geo.t1 - geo.t0);
        let best = null;
        for (const s of data.samples) if (!best || Math.abs(s[F.T] - t) < Math.abs(best[F.T] - t)) best = s;
        if (!best || Math.abs(best[F.T] - t) > data.sample_sec * 3) { hideHover(); return; }
        hideHover();
        const X = geo.x(best[F.T]);
        const hov = box.querySelector('.mon-hover');
        hov.style.display = '';
        hov.querySelector('.hx').setAttribute('x1', X);
        hov.querySelector('.hx').setAttribute('x2', X);
        c.lines.forEach((l, i) => {
            const el = hov.querySelector('.hd' + i), v = best[l.idx];
            if (v == null) { el.style.display = 'none'; return; }
            el.style.display = ''; el.setAttribute('cx', X); el.setAttribute('cy', geo.y(v));
        });
        const near = data.events.filter((e) => Math.abs(e[0] - best[F.T]) <= data.sample_sec && !QUIET_KINDS.includes(e[1]));
        const row = (color, name, val) => '<div><i style="background:' + color + '"></i>' + name + ' ' + val + '</div>';
        const tip = box.querySelector('.mon-tip');
        tip.innerHTML = '<div class="t">' + fmtTime(best[F.T], data.hours > 24) + (best[F.PLAY] ? ' · 在播放' : '') + '</div>' +
            row('var(--mon-s1)', 'shairport', mb(best[F.SP])) + row('var(--mon-s2)', '容器内存', mb(best[F.CG])) +
            row('var(--mon-s2)', '容器 CPU', pct(best[F.CPU])) + row('var(--mon-host)', '整台 CPU', pct(best[F.HOST])) +
            (best[F.LAG] != null ? row('var(--mon-s3)', '积压', sec(best[F.LAG])) : '') +
            near.map((e) => '<div style="color:' + KIND_COLOR[e[1]] + '">● ' + esc(data.labels[e[1]] || e[1]) + '</div>').join('');
        tip.hidden = false;
        const left = X / geo.W * rect.width, w = tip.offsetWidth;
        tip.style.left = Math.min(rect.width - w, Math.max(0, left > rect.width / 2 ? left - w - 10 : left + 10)) + 'px';
    }
    function hideHover() {
        for (const c of CHARTS) {
            const box = $('mon-chart-' + c.id);
            if (!box) continue;
            const hov = box.querySelector('.mon-hover'), tip = box.querySelector('.mon-tip');
            if (hov) hov.style.display = 'none';
            if (tip) tip.hidden = true;
        }
    }

    // ---- 事件列表 ----
    function renderEvents() {
        const all = data.events.slice().reverse();
        const list = onlyKind ? all.filter((e) => e[1] === onlyKind)
            : (showAll ? all : all.filter((e) => !QUIET_KINDS.includes(e[1])));
        const rows = list.slice(0, listN).map((e) => {
            const id = e[0] + '|' + e[1], open = openEv.has(id);
            return '<div class="ev' + (open ? ' open' : '') + '" data-id="' + esc(id) + '" role="button" tabindex="0" aria-expanded="' + open + '">' +
                '<div class="ev-line"><span class="tm">' + fmtTime(e[0], true) + '</span>' +
                '<span class="lb" style="--mon-c:' + (KIND_COLOR[e[1]] || 'var(--text-muted)') + '">' + esc(data.labels[e[1]] || e[1]) + '</span>' +
                (e[3] ? '<span class="src">' + esc(e[3].split(' · ')[0]) + '</span>' : '') +
                '<span class="dt">' + esc(detail(e)) + '</span></div>' +
                (open ? '<div class="ev-full">' + esc(e[2]) + (e[3] ? '<div class="ev-src">当时在放：' + esc(e[3]) + '</div>' : '') +
                    '<div class="ev-src">' + fmtTime(e[0], true) + ':' + pad(new Date(e[0] * 1000).getSeconds()) + '</div></div>' : '') +
                '</div>';
        }).join('');
        const more = list.length > listN ? '<button type="button" id="mon-more">再显示 ' + Math.min(LIST_STEP, list.length - listN) + ' 条</button>' : '<span></span>';
        const empty = onlyKind ? '这段时间没有这一种' : '这段时间没有重启、卡顿或出错';
        $('mon-events').innerHTML = (rows || '<div class="empty">' + empty + '</div>') +
            '<div class="more">' + (onlyKind ? '<button type="button" id="mon-allkinds">看全部种类</button>'
                : '<label><input type="checkbox" id="mon-all"' + (showAll ? ' checked' : '') + '>也显示开始 / 停止、在放什么、换歌空当、追延迟</label>') + more + '</div>';
        if ($('mon-all')) $('mon-all').onchange = (ev) => { showAll = ev.target.checked; listN = LIST_STEP; renderEvents(); };
        if ($('mon-allkinds')) $('mon-allkinds').onclick = () => { onlyKind = null; listN = LIST_STEP; renderChips(); renderEvents(); };
        const m = $('mon-more');
        if (m) m.onclick = () => { listN += LIST_STEP; renderEvents(); };
    }
    // 日志原文去掉前缀，留关键的那句
    function detail(e) {
        return String(e[2]).replace(/^(AirPlay 2|音频流|AirPlay): /, '');
    }

    // ---- 启动 ----
    function initMonitor() {
        if (!$('mon-section')) return;
        $('mon-tabs').addEventListener('click', (ev) => {
            const b = ev.target.closest('button[data-tab]');
            if (!b || b.dataset.tab === tab) return;
            tab = b.dataset.tab;
            try { localStorage.setItem('miair-mon-tab', tab); } catch (e) { /* 同上 */ }
            if (data) render();
        });
        $('mon-chips').addEventListener('click', (ev) => {
            const b = ev.target.closest('button[data-kind]');
            if (!b) return;
            onlyKind = onlyKind === b.dataset.kind ? null : b.dataset.kind;
            listN = LIST_STEP;
            renderChips(); renderEvents();
        });
        const toggleEv = (ev) => {
            const r = ev.target.closest('.ev[data-id]');
            if (!r || ev.target.closest('button, input, label')) return;
            const id = r.dataset.id;
            if (openEv.has(id)) openEv.delete(id); else openEv.add(id);
            renderEvents();
        };
        $('mon-events').addEventListener('click', toggleEv);
        $('mon-events').addEventListener('keydown', (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); toggleEv(ev); } });
        $('mon-range').addEventListener('click', (ev) => {
            const b = ev.target.closest('button[data-h]');
            if (!b) return;
            hours = Number(b.dataset.h);
            listN = LIST_STEP;
            for (const x of $('mon-range').querySelectorAll('button')) x.classList.toggle('on', x === b);
            load();
        });
        for (const c of CHARTS) {
            const box = $('mon-chart-' + c.id);
            const h = (ev) => onHover(c, ev);
            box.addEventListener('mousemove', h);
            box.addEventListener('mouseleave', hideHover);
            box.addEventListener('touchstart', h, { passive: true });
            box.addEventListener('touchmove', h, { passive: true });
            box.addEventListener('touchend', () => setTimeout(hideHover, 1500));
        }
        document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
        if ($('mon-fold')) $('mon-fold').addEventListener('toggle', () => { if (isOpen() && data) render(); });
        let rt = null;
        window.addEventListener('resize', () => {
            clearTimeout(rt);
            rt = setTimeout(() => { const c = CHARTS.find((x) => x.id === tab); if (data && isOpen() && c) renderChart(c); }, 150);
        });
        load();
        clearInterval(timer);
        timer = setInterval(() => { if (!document.hidden) load(); }, 60000);
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initMonitor);
    else initMonitor();
    window._miairMonitor = { load, render: () => data && render() };
})();
