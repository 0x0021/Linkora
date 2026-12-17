// v2026-07-12-2343 — cache bust (fix api.js syntax)

// 使用 api.js 中已创建的全局实例（避免重复创建）
const api = window.api || new ApiClient();

// ============ Linkora 统一命名空间 + 事件委托（Phase 0 解锁层）============
// 渐进式收敛散落的 window.X 全局桥接与模板内联 onclick：
//   模板按钮改用 data-action="fn" data-args='[...]'（见 scripts/migrate_inline_onclick.mjs），
//   点击由下方 document 级委托分发到 window.Linkora.actions[fn] 或 window[fn]（兼容遗留全局）。
//   data-args 中的 "@el" 表示“被点击元素本身”，等价旧 onclick 里的 this。
//   委托仅做分发，不调用 preventDefault（保留与原内联 onclick 完全等价的行为，
//   避免破坏复选框等表单控件原生逻辑；详见下方分发函数内的说明）。
(function () {
  // 注意：页面脚本（dashboard/messages/persona/cost_quality）会先以
  // `window.Linkora = window.Linkora || {}` 创建无 actions 的命名空间，
  // 这里必须补齐 actions，而不是依赖 `|| { actions: {} }` 的默认值——
  // 否则 L.actions 为 undefined，register('pager-go') 抛错并中断整个 IIFE，
  // 事件委托（document click 分发）将永远挂不上，全站 data-action 按钮失效。
  window.Linkora = window.Linkora || {};
  if (!window.Linkora.actions) window.Linkora.actions = {};
  const L = window.Linkora;

  // 统一动作分发：把 data-action / data-args 映射到已注册动作或全局函数，
  // 用于替代散落的 inline onclick/onchange/oninput/onkeydown（配合去除 CSP 'unsafe-inline'）。
  // 占位符：
  //   "@el"        -> 触发元素自身（等价于旧 onclick 里的 this）
  //   "@event"     -> 触发事件对象（等价于旧 onclick 里的 event）
  //   "@attr:NAME" -> el.getAttribute('data-NAME')（等价 this.dataset.NAME 作为字符串参数）
  //   "@prop:NAME" -> el[NAME]（等价 this.checked / this.value 等属性读取）
  // attr 允许换用其他 data-* 属性名：同一元素可按不同事件分发到不同动作
  // （如上传拖拽区 data-dragover / data-dragleave / data-drop，输入框 data-keydown）。
  function runAction(e, attr) {
    attr = attr || 'data-action';
    const el = e.target && e.target.closest ? e.target.closest('[' + attr + ']') : null;
    if (!el) return;
    const action = el.getAttribute(attr);
    if (!action) return;
    let args = [];
    if (el.dataset.args) {
      try { args = JSON.parse(el.dataset.args); }
      catch (_) {
        // 不静默：data-args 坏值（如历史 bug 的字面量拼接渲染出 data-args='['），
        // 动作将收到空参数，必须有 console 痕迹可查。
        args = [];
        console.warn('[Linkora] data-args JSON.parse 失败:', action, JSON.stringify(el.dataset.args));
      }
    }
    if (!Array.isArray(args)) args = [];
    args = args.map((a) => {
      if (a === '@el') return el;
      if (a === '@event') return e;
      if (typeof a === 'string' && a.indexOf('@attr:') === 0) return el.getAttribute('data-' + a.slice(6));
      if (typeof a === 'string' && a.indexOf('@prop:') === 0) return el[a.slice(6)];
      return a;
    });
    const fn = (L.actions && L.actions[action]) || window[action];
    if (typeof fn !== 'function') {
      console.warn('[Linkora] 未找到 action 处理器:', action);
      return;
    }
    if (el.hasAttribute('data-stop-propagation')) e.stopPropagation();
    // <a href="#"> 阻止默认的 # 跳转（等价于旧 onclick 的 return false）；
    // 其余（复选框/表单/按钮）保留原生默认行为，避免 toggleAll 等读不到翻转后的 checked。
    if (e.type === 'click' && el.tagName === 'A' && el.getAttribute('href') === '#') e.preventDefault();
    try { fn.apply(el, args); } catch (err) { console.error('[Linkora] action 执行失败:', action, err); }
  }
  // click：覆盖绝大多数按钮/行点击
  document.addEventListener('click', (e) => runAction(e), false);
  // change/input/click 三通道分流：旧内联 oninput 的载体（text/search 输入框、
  // range 滑块）只在 input 分发——若 change 也分发，失焦/松手时会重复触发一次；
  // 旧内联 onchange 的载体（select/file）只在 change 分发；checkbox/radio 的旧内联
  // 是 onclick 或 onchange，统一走 click 通道（click 时 checked 已是翻转后的新值，
  // 键盘空格切换同样会派发 click），避免 input+change+click 三连发。
  document.addEventListener('change', function (e) {
    const t = e.target;
    // 只服务 select/file：text/search/range/textarea 的旧内联是 oninput（走 input 通道）；
    // checkbox/radio 的旧内联是 onclick 或 onchange，统一走 click 通道（click 时 checked
    // 已是翻转后的新值，键盘空格切换同样会派发 click），避免多事件各发一次。
    if (t && !(t.tagName === 'SELECT' || (t.tagName === 'INPUT' && t.type === 'file'))) return;
    runAction(e);
  }, false);
  document.addEventListener('input', function (e) {
    const t = e.target;
    // select/file 走 change、checkbox/radio 走 click，这里跳过防双发。
    // file input 尤其关键：选完文件浏览器会同时派发 input + change，
    // 若不在此排除，handleBatchFileSelect 会被调用两次（同一文件入列两遍）。
    if (t && (t.tagName === 'SELECT' || t.type === 'checkbox' || t.type === 'radio' ||
      (t.tagName === 'INPUT' && t.type === 'file'))) return;
    runAction(e);
  }, false);
  // 拖拽：覆盖批量上传拖拽区（原 ondragover/ondragleave/ondrop 内联）。
  // 用 data-dragover / data-dragleave / data-drop 分别指定动作，data-args 传 '@event'。
  ['dragover', 'dragleave', 'drop'].forEach(function (t) {
    document.addEventListener(t, function (e) { runAction(e, 'data-' + t); }, false);
  });
  // submit：覆盖表单 onsubmit（如登录框）。用独立 data-submit 属性而非 data-action——
  // 表单若挂 data-action，form 内任意元素的 click 冒泡到表单都会命中委托、误触发动作
  // （表现为「点一下登录输入框就报请输入用户名密码」）。仅拦截带 data-submit 的表单
  // 并统一 preventDefault（等价原内联 "event.preventDefault(); doLogin(); return false;"）。
  document.addEventListener('submit', function (e) {
    const f = e.target && e.target.closest ? e.target.closest('[data-submit]') : null;
    if (!f) return;
    e.preventDefault();
    runAction(e, 'data-submit');
  }, false);
  // 图片加载失败兜底（替代 inline onerror）：带 data-fallback-onerror 的 img
  // 加载失败时隐藏自身并显示紧邻的兄弟兜底元素。
  window.addEventListener('error', function (e) {
    const t = e.target;
    if (t && t.tagName === 'IMG' && t.hasAttribute('data-fallback-onerror')) {
      t.style.display = 'none';
      const sib = t.nextElementSibling;
      if (sib) sib.style.display = 'flex';
    }
  }, true);

  // 键盘可达性：非原生按钮元素（<div role="button"> 等）以 Enter / Space 等价一次点击。
  // 替代模板里散落的内联 onkeydown（如上传区 upload-area）——对所有同类元素通用。
  // 原生 <button>/<a> 已自带 Enter/Space 激活，跳过以免重复触发。
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
      const el = e.target && e.target.closest ? e.target.closest('[role="button"][data-action]') : null;
      if (el && el.tagName !== 'BUTTON' && el.tagName !== 'A') {
        e.preventDefault();
        el.click();
        return;
      }
    }
    // 显式键盘动作：data-keydown="fn" 等价旧内联 onkeydown。绝大多数旧内联是
    // "if(event.key==='Enter')fn()" 形态——若不设守卫，打字每个键都会触发
    // （曾致技能搜索框每敲一个字符就调 installSkill）。故默认仅 Enter 触发，
    // 并 preventDefault（防输入框在 form 内时回车误提交）；需要接收全部按键
    // 的处理函数（如 RAG 输入框 handleChatKeydown 自行判断 Enter/Shift+Enter）
    // 用 data-keydown-keys="*" 声明，事件对象通过 data-args='["@event"]' 原样传入。
    const holder = e.target && e.target.closest ? e.target.closest('[data-keydown]') : null;
    if (!holder) return;
    if (holder.getAttribute('data-keydown-keys') !== '*') {
      if (e.key !== 'Enter') return;
      e.preventDefault();
    }
    runAction(e, 'data-keydown');
  }, false);

  L.register = function (name, fn) { L.actions[name] = fn; return fn; };

  // 通用动作：触发同页某元素的 click（替代内联 document.getElementById('x').click()，
  // 例如上传区/拖拽提示触发隐藏的 file input）
  L.register('triggerClick', function (id) {
    const t = document.getElementById(id);
    if (t) t.click();
  });

  // 聚合常用入口（保留 window.X 全部向后兼容）
  L.api = api;
  L.store = window.store;
  L.switchPage = switchPage;
  L.showToast = showToast;
  L.debounce = debounce;
  // 翻页：替代 renderPager 内联 onclick + window.__pagerCb 回调注册
  L.register('pager-go', function () {
    renderPager_go(this.dataset.pid, Number(this.dataset.page), Number(this.dataset.ps));
  });
})();

