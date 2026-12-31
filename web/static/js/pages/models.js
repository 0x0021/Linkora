// ============ pages/models.js ============
// 「模型状态」页：展示本地重排(rerank)与嵌入(embedding)模型详情，
// 并轮询后端 /api/models/status 实时刷新 CPU / 内存 / GPU / 进程 资源占用。

let modelsPolling = null;

function startModelsPolling() {
    if (modelsPolling) return;
    modelsPolling = setInterval(loadModelsPage, 3000);
    loadModelsPage();
}

function stopModelsPolling() {
    if (modelsPolling) {
        clearInterval(modelsPolling);
        modelsPolling = null;
    }
}

// 格式化字节为易读单位（B/KB/MB/GB）
function fmtBytes(n) {
    if (n == null) return '-';
    const u = ['B', 'KB', 'MB', 'GB', 'TB'];
    let v = Number(n);
    let i = 0;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return (i === 0 ? v : v.toFixed(1)) + ' ' + u[i];
}

// 依据占用百分比返回配色档位（与系统主题一致）
function usageLevel(pct) {
    if (pct == null) return 'unknown';
    if (pct >= 90) return 'critical';
    if (pct >= 75) return 'warn';
    if (pct >= 50) return 'mid';
    return 'ok';
}

function badgeClass(state) {
    // 与 vector_status.js 的 state→badge 映射保持一致
    const map = {
        ready: 'success', loaded: 'success', idle: 'warning',
        pending: 'warning', downloading: 'warning', loading: 'warning',
        delegated: 'success', not_ready: 'warning',
        disabled: 'muted', error: 'error', unknown: 'muted', not_loaded: 'muted',
    };
    return map[state] || 'muted';
}

function badgeText(state) {
    const map = {
        ready: '已就绪', loaded: '已加载', idle: '待命中',
        pending: '等待中', downloading: '下载中', loading: '加载中',
        delegated: '运行中(worker)', not_ready: '未就绪',
        disabled: '已禁用', error: '错误', unknown: '未知', not_loaded: '未加载',
    };
    return map[state] || state || '-';
}

function renderModelCard(kind, d) {
    if (!d) d = {};
    const isEmb = kind === 'embedding';
    const title = isEmb ? '嵌入模型 (Embedding)' : '重排模型 (Rerank)';
    const icon = isEmb ? 'fa-brain' : 'fa-arrows-left-right';
    const enabled = d.enabled !== false; // rerank 默认视为开启态由 state 体现
    const state = d.state || 'unknown';
    const showProgress = isEmb && (state === 'downloading' || state === 'loading');

    const rows = [];
    rows.push(`<div class="mc-row"><span class="mc-label">模型名称</span><span class="mc-value">${escapeHtml(d.model || '-')}</span></div>`);
    if (isEmb) {
        rows.push(`<div class="mc-row"><span class="mc-label">提供方</span><span class="mc-value">${escapeHtml(d.provider || '-')}</span></div>`);
    }
    rows.push(`<div class="mc-row"><span class="mc-label">功能开关</span><span class="mc-value">${enabled ? '已开启' : '已关闭'}</span></div>`);
    if (d.offline !== null && d.offline !== undefined) {
        rows.push(`<div class="mc-row"><span class="mc-label">离线模式</span><span class="mc-value">${d.offline ? '是' : '否'}</span></div>`);
    }
    if (!isEmb) {
        rows.push(`<div class="mc-row"><span class="mc-label">已载入内存</span><span class="mc-value">${d.loaded ? '是' : '否'}</span></div>`);
        if (d.device) rows.push(`<div class="mc-row"><span class="mc-label">运行设备</span><span class="mc-value">${escapeHtml(d.device)}</span></div>`);
    }
    if (d.message) rows.push(`<div class="mc-row mc-msg"><span class="mc-value">${escapeHtml(d.message)}</span></div>`);

    const progressHtml = showProgress
        ? `<div class="mc-progress"><div class="mc-progress-bar" style="width:${Math.max(0, Math.min(100, d.progress || 0))}%"></div></div>`
        : '';

    return `
    <div class="model-card">
        <div class="mc-head">
            <div class="mc-title"><i class="fa-solid ${icon}"></i> ${title}</div>
            <span class="status-badge ${badgeClass(state)}">${badgeText(state)}</span>
        </div>
        <div class="mc-body">${rows.join('')}</div>
        ${progressHtml}
    </div>`;
}

