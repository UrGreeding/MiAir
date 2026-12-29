    let currentSetting = {};
    let initialLoaded = false;
    let _latestRelease = null;
    let _initialFormValues = null;
    let _initialSelectedDids = null;
    let _initialDeviceNames = null;
    let _initialCompatibilityModes = null;

    // 拼进 innerHTML 的字符串（设备名、型号、来源、错误信息……来自后端 / 用户 / 别的设备）一律先转义，
    // 不然设备名里写 <img onerror=...> 就能在管理页里跑脚本
    function escapeHtml(v) {
        return String(v == null ? '' : v)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    // 数字输入框：空的、乱填的返回 null（不提交），不用 parseInt 得 NaN
    function intOrNull(id) {
        const v = document.getElementById(id).value.trim();
        return /^-?\d+$/.test(v) ? parseInt(v, 10) : null;
    }

    document.addEventListener('DOMContentLoaded', init);

    // ---- 能收起的块：记住开着还是收着，收着时标题右边写一句现在的状态 ----
    function initFolds() {
        for (const d of document.querySelectorAll('details.fold[data-fold]')) {
            const k = 'miair-fold-' + d.dataset.fold;
            try { const v = localStorage.getItem(k); if (v !== null) d.open = v === '1'; } catch (e) { /* 无痕模式 */ }
            d.addEventListener('toggle', () => { try { localStorage.setItem(k, d.open ? '1' : '0'); } catch (e) { /* 同上 */ } });
        }
        for (const ev of ['input', 'change', 'click']) document.addEventListener(ev, updateFoldHints);
        updateFoldHints();
    }
    function setHint(id, text) { const el = document.getElementById(id); if (el) el.textContent = text; }
    function updateFoldHints() {
        const v = id => { const el = document.getElementById(id); return el ? el.value : ''; };
        const c = id => { const el = document.getElementById(id); return !!(el && el.checked); };
        setHint('hint-vol', c('chk-follow-volume') ? '跟随音箱' : ('开始时 ' + v('input-default-volume') + '%'));
        const mode = { auto: '自动', ap2: 'AirPlay 2', ap1: 'AirPlay 1' }[v('input-airplay-mode')] || '';
        const off = Number(v('input-airplay2-offset')) || 0;
        setHint('hint-airplay', mode + (off ? ' · 提前 ' + off + ' 秒' : ''));
        setHint('hint-bark', c('chk-bark') ? '开' : '关');
        setHint('hint-ports', 'DLNA ' + (v('input-dlna-port') || '—') + ' · 网页 ' + (v('input-web-port') || '—'));
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initFolds);
    else initFolds();

    // 开了网页登录：登录过期（换了密码 / Cookie 没了）时接口回 401，回登录页
    const _fetch = window.fetch.bind(window);
    window.fetch = async function (...args) {
        const resp = await _fetch(...args);
        if (resp.status === 401 && !location.pathname.endsWith('/login')) {
            location.href = './login';
        }
        return resp;
    };

    async function logout() {
        try { await _fetch('./api/logout', { method: 'POST' }); } catch (e) { /* 照样回登录页 */ }
        location.href = './login';
    }
    window.logout = logout;

    // 设备列表要去小米云拉（没登录时还会登录一次）：打开页面、保存后各拉一次；
    // 还没拉到音箱的话最多一分钟再试一次。以前没选音箱时每 5 秒拉一次，有被风控的风险
    const DEVICE_LIST_RETRY_MS = 60000;
    let _lastDeviceListAt = 0;

    function deviceListShown() {
        return document.querySelectorAll('.device-item').length > 0;
    }

    async function init() {
        _lastDeviceListAt = Date.now();
        await fetchSetting(true);
        // 网页在后台（切到别的标签、手机锁屏）时不刷新，回到前台马上刷一次；以前一直每 5 秒拉两个接口
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden && _settingInflight === 0) fetchSetting(false);
        });
        setInterval(() => {
            if (document.hidden) return;
            let want = false;
            if (!deviceListShown() && currentSetting.has_account
                    && Date.now() - _lastDeviceListAt >= DEVICE_LIST_RETRY_MS) {
                want = true;
                _lastDeviceListAt = Date.now();
            }
            if (_settingInflight > 0 && !want) return;   // 上一次还没回来（走小米云时慢）：这次不叠
            fetchSetting(want);      // 里面服务在跑时会顺带刷新播放状态
        }, 5000);
    }

    // 刷新设置的请求编号：只认最新一次的结果。以前慢的旧请求（带设备列表、走小米云）在保存之后才回来，
    // 把表单和对比基准都改回保存前的值
    let _settingSeq = 0;
    let _settingInflight = 0;

    async function fetchSetting(withDeviceList) {
        const my = ++_settingSeq;
        _settingInflight++;
        try {
            const url = withDeviceList ? './api/setting?need_device_list=true' : './api/setting';
            const resp = await fetch(url);
            const data = await resp.json();
            if (my !== _settingSeq) {
                // 被后发的盖掉了：表单不用它的，但它带着设备列表（后发的那次可能没带）就照样重画列表，
                // 不然切回网页那一下发的请求会把换账号后的新列表扔掉，一直显示旧的
                if (data.device_list && withDeviceList && !selectionDirty()) {
                    renderDeviceList(data.device_list, data.mi_did || '');
                }
                return;
            }
            currentSetting = data;
            renderWebLogin(data);

            updateStatusBar(data);
            renderAccountState(data);

            if (data.version) {
                document.getElementById('version-text').textContent = 'V' + data.version;
                if (!window._updateChecked && !data.in_docker) {
                    window._updateChecked = true;
                    checkUpdate(data.version);
                }
            }

            if (!initialLoaded) {
                initialLoaded = true;
                loadFormData(data);
            }

            // 正在勾选、改名的时候不重画，不然点了一半的选择被冲掉
            if (data.device_list && withDeviceList && !selectionDirty()) {
                renderDeviceList(data.device_list, data.mi_did || '');
            } else if (!data.has_account && withDeviceList) {
                document.getElementById('device-list').innerHTML = `
                    <div class="empty">
                        <p>先登录小米账号，才能找到音箱</p>
                        <button class="btn btn-primary" onclick="openAccountModal()">登录小米账号</button>
                    </div>
                `;
            }

            if (data.dlna_running) fetchRenderers();
            else renderRenderers([]);      // 服务停了：不再留着停之前的“正在播放”
        } catch (e) {
            console.error('Fetch error:', e);
        } finally {
            _settingInflight--;
        }
    }

    function loadFormData(data) {
        if (data.cookie) {
            const uid = data.cookie.match(/userId=([^;]+)/);
            const ptk = data.cookie.match(/passToken=([^;]+)/);
            if (uid) document.getElementById('input-userId').value = uid[1];
            if (ptk) document.getElementById('input-passToken').value = ptk[1];
        }
        if (data.dlna_port) document.getElementById('input-dlna-port').value = data.dlna_port;
        if (data.web_port) document.getElementById('input-web-port').value = data.web_port;
        if (data.auto_resume_on_interrupt !== undefined) {
            document.getElementById('chk-auto-resume').checked = data.auto_resume_on_interrupt;
        }
        if (data.resume_delay_seconds !== undefined) {
            document.getElementById('input-resume-delay').value = data.resume_delay_seconds;
        }
        if (data.default_volume !== undefined) {
            document.getElementById('input-default-volume').value = data.default_volume;
            document.getElementById('volume-display').textContent = data.default_volume + '%';
        }
        if (data.follow_device_volume !== undefined) {
            document.getElementById('chk-follow-volume').checked = data.follow_device_volume;
        }
        if (data.airplay_mode) document.getElementById('input-airplay-mode').value = data.airplay_mode;
        if (data.bark_enabled !== undefined) document.getElementById('chk-bark').checked = data.bark_enabled;
        if (data.bark_server !== undefined) document.getElementById('input-bark-server').value = data.bark_server;
        if (data.bark_key !== undefined) document.getElementById('input-bark-key').value = data.bark_key;
        toggleBarkRows();
        if (data.airplay2_latency_offset !== undefined) {
            // 存的是负数（shairport 要的「往前挪」），网页上显示成正的「提前几秒」
            document.getElementById('input-airplay2-offset').value = String(0 - (Number(data.airplay2_latency_offset) || 0));
        }
        refreshSteppers();
        document.getElementById('airplay2-hint').textContent = data.airplay2_available
            ? '已装好 AirPlay 2'
            : '这个版本没有 AirPlay 2，只能用 AirPlay 1';
        toggleDefaultVolume();
        updateFoldHints();

        // 保存初始值快照，用于变更检测（和 experimentalValues 用同一套取值，空的数字是 null 不是 NaN，
        // 以前 NaN !== NaN，端口框是空的时候“有改动”永远为真）
        _initialFormValues = experimentalValues();
        refreshSaveButtons();
    }

    function toggleDefaultVolume() {
        const follow = document.getElementById('chk-follow-volume').checked;
        // 跟随音箱音量时，「开始播放时的音量」用不上，直接收起来
        document.getElementById('div-default-volume').hidden = follow;
    }

    async function checkUpdate(currentVersion) {
        try {
            // 使用 GitHub API 获取最新 release
            const resp = await fetch('https://api.github.com/repos/KiriChen-Wind/MiAir/releases/latest');
            if (!resp.ok) return;
            const data = await resp.json();
            const latestVersion = data.tag_name; // 例如 v0.3.2

            if (compareVersions(latestVersion, currentVersion) > 0) {
                _latestRelease = data;
                _latestRelease._currentVersion = currentVersion;
                const updateLink = document.getElementById('update-link');
                const badge = document.createElement('a');
                badge.className = 'update-badge';
                badge.href = 'javascript:void(0)';
                badge.textContent = '发现新版本';
                badge.onclick = function () { showUpdateModal(); };
                updateLink.innerHTML = '';
                updateLink.appendChild(badge);
            }
        } catch (e) {
            console.warn('Update check failed:', e);
        }
    }

    function compareVersions(v1, v2) {
        // 基础版本号比对函数
        const parse = (v) => v.replace(/^v/i, '').split(/[\.-]/).map(x => isNaN(x) ? x : parseInt(x));
        const p1 = parse(v1);
        const p2 = parse(v2);
        const len = Math.max(p1.length, p2.length);
        for (let i = 0; i < len; i++) {
            const a = p1[i] === undefined ? 0 : p1[i];
            const b = p2[i] === undefined ? 0 : p2[i];
            if (typeof a === 'string' || typeof b === 'string') {
                if (a.toString() < b.toString()) return -1;
                if (a.toString() > b.toString()) return 1;
            } else {
                if (a < b) return -1;
                if (a > b) return 1;
            }
        }
        return 0;
    }

    // ========== 一键更新功能 ==========

    function showUpdateModal() {
        if (!_latestRelease) return;
        const data = _latestRelease;
        const currentVer = data._currentVersion || currentSetting.version;
        const latestVer = (data.tag_name || '').replace(/^v/i, '');

        document.getElementById('update-current-ver').textContent = 'V' + currentVer;
        document.getElementById('update-latest-ver').textContent = 'V' + latestVer;
        document.getElementById('update-modal-title').textContent = data.name || '发现新版本';

        // 显示更新日志
        const body = data.body || '';
        const notesSection = document.getElementById('release-notes-section');
        if (body.trim()) {
            notesSection.style.display = 'block';
            document.getElementById('release-notes-content').innerHTML = mdToHtml(body);
        } else {
            notesSection.style.display = 'none';
        }

        // 重置弹窗状态
        document.getElementById('update-progress').style.display = 'none';
        document.getElementById('update-error').style.display = 'none';
        document.getElementById('btn-update-confirm').disabled = false;
        document.getElementById('btn-update-cancel').disabled = false;
        document.getElementById('btn-update-confirm').textContent = '一键更新';

        document.getElementById('modal-update').classList.add('active');
    }

    function closeUpdateModal() {
        document.getElementById('modal-update').classList.remove('active');
    }

    async function executeUpdate() {
        const btnConfirm = document.getElementById('btn-update-confirm');
        const btnCancel = document.getElementById('btn-update-cancel');
        const progress = document.getElementById('update-progress');
        const errorDiv = document.getElementById('update-error');

        // 进入加载状态
        btnConfirm.disabled = true;
        btnCancel.disabled = true;
        btnConfirm.textContent = '更新中...';
        progress.style.display = 'block';
        errorDiv.style.display = 'none';

        try {
            const resp = await fetch('./api/update', { method: 'POST' });
            const data = await resp.json();

            if (data.ok) {
                btnConfirm.textContent = '更新成功';
                progress.querySelector('span').textContent = '更新成功，正在重启服务...';

                // 轮询等待服务重启完成
                let waited = 0;
                const maxWait = 60000;
                const interval = 2000;
                while (waited < maxWait) {
                    await new Promise(r => setTimeout(r, interval));
                    waited += interval;
                    try {
                        const r = await fetch('./api/status', { signal: AbortSignal.timeout(3000) });
                        if (r.ok) {
                            // 服务已重启，刷新页面
                            window.location.reload();
                            return;
                        }
                    } catch (_) {
                        // 服务还在重启中，继续等待
                    }
                }
                // 超时后直接刷新
                window.location.reload();
            } else {
                throw new Error(data.error || '未知错误');
            }
        } catch (e) {
            progress.style.display = 'none';
            errorDiv.style.display = 'flex';
            errorDiv.innerHTML = `<span style="flex-shrink:0;">&#9888;</span><span>更新失败：${escapeHtml(e.message)}</span>`;
            btnConfirm.disabled = false;
            btnCancel.disabled = false;
            btnConfirm.textContent = '重试';
        }
    }

    function mdToHtml(md) {
        if (!md) return '';
        let html = '';
        let inCodeBlock = false;
        let inList = false;
        const lines = md.split('\n');

        for (let i = 0; i < lines.length; i++) {
            let line = lines[i];

            // 代码块
            if (line.trimStart().startsWith('```')) {
                if (inCodeBlock) {
                    html += '</code></pre>';
                    inCodeBlock = false;
                } else {
                    if (inList) { html += '</ul>'; inList = false; }
                    html += '<pre><code>';
                    inCodeBlock = true;
                }
                continue;
            }
            if (inCodeBlock) {
                html += line.replace(/</g, '&lt;').replace(/>/g, '&gt;') + '\n';
                continue;
            }

            // 标题
            if (/^### /.test(line)) {
                if (inList) { html += '</ul>'; inList = false; }
                html += '<h3>' + inlineMd(line.slice(4)) + '</h3>';
                continue;
            }
            if (/^## /.test(line)) {
                if (inList) { html += '</ul>'; inList = false; }
                html += '<h2>' + inlineMd(line.slice(3)) + '</h2>';
                continue;
            }
            if (/^# /.test(line)) {
                if (inList) { html += '</ul>'; inList = false; }
                html += '<h1>' + inlineMd(line.slice(2)) + '</h1>';
                continue;
            }

            // 分割线
            if (/^(-{3,}|\*{3,}|_{3,})$/.test(line.trim())) {
                if (inList) { html += '</ul>'; inList = false; }
                html += '<hr>';
                continue;
            }

            // 列表项
            if (/^\s*[-*+] /.test(line)) {
                if (!inList) { html += '<ul>'; inList = true; }
                html += '<li>' + inlineMd(line.replace(/^\s*[-*+] /, '')) + '</li>';
                continue;
            }

            // 普通段落
            if (inList) { html += '</ul>'; inList = false; }
            const trimmed = line.trim();
            if (trimmed) {
                html += '<p>' + inlineMd(trimmed) + '</p>';
            }
        }
        if (inCodeBlock) html += '</code></pre>';
        if (inList) html += '</ul>';
        return html;
    }

    function inlineMd(text) {
        // 链接先换成占位，粗体、斜体做完再放回：以前网址里的 _ 被当成斜体，链接坏掉
        const links = [];
        const out = escapeHtml(text).replace(/\u0000/g, '')     // 原文里的 \0 去掉，免得和占位混
            // 链接只认 http(s)，挡掉 javascript: 之类
            .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, (m, label, url) => {
                links.push([label, url]);
                return '\u0000' + (links.length - 1) + '\u0000';
            })
            .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
            .replace(/__(.+?)__/g, '<strong>$1</strong>')
            .replace(/\*(.+?)\*/g, '<em>$1</em>')
            .replace(/_(.+?)_/g, '<em>$1</em>')
            .replace(/`([^`]+)`/g, '<code>$1</code>');
        return out.replace(/\u0000(\d+)\u0000/g, (m, i) =>
            '<a href="' + links[+i][1] + '" target="_blank" rel="noopener">' + links[+i][0] + '</a>');
    }

    // ========== 一键更新功能 END ==========

    function updateStatusBar(data) {
        const bar = document.getElementById('status-bar');
        const text = document.getElementById('status-text');

        if (data.dlna_running) {
            bar.className = 'status-bar status-running';
            // 后台没给音箱数时只写“运行中”，不显示 undefined
            const n = data.renderers_count;
            text.textContent = typeof n === 'number' ? '运行中 · ' + n + ' 台音箱可以投送' : '运行中';
        } else if (!data.has_account) {
            bar.className = 'status-bar status-stopped';
            text.textContent = '等待配置小米账号';
        } else if (!data.mi_did) {
            bar.className = 'status-bar status-stopped';
            text.textContent = '已登录，请选择设备';
        } else {
            bar.className = 'status-bar status-stopped';
            text.textContent = '准备好了';
        }
    }

    const deviceModelMap = {
        'L06A': { model: '小爱音箱', image: 'L06A.webp' },
        'L07A': { model: 'Redmi小爱音箱 Play', image: 'L07A.webp' },
        'S12': { model: '小米AI音箱', image: 'S12_S12A_MDZ-25-DA.webp' },
        'S12A': { model: '小米AI音箱', image: 'S12_S12A_MDZ-25-DA.webp' },
        'MDZ-25-DA': { model: '小米AI音箱', image: 'S12_S12A_MDZ-25-DA.webp' },
        'LX5A': { model: '小爱音箱 万能遥控版', image: 'LX5A.webp' },
        'LX05': { model: '小爱音箱Play (2019款)', image: 'LX05.webp' },
        'L15A': { model: '小米AI音箱（第二代）', image: 'L15A.webp' },
        'L16A': { model: 'Xiaomi Sound', image: 'L16A.webp' },
        'L17A': { model: 'Xiaomi Sound Pro', image: 'L17A.webp' },
        'LX06': { model: '小爱音箱Pro', image: 'LX06.webp' },
        'LX01': { model: '小爱音箱mini', image: 'LX01.webp' },
        'L05B': { model: '小爱音箱Play', image: 'L05B.webp' },
        'L05C': { model: '小爱音箱Play 增强版', image: 'L05C.webp' },
        'L09A': { model: '小爱音箱Art', image: 'L09A.webp' },
        'LX04': { model: '小爱触屏音箱', image: 'LX04_X10A_X08A.webp' },
        'X10A': { model: '小爱触屏音箱', image: 'LX04_X10A_X08A.webp' },
        'X08A': { model: '小爱触屏音箱', image: 'LX04_X10A_X08A.webp' },
        'X08C': { model: '小米触屏音箱', image: 'X08C_X08E_X8F.webp' },
        'X08E': { model: '小米触屏音箱', image: 'X08C_X08E_X8F.webp' },
        'X8F': { model: '小米触屏音箱', image: 'X08C_X08E_X8F.webp' },
        'M01': { model: '小爱音箱HD', image: 'L05B.webp' },
        'XMYX01JY': { model: '小爱音箱HD', image: 'L05B.webp' },
        'OH2P': { model: 'Xiaomi 智能音箱 Pro', image: 'OH2P.webp' },
        'OH2': { model: 'Xiaomi 智能音箱', image: 'OH2.webp' }
    };

    function getDeviceInfo(hardware) {
        const h = hardware || '';
        for (const key in deviceModelMap) {
            if (h.includes(key)) return deviceModelMap[key];
        }
        return { model: h || '未知音箱', image: 'L05B.webp' };
    }

    function renderDeviceList(devices, selectedDids) {
        const container = document.getElementById('device-list');
        const selectedList = selectedDids ? selectedDids.split(',') : [];

        if (!devices.length) {
            container.innerHTML = '<div class="empty">没找到音箱，检查一下小米账号是否登录正确</div>';
            return;
        }

        let html = '';
        devices.forEach(dev => {
            const did = dev.miotDID;
            const isSelected = selectedList.includes(did);
            const info = getDeviceInfo(dev.hardware);
            const displayName = (currentSetting.speakers && currentSetting.speakers[did])
                ? currentSetting.speakers[did].dlna_name : dev.name;
            const compat = compatInfo(dev);
            // 没报型号代码（或和型号名一样）就不写“ · 代码”，免得后面挂个孤零零的点
            const metaText = (dev.hardware && dev.hardware !== info.model) ? info.model + ' · ' + dev.hardware : info.model;

            html += `
            <div class="device-item ${isSelected ? 'selected' : ''}" data-did="${escapeHtml(did)}" onclick="toggleDevice(this, this.dataset.did)">
                <img src="./static/devicespic/${info.image}" class="device-img" alt="" width="44" height="44" onerror="this.src='./static/devicespic/L05B.webp'">
                <div class="device-body">
                    <button type="button" class="device-name" aria-label="改名：${escapeHtml(displayName)}">${escapeHtml(displayName)}</button>
                    <input type="text" class="device-name-input" value="${escapeHtml(displayName)}" data-did="${escapeHtml(did)}" maxlength="20" hidden
                        aria-label="音箱名字（手机投送时看到的，最多 20 个字）" onclick="event.stopPropagation()">
                    <div class="device-meta">
                        <span>${escapeHtml(metaText)}</span>
                        ${compat.show ? `<label class="compatibility-label" onclick="event.stopPropagation()" title="换一种播放命令；音箱推送没声音时再试">
                            <input type="checkbox" class="compatibility-checkbox" data-did="${escapeHtml(did)}" ${compat.on ? 'checked' : ''}>
                            <span>兼容模式</span>
                        </label>` : ''}
                    </div>
                </div>
                <button type="button" class="device-checkbox" role="checkbox" aria-checked="${isSelected ? 'true' : 'false'}" aria-label="接管 ${escapeHtml(displayName)}">
                    <svg aria-hidden="true" focusable="false" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">
                        <polyline points="20 6 9 17 4 12"></polyline>
                    </svg>
                </button>
            </div>`;
        });
        container.innerHTML = html;
        container.querySelectorAll('.device-name').forEach(btn => {
            btn.addEventListener('click', e => { e.stopPropagation(); editDeviceName(btn); });
        });

        // 记录初始选中状态和设备名，用于变更检测
        _initialSelectedDids = selectedList.filter(Boolean).sort().join(',');
        _initialDeviceNames = {};
        _initialCompatibilityModes = {};
        devices.forEach(dev => {
            const did = dev.miotDID;
            _initialDeviceNames[did] = (currentSetting.speakers && currentSetting.speakers[did])
                ? currentSetting.speakers[did].dlna_name : dev.name;
            _initialCompatibilityModes[did] = compatInfo(dev).on;
        });
        refreshSaveButtons();
    }

    // 兼容模式 = 换用通用播放命令（play_by_url）。已知型号（need_use_play_music_api 名单里的）
    // 只能用音乐播放命令，开关没用，不显示；名单外的型号、或者以前手动改过的，才显示开关。
    function compatInfo(dev) {
        const hw = dev.hardware || '';
        const known = (currentSetting.need_use_play_music_api || []).some(m => hw.includes(m));
        const saved = currentSetting.speakers && currentSetting.speakers[dev.miotDID]
            ? currentSetting.speakers[dev.miotDID].compatibility_mode : null;
        const def = !known;
        const on = (saved === null || saved === undefined) ? def : !!saved;
        return { on, show: !known || on !== def };
    }

    // 名字平时是能换行的文字（长名字也看得全），点一下才变输入框；改完（回车、点别处）变回文字，Esc 放弃
    function editDeviceName(btn) {
        const inp = btn.nextElementSibling;
        const before = inp.value;
        btn.hidden = true; inp.hidden = false;
        inp.focus(); inp.select();
        const done = (keep) => {
            inp.removeEventListener('blur', onBlur); inp.removeEventListener('keydown', onKey);
            const v = inp.value.trim();
            inp.value = keep && v ? v : before;      // 清空了就当没改
            btn.textContent = inp.value;
            btn.setAttribute('aria-label', '改名：' + inp.value);
            inp.hidden = true; btn.hidden = false;
            refreshSaveButtons();
        };
        const onBlur = () => done(true);
        const onKey = (e) => {
            if (e.key === 'Enter') { e.preventDefault(); inp.blur(); }
            else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); inp.removeEventListener('blur', onBlur); done(false); btn.focus(); }
        };
        inp.addEventListener('blur', onBlur); inp.addEventListener('keydown', onKey);
    }

    function toggleDevice(el, did) {
        el.classList.toggle('selected');   // 勾的颜色跟着 .selected 走（样式里定）
        const cb = el.querySelector('.device-checkbox');
        if (cb) cb.setAttribute('aria-checked', String(el.classList.contains('selected')));
    }

    function selectedDids() {
        return Array.from(document.querySelectorAll('.device-item.selected'))
            .map(item => item.dataset.did);
    }

    function captureSelectionBaseline() {
        _initialSelectedDids = selectedDids().sort().join(',');
        _initialDeviceNames = {};
        document.querySelectorAll('.device-name-input').forEach(input => {
            _initialDeviceNames[input.dataset.did] = input.value;
        });
        _initialCompatibilityModes = {};
        document.querySelectorAll('.compatibility-checkbox').forEach(chk => {
            _initialCompatibilityModes[chk.getAttribute('data-did')] = chk.checked;
        });
    }

    // 音箱这一块有没有改过（选中列表 + 设备名称 + 兼容模式）
    function selectionDirty() {
        if (_initialSelectedDids === null) return false;
        const currentDids = selectedDids().sort().join(',');
        let namesChanged = false;
        if (_initialDeviceNames) {
            document.querySelectorAll('.device-name-input').forEach(input => {
                const did = input.dataset.did;
                if (_initialDeviceNames[did] !== undefined && input.value !== _initialDeviceNames[did]) {
                    namesChanged = true;
                }
            });
        }

        let compatibilityChanged = false;
        if (_initialCompatibilityModes) {
            document.querySelectorAll('.compatibility-checkbox').forEach(chk => {
                const did = chk.getAttribute('data-did');
                if (_initialCompatibilityModes[did] !== undefined && chk.checked !== _initialCompatibilityModes[did]) {
                    compatibilityChanged = true;
                }
            });
        }

        return namesChanged || compatibilityChanged || currentDids !== _initialSelectedDids;
    }

    async function saveSelection() {
        const btn = document.getElementById('btn-save');
        const selected = selectedDids();
        if (!selectionDirty()) {
            showTip(document.getElementById('tip-save'), '没有变更的设置项', 'error');
            return;
        }

        const speakersData = {};
        const chosen = new Set(selected);
        document.querySelectorAll('.device-name-input').forEach(input => {
            const did = input.dataset.did;
            const dlnaName = input.value;
            const compatibilityCheckbox = input.closest('.device-item').querySelector('.compatibility-checkbox');
            // 没显示开关的型号传 null：服务端按型号用默认的播放命令（以前固定传 false，会把别的型号改坏）
            const compatibilityMode = compatibilityCheckbox ? compatibilityCheckbox.checked : null;
            // 只发选中的和改过的：没选的音箱名字是小米云给的，可能很长，以前一起发过去被拒，保存不了
            // 没显示兼容开关的型号发的是 null，基准里存的是 true/false：没开关就不算改了兼容
            const changed = (_initialDeviceNames || {})[did] !== dlnaName ||
                (compatibilityCheckbox ? compatibilityMode !== (_initialCompatibilityModes || {})[did] : false);
            if (!chosen.has(did) && !changed) return;
            speakersData[did] = {
                dlna_name: dlnaName,
                compatibility_mode: compatibilityMode
            };
        });

        showLoading(btn, true, '正在保存');
        try {
            const resp = await fetch('./api/setting', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    mi_did: selected.join(','),
                    speakers: speakersData
                }),
            });
            await afterSave(resp, btn, document.getElementById('tip-save'), '保存音箱');
        } catch (e) {
            showLoading(btn, false, '保存音箱');
            showTip(document.getElementById('tip-save'), '保存失败，请再试一次', 'error');
        }
    }

    // 保存后：不用重启的马上生效；要重启的只在后台重启 DLNA / AirPlay，页面不刷新，
    // 一直看着服务状态，重启好了提示；只有改网页端口才整个程序重启、换到新地址
    async function afterSave(resp, btn, tip, label) {
        let data = {};
        try { data = await resp.json(); } catch (e) { /* 老版本回的不是 JSON */ }
        if (resp.status === 400) {
            showLoading(btn, false, label);
            showTip(tip, data.error || '设置有误，没有保存', 'error');
            return;
        }
        // 服务器出错（500、回的不是 JSON）：不能说“已保存”
        if (!resp.ok || data.ok === false) {
            showLoading(btn, false, label);
            showTip(tip, '保存失败：' + (data.error || ('服务器出错 ' + resp.status)), 'error');
            return;
        }
        const section = btn && btn.id === 'btn-save' ? 'selection'
            : (btn && btn.id === 'btn-save-experimental' ? 'experimental' : 'account');
        if (data.restart === true) {
            showTip(tip, '网页端口改了，程序正在重启，稍后自动打开新地址', 'info', 0);
            const port = data.web_port || location.port;
            setTimeout(() => {
                location.href = location.protocol + '//' + location.hostname + ':' + port + location.pathname;
            }, 10000);
            return;
        }
        if (data.restart === 'services') {
            const span = btn.querySelector('span');   // 再调 showLoading 会把按钮原来的字记成转圈
            if (span) span.textContent = '正在后台重启服务...';
            showTip(tip, '已保存，正在后台重启服务，几秒钟；正在放的会断一下', 'info', 0);
            const res = await waitServicesReady(60);
            showLoading(btn, false, label);
            await reloadSettingsInPlace(section);      // 先读回新设置（改动提示随之清掉），再说结果
            if (res.ok) {
                showTip(tip, '服务已重启好，设置已生效', 'success', 6000);
            } else if (res.error) {
                showTip(tip, '设置已保存，但服务没起来：' + res.error + '（改好后再保存一次会重试）', 'error', 0);
            } else {
                showTip(tip, '服务重启还没好，稍后刷新页面看看', 'error', 0);
            }
            return;
        }
        showLoading(btn, false, label);
        await reloadSettingsInPlace(section);
        showTip(tip, '已保存，马上生效', 'success');
    }

    // 「重启服务」：设置没变也在后台把 AirPlay / DLNA 重新起一遍（网页不动），好了在那一行说一声
    async function restartServicesNow() {
        const btn = document.getElementById('btn-restart-services');
        const desc = document.getElementById('restart-services-desc');
        const span = btn.querySelector('span');
        const old = desc.textContent;
        btn.disabled = true;
        span.textContent = '重启中…';
        desc.textContent = '正在后台重启 AirPlay 和 DLNA…';
        let msg;
        try {
            const resp = await fetch('./api/restart-services', { method: 'POST' });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok || !data.ok) {
                msg = '没重启：' + (data.error || ('服务器出错 ' + resp.status));
            } else {
                const res = await waitServicesReady(60);
                msg = res.ok ? '服务已重启好' : (res.error ? '重启了，但服务没起来：' + res.error
                                                          : '还在重启，稍后刷新页面看看');
            }
        } catch (e) {
            msg = '没重启：连不上 miair';
        }
        btn.disabled = false;
        span.textContent = '重启';
        desc.textContent = msg;
        setTimeout(() => { if (desc.textContent === msg) desc.textContent = old; }, 8000);
    }

    // 后台重启时每秒看一次服务状态：不在重启了就算做完了，再看有没有起来
    async function waitServicesReady(maxSec) {
        for (let i = 0; i < maxSec; i++) {
            await new Promise(r => setTimeout(r, 1000));
            try {
                const st = await (await fetch('./api/status')).json();
                if (!st.restarting) return { ok: !st.restart_error, error: st.restart_error || '' };
            } catch (e) { /* 网页本身没重启，偶尔出错就接着等 */ }
        }
        return { ok: false, error: '' };
    }

    // 不刷新页面，重新读设置和音箱列表（改动基准也一起更新，保存按钮回到浅蓝）。
    // 另一块改了还没保存的：留着用户填的，不冲掉
    async function reloadSettingsInPlace(saved) {
        const keepExp = saved !== 'experimental' && experimentalDirty() ? snapshotExperimental() : null;
        const keepSel = saved !== 'selection' && selectionDirty();
        // 刚存好的音箱这一块：基准作废，按存好的设置重画（不然页面上的值和旧基准比，一直算“有改动”）
        if (saved === 'selection') _initialSelectedDids = null;
        initialLoaded = false;
        _lastDeviceListAt = Date.now();
        await fetchSetting(!keepSel);
        // 读回失败（或没带回设备列表）时没人重画列表：就拿页面上现在的（也就是刚存进去的）当基准
        if (_initialSelectedDids === null) captureSelectionBaseline();
        if (keepExp) restoreExperimental(keepExp);
        refreshSaveButtons();
    }

    const EXPERIMENTAL_FIELDS = ['chk-auto-resume', 'input-resume-delay', 'input-default-volume',
        'chk-follow-volume', 'input-dlna-port', 'input-web-port',
        'input-airplay-mode', 'input-airplay2-offset', 'chk-bark', 'input-bark-server', 'input-bark-key'];
    function snapshotExperimental() {
        const snap = {};
        EXPERIMENTAL_FIELDS.forEach(id => {
            const e = document.getElementById(id);
            snap[id] = id.startsWith('chk-') ? e.checked : e.value;
        });
        return snap;
    }
    function restoreExperimental(snap) {
        EXPERIMENTAL_FIELDS.forEach(id => {
            const e = document.getElementById(id);
            if (id.startsWith('chk-')) e.checked = snap[id]; else e.value = snap[id];
        });
        refreshSteppers();
        const vd = document.getElementById('volume-display');
        if (vd) vd.textContent = snap['input-default-volume'] + '%';
        // 勾选框放回你没保存的值后，跟着它显示 / 隐藏的那几行也要重算（以前 Bark 勾着、下面几行却藏了）
        toggleBarkRows();
        toggleDefaultVolume();
        updateFoldHints();
    }

    async function loginXiaomi() {
        const btn = document.getElementById('btn-login');
        const tip = document.getElementById('tip-account');
        const uid = document.getElementById('input-userId').value.trim();
        const token = document.getElementById('input-passToken').value.trim();

        if (!uid || !token) {
            showTip(tip, '请输入完整的信息', 'error');
            return;
        }

        showLoading(btn, true, '正在保存');
        try {
            const resp = await fetch('./api/setting', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ cookie: `userId=${uid}; passToken=${token}` }),
            });
            await afterSave(resp, btn, tip, '保存');
        } catch (e) {
            showLoading(btn, false, '保存');
            showTip(tip, '保存失败，请再试一次', 'error');
        }
    }

    function experimentalValues() {
        return {
            auto_resume_on_interrupt: document.getElementById('chk-auto-resume').checked,
            resume_delay_seconds: intOrNull('input-resume-delay'),
            default_volume: intOrNull('input-default-volume'),
            follow_device_volume: document.getElementById('chk-follow-volume').checked,
            dlna_port: intOrNull('input-dlna-port'),
            web_port: intOrNull('input-web-port'),
            airplay_mode: document.getElementById('input-airplay-mode').value,
            airplay2_latency_offset: 0 - (parseFloat(document.getElementById('input-airplay2-offset').value) || 0),
            bark_enabled: document.getElementById('chk-bark').checked,
            bark_server: document.getElementById('input-bark-server').value.trim(),
            bark_key: document.getElementById('input-bark-key').value.trim(),
        };
    }

    function experimentalDirty() {
        if (!_initialFormValues) return false;
        const data = experimentalValues();
        return Object.keys(data).some(key => data[key] !== _initialFormValues[key]);
    }

    // 没改动时两个保存按钮是浅蓝、点不了；一改就变回深蓝（正在保存时不动它）
    function refreshSaveButtons() {
        [['btn-save', selectionDirty], ['btn-save-experimental', experimentalDirty]].forEach(([id, dirty]) => {
            const btn = document.getElementById(id);
            if (btn && !btn.classList.contains('busy')) btn.disabled = !dirty();
        });
        refreshRestartHints();
    }

    // 保存前就在按钮旁边说清楚：这次保存会不会重启服务
    function experimentalRestartNeed() {
        if (!_initialFormValues) return '';
        const data = experimentalValues();
        const changed = k => data[k] !== _initialFormValues[k];
        if (changed('web_port')) return '改了网页端口：保存后程序要整个重启，换新地址打开';
        if (['dlna_port', 'airplay_mode', 'airplay2_latency_offset'].some(changed)) {
            return '这几项保存后会在后台重启服务（几秒钟，正在放的会断一下），页面不用刷新';
        }
        return '';
    }
    function selectionRestartNeed() {
        if (_initialSelectedDids === null) return '';
        let names = false;
        document.querySelectorAll('.device-name-input').forEach(input => {
            const did = input.dataset.did;
            if (_initialDeviceNames && _initialDeviceNames[did] !== undefined && input.value !== _initialDeviceNames[did]) names = true;
        });
        if (names || selectedDids().sort().join(',') !== _initialSelectedDids) {
            return '换音箱或改名字保存后会在后台重启服务（几秒钟），页面不用刷新';
        }
        return '';
    }
    function refreshRestartHints() {
        [['tip-experimental', 'btn-save-experimental', experimentalRestartNeed],
         ['tip-save', 'btn-save', selectionRestartNeed]].forEach(([tipId, btnId, need]) => {
            const tip = document.getElementById(tipId);
            const btn = document.getElementById(btnId);
            if (!tip || !btn || btn.classList.contains('busy')) return;
            const hint = need();
            if (hint) {
                tip.textContent = hint;
                tip.className = 'tip active tip-info tip-hint';
            } else if (tip.classList.contains('tip-hint')) {
                tip.textContent = '';
                tip.className = 'tip';
            }
        });
    }
    ['input', 'change', 'click'].forEach(ev =>
        document.addEventListener(ev, () => setTimeout(refreshSaveButtons, 0)));

    // ---------- 秒数的 − / + ----------
    function _stepDecimals(step) { const s = String(step); return s.includes('.') ? s.split('.')[1].length : 0; }
    function refreshSteppers() {
        document.querySelectorAll('.stepper').forEach(st => {
            const inp = st.querySelector('input'); if (!inp) return;
            const v = parseFloat(inp.value), min = parseFloat(inp.min), max = parseFloat(inp.max);
            st.querySelectorAll('.stepper-btn').forEach(b => {
                const up = parseFloat(b.dataset.step) > 0;
                b.disabled = !isNaN(v) && (up ? (!isNaN(max) && v >= max) : (!isNaN(min) && v <= min));
            });
        });
    }
    function stepNumber(inp, dir) {
        const step = parseFloat(inp.step) || 1, min = parseFloat(inp.min), max = parseFloat(inp.max);
        let v = parseFloat(inp.value);
        if (isNaN(v)) v = !isNaN(min) ? min : 0;
        v = Math.round((v + dir * step) / step) * step;       // 对齐到步长，0.1 加来加去不出 0.30000000004
        if (!isNaN(min)) v = Math.max(min, v);
        if (!isNaN(max)) v = Math.min(max, v);
        inp.value = String(Number(v.toFixed(_stepDecimals(inp.step || 1))));   // 0 显示 0，不是 0.0 / -0
        inp.dispatchEvent(new Event('input', { bubbles: true }));
        inp.dispatchEvent(new Event('change', { bubbles: true }));
        refreshSteppers();
    }
    document.addEventListener('click', e => {
        const b = e.target.closest && e.target.closest('.stepper-btn');
        if (!b || b.disabled) return;
        const inp = b.parentElement.querySelector('input');
        if (inp) stepNumber(inp, parseFloat(b.dataset.step) > 0 ? 1 : -1);
    });
    document.addEventListener('input', e => { if (e.target.classList && e.target.classList.contains('stepper-input')) refreshSteppers(); });

    // Bark：关着时只留开关这一行
    function toggleBarkRows() {
        const on = document.getElementById('chk-bark').checked;
        document.querySelectorAll('.bark-row').forEach(r => { r.hidden = !on; });
    }
    document.addEventListener('change', e => { if (e.target && e.target.id === 'chk-bark') toggleBarkRows(); });

    async function testBark() {
        const btn = document.getElementById('btn-bark-test');
        const tip = document.getElementById('tip-bark-test');
        const key = document.getElementById('input-bark-key').value.trim();
        if (!key) { tip.textContent = '先填设备 Key'; tip.className = 'row-desc tip-error'; return; }
        btn.disabled = true;
        tip.textContent = '正在发…'; tip.className = 'row-desc';
        try {
            const r = await fetch('./api/bark/test', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ bark_server: document.getElementById('input-bark-server').value.trim(), bark_key: key }),
            });
            const d = await r.json();
            tip.textContent = d.ok ? '已发出，看看手机收到没有' : (d.message || '没发成');
            tip.className = 'row-desc ' + (d.ok ? 'tip-ok' : 'tip-error');
        } catch (e) {
            tip.textContent = '没发成，请再试一次'; tip.className = 'row-desc tip-error';
        }
        btn.disabled = false;
    }
    window.testBark = testBark;

    async function saveExperimental() {
        const btn = document.getElementById('btn-save-experimental');
        const tip = document.getElementById('tip-experimental');
        const data = experimentalValues();
        if (!experimentalDirty()) {
            showTip(tip, '没有变更的设置项', 'error');
            return;
        }
        // 端口空着、乱填、超范围：不提交（以前提交 NaN，存成 null 后 DLNA 再也起不来）
        for (const [key, label] of [['dlna_port', 'DLNA 端口'], ['web_port', '网页端口']]) {
            if (data[key] === null || data[key] < 1 || data[key] > 65535) {
                showTip(tip, `${label}要填 1-65535 的数字`, 'error');
                return;
            }
        }
        // 其它没填好的数字项不提交，服务端保持原值
        Object.keys(data).forEach(k => { if (data[k] === null) delete data[k]; });

        showLoading(btn, true, '正在保存');
        try {
            const resp = await fetch('./api/setting', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(data),
            });
            await afterSave(resp, btn, tip, '保存设置');
        } catch (e) {
            showLoading(btn, false, '保存设置');
            showTip(tip, '保存失败，请再试一次', 'error');
        }
    }

    async function fetchRenderers() {
        try {
            const resp = await fetch('./api/speakers');
            const speakers = await resp.json();
            renderRenderers(speakers);
        } catch (e) { }
    }

    function renderRenderers(speakers) {
        const container = document.getElementById('renderers-list');
        if (!speakers.length) {
            container.innerHTML = '<div class="empty">没有在播放</div>';
            return;
        }

        const stateMap = {
            'NO_MEDIA_PRESENT': '空闲',
            'STOPPED': '已停止',
            'PLAYING': '播放中',
            'PAUSED_PLAYBACK': '已暂停',
            'TRANSITIONING': '加载中'
        };

        let html = '';
        speakers.forEach(s => {
            const isPlaying = s.airplay_active || s.transport_state === 'PLAYING';
            // 只有在非空闲（有媒体、播放中、暂停等）时才显示标签
            const showBadge = s.airplay_active || (s.current_uri && s.transport_state !== 'NO_MEDIA_PRESENT');

            const info = getDeviceInfo(s.hardware);
            let source = s.airplay_active ? (s.airplay_client || '苹果设备') : formatSource(s.current_uri);
            if (s.airplay_active && s.airplay_source) source += ' · ' + s.airplay_source;

            html += `
            <div class="speaker-item">
                <div class="speaker-info">
                    <div class="speaker-header">
                        <span class="speaker-name">${escapeHtml(s.dlna_name)}</span>
                        ${showBadge ? `<span class="badge ${s.airplay_active ? 'badge-airplay' : 'badge-dlna'}">${s.airplay_active ? 'AirPlay' : 'DLNA'}</span>` : ''}
                    </div>
                    <div class="speaker-meta">${escapeHtml(info.model)} · ${escapeHtml(source ? '来自 ' + source : '暂无媒体')}</div>
                </div>
                <div class="speaker-status ${isPlaying ? 'playing' : ''}">
                    ${isPlaying ? '正在播放' : (stateMap[s.transport_state] || '待机')}
                </div>
            </div>`;
        });
        container.innerHTML = html;
    }

    function formatSource(uri) {
        if (!uri) return '';
        try {
            const host = new URL(uri).hostname;
            if (host.includes('qq.com')) return 'QQ音乐';
            if (host.includes('music.126.net') || host.includes('163.com')) return '网易云音乐';
            if (host.includes('kugou.com')) return '酷狗音乐';
            return host;
        } catch { return '外部音频'; }
    }

    // 扫码登录：拿二维码 → 长轮询（每次最多约 35 秒）直到确认 / 过期
    let _qrSid = null;
    async function startQrLogin() {
        const box = document.getElementById('qr-box');
        const status = document.getElementById('qr-status');
        _qrSid = null;
        box.innerHTML = '<div class="loading-spinner"></div>';
        status.textContent = '正在获取二维码...';
        try {
            const resp = await fetch('./api/qr/start', { method: 'POST' });
            const data = await resp.json();
            if (!data.ok) throw new Error(data.error || '获取二维码失败');
            _qrSid = data.sid;
            box.innerHTML = '';
            const img = document.createElement('img');
            img.alt = '小米登录二维码';
            img.src = data.image + '&t=' + Date.now();
            box.appendChild(img);
            status.textContent = '打开米家 App 扫一扫，在手机上确认';
            pollQrLogin(data.sid);
        } catch (e) {
            qrRetry(e.message || '获取二维码失败');
        }
    }

    function qrRetry(msg) {
        const box = document.getElementById('qr-box');
        box.innerHTML = '<button class="btn btn-primary" onclick="startQrLogin()">重新获取</button>';
        document.getElementById('qr-status').textContent = msg;
    }

    async function pollQrLogin(sid) {
        const status = document.getElementById('qr-status');
        while (_qrSid === sid && document.getElementById('modal-account').classList.contains('active')) {
            let data;
            try {
                const resp = await fetch('./api/qr/poll', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ sid }),
                });
                data = await resp.json();
            } catch (e) {
                await new Promise(r => setTimeout(r, 2000));
                continue;
            }
            if (_qrSid !== sid) return;
            if (data.state === 'confirmed') {
                if (data.restart === 'services') {
                    status.textContent = '登录成功，正在后台重启服务...';
                    const res = await waitServicesReady(60);
                    status.textContent = res.ok ? '登录成功，服务已重启好'
                        : (res.error ? '登录成功，但服务没起来：' + res.error
                                     : '登录成功，服务还在重启，稍后刷新页面看看');
                    await reloadSettingsInPlace('account');
                } else {
                    status.textContent = '登录成功，正在重启服务...';
                    setTimeout(() => location.reload(), 6000);
                }
                return;
            }
            if (data.state === 'expired' || data.state === 'failed') {
                _qrSid = null;
                qrRetry((data.message || '二维码已失效') + '，请重新获取');
                return;
            }
            status.textContent = data.message || '等待扫码';
        }
    }

    // UI Utils
    // 小米账号：已登录时窗口里先显示「已登录」，顶上按钮带绿点，免得以为还没登录
    let _account = { loggedIn: false, uid: '', devices: null };
    function renderAccountState(data) {
        const uid = (data.cookie || '').match(/userId=([^;]+)/);
        _account.loggedIn = !!data.has_account;
        _account.uid = uid ? uid[1] : '';
        if (Array.isArray(data.device_list)) _account.devices = data.device_list.length;
        const btn = document.getElementById('btn-account');
        btn.classList.toggle('logged-in', _account.loggedIn);
        btn.title = _account.loggedIn ? '小米账号（已登录）' : '小米账号（未登录）';
        document.getElementById('btn-account-text').textContent = _account.loggedIn ? '已登录' : '登录小米账号';
    }
    function setAccountView(showForm) {
        const logged = _account.loggedIn;
        const form = showForm || !logged;
        document.getElementById('account-state').hidden = form;
        document.getElementById('account-form').hidden = !form;
        document.getElementById('btn-login').hidden = !form;
        document.getElementById('account-modal-desc').textContent = form
            ? (logged ? '换成别的账号：扫码或手动填 Cookie' : '用米家 App 扫码登录，或手动填 Cookie')
            : '音箱就是从这个账号里找的';
        const parts = [];
        if (_account.uid) parts.push('账号 ' + _account.uid);
        if (_account.devices !== null) parts.push(`找到 ${_account.devices} 台音箱`);
        document.getElementById('account-desc').textContent = parts.join(' · ');
    }
    let _accountSwitching = false;
    function showAccountForm() {
        // 换账号：输入框里原来是旧账号打了码的内容，清空免得混着填
        _accountSwitching = true;
        document.getElementById('input-userId').value = '';
        document.getElementById('input-passToken').value = '';
        setAccountView(true);
    }
    function openAccountModal() {
        _accountSwitching = false;
        setAccountView(false);
        document.getElementById('modal-account').classList.add('active');
    }
    // ---- 网页登录（右上角锁形按钮）：看用户名、改用户名密码、退出 ----
    let _webLogin = { enabled: false, user: '' };
    let _webLoginForm = false;
    function renderWebLogin(data) {
        _webLogin = { enabled: !!data.login_enabled, user: data.login_user || '' };
        const btn = document.getElementById('btn-web-login');
        if (!btn) return;
        document.getElementById('btn-web-login-text').textContent = _webLogin.enabled ? _webLogin.user : '设密码';
        btn.title = _webLogin.enabled ? `网页登录：${_webLogin.user}` : '还没设密码，局域网里谁都能打开';
        btn.classList.toggle('unlocked', !_webLogin.enabled);
        // 没设密码时锁是开着的
        document.getElementById('lock-shackle').setAttribute('d',
            _webLogin.enabled ? 'M8 11V7a4 4 0 0 1 8 0v4' : 'M8 11V7a4 4 0 0 1 7.5-2');
    }
    function setWebLoginView(form) {
        _webLoginForm = form;
        const en = _webLogin.enabled;
        document.getElementById('web-login-state').hidden = form;
        document.getElementById('web-login-form').hidden = !form;
        document.getElementById('fg-web-current').hidden = !en;
        document.getElementById('btn-web-login-save').hidden = !form;
        document.getElementById('web-login-user').textContent = _webLogin.user;
        document.getElementById('web-login-modal-desc').textContent = !form ? '打开这个网页要用的账号'
            : en ? '改完以后，别的手机、电脑要用新密码重新登录'
            : '还没设密码，局域网里谁都能打开。设好以后打开这个网页要先登录';
        if (form) {
            ['input-web-current', 'input-web-new', 'input-web-new2'].forEach(id => document.getElementById(id).value = '');
            document.getElementById('input-web-user').value = _webLogin.user || 'admin';
            setTimeout(() => document.getElementById(en ? 'input-web-current' : 'input-web-new').focus(), 50);
        }
    }
    function openWebLoginModal() {
        setWebLoginView(!_webLogin.enabled);      // 没设密码直接出输入框
        document.getElementById('modal-web-login').classList.add('active');
    }
    function showWebLoginForm() { setWebLoginView(true); }
    function closeWebLoginModal() {
        document.getElementById('modal-web-login').classList.remove('active');
    }

    // ---------- 弹窗统一关闭：右上角 ×、点外面黑底、按 Esc ----------
    // 填了东西还没保存，先问一句，免得点歪了白填
    const _MODAL_CLOSE = {
        'modal-account': () => closeAccountModal(),
        'modal-web-login': () => closeWebLoginModal(),
        'modal-update': () => closeUpdateModal(),
        'modal-monitor': () => window.closeMonitorModal && window.closeMonitorModal(),
    };
    function _modalDirty(id) {
        const val = k => (document.getElementById(k) || {}).value || '';
        if (id === 'modal-account') {
            return !document.getElementById('account-form').hidden && !!(val('input-userId') || val('input-passToken'));
        }
        if (id === 'modal-web-login') {
            return _webLoginForm && !!(val('input-web-current') || val('input-web-new') || val('input-web-new2')
                || val('input-web-user') !== (_webLogin.user || 'admin'));
        }
        return false;
    }
    function requestCloseModal(id) {
        const x = document.querySelector('#' + id + ' .modal-close');
        if (x && x.disabled) return;                     // 正在更新之类，不许关
        if (_modalDirty(id) && !confirm('放弃修改？')) return;
        _MODAL_CLOSE[id]();
    }
    document.querySelectorAll('.modal-overlay').forEach(ov => {
        let downOnOverlay = false;                       // 在框里按下、拖到外面松开（选字）不算
        ov.addEventListener('pointerdown', e => { downOnOverlay = e.target === ov; });
        ov.addEventListener('click', e => {
            if (e.target === ov && downOnOverlay) requestCloseModal(ov.id);
            downOnOverlay = false;
        });
    });
    // 弹窗打开：焦点放进窗口（不弹键盘），关了回到打开它的按钮；开着时后面的页面不滚
    if (typeof MutationObserver !== 'undefined') document.querySelectorAll('.modal-overlay').forEach(ov => {
        new MutationObserver(() => {
            const on = ov.classList.contains('active');
            if (on === !!ov._on) return;
            ov._on = on;
            document.documentElement.classList.toggle('modal-open', !!document.querySelector('.modal-overlay.active'));
            const m = ov.querySelector('.modal');
            if (on) {
                ov._opener = document.activeElement;
                // 电脑上从打开它的按钮那里放大出来（手机是从底下滑上来，样式里定）
                const o = ov._opener;
                if (o && o !== document.body && o.getBoundingClientRect && !_isSheet()) {
                    const a = o.getBoundingClientRect(), b = m.getBoundingClientRect();
                    m.style.transformOrigin = Math.round(a.left + a.width / 2 - b.left) + 'px ' + Math.round(a.top + a.height / 2 - b.top) + 'px';
                } else {
                    m.style.transformOrigin = '';
                }
                m.setAttribute('tabindex', '-1');
                requestAnimationFrame(() => m.focus({ preventScroll: true }));
            } else if (ov._opener && ov._opener.isConnected && ov._opener !== document.body) {
                ov._opener.focus({ preventScroll: true });
            }
        }).observe(ov, { attributes: true, attributeFilter: ['class'] });
    });
    // ---- 手机上的弹窗：按住顶部往下拉关（apple-design：跟手、往上拉有阻力、按松手速度算会停在哪） ----
    const _sheetMQ = window.matchMedia ? window.matchMedia('(max-width: 480px)') : null;
    function _isSheet() { return !!(_sheetMQ && _sheetMQ.matches); }
    // 越拉越拉不动：真东西停下来之前会先慢下来
    function _rubberband(over, dim, c = 0.55) { return (over * dim * c) / (dim + c * Math.abs(over)); }
    // 按松手速度（px/s）算还会往前滑多远，和 iOS 滚动减速一样
    function _project(v, d = 0.998) { return (v / 1000) * d / (1 - d); }
    if (typeof document.querySelectorAll === 'function') document.querySelectorAll('.modal-overlay').forEach(ov => {
        const m = ov.querySelector && ov.querySelector('.modal');
        const head = m && m.querySelector('.modal-header');
        if (!head || !head.addEventListener) return;
        let drag = null, raf = 0;
        const paint = y => { cancelAnimationFrame(raf); raf = requestAnimationFrame(() => { m.style.transform = 'translateY(' + y + 'px)'; }); };
        head.addEventListener('pointerdown', e => {
            if (!_isSheet() || (e.button && e.button > 0) || e.target.closest('button, input, select, a')) return;
            drag = { id: e.pointerId, y0: e.clientY, h: m.offsetHeight, y: 0, hist: [[e.timeStamp, 0]] };
            head.setPointerCapture(e.pointerId);
            m.classList.add('dragging');                 // 拉的时候不走过渡，1:1 跟手
        });
        head.addEventListener('pointermove', e => {
            if (!drag || e.pointerId !== drag.id) return;
            const dy = e.clientY - drag.y0;
            drag.y = dy >= 0 ? dy : -_rubberband(-dy, drag.h);
            drag.hist.push([e.timeStamp, drag.y]);
            if (drag.hist.length > 6) drag.hist.shift();
            paint(drag.y);
        });
        const end = (e, cancelled) => {
            if (!drag || e.pointerId !== drag.id) return;
            const d = drag; drag = null;
            cancelAnimationFrame(raf);
            // 松手时的速度：最后一下移动离松手超过 80ms 就算停住了（速度 0，弹回）；
            // 否则看最后一下之前 100ms 内移动了多少
            const [t1, y1] = d.hist[d.hist.length - 1];
            const recent = d.hist.filter(([t]) => t1 - t <= 100);
            const [t0, y0] = recent[0];
            const v = (e.timeStamp - t1 > 80 || t1 - t0 <= 0) ? 0 : (y1 - y0) / (t1 - t0) * 1000;   // px/s，往下为正
            const landing = d.y + _project(v);
            m.style.transform = 'translateY(' + d.y + 'px)';
            m.classList.remove('dragging');
            // 接着手指的速度走完剩下的路：快甩就短，慢放就长（0.15～0.34 秒）
            // 和另外几个 App 的窗口一样：停住松手弹回，往下甩才关（甩的力度按落点算，轻轻一拨不算）
            const goClose = !cancelled && d.y > 0 && v > 150 && landing > d.h * 0.3;
            const rest = goClose ? d.h - d.y : Math.abs(d.y);
            const dur = Math.abs(v) > 50 ? Math.min(0.34, Math.max(0.15, rest / Math.abs(v))) : 0.34;
            m.style.transitionDuration = dur + 's';
            if (goClose) requestCloseModal(ov.id);       // 写了没保存的照样先问“放弃修改？”
            m.style.transform = '';                      // 关了就滑到底，没关就弹回原位，都从现在的位置接着走
            setTimeout(() => { m.style.transitionDuration = ''; }, dur * 1000 + 50);
        };
        head.addEventListener('pointerup', e => end(e, false));
        head.addEventListener('pointercancel', e => end(e, true));
    });
    const _FOCUSABLE = 'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
    document.addEventListener('keydown', e => {
        const open = [...document.querySelectorAll('.modal-overlay.active')].pop();
        if (!open) return;
        if (e.key === 'Escape') { requestCloseModal(open.id); return; }
        if (e.key === 'Tab') {                           // Tab 只在窗口里转，不跑到后面的页面
            const items = [...open.querySelectorAll(_FOCUSABLE)].filter(x => x.offsetParent !== null);
            if (!items.length) return;
            const first = items[0], last = items[items.length - 1], cur = document.activeElement;
            if (e.shiftKey && (cur === first || !open.contains(cur) || cur === open.querySelector('.modal'))) { e.preventDefault(); last.focus(); }
            else if (!e.shiftKey && (cur === last || !open.contains(cur))) { e.preventDefault(); first.focus(); }
        }
    });
    // 禁止缩放：iPhone Safari 不理 user-scalable=no，双指捏合要自己拦
    ['gesturestart', 'gesturechange'].forEach(t => document.addEventListener(t, e => e.preventDefault()));
    document.addEventListener('touchmove', e => { if (e.touches.length > 1) e.preventDefault(); }, { passive: false });
    async function saveWebLogin() {
        const tip = document.getElementById('tip-web-login');
        const btn = document.getElementById('btn-web-login-save');
        const user = document.getElementById('input-web-user').value.trim();
        const pw = document.getElementById('input-web-new').value;
        if (!user) return showTip(tip, '用户名不能空着', 'error');
        if (pw.length < 6) return showTip(tip, '新密码至少 6 位', 'error');
        if (pw !== document.getElementById('input-web-new2').value) return showTip(tip, '两次输的新密码不一样', 'error');
        showLoading(btn, true, '正在保存');
        try {
            const r = await fetch('./api/web-login', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    current_password: document.getElementById('input-web-current').value,
                    username: user, new_password: pw,
                }),
            });
            const d = await r.json().catch(() => ({}));
            if (!r.ok || !d.ok) { showTip(tip, d.error || '没改成功', 'error'); return; }
            renderWebLogin({ login_enabled: true, login_user: d.user });
            showTip(tip, '改好了', 'success');
            setTimeout(() => setWebLoginView(false), 800);
        } catch (e) {
            showTip(tip, '连不上服务', 'error');
        } finally {
            showLoading(btn, false, '保存');
        }
    }

    function closeAccountModal() {
        // 关了就不再等扫码结果：二维码也收起来（以前留着，再打开时扫了也没人去问结果，登录不上）
        if (_qrSid !== null || !document.getElementById('btn-qr-start')) {
            document.getElementById('qr-box').innerHTML =
                '<button class="btn btn-primary" id="btn-qr-start" onclick="startQrLogin()">扫码登录</button>';
            document.getElementById('qr-status').textContent = '打开米家 App，扫一扫二维码，在手机上确认即可';
        }
        _qrSid = null;
        document.getElementById('modal-account').classList.remove('active');
    }

    function showTip(el, msg, type, duration = 5000) {
        el.textContent = msg;
        el.className = `tip active tip-${type}`;
        // 上一条的“过几秒收起”作废，不然会把这一条（可能要一直显示）提前收掉
        if (el._tipTimer) { clearTimeout(el._tipTimer); el._tipTimer = null; }
        if (duration) el._tipTimer = setTimeout(() => { el._tipTimer = null; el.classList.remove('active'); }, duration);
    }

    function showLoading(btn, loading, text) {
        if (loading) {
            btn.classList.add('busy');
            btn.disabled = true;
            btn.dataset.original = btn.innerHTML;
            btn.innerHTML = `<div class="loading-spinner"></div> <span>${text}...</span>`;
        } else {
            btn.classList.remove('busy');
            btn.disabled = false;
            btn.innerHTML = btn.dataset.original || text;
        }
    }
    refreshSteppers();   // 打开页面先按默认值把到头的 − / + 变灰（读完设置后还会再刷一次）