let currentPage = 'dashboard';
let selectedKeywordIds = new Set();


// ============ 图片签名 token（替代 Basic Auth，兼容 <img src>） ============
// 后端 /api/image/ 已不再信任 Basic Auth（<img> 浏览器不自动带头），
// 改为校验 ?it= 签名 token。前端在已认证状态下领取并缓存，拼到图片 URL。
let _imgTok = { v: '', exp: 0 };
async function refreshImageToken() {
    try {
        const r = await api.getImageToken();
        if (r && r.token) {
            _imgTok = { v: r.token, exp: Date.now() + Math.max(0, (r.ttl || 300) * 1000 - 10000) };
        }
    } catch (e) { /* 保留旧 token，下次轮询再试 */ }
}
// 启动即拉取，并每 4 分钟刷新（token TTL 5 分钟）。登出后不再请求，避免持续 401。
refreshImageToken();
setInterval(() => { if (api.isAuthenticated()) refreshImageToken(); }, 4 * 60 * 1000);

// Chart.js 实例缓存
let _messageTrendChart = null;
let _msgTypeChart = null;


// ============ 图表主题适配（暗色/浅色自动切换） ============
function chartTheme() {
    const dark = document.documentElement.getAttribute('data-theme') === 'dark';
    return dark ? {
        grid: 'rgba(148, 163, 184, 0.14)',
        tick: 'rgba(226, 232, 240, 0.70)',
        legendText: 'rgba(226, 232, 240, 0.88)',
        tooltipBg: 'rgba(15, 23, 42, 0.95)',
        tooltipText: '#e2e8f0',
        tooltipBorder: 'rgba(148, 163, 184, 0.25)',
    } : {
        grid: 'rgba(100, 116, 139, 0.16)',
        tick: 'rgba(71, 85, 105, 0.90)',
        legendText: 'rgba(51, 65, 85, 0.90)',
        tooltipBg: 'rgba(255, 255, 255, 0.97)',
        tooltipText: '#1e293b',
        tooltipBorder: 'rgba(148, 163, 184, 0.30)',
    };
}

// 刷新所有已渲染图表的主题配色（主题切换时调用，无动画避免闪烁）
function refreshChartsTheme() {
    const ct = chartTheme();
    const charts = [_messageTrendChart, _msgTypeChart];
    try { if (typeof toolCallsChart !== 'undefined' && toolCallsChart) charts.push(toolCallsChart); } catch (e) {}
    charts.filter(Boolean).forEach(ch => {
        if (ch.options && ch.options.scales) {
            ['x', 'y'].forEach(ax => {
                const s = ch.options.scales[ax];
                if (!s) return;
                if (s.grid) s.grid.color = ct.grid;
                if (s.ticks) s.ticks.color = ct.tick;
            });
        }
        if (ch.options && ch.options.plugins) {
            const p = ch.options.plugins;
            if (p.legend && p.legend.labels) p.legend.labels.color = ct.legendText;
            if (p.tooltip) {
                p.tooltip.backgroundColor = ct.tooltipBg;
                p.tooltip.titleColor = ct.tooltipText;
                p.tooltip.bodyColor = ct.tooltipText;
                p.tooltip.borderColor = ct.tooltipBorder;
                p.tooltip.borderWidth = 1;
            }
        }
        ch.update('none');
    });
}

// 监听主题变化（由 theme.js 派发），同步刷新图表配色
window.addEventListener('dt-theme-change', refreshChartsTheme);

function formatTime(timestamp) {
    if (!timestamp) return '-';
    return new Date(timestamp).toLocaleString('zh-CN', {
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit'
    });
}