function renderResourcePanel(sys) {
    if (!sys) sys = {};
    const cpu = sys.cpu_percent;
    const mem = sys.memory || {};
    const gpu = sys.gpu || {};
    const proc = sys.process || {};

    const cpuLevel = usageLevel(cpu);
    const memLevel = usageLevel(mem.percent);

    let gpuHtml;
    if (gpu.available && gpu.devices && gpu.devices.length) {
        // 过滤出有实际数据的设备；全部无数据时折叠为单行提示
        const devicesWithData = gpu.devices.filter(dev =>
            dev.utilization_percent != null || (dev.memory_total_bytes && dev.memory_total_bytes > 0)
        );
        if (devicesWithData.length) {
            gpuHtml = devicesWithData.map(dev => {
                const lvl = usageLevel(dev.utilization_percent);
                const util = dev.utilization_percent != null ? `${dev.utilization_percent}%` : 'N/A';
                const memPct = (dev.memory_total_bytes) ? Math.round((dev.memory_used_bytes || 0) / dev.memory_total_bytes * 100) : null;
                const memLvl = usageLevel(memPct);
                return `
            <div class="gpu-card">
                <div class="gpu-head"><i class="fa-solid fa-microchip"></i> ${escapeHtml(dev.name || ('GPU ' + dev.index))}
                    <span class="gpu-backend">${escapeHtml(gpu.backend || '')}</span></div>
                <div class="meter">
                    <div class="meter-head"><span>利用率</span><span>${util}</span></div>
                    <div class="meter-track"><div class="meter-fill lvl-${lvl}" style="width:${dev.utilization_percent != null ? dev.utilization_percent : 0}%"></div></div>
                </div>
                <div class="meter">
                    <div class="meter-head"><span>显存</span><span>${fmtBytes(dev.memory_used_bytes)} / ${fmtBytes(dev.memory_total_bytes)}</span></div>
                    <div class="meter-track"><div class="meter-fill lvl-${memLvl}" style="width:${memPct != null ? memPct : 0}%"></div></div>
                </div>
            </div>`;
            }).join('');
        } else {
            // 设备存在但无可读指标（如 Apple Silicon MPS），折叠为一行
            const names = gpu.devices.map(d => escapeHtml(d.name || ('GPU ' + d.index))).join('、');
            gpuHtml = `<div class="gpu-compact"><i class="fa-solid fa-microchip"></i> GPU：${names}（${escapeHtml(gpu.backend || '')}，暂无占用指标）</div>`;
        }
    } else {
        gpuHtml = `<div class="gpu-none"><i class="fa-solid fa-circle-info"></i> 未检测到 GPU（${escapeHtml(gpu.reason || '当前环境无可用 GPU 库')}）</div>`;
    }

    return `
    <div class="resource-panel">
        <div class="rp-title"><i class="fa-solid fa-gauge-high"></i> 运行时资源占用</div>
        <div class="rp-grid">
            <div class="meter-card">
                <div class="meter">
                    <div class="meter-head"><span><i class="fa-solid fa-microchip"></i> CPU</span><span>${cpu != null ? cpu + '%' : 'N/A'}</span></div>
                    <div class="meter-track"><div class="meter-fill lvl-${cpuLevel}" style="width:${cpu != null ? cpu : 0}%"></div></div>
                    <div class="meter-sub">${sys.cpu_count_physical || '?'} 物理核 / ${sys.cpu_count_logical || '?'} 逻辑核</div>
                </div>
            </div>
            <div class="meter-card">
                <div class="meter">
                    <div class="meter-head"><span><i class="fa-solid fa-memory"></i> 内存</span><span>${mem.percent != null ? mem.percent + '%' : 'N/A'}</span></div>
                    <div class="meter-track"><div class="meter-fill lvl-${memLevel}" style="width:${mem.percent != null ? mem.percent : 0}%"></div></div>
                    <div class="meter-sub">${fmtBytes(mem.used_bytes)} / ${fmtBytes(mem.total_bytes)}</div>
                </div>
            </div>
        </div>
        <div class="gpu-section">
            <div class="gpu-section-title"><i class="fa-solid fa-server"></i> GPU</div>
            ${gpuHtml}
        </div>
        <div class="proc-line">
            <i class="fa-solid fa-gear"></i> 托管进程：PID ${proc.pid != null ? proc.pid : '-'}
            ${proc.name ? '· ' + escapeHtml(proc.name) : ''}
            ${proc.cpu_percent != null ? '· CPU ' + proc.cpu_percent + '%' : ''}
            ${proc.memory_rss_bytes != null ? '· 内存 ' + fmtBytes(proc.memory_rss_bytes) : ''}
            ${proc.num_threads != null ? '· 线程 ' + proc.num_threads : ''}
        </div>
    </div>`;
}

