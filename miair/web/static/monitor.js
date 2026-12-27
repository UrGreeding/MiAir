// 运行监控：读 /api/monitor 画内存、CPU、声音积压三张图（同一条时间轴）和事件列表。
// 每分钟刷新一次，页面藏起来时不刷。
(function () {
    // 采样各列，和 miair/monitor.py 的 F_* 一致
    const F = { T: 0, SP: 1, ME: 2, CG: 3, PLAY: 4, PID: 5, CPU: 6, HOST: 7, LAG: 8 };
    const KIND_COLOR = {
        crash: 'var(--mon-bad)', oom: 'var(--mon-bad)', error: 'var(--mon-bad)', cloud_fail: 'var(--mon-bad)',
        mem_restart: 'var(--mon-info)', start: 'var(--mon-info)', nqptp: 'var(--mon-info)', mdns: 'var(--mon-warn)',
        stutter: 'var(--mon-warn)', silence: 'var(--text-muted)', catchup: 'var(--text-muted)',
        play_start: 'var(--text-muted)', play_stop: 'var(--text-muted)',
    };
    // 内存图底部打点的种类（其余只在列表里）
    const MARK_KINDS = ['crash', 'oom', 'error', 'cloud_fail', 'mem_restart', 'start', 'nqptp', 'mdns', 'stutter'];
    // 列表默认不显示的（太多太碎）；「手机没送声音」.10 上实测每首歌换歌时都有一次（3 秒），不是毛病
    const QUIET_KINDS = ['play_start', 'play_stop', 'catchup', 'silence'];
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

    let hours = 24;
    let data = null;
    let showAll = false;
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

    async function load() {
        try {
            const r = await fetch('./api/monitor?hours=' + hours);
            if (!r.ok) throw new Error('HTTP ' + r.status);
            data = await r.json();
            render();
        } catch (e) {
            $('mon-tiles').innerHTML = '<div class="empty">监控数据读不到（' + esc(e.message) + '）</div>';
        }
    }

    function render() {
        renderTiles();
        for (const c of CHARTS) { renderLegend(c); renderChart(c); }
        renderEvents();
    }

    // ---- 上面的数字 ----
    function renderTiles() {
        const d = data, c = d.current || {}, n = d.counts || {};
        const over = c.shairport_mb != null && c.shairport_mb >= d.threshold_mb;
        const killed = (n.crash || 0) + (n.oom || 0);
        const span = d.hours >= 72 ? '3 天' : d.hours + ' 小时';
        const grow = d.grow_mb_per_hour == null ? '—' : ('+' + d.grow_mb_per_hour + '<small>M/小时</small>');
        const growSub = d.grow_mb_per_hour == null ? ('放满 10 分钟才算（这段放了 ' + d.play_minutes + ' 分钟）')
            : ('按这段放的 ' + d.play_minutes + ' 分钟算');
        const cpu = d.cpu, host = d.host_cpu, lag = d.backlog;
        const other = (n.mdns || 0) + (n.nqptp || 0);
        $('mon-tiles').innerHTML =
            tile('shairport 内存', '<div class="v' + (over ? ' bad' : '') + '">' + mb(c.shairport_mb) + '</div>',
                '超过 ' + d.threshold_mb + 'M、没在放时自动重启') +
            tile('整个容器内存', '<div class="v">' + mb(c.container_mb) + (d.limit_mb ? '<small> / ' + mb(d.limit_mb) + '</small>' : '') + '</div>',
                '主程序 ' + mb(c.miair_mb)) +
            tile('播放时 shairport 涨速', '<div class="v">' + grow + '</div>', growSub) +
            tile('近 ' + span + ' 重启 / 被杀', '<div class="v' + (killed ? ' bad' : '') + '">' + (n.mem_restart || 0) +
                ' <small>/</small> ' + killed + '</div>', '卡顿 / 断声 ' + (n.stutter || 0) + ' 次') +
            tile('CPU（miair 容器）', '<div class="v">' + pct(cpu && cpu.avg) + '<small> 平均</small></div>',
                '最高 ' + pct(cpu && cpu.max) + ' · 整台机器平均 ' + pct(host && host.avg)) +
            tile('播放时声音积压', '<div class="v">' + sec(lag && lag.avg) + '<small> 平均</small></div>',
                lag ? ('最多 ' + sec(lag.max)) : '这段没在播放') +
            tile('小米云出错', '<div class="v' + (n.cloud_fail ? ' bad' : '') + '">' + (n.cloud_fail || 0) + '<small> 次</small></div>',
                '推送、调音量、停止等没成功') +
            tile('手机搜不到 / 对时重启', '<div class="v' + (other ? ' bad' : '') + '">' + (n.mdns || 0) + ' <small>/</small> ' + (n.nqptp || 0) + '</div>',
                '自动重新广播 / 拉起 nqptp');
    }
    function tile(k, v, s) {
        return '<div class="mon-tile"><div class="k">' + esc(k) + '</div>' + v + '<div class="s">' + esc(s) + '</div></div>';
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
        const first = Math.ceil(t0 / 3600 / tickH) * tickH * 3600;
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
        const list = showAll ? all : all.filter((e) => !QUIET_KINDS.includes(e[1]));
        const rows = list.slice(0, listN).map((e) =>
            '<div class="ev"><span class="tm">' + fmtTime(e[0], true) + '</span>' +
            '<span class="lb" style="--mon-c:' + (KIND_COLOR[e[1]] || 'var(--text-muted)') + '">' + esc(data.labels[e[1]] || e[1]) + '</span>' +
            '<span class="dt" title="' + esc(e[2]) + '">' + esc(detail(e)) + '</span></div>').join('');
        const more = list.length > listN ? '<button type="button" id="mon-more">再显示 ' + Math.min(LIST_STEP, list.length - listN) + ' 条</button>' : '<span></span>';
        $('mon-events').innerHTML = (rows || '<div class="empty">这段时间没有重启、卡顿或出错</div>') +
            '<div class="more"><label><input type="checkbox" id="mon-all"' + (showAll ? ' checked' : '') + '>也显示开始 / 停止播放、换歌空当、追延迟</label>' + more + '</div>';
        $('mon-all').onchange = (ev) => { showAll = ev.target.checked; listN = LIST_STEP; renderEvents(); };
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
        let rt = null;
        window.addEventListener('resize', () => {
            clearTimeout(rt);
            rt = setTimeout(() => { if (data) for (const c of CHARTS) renderChart(c); }, 150);
        });
        load();
        clearInterval(timer);
        timer = setInterval(() => { if (!document.hidden) load(); }, 60000);
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initMonitor);
    else initMonitor();
    window._miairMonitor = { load, render: () => data && render() };
})();