function showToast(message, type = 'success') {
    const toast = document.getElementById('toast');
    if (!toast) return;
    // 错误提示脱敏收口：后端 4xx detail / CLI stderr / 异常原文经这里统一净化，
    // 剥离内部路径、堆栈与凭据并限长；正常业务文案不受影响。
    const text = typeof window.safeErrorText === 'function'
        ? window.safeErrorText(message) : message;
    toast.textContent = text;
    toast.className = `toast show ${type}`;
    toast.setAttribute('role', type === 'error' ? 'alert' : 'status');
    setTimeout(() => { toast.className = 'toast'; toast.setAttribute('role', 'status'); }, 3000);
}
// 暴露到 window，供按页拆分的模块（如 persona.js）复用，避免 fallback 到 console
window.showToast = showToast;

// ── 统一翻页渲染器 ──
// 用法：renderPager('容器id', { total, page, pageSize }, (page) => { ...加载第page页... })
// 渲染与决策追踪一致的 Bootstrap .pagination（带省略号页码），三处列表（死信/草稿/文档）共用。
// total=0 或单页时返回空字符串（不渲染翻页条）。page 从 1 开始。
function renderPager(containerId, { total = 0, page = 1, pageSize = 20 } = {}, onPage) {
    const container = document.getElementById(containerId);
    if (!container) return '';
    const totalPages = Math.max(1, Math.ceil(total / pageSize));
    if (totalPages <= 1) {
        container.innerHTML = '';
        return '';
    }
    // 改用 data-action（由 app.js 顶部事件委托分发），不再内联 onclick + window.__pagerCb
    const go = (p) => `data-action="pager-go" data-pid="${containerId}" data-page="${p}" data-ps="${pageSize}"`;
    const delta = 2;
    const rangeStart = Math.max(1, page - delta);
    const rangeEnd = Math.min(totalPages, page + delta);

    let html = '<nav aria-label="分页"><ul class="pagination pagination-sm">';
    html += `<li class="page-item ${page <= 1 ? 'disabled' : ''}"><a class="page-link" href="#" ${page > 1 ? go(page - 1) : ''}>&laquo;</a></li>`;
    if (rangeStart > 1) {
        html += `<li class="page-item"><a class="page-link" href="#" ${go(1)}>1</a></li>`;
        if (rangeStart > 2) html += '<li class="page-item disabled"><span class="page-link">…</span></li>';
    }
    for (let i = rangeStart; i <= rangeEnd; i++) {
        html += `<li class="page-item ${i === page ? 'active' : ''}"><a class="page-link" href="#" ${go(i)}>${i}</a></li>`;
    }
    if (rangeEnd < totalPages) {
        if (rangeEnd < totalPages - 1) html += '<li class="page-item disabled"><span class="page-link">…</span></li>';
        html += `<li class="page-item"><a class="page-link" href="#" ${go(totalPages)}>${totalPages}</a></li>`;
    }
    html += `<li class="page-item ${page >= totalPages ? 'disabled' : ''}"><a class="page-link" href="#" ${page < totalPages ? go(page + 1) : ''}>&raquo;</a></li>`;
    html += '</ul></nav>';
    container.innerHTML = html;
    // 把 onPage 回调挂到全局，供翻页点击调用（闭包无法内联 onclick）
    window.__pagerCb = window.__pagerCb || {};
    window.__pagerCb[containerId] = onPage;
    return html;
}

// 翻页点击处理器：读取该容器注册的回调并跳页
function renderPager_go(containerId, page, pageSize) {
    const cb = window.__pagerCb && window.__pagerCb[containerId];
    if (typeof cb === 'function') cb(page, pageSize);
    return false;
}

// 将 UTC ISO 字符串（来自决策追踪器 datetime.now(timezone.utc).isoformat()）
// 转换为浏览器本地时区的可读时间。后端存 UTC，前端按访问者本地时区显示。
// 格式：YYYY-MM-DD HH:MM:SS（不带秒 / 带秒可切换）
// 空值、无法解析时原样返回 +08:00 假设，保证 UI 不显示 NaN。
function formatTsLocal(isoUtc, withSeconds = true) {
    if (!isoUtc) return '';
    try {
        // 后端可能写 "2026-07-12T04:30:00+00:00" 或 "2026-07-12T04:30:00Z"
        const d = new Date(isoUtc);
        if (isNaN(d.getTime())) return isoUtc;
        const pad = (n) => String(n).padStart(2, '0');
        const y = d.getFullYear();
        const m = pad(d.getMonth() + 1);
        const day = pad(d.getDate());
        const hh = pad(d.getHours());
        const mm = pad(d.getMinutes());
        const ss = pad(d.getSeconds());
        return withSeconds ? `${y}-${m}-${day} ${hh}:${mm}:${ss}` : `${y}-${m}-${day} ${hh}:${mm}`;
    } catch (e) {
        return isoUtc;
    }
}