// ============ 语音转写模型卡（TinyASR） ============
// 状态数据来自 /api/models/status 的 asr 段；在线试转写走 /api/asr/test（上传音频）。
let _asrData = null;
const _asrTest = {
    file: null, fileName: '', loading: false, done: false,
    text: '', elapsedMs: null, error: '',
};

/** 带签名比对地更新某个容器：内容未变不触碰 DOM（避免 3s 轮询打断文件选择/输入）。 */
function _patchModelsBlock(id, html) {
    const host = document.getElementById(id);
    if (!host) return;
    if (host.getAttribute('data-sig') === html) return;
    host.innerHTML = html;
    host.setAttribute('data-sig', html);
}

function refreshAsrCard() {
    if (!_asrData) return;
    _patchModelsBlock('models-asr-card', renderAsrCard(_asrData));
}

function renderAsrCard(d) {
    if (!d) d = {};
    const state = d.state || 'unknown';
    const checks = d.checks || {};
    const depNames = { ffmpeg: 'ffmpeg', cli: 'tinyasr-cli', model: 'zh.tzf 模型', vad: 'silero_vad.onnx' };
    const depHtml = Object.keys(depNames).map(k => {
        const ok = !!checks[k];
        return `<span class="asr-dep ${ok ? 'is-ok' : 'is-missing'}">${ok ? '✓' : '✗'} ${depNames[k]}</span>`;
    }).join('');
    const platNames = { dingtalk: '钉钉', feishu: '飞书', wecom: '企业微信' };
    const platforms = d.platforms || {};
    const platHtml = Object.keys(platforms).map(pid =>
        `<span class="asr-plat ${platforms[pid] ? 'is-on' : 'is-off'}">${escapeHtml(platNames[pid] || pid)} ${platforms[pid] ? '开' : '关'}</span>`
    ).join('');

    const rows = [];
    rows.push(`<div class="mc-row"><span class="mc-label">模型名称</span><span class="mc-value">${escapeHtml(d.model || '-')}</span></div>`);
    rows.push(`<div class="mc-row"><span class="mc-label">运行方式</span><span class="mc-value">${escapeHtml(d.runtime || '-')}</span></div>`);
    rows.push(`<div class="mc-row"><span class="mc-label">识别语言</span><span class="mc-value">${escapeHtml(d.lang || 'zh')}</span></div>`);
    rows.push(`<div class="mc-row"><span class="mc-label">模型体积</span><span class="mc-value">${d.size_bytes ? fmtBytes(d.size_bytes) : '-'}</span></div>`);
    rows.push(`<div class="mc-row"><span class="mc-label">模型目录</span><span class="mc-value">${escapeHtml(d.model_dir || '-')}</span></div>`);
    if (d.timeout_seconds != null) {
        rows.push(`<div class="mc-row"><span class="mc-label">单步超时</span><span class="mc-value">${escapeHtml(String(d.timeout_seconds))} s</span></div>`);
    }
    rows.push(`<div class="mc-row"><span class="mc-label">平台开关</span><span class="mc-value asr-plats">${platHtml || '-'}</span></div>`);
    rows.push(`<div class="mc-row"><span class="mc-label">运行时依赖</span><span class="mc-value asr-deps">${depHtml}</span></div>`);
    if (d.message) rows.push(`<div class="mc-row mc-msg"><span class="mc-value">${escapeHtml(d.message)}</span></div>`);

    let installHtml = '';
    if (state === 'not_ready') {
        installHtml = `<div class="asr-install"><i class="fa-solid fa-triangle-exclamation"></i>
            <span>缺少：${escapeHtml((d.missing || []).join('、') || '运行依赖')}，在服务器执行</span>
            <code class="asr-cmd">${escapeHtml(d.install_hint || 'bash scripts/setup_tinyasr.sh')}</code>
            <button type="button" class="btn btn-sm asr-copy-btn" data-action="asrCopyInstallCmd" title="复制安装命令"><i class="fa-solid fa-copy"></i> 复制</button>
        </div>`;
    } else if (state === 'disabled') {
        installHtml = `<div class="asr-install asr-install--muted"><i class="fa-solid fa-circle-info"></i>
            <span>语音转写已关闭，可在「系统配置 → 轮询高级 → 语音转写」启用。</span>
        </div>`;
    }

    const maxMb = Math.round((d.max_upload_bytes || 10 * 1024 * 1024) / 1024 / 1024);
    const t = _asrTest;
    const canTest = state === 'ready';
    const fileLabel = t.fileName
        ? `已选择：${escapeHtml(t.fileName)}`
        : `选择音频文件（≤${maxMb} MB，amr / mp3 / wav / opus / m4a …）`;
    let resultHtml = '';
    if (t.loading) {
        resultHtml = '<div class="asr-test-result asr-test-pending"><i class="fa-solid fa-spinner fa-spin"></i> 转写中…</div>';
    } else if (t.error) {
        resultHtml = `<div class="asr-test-result asr-test-error"><i class="fa-solid fa-triangle-exclamation"></i> ${escapeHtml(t.error)}</div>`;
    } else if (t.done) {
        resultHtml = `<div class="asr-test-result">
            <div class="asr-test-meta">${escapeHtml(t.fileName || '')} · 耗时 ${t.elapsedMs != null ? escapeHtml(String(t.elapsedMs)) + ' ms' : '-'}</div>
            <div class="asr-test-text">${escapeHtml(t.text || '（未识别到有效语音）')}</div>
        </div>`;
    }
    const disabledAttr = canTest ? '' : ' disabled';
    const runDisabled = (!canTest || t.loading || !t.fileName) ? ' disabled' : '';
    const testHtml = `<div class="asr-test">
        <div class="asr-test-row">
            <label class="asr-file-btn${canTest ? '' : ' is-disabled'}" title="选择本地音频试转写"><i class="fa-solid fa-file-audio"></i> ${fileLabel}
                <input type="file" id="asr-test-file" class="asr-file-input" accept=".amr,.mp3,.wav,.opus,.ogg,.m4a,.aac,.flac,.webm,.mp4,audio/*" data-action="asrFileChosen" data-args='["@el"]'${disabledAttr}>
            </label>
            <button type="button" class="btn btn-sm btn-primary asr-run-btn" data-action="asrRunTest"${runDisabled}>${t.loading ? '转写中…' : '试转写'}</button>
        </div>
        ${resultHtml}
        <div class="asr-test-note">走真实语音链路（ffmpeg → tinyasr-cli）本地识别，文件仅用于本次试转写，用完即删。</div>
    </div>`;

    return `<div class="model-card model-card--asr">
        <div class="mc-head">
            <div class="mc-title"><i class="fa-solid fa-microphone-lines"></i> 语音转写模型 (TinyASR)</div>
            <span class="status-badge ${badgeClass(state)}">${badgeText(state)}</span>
        </div>
        <div class="mc-body">${rows.join('')}</div>
        ${installHtml}
        ${testHtml}
    </div>`;
}

