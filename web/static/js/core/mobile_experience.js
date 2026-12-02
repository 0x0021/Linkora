/* 小屏信息层级：把辅助说明与低频操作收进按需入口。
   仅在 <=480px 生效；桌面端不创建任何 DOM，保持原有布局不变。 */
(function () {
    'use strict';

    const mq = typeof window.matchMedia === 'function'
        ? window.matchMedia('(max-width: 480px)')
        : null;
    const mdMq = typeof window.matchMedia === 'function'
        ? window.matchMedia('(max-width: 768px)')
        : { matches: false };
    const MASTER_DETAIL = [
        { root: '#page-messages .message-layout', item: '.conversation-item' },
        { root: '#rag-tab-chunks .chunk-layout', item: '.chunk-doc-item' }
    ];
    const HINT_SELECTOR = [
        '.page-header-desc',
        '.sub-hint',
        '.form-tip',
        '.config-hint',
        '.io-desc',
        '.refresh-hint',
        '.sim-card-static-hint',
        '.sim-options-hint',
        '.ps-hint',
        '.guard-panel-hint',
        '.metrics-refresh-hint',
        '.summaries-refresh-hint',
        '.models-refresh-hint',
        '.form-help-text'
    ].join(', ');

    function closeActionPanels() {
        document.querySelectorAll('.mobile-actions-panel').forEach((panel) => {
            panel.hidden = true;
        });
        document.querySelectorAll('.mobile-actions-toggle').forEach((btn) => {
            btn.setAttribute('aria-expanded', 'false');
        });
    }

    function closeHints() {
        document.body.classList.remove('mobile-hints-visible');
        document.querySelectorAll('.mobile-info-toggle').forEach((btn) => {
            btn.setAttribute('aria-expanded', 'false');
        });
    }

    /* 页头操作超过 2 个时：保留主操作 + 最多一个次操作，其余收进「更多」。
       移动 DOM 节点而非重建，原有 data-action / addEventListener 均保留。 */
    function buildActionMenu() {
        document.querySelectorAll('.page-header-actions').forEach((bar) => {
            if (bar.querySelector('.mobile-actions-toggle')) return;
            const buttons = Array.from(bar.querySelectorAll('.btn'));
            if (buttons.length <= 2) return;

            const primary = buttons.filter((b) => b.classList.contains('btn-primary'));
            const keep = new Set();
            if (primary.length) keep.add(primary[primary.length - 1]);
            else keep.add(buttons[0]);
            const extras = buttons.filter((b) => !keep.has(b));
            if (!extras.length) return;

            const wrap = document.createElement('div');
            wrap.className = 'mobile-actions-more';

            const toggle = document.createElement('button');
            toggle.type = 'button';
            toggle.className = 'mobile-actions-toggle';
            toggle.setAttribute('aria-expanded', 'false');
            toggle.setAttribute('aria-label', '更多操作');
            toggle.textContent = '更多';

            const panel = document.createElement('div');
            panel.className = 'mobile-actions-panel';
            panel.hidden = true;
            extras.forEach((btn) => panel.appendChild(btn));

            wrap.appendChild(toggle);
            wrap.appendChild(panel);
            bar.appendChild(wrap);

            /* 配置页等把次级按钮放在额外分组里：按钮搬走后隐藏空壳与分隔线，
               不直接删节点，窗口放大回桌面时样式自然恢复。 */
            Array.from(bar.children).forEach((child) => {
                if (child === wrap) return;
                if (child.querySelector('.btn, input')) return;
                if (child.textContent.trim()) return;
                child.classList.add('mobile-collapsed-empty');
            });
        });
    }

    /* 辅助说明默认收起：每个有说明的页面补一个「说明」开关，按需展开。 */
    function buildInfoToggle() {
        document.querySelectorAll('.page').forEach((page) => {
            if (page.querySelector('.mobile-info-toggle')) return;
            if (!page.querySelector(HINT_SELECTOR)) return;
            const header = page.querySelector('.page-header');
            if (!header) return;

            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'mobile-info-toggle';
            btn.setAttribute('aria-expanded', 'false');
            btn.setAttribute('aria-label', '显示或隐藏辅助说明');
            btn.textContent = '说明';

            const actions = page.querySelector('.page-header-actions');
            if (actions) actions.appendChild(btn);
            else header.appendChild(btn);
        });
    }

    /* 小屏主从布局：列表与明细不再对半分高，而是先列表、点击后整屏看明细。
       返回按钮插进标题容器内部，保持 CSS 里 .main-panel-header > div:first-child 的换行规则。 */
    function buildMasterDetail() {
        MASTER_DETAIL.forEach((cfg) => {
            const root = document.querySelector(cfg.root);
            if (!root || root.classList.contains('mobile-master-detail')) return;
            const detail = root.querySelector('.main-panel');
            const header = detail && detail.querySelector('.main-panel-header');
            if (!header) return;

            root.classList.add('mobile-master-detail');
            root.dataset.view = 'list';

            const back = document.createElement('button');
            back.type = 'button';
            back.className = 'mobile-detail-back';
            back.setAttribute('aria-label', '返回列表');
            back.innerHTML = '<i class="fa-solid fa-arrow-left"></i> 返回';

            const title = header.firstElementChild;
            if (title && title.tagName === 'DIV') title.insertBefore(back, title.firstChild);
            else header.insertBefore(back, header.firstChild);
        });
    }

    function resetMasterDetail(root) {
        if (root && root.dataset.view) root.dataset.view = 'list';
    }

    document.addEventListener('click', (event) => {
        const back = event.target.closest('.mobile-detail-back');
        if (back) {
            event.preventDefault();
            event.stopPropagation();
            resetMasterDetail(back.closest('.mobile-master-detail'));
            return;
        }

        /* 切标签/切页面后回到列表视图，避免下次进入仍停在明细。 */
        if (event.target.closest('.section-tab')) {
            document.querySelectorAll('.mobile-master-detail').forEach(resetMasterDetail);
        }

        /* 只切视图，不拦截事件：原有 data-action 业务处理照常执行。 */
        const master = event.target.closest('.mobile-master-detail');
        if (master && master.dataset.view === 'list') {
            const cfg = MASTER_DETAIL.find((c) => master.matches(c.root));
            if (cfg && event.target.closest(cfg.item)) {
                master.dataset.view = 'detail';
                const body = master.querySelector('.main-panel-body');
                if (body) body.scrollTop = 0;
            }
        }

        const info = event.target.closest('.mobile-info-toggle');
        if (info) {
            event.preventDefault();
            const open = document.body.classList.toggle('mobile-hints-visible');
            info.setAttribute('aria-expanded', String(open));
            return;
        }

        const more = event.target.closest('.mobile-actions-toggle');
        if (more) {
            event.preventDefault();
            const panel = more.parentElement.querySelector('.mobile-actions-panel');
            const open = panel.hidden;
            closeActionPanels();
            panel.hidden = !open;
            more.setAttribute('aria-expanded', String(open));
            return;
        }

        const navMore = event.target.closest('#mobile-more');
        if (navMore) {
            event.preventDefault();
            const toggle = document.getElementById('sidebar-toggle');
            if (toggle) toggle.click();
            return;
        }

        if (event.target.closest('.mobile-actions-panel')) {
            setTimeout(closeActionPanels, 0);
            return;
        }
        if (!event.target.closest('.mobile-actions-more')) closeActionPanels();

        if (event.target.closest('.nav-item, .mobile-nav-item')) {
            closeHints();
            document.querySelectorAll('.mobile-master-detail').forEach(resetMasterDetail);
        }
    });

    function init() {
        if (document.documentElement.dataset.mobileUiReady === '1') return;
        document.documentElement.dataset.mobileUiReady = '1';
        if (mq && mq.matches) {
            buildActionMenu();
            buildInfoToggle();
        }
        /* 主从切换覆盖到 768px：600px 宽的窄屏同样是对半分高，明细看不了。 */
        if (mdMq.matches) buildMasterDetail();
    }

    window.initMobileExperience = init;

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