function simpleMarkdown(md) {
    if (!md) return '';
    let html = escapeHtml(md);
    html = html.replace(/^### (.*$)/gim, '<h3>$1</h3>');
    html = html.replace(/^## (.*$)/gim, '<h2>$1</h2>');
    html = html.replace(/^# (.*$)/gim, '<h1>$1</h1>');
    html = html.replace(/\*\*([\s\S]*?)\*\*/g, '<strong>$1</strong>');
    html = html.replace(/\*(.*?)\*/g, '<em>$1</em>');
    html = html.replace(/`(.*?)`/g, '<code>$1</code>');
    html = html.replace(/\n/g, '<br>');
    return html;
}

/* 专门格式化 AI 对话摘要块：每行 "• **名字**：内容" → 结构化卡片 */
function renderDigestBlocks(md) {
    if (!md) return '';
    const lines = md.split('\n');
    let header = '';
    const entries = [];
    let inHeader = true;
    for (const raw of lines) {
        const line = raw.trim();
        if (!line) continue;
        if (inHeader) {
            header = line;
            inHeader = false;
            continue;
        }
        const m = line.match(/^•\s+\*\*(.+?)\*\*\s*：\s*(.+)$/);
        if (m) {
            entries.push({ name: m[1], content: m[2] });
        } else {
            entries.push({ name: null, content: line });
        }
    }
    if (!header && entries.length === 0) return simpleMarkdown(md);
    const escHeader = escapeHtml(header);
    const rows = entries.map(e => {
        if (!e.name) {
            return `<div class="db-block">${escapeHtml(e.content)}</div>`;
        }
        const escName = escapeHtml(e.name);
        const escContent = simpleMarkdown(escapeHtml(e.content));
        return `<div class="db-row"><div class="db-name">${escName}</div><div class="db-sep">·</div><div class="db-text">${escContent}</div></div>`;
    }).join('');
    return `<div class="db-card"><div class="db-header">${escHeader}</div><div class="db-body">${rows}</div></div>`;
}

function setText(id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
}

/* 关闭移动端侧边栏 */
function closeSidebar() {
    const sidebar = document.querySelector('.sidebar');
    const backdrop = document.getElementById('sidebar-backdrop');
    if (sidebar) sidebar.classList.remove('open');
    if (backdrop) backdrop.classList.remove('show');
    document.body.style.overflow = '';
}

function switchPage(page) {
    if (currentPage === page) return;
    // 关闭头像下拉菜单
    const userDd = document.getElementById('web-user-info');
    if (userDd) userDd.classList.remove('open');
    // 切换页面时关闭移动端侧边栏
    closeSidebar();
    // 先更新 DOM，再更新状态变量，消除 currentPage 与 DOM 的不一致窗口
    document.querySelectorAll('.nav-item, .mobile-nav-item').forEach(item => {
        const on = item.dataset.page === page;
        item.classList.toggle('active', on);
        // 可访问性：用 aria-current 标记当前导航项，便于屏幕阅读器识别（WCAG 4.1.2）
        if (on) item.setAttribute('aria-current', 'page');
        else item.removeAttribute('aria-current');
    });
    document.querySelectorAll('.page').forEach(p => {
        p.classList.toggle('active', p.id === `page-${page}`);
    });
    const titles = {
        dashboard: '仪表盘',
        keywords: '关键词规则',
        rag: 'RAG 知识库',
        messages: '消息记录',
        intent: '意图 & 路由',
        skills: '技能管理',
        tools: '工具链路',
        deadletters: '死信队列',
        'offhours-todos': '未回复消息 → 待办',
        drafts: '草稿审阅',
        config: '系统配置',
        persona: '主人风格画像',
        metrics: '指标监控',
        models: '模型状态',
        'cost-quality': '成本 / 质量',
        logs: '运行日志',
        simulate: '模拟测试',
        summaries: '对话摘要',
        'gate-rules': '答复门禁',
        guard: '安全防护',
    };
    document.getElementById('page-title').textContent = titles[page] || page;
    currentPage = page;
    try { sessionStorage.setItem('marvis_last_page', page); } catch (_) {}
    stopIntentPolling(); // 离开任意页时停掉意图页轮询
    stopRouteTracePolling(); // 离开任意页时停掉路由追踪轮询
    stopMetricsPolling(); // 离开任意页时停掉指标监控轮询
    stopModelsPolling(); // 离开任意页时停掉模型状态轮询
    // 离开 RAG 页时强制隐藏关键词测试面板（已迁移到关键词页面）

    if (page === 'dashboard') {
        loadDashboard();
        startDashboardLivePolling();
        startEmbeddingStatusPolling();
    } else {
        stopDashboardLivePolling();
        stopEmbeddingStatusPolling();
        // 销毁 Chart.js 实例，防止切页后内存泄漏和 resize 事件空转
        if (_messageTrendChart) { _messageTrendChart.destroy(); _messageTrendChart = null; }
        if (_msgTypeChart) { _msgTypeChart.destroy(); _msgTypeChart = null; }
    }
    // 运行日志页：独立轮询（与仪表盘 realtime-log 面板互不干扰）
    if (page === 'logs') {
        if (typeof loadLogsPage === 'function') loadLogsPage();
        if (typeof startLogsPolling === 'function') startLogsPolling();
    } else {
        if (typeof stopLogsPolling === 'function') stopLogsPolling();
    }
    if (page === 'keywords') loadKeywords();
    if (page === 'gate-rules') loadGateRules();
    if (page === 'guard') loadGuardPage();
    if (page === 'rag') loadRagPage();
    if (page === 'messages') { loadMessages(); loadDepartments(); startMessageRefresh(); window.loadMessagesAnalytics && loadMessagesAnalytics(); }
    else { stopMessageRefresh(); }
    if (page === 'intent') loadIntentPage();
    if (page === 'skills') { loadSkillsPage(); loadMarketplace(); startSkillsAutoCheck(); }
    else { stopSkillsAutoCheck(); }
    if (page === 'tools') loadToolsPage();
    if (page === 'config') loadConfigPage();
    if (page === 'deadletters') loadDeadLettersPage();
    if (page === 'offhours-todos') loadOffhoursTodosPage();
    if (page === 'drafts') loadDraftsPage();
    if (page === 'persona') { window.loadPersonaPage && window.loadPersonaPage(); }
    if (page === 'metrics') { loadMetricsPage(); startMetricsPolling(); window.loadMetricsReliability && window.loadMetricsReliability(); }
    if (page === 'models') { loadModelsPage(); startModelsPolling(); }
    if (page === 'cost-quality') { loadCostQualityPage(); startCostQualityPolling(); }
    else { stopCostQualityPolling(); }
    if (page === 'simulate') { window.loadSimulatePage && window.loadSimulatePage(); }
    if (page === 'summaries') { loadSummariesPage(); startSummariesPolling(); }
    else { stopSummariesPolling(); }

    // 可访问性：切换页面后将焦点移到目标页面容器，避免键盘/屏幕阅读器用户丢失位置（WCAG 2.4.3）
    const _pageEl = document.getElementById(`page-${page}`);
    if (_pageEl) {
        _pageEl.setAttribute('tabindex', '-1');
        _pageEl.focus({ preventScroll: true });
    }
}

// ============ 多平台隔离：平台切换器 ============
const _PLATFORM_ADAPTER_COLORS = {
    dingtalk: '#1677ff',
    feishu: '#18C08F',
    wecom: '#2ba245',
};
const _platformNames = {};

async function initPlatformSwitcher() {
    const container = document.getElementById('platform-switcher');
    if (!container) return;

    let platforms = [];
    try {
        const r = await api.fetch('/api/platforms');
        platforms = (r && r.platforms) || [];
    } catch (e) {
        platforms = [];
    }
    if (!platforms.length) {
        platforms = [{ id: 'dingtalk', display_name: '钉钉', enabled: true, adapter_type: 'dingtalk' }];
    }

    // 校验本地存储的平台是否仍有效，无效则回退 dingtalk
    const current = window.store.getPlatform();
    if (!platforms.some(p => p.id === current)) {
        window.store.setPlatform('dingtalk');
    }

    Object.keys(_platformNames).forEach(k => delete _platformNames[k]);
    container.innerHTML = '';
    platforms.forEach(p => {
        _platformNames[p.id] = p.display_name || p.id;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'platform-btn'
            + (p.id === window.store.getPlatform() ? ' active' : '')
            + (p.enabled ? '' : ' disabled');
        btn.dataset.platform = p.id;
        const color = _PLATFORM_ADAPTER_COLORS[p.adapter_type] || 'var(--brand-primary)';
        btn.innerHTML = `<span class="pf-dot" style="background:${color}"></span>`
            + `<span class="pf-label">${escapeHtml(p.display_name || p.id)}</span>`
            + (p.enabled ? '' : `<span class="pf-badge" title="${escapeHtml(p.disabled_reason || '该平台未启用，请联系管理员配置')}">禁用</span>`);
        btn.addEventListener('click', () => {
            if (!p.enabled) {
                showToast(`${p.display_name || p.id} 未启用`, 'info');
                return;
            }
            switchPlatform(p.id);
        });
        container.appendChild(btn);
    });

    // 订阅平台变化，同步按钮高亮（切换时实时更新）
    window.store.subscribe('platform', (pid) => {
        container.querySelectorAll('.platform-btn').forEach(b => {
            b.classList.toggle('active', b.dataset.platform === pid);
        });
    });
}

function switchPlatform(pid) {
    const prev = window.store.getPlatform();
    if (prev === pid) return;
    window.store.setPlatform(pid);
    // 清空前端数据缓存 + 请求缓存，强制按新平台隔离重渲染
    window.store.clearData();
    api.clearCache();
    showToast('已切换到 ' + (_platformNames[pid] || pid), 'success');
    reloadCurrentPage();
}

function reloadCurrentPage() {
    const page = currentPage || 'dashboard';
    // 临时重置 currentPage 绕过 switchPage 同页短路，确保重载数据 + 启停轮询
    currentPage = '';
    switchPage(page);
}


// ============ Init ============
window.switchPage = switchPage;

window.loadKeywords = loadKeywords;
window.toggleAllKwSelect = toggleAllKwSelect;
window.toggleKwSelect = toggleKwSelect;
window.showKeywordModal = showKeywordModal;
window.closeKeywordModal = closeKeywordModal;
window.saveKeyword = saveKeyword;
window.editKeyword = editKeyword;
window.deleteKeyword = deleteKeyword;
window.batchEnable = batchEnable;
window.batchDisable = batchDisable;
window.batchDelete = batchDelete;
window.showImportModal = showImportModal;
window.closeImportModal = closeImportModal;
window.handleImportFile = handleImportFile;
window.clearImportPreview = clearImportPreview;
window.confirmImport = confirmImport;
window.exportKeywords = exportKeywords;
window.testMatch = testMatch;
window.clearKwTest = clearKwTest;

window.switchRagTab = switchRagTab;
window.loadKbDocs = loadKbDocs;
window.viewKbDoc = viewKbDoc;
window.reindexKbDoc = reindexKbDoc;
window.deleteKbDoc = deleteKbDoc;
window.showKbModal = showKbModal;
window.closeKbModal = closeKbModal;
window.saveKbDocument = saveKbDocument;
window.showBatchUploadModal = showBatchUploadModal;
window.closeBatchUploadModal = closeBatchUploadModal;
window.handleDragOver = handleDragOver;
window.handleDragLeave = handleDragLeave;
window.handleDrop = handleDrop;
window.handleBatchFileSelect = handleBatchFileSelect;
window.removeBatchFile = removeBatchFile;
window.startBatchUpload = startBatchUpload;
window.showImportUrlModal = showImportUrlModal;
window.closeImportUrlModal = closeImportUrlModal;
window.startImportUrl = startImportUrl;
window.viewKbDocChunks = viewKbDocChunks;
window.sendRagChat = sendRagChat;
window.handleChatKeydown = handleChatKeydown;
window.saveChunkConfig = saveChunkConfig;
window.testRagSearch = testRagSearch;
window.loadMemoryList = loadMemoryList;
window.editMemory = editMemory;
window.deleteMemoryConfirm = deleteMemoryConfirm;
window.clearRagSearch = clearRagSearch;

window.closeDocViewModal = closeDocViewModal;

window.loadMessages = loadMessages;
window.saveConfig = saveConfig;
window.restoreDefaultConfig = restoreDefaultConfig;
window.rechunkAllDocs = rechunkAllDocs;
window.exportConfig = exportConfig;
window.closeDocEditModal = closeDocEditModal;
window.saveDocEdit = saveDocEdit;
window.editKbDoc = editKbDoc;


// ============ Initialization ============
async function init() {
    // Bind navigation clicks
    document.querySelectorAll('.nav-item').forEach(item => {
        item.addEventListener('click', (e) => {
            e.preventDefault();
            const page = item.dataset.page;
            if (page) switchPage(page);
            // 移动端：点击导航项后自动关闭侧边栏
            closeSidebar();
        });
    });

    // 移动端首次加载强制收起侧边栏（防御性）
    if (window.innerWidth <= 768) {
        closeSidebar();
    }
    // 双重兜底：延迟 100ms 再判断一次，防止 DOM/样式/CSS 加载时序导致侧边栏残影
    setTimeout(() => {
        if (window.innerWidth <= 768) closeSidebar();
    }, 100);

    // 移动端汉堡菜单：切换侧边栏
    const sidebarToggle = document.getElementById('sidebar-toggle');
    const sidebar = document.querySelector('.sidebar');
    const backdrop = document.getElementById('sidebar-backdrop');
    if (sidebarToggle && sidebar && backdrop) {
        sidebarToggle.addEventListener('click', () => {
            const isOpen = sidebar.classList.toggle('open');
            backdrop.classList.toggle('show', isOpen);
            if (isOpen) {
                document.body.style.overflow = 'hidden';
            } else {
                document.body.style.overflow = '';
            }
        });
        backdrop.addEventListener('click', () => {
            closeSidebar();
        });
        // 侧边栏内的 nav-item 点击：通过冒泡委托统一处理
        sidebar.addEventListener('click', (e) => {
            if (e.target.closest('.nav-item')) {
                closeSidebar();
            }
        });
    }

    // ── 头像下拉菜单切换 ──
    const userInfoEl = document.getElementById('web-user-info');
    if (userInfoEl) {
        userInfoEl.addEventListener('click', (e) => {
            e.stopPropagation();
            userInfoEl.classList.toggle('open');
        });
    }
    // 点击外部关闭下拉菜单
    document.addEventListener('click', (e) => {
        const el = document.getElementById('web-user-info');
        if (el && !el.contains(e.target)) {
            el.classList.remove('open');
        }
    });

    // Bind any [data-page] link (e.g. in-page quick jump to a sidebar page)
    // 注：原先还选择 `.link-to-config[data-page]`，但模板中该类名为 0 处（死代码，已收敛）。
    document.querySelectorAll('a[data-page]').forEach(item => {
        item.addEventListener('click', (e) => {
            e.preventDefault();
            const page = item.dataset.page;
            if (page) switchPage(page);
        });
    });

    // Load initial data
    if (!api.isAuthenticated()) {
        showLoginOverlay();
    } else {
        // 刷新后恢复上次浏览的页面（首次访问默认仪表盘）
        // 注意：currentPage 初始为 'dashboard'，switchPage('dashboard') 会因页面未改变而短路返回，
        // 导致 loadDashboard/lodaDashboardData 不会被触发。因此对仪表盘场景需直接调用 loadDashboard。
        // 允许的页面白名单（与 switchPage 的 titles 保持一致）
        const ALLOWED_PAGES = ['dashboard', 'keywords', 'rag', 'messages', 'intent', 'skills', 'tools', 'config', 'deadletters', 'offhours-todos', 'drafts', 'persona', 'metrics', 'models', 'cost-quality', 'logs', 'simulate', 'summaries', 'gate-rules'];
        const saved = (() => { try { return sessionStorage.getItem('marvis_last_page'); } catch (_) { return null; } })();
        if (saved && ALLOWED_PAGES.includes(saved)) {
            if (saved === 'dashboard') {
                loadDashboard();
            } else {
                switchPage(saved);
            }
        } else {
            loadDashboard();
        }
        // 仅仪表盘直接 loadDashboard() 绕过了 switchPage，需手动启停轮询
        if (!saved || saved === 'dashboard') {
            startDashboardLivePolling();
            startEmbeddingStatusPolling();
        }
    }

    // 实时日志面板控件绑定
    const logLevelSel = document.getElementById('log-level-select');
    if (logLevelSel) {
        logLevelSel.addEventListener('change', () => {
            lastLogId = 0;  // 切换级别时重置增量游标，重新拉取全量
            const s = document.getElementById('realtime-log-stream');
            if (s) s.innerHTML = '<div class="rt-log-empty"><span class="empty-icon">📜</span><span>等待日志输出…</span></div>';
            pollRealtimeLogs();
        });
    }
    const logAuto = document.getElementById('log-autoscroll');
    if (logAuto) {
        logAutoScroll = logAuto.checked;
        logAuto.addEventListener('change', (e) => { logAutoScroll = e.target.checked; });
    }
    const logClear = document.getElementById('log-clear-btn');
    if (logClear) {
        logClear.addEventListener('click', () => {
            const s = document.getElementById('realtime-log-stream');
            if (s) s.innerHTML = '<div class="rt-log-empty"><span class="empty-icon">📜</span><span>已清空，等待新日志…</span></div>';
        });
    }

    // Auto-refresh dashboard every 30s (silent, no skeleton flash)
    setInterval(() => {
        if (api.isAuthenticated() && currentPage === 'dashboard') {
            loadDashboardData(false);
        }
    }, 30000);

    // Update sidebar status
    const statusIcon = document.getElementById('sidebar-status-icon');
    const statusText = document.getElementById('sidebar-status-text');
    if (statusIcon && statusText) {
        statusIcon.className = 'sidebar-status-icon ok';
        statusText.className = 'sidebar-status-text ok';
        statusText.textContent = '运行正常';
    }

    // 多平台隔离：渲染平台切换器（/api/platforms 免认证，登录前即可渲染）
    try { await initPlatformSwitcher(); } catch (e) { console.error('[platform] 切换器初始化失败:', e); }

    // Expose key functions to global scope for debugging/testing and inline handlers
    window.switchPage = switchPage;
    window.switchPlatform = switchPlatform;
    window.initPlatformSwitcher = initPlatformSwitcher;
    window.loadSkillsPage = loadSkillsPage;
    window.loadDeadLettersPage = loadDeadLettersPage;
    window.loadOffhoursTodosPage = loadOffhoursTodosPage;
    window.loadDraftsPage = loadDraftsPage;
    // drafts.js 是 type=module（defer 执行），在 app.js 同步求值时 loadDraftsPage 尚不可用。
    // 把 debounced 包装放在 init()（DOMContentLoaded 后）创建，确保函数已暴露到全局。
    window.debouncedLoadDraftsPage = debounce(loadDraftsPage, 300);

    window.loadDashboard = loadDashboard;
    window.loadDashboardData = loadDashboardData;
    window.loadMessages = loadMessages;
    window.syncHistory = syncHistory;
    window.selectMessageConversation = selectMessageConversation;
}

// ---- 全局状态：必须声明在 init() 之前，避免同步执行 init 时触发 TDZ ----
// 本脚本以经典 <script>（非 module）加载并置于各 pages/*.js 之后。若文档已解析
// （readyState !== 'loading'），init() 会在脚本求值阶段同步运行；而下方的
// let _marketState 等声明位于文件更靠后，提前到这里可确保 init →
// switchPage('skills') → loadMarketplace 访问时它们已初始化。
let _installedSkillNames = new Set();
let _marketState = {
    loaded: false,
    loading: false,
    sections: null,   // {all, featured, trending, hot, newest, stars}
    tab: 'all',
    keyword: '',
    page: 1,         // 当前分页（1-based）
    apiKey: 'all',   // 全局筛选：all / required(需要 API Key) / none(无需 API Key)
    searchResults: null,  // 搜索结果（API 返回的完整列表，非榜单切片）；null=未搜索或正在搜索
    searchLoading: false, // 正在调搜索接口
    searchError: null,    // 搜索失败原因
};
let _marketSearchTimer = null;  // 搜索 debounce 句柄
const _MARKET_TAB_NAMES = {
    all: '全部', featured: '推荐精选', trending: '近期飙升',
    hot: '下载量', stars: '收藏量', newest: '最近上新',
};
const _MARKET_CAT_LABELS = {
    'ai-agent': 'AI 智能体', 'knowledge-management': '知识管理', 'office': '办公效率',
    'content-creation': '内容创作', 'ai-agent-framework': 'Agent 框架', 'data-analysis': '数据分析',
    'dev-programming': '开发编程', 'design-media': '设计多媒体', 'business-operations': '商业运营',
    'life-services': '生活服务', 'it-ops-security': 'IT 运维与安全', 'finance': '金融',
    'education': '教育', 'productivity': '效率工具', 'writing': '写作',
};

// Run initialization when DOM is ready
// 生产 bundle 是 <script defer> 单文件：执行时 readyState 已是 'interactive'，
// 若此处同步 init()，排在 app.js 之后的 onboarding.js / simulate.js 顶层
// let/const 尚未求值（TDZ），init 链路一旦触到即抛
// "Cannot access X before initialization"。defer 脚本一定先于 DOMContentLoaded
// 执行完，故 'interactive' 时也应等 DOMContentLoaded；仅 complete（脚本被动态
// 注入等极端场景）才同步初始化。
if (document.readyState === 'complete') {
    init();
} else {
    document.addEventListener('DOMContentLoaded', init);
}


// ============ Web Auth ============
function showLoginOverlay() {
    const overlay = document.getElementById('login-overlay');
    const alreadyShown = overlay && overlay.style.display === 'flex';
    // 保存当前页面，登录后恢复（避免登录后跳到仪表盘）
    window._preLoginPage = currentPage;
    // 停止所有轮询，防止 401 风暴
    stopDashboardLivePolling();
    overlay.style.display = 'flex';
    document.getElementById('login-error').textContent = '';
    // 仅在「首次弹出」时清空输入框：避免 401 等事件反复触发 showLoginOverlay 时
    // 把用户刚输入到一半的用户名/密码冲掉（表现为“登录页自动刷新、内容丢失”）。
    if (!alreadyShown) {
        document.getElementById('login-username').value = '';
        document.getElementById('login-password').value = '';
    }
    setTimeout(() => document.getElementById('login-username').focus(), 100);
}

function hideLoginOverlay() {
    document.getElementById('login-overlay').style.display = 'none';
}

async function doLogin() {
    if (window.__loginInProgress) return;  // 防连按回车/重复提交
    const username = document.getElementById('login-username').value.trim();
    const password = document.getElementById('login-password').value;
    const errorEl = document.getElementById('login-error');

    if (!username || !password) {
        errorEl.textContent = '请输入用户名和密码';
        return;
    }

    errorEl.textContent = '';
    window.__loginInProgress = true;
    try {
        // 尝试使用新的 JSON API 登录（JWT）
        try {
            const loginResult = await api.loginJson(username, password);
            if (loginResult && loginResult.access_token) {
                // JWT 登录成功
                hideLoginOverlay();
                const userRole = loginResult.role || 'viewer';
                updateWebUserInfo(username, userRole);
                showToast('登录成功', 'success');
                await refreshImageToken();
                try { await refreshRagModeBadge(); } catch (e) {}
                try { await initPlatformSwitcher(); } catch (e) {}
                
                const prevPage = window._preLoginPage;
                delete window._preLoginPage;
                if (prevPage && prevPage !== 'dashboard') {
                    currentPage = '';
                    switchPage(prevPage);
                } else {
                    loadDashboard();
                    startDashboardLivePolling();
                    startEmbeddingStatusPolling();
                }
                return;
            }
        } catch (jwtError) {
            // JWT 登录失败，尝试旧的 Basic Auth 方式
            logger.log('JWT login failed, falling back to Basic Auth:', jwtError);
        }
        
        // 回退到 Basic Auth
        api.setAuth(username, password);
        const data = await api.getStatus();
        if (data && data.status === 'running') {
            hideLoginOverlay();
            updateWebUserInfo(username);
            showToast('登录成功', 'success');
            await refreshImageToken();
            try { await initPlatformSwitcher(); } catch (e) {}
            
            const prevPage = window._preLoginPage;
            delete window._preLoginPage;
            if (prevPage && prevPage !== 'dashboard') {
                currentPage = '';
                switchPage(prevPage);
            } else {
                loadDashboard();
                startDashboardLivePolling();
                startEmbeddingStatusPolling();
            }
        } else if (data && data.error === 'unauthorized') {
            api.clearAuth();
            errorEl.textContent = '用户名或密码错误';
        } else {
            api.clearAuth();
            errorEl.textContent = '登录失败，请检查网络或服务状态';
        }
    } catch (e) {
        api.clearAuth();
        errorEl.textContent = '登录失败，请检查网络或服务状态';
    } finally {
        window.__loginInProgress = false;
    }
}

function doLogout() {
    api.clearAuth();
    updateWebUserInfo(null);
    showLoginOverlay();
    showToast('已退出登录', 'info');
}

function updateWebUserInfo(username) {
    const infoEl = document.getElementById('web-user-info');
    if (username) {
        document.getElementById('web-user-name').textContent = username;
        infoEl.style.display = 'flex';
    } else {
        infoEl.style.display = 'none';
    }
}

async function checkWebAuth() {
    if (api.isAuthenticated()) {
        const data = await api.getStatus();
        if (data && data.status === 'running') {
            const realName = (data.user || {}).name || '管理员';
            updateWebUserInfo(realName);
            return;
        }
        api.clearAuth();
    }

    // 防止重复检查：如果登录框已显示，不再重复调用
    const loginOverlay = document.getElementById('login-overlay');
    if (loginOverlay && loginOverlay.style.display === 'flex') {
        return;
    }

    try {
        const res = await fetch('/api/status', { credentials: 'omit' });
        if (res.status === 401) {
            showLoginOverlay();
        } else {
            updateWebUserInfo(null);
        }
    } catch (e) {
        console.error('Auth check failed:', e);
        showLoginOverlay();
    }
}

// 监听 401 事件
window.addEventListener('web-auth-required', () => {
    // 与 checkWebAuth 一致：登录框已显示则不再重复弹出/清空，
    // 避免反复 401 把用户正在输入的用户名/密码冲掉。
    const overlay = document.getElementById('login-overlay');
    if (overlay && overlay.style.display === 'flex') return;
    showLoginOverlay();
});

// 页面加载时检查认证
document.addEventListener('DOMContentLoaded', () => {
    checkWebAuth();
});

// 暴露钉钉文档导入弹窗函数到全局（因为 app.js 是 type="module"）
window.showDingtalkImportModal = showDingtalkImportModal;
window.closeDingtalkImportModal = closeDingtalkImportModal;
window.refreshDingtalkImportList = refreshDingtalkImportList;
window.selectDingtalkImportDoc = selectDingtalkImportDoc;
window.searchDingtalkImport = searchDingtalkImport;
window.syncAndSelectDingtalkDoc = syncAndSelectDingtalkDoc;
window.confirmDingtalkImport = confirmDingtalkImport;
window.doLogin = doLogin;
window.doLogout = doLogout;
window.showLoginOverlay = showLoginOverlay;

// ===== 图片灯箱：当前页弹出查看大图（替代 window.open 跳转新窗口）=====
let _lbEscBound = false;
function openImageLightbox(src) {
    const modal = document.getElementById('image-lightbox');
    const img = document.getElementById('image-lightbox-img');
    if (!modal || !img) return;
    img.src = src;
    const openEl = document.getElementById('image-lightbox-open');
    const dlEl = document.getElementById('image-lightbox-download');
    if (openEl) openEl.href = src;
    if (dlEl) dlEl.href = src;
    modal.classList.add('active');
    // 防重复绑定：同一会话多次打开灯箱只挂一个 Esc 监听（closeImageLightbox 负责摘除）
    if (!_lbEscBound) {
        document.addEventListener('keydown', _lightboxEscHandler);
        _lbEscBound = true;
    }
}

function closeImageLightbox() {
    const modal = document.getElementById('image-lightbox');
    if (modal) modal.classList.remove('active');
    const img = document.getElementById('image-lightbox-img');
    if (img) img.src = '';
    if (_lbEscBound) {
        document.removeEventListener('keydown', _lightboxEscHandler);
        _lbEscBound = false;
    }
}

function _lightboxEscHandler(e) {
    if (e.key === 'Escape') closeImageLightbox();
}

window.openImageLightbox = openImageLightbox;
window.closeImageLightbox = closeImageLightbox;

// 背景点击关闭灯箱（替代原内联 onclick="if(event.target===this)closeImageLightbox()"）
(function () {
    const lb = document.getElementById('image-lightbox');
    if (lb) lb.addEventListener('click', function (e) { if (e.target === lb) closeImageLightbox(); });
})();

// ===== 图片加载失败降级：/api/image/ 破图替换为占位 =====
// 背景：图片可能因历史回收事故 / 磁盘缺失而 404（本地图片已不在 tmp_images）。
// 后端 404 是正确行为（不伪造图片），但前端仍会渲染出破图图标，一片狼藉。
// 这里在捕获阶段监听全站 img 的 error，仅针对本站图片接口 src 做降级，
// 避免影响任意第三方图片（外链挂了不该被我们改名）。
(function () {
    const FALLBACK_TEXT = '图片已不可用';
    // 灯箱图（image-lightbox-img）不降级：它是共享节点，降级会破坏 openImageLightbox。
    const SKIP_IDS = { 'image-lightbox-img': 1 };

    document.addEventListener('error', function (e) {
        const img = e.target;
        if (!img || img.tagName !== 'IMG') return;
        if (img.dataset && img.dataset.imgDegraded === '1') return;  // 幂等
        if (SKIP_IDS[img.id]) return;
        const src = img.getAttribute('src') || '';
        if (src.indexOf('/api/image/') === -1) return;
        if (img.dataset) img.dataset.imgDegraded = '1';
        const ph = document.createElement('span');
        ph.className = 'img-unavailable';
        ph.textContent = FALLBACK_TEXT;
        if (img.getAttribute('alt')) ph.title = img.getAttribute('alt');
        // 对话图的 img 被 .chat-image-wrap（带边框 + max-width）包着，只换 img 会
        // 留下一个空边框盒子；此时连包裹层一起换掉。
        const p = img.parentNode;
        const target = (p && p.classList && p.classList.contains('chat-image-wrap')) ? p : img;
        if (target.parentNode) target.parentNode.replaceChild(ph, target);
    }, true);
})();

// ===== 工具：防抖（搜索框复用，减少请求与免费 LLM 限流风险）=====
function debounce(fn, wait = 300) {
    let t;
    return function (...args) {
        clearTimeout(t);
        t = setTimeout(() => fn.apply(this, args), wait);
    };
}
window.debouncedLoadKeywords = debounce(loadKeywords, 300);
window.debouncedLoadKbDocs = debounce(loadKbDocs, 300);
window.debouncedLoadMessages = debounce(loadMessages, 300);
window.debouncedRefreshDingtalkImportList = debounce(refreshDingtalkImportList, 300);
window.debouncedFilterThread = debounce(filterThread, 300);
// 死信/草稿搜索框：过滤本就是客户端（_dlqFilterItems/_draftFilterItems），
// 但 oninput 直接触发整页服务端重载 → 中文 IME 下 8–10 次/键击 = 8–10 次全量请求。
// 套 debounce(300) 把请求收敛到输入停顿后一次（过滤仍由 load 内客户端逻辑完成）。
window.debouncedLoadDeadLettersPage = debounce(loadDeadLettersPage, 300);
window.debouncedLoadGateRules = debounce(loadGateRules, 300);

// ===== 全局模态框行为：Esc 关闭 + 背景点击关闭 + 焦点管理 + 无障碍 =====
(function () {
    const modals = Array.from(document.querySelectorAll('.modal:not(.image-lightbox)'));
    let lastTrigger = null;

    function topModal() {
        const actives = modals.filter(m => m.classList.contains('active'));
        return actives[actives.length - 1] || null;
    }
    function closeModal(m) {
        if (!m) return;
        const btn = m.querySelector('[data-action^="close"]');
        if (btn) btn.click();
        else m.classList.remove('active');
        if (lastTrigger && document.contains(lastTrigger)) {
            try { lastTrigger.focus(); } catch (e) {}
        }
        lastTrigger = null;
    }

    modals.forEach(m => {
        m.setAttribute('role', 'dialog');
        m.setAttribute('aria-modal', 'true');
        const closeBtn = m.querySelector('[data-action^="close"]');
        if (closeBtn && !closeBtn.getAttribute('aria-label')) {
            closeBtn.setAttribute('aria-label', '关闭');
        }
        // 点击遮罩本身（非内容）关闭
        m.addEventListener('click', e => { if (e.target === m) closeModal(m); });
    });

    // Esc 关闭最上层模态框
    document.addEventListener('keydown', e => {
        if (e.key === 'Tab') {
            const m = topModal();
            if (m) {
                const f = m.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]), select, textarea, [tabindex]:not([tabindex="-1"])');
                if (f.length === 0) { e.preventDefault(); return; }
                const first = f[0];
                const last = f[f.length - 1];
                if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
                else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
            }
        }
        if (e.key === 'Escape') {
            const m = topModal();
            if (m) { e.preventDefault(); closeModal(m); }
        }
        // Ctrl+S: 保存配置（仅 config 页）
        if ((e.ctrlKey || e.metaKey) && e.key === 's') {
            if (currentPage === 'config') {
                e.preventDefault();
                if (typeof saveConfig === 'function') saveConfig();
            }
        }
        // Ctrl+Enter: 发送模拟测试（仅 simulate 页）
        if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
            if (currentPage === 'simulate') {
                e.preventDefault();
                if (typeof sendSimulatedMessage === 'function') sendSimulatedMessage();
            }
        }
    });

    // 打开时聚焦首个输入控件，关闭时归还焦点给触发元素（覆盖 X / Esc / 背景所有路径）
    const obs = new MutationObserver(muts => {
        muts.forEach(mu => {
            if (mu.attributeName !== 'class') return;
            const m = mu.target;
            if (m.classList.contains('active')) {
                if (!lastTrigger) lastTrigger = document.activeElement;
                const f = m.querySelector('input, textarea, select, button:not(.modal-close)');
                if (f) setTimeout(() => { try { f.focus(); } catch (e) {} }, 30);
                // 弹窗开启时锁定背景滚动，避免遮罩后页面跟随滚轮滚动
                document.body.classList.add('modal-open');
            } else {
                if (lastTrigger && document.contains(lastTrigger)) {
                    try { lastTrigger.focus(); } catch (e) {}
                }
                lastTrigger = null;
                // 仅当没有任何其它模态框仍激活时才解除背景滚动锁
                if (!modals.some(x => x.classList.contains('active'))) {
                    document.body.classList.remove('modal-open');
                }
            }
        });
    });
    modals.forEach(m => obs.observe(m, { attributes: true, attributeFilter: ['class'] }));
})();