function asrFileChosen(input) {
    const f = input && input.files && input.files[0];
    if (!f) return;
    _asrTest.file = f;
    _asrTest.fileName = f.name;
    _asrTest.done = false;
    _asrTest.text = '';
    _asrTest.elapsedMs = null;
    _asrTest.error = '';
    refreshAsrCard();
}

async function asrRunTest() {
    const t = _asrTest;
    if (t.loading) return;
    if (!t.file) {
        showToast('请先选择音频文件', 'warning');
        return;
    }
    const maxBytes = (_asrData && _asrData.max_upload_bytes) || 10 * 1024 * 1024;
    if (t.file.size > maxBytes) {
        showToast(`音频文件超过 ${Math.round(maxBytes / 1024 / 1024)}MB 上限`, 'error');
        return;
    }
    t.loading = true;
    t.done = false;
    t.error = '';
    t.text = '';
    t.elapsedMs = null;
    refreshAsrCard();
    try {
        const fd = new FormData();
        fd.append('file', t.file, t.file.name);
        const r = await api.upload('/api/asr/test', fd);
        if (r && r.success) {
            t.text = r.text || '';
            t.elapsedMs = r.elapsed_ms;
            t.done = true;
        } else {
            t.error = (r && typeof r.error === 'string' && r.error)
                || (r && typeof r.detail === 'string' && r.detail)
                || '转写失败';
        }
    } catch (e) {
        t.error = (e && e.message) || '转写请求失败';
    } finally {
        t.loading = false;
        refreshAsrCard();
    }
}

async function asrCopyInstallCmd() {
    const cmd = (_asrData && _asrData.install_hint) || 'bash scripts/setup_tinyasr.sh';
    let copied = false;
    try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(cmd);
            copied = true;
        }
    } catch (_) {
        copied = false;
    }
    if (!copied) {
        // 非安全上下文（http 内网）没有 clipboard API：退回临时 textarea + execCommand
        try {
            const ta = document.createElement('textarea');
            ta.value = cmd;
            ta.style.position = 'fixed';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.select();
            copied = document.execCommand('copy');
            document.body.removeChild(ta);
        } catch (_) {
            copied = false;
        }
    }
    showToast(copied ? '已复制安装命令' : `复制失败，请手动执行：${cmd}`, copied ? 'success' : 'error');
}

async function loadModelsPage() {
    const body = document.getElementById('models-body');
    if (!body) return;
    try {
        const r = await api.fetch('/api/models/status');
        if (!r || r.error) {
            body.innerHTML = `<div class="models-error"><i class="fa-solid fa-triangle-exclamation"></i> 无法获取模型状态（${r && r.error ? escapeHtml(r.error) : '未知错误'}）</div>`;
            return;
        }
        // 一次性搭骨架，之后只按块比对更新：资源仪表每 3s 刷新，
        // ASR 卡片带文件选择/试转写交互，内容未变时不重绘 DOM。
        if (!document.getElementById('models-card-embedding')) {
            body.innerHTML = `
                <div class="models-cards" id="models-cards">
                    <div id="models-card-embedding"></div>
                    <div id="models-card-rerank"></div>
                    <div id="models-asr-card" class="models-asr-host"></div>
                </div>
                <div id="models-resources"></div>
                <div class="models-foot" id="models-foot"></div>`;
        }
        _patchModelsBlock('models-card-embedding', renderModelCard('embedding', r.embedding));
        _patchModelsBlock('models-card-rerank', renderModelCard('rerank', r.rerank));
        _asrData = r.asr || null;
        refreshAsrCard();
        _patchModelsBlock('models-resources', renderResourcePanel(r.system));
        _patchModelsBlock('models-foot', `最后更新：${formatTsLocal(new Date(r.timestamp).toISOString())}`);
    } catch (e) {
        // 瞬时网络错误：保留上一次内容，仅提示
        if (body.innerHTML.indexOf('models-error') === -1) {
            body.innerHTML = `<div class="models-error"><i class="fa-solid fa-triangle-exclamation"></i> 状态刷新失败，将自动重试…</div>`;
        }
    }
}

window.loadModelsPage = loadModelsPage;
window.startModelsPolling = startModelsPolling;
window.stopModelsPolling = stopModelsPolling;
window.asrFileChosen = asrFileChosen;
window.asrRunTest = asrRunTest;
window.asrCopyInstallCmd = asrCopyInstallCmd;
window.refreshAsrCard = refreshAsrCard;
window.renderAsrCard = renderAsrCard;
