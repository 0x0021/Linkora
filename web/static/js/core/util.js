// core/util.js — 全局通用工具函数单一来源
// 在所有页面脚本之前加载（模板中紧随 core/store.js），消除各页重复定义、靠加载顺序覆盖的脆弱性。
(function (global) {
    'use strict';

    function escapeHtml(text) {
        if (text === null || text === undefined) return '';
        return String(text)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function setText(id, text) {
        const el = document.getElementById(id);
        if (el) el.textContent = text;
    }

    // ============ URL 协议白名单（XSS 防护单一真源） ============
    // escapeHtml 只转义 & < > " '，冒号与 ASCII 字母原样保留，因此
    // `javascript:alert(1)` 会被原样写入 href="..." —— 浏览器在 href 属性
    // 中会执行 javascript: URL，导致存储型 XSS（可窃取 localStorage 的
    // jwt_token）。因此凡是把外部数据拼进 href/src 的地方，都必须先过
    // 本函数做协议白名单，再 escapeHtml。
    //
    // 放行：http / https / mailto（mailto: 供卡片里的邮箱链接）。
    // 阻断：javascript: / data: / vbscript: / file: 及一切相对/无协议 URL。
    const SAFE_URL_SCHEME_RE = /^(https?:|mailto:)/i;

    /**
     * 清洗 href/src 用 URL：去折行空格 + 协议白名单。
     * @param {string} url - 原始 URL
     * @returns {string|null} 安全 URL（已去空格、已验证协议）；不通过白名单返回 null
     */
    function sanitizeUrl(url) {
        if (typeof url !== 'string') return null;
        // 折行空格/换行是钉钉飞书长 URL 的常见污染，需先剔除再验协议，
        // 否则 "java\nscript:" 会被拼成合法 javascript: 绕过白名单
        const clean = url.replace(/\s+/g, '');
        if (!clean) return null;
        if (!SAFE_URL_SCHEME_RE.test(clean)) return null;
        return clean;
    }

    /**
     * 生成可安全嵌入 HTML 属性、并能被 JSON.parse 还原的参数字符串。
     *
     * 背景（真实故障）：模拟测试页把历史消息渲染成
     *   data-args='["${escapeHtml(content)}", "${escapeHtml(name)}"]'
     * 「先 HTML 转义、再手工拼 JSON」。浏览器解析属性时会**还原 HTML 实体**，
     * 于是内容里的 `"` 变回裸引号、内容里的**真实换行**原样留在 JSON 字符串里：
     *   - 裸引号 → JSON 结构被截断（Expecting ',' delimiter）
     *   - 裸换行 → JSON 规范禁止字符串内出现控制字符（Invalid control character）
     * 两者都会让 data-args JSON.parse 抛错 → 动作收到空参数 → 输入框被填成 undefined。
     *
     * 正确做法：先 JSON.stringify（它会正确转义引号/换行/反斜杠），再整体做 HTML 转义。
     * 浏览器还原实体后拿到的正是那段合法 JSON。
     *
     * 用法：data-args='${jsonAttr([content, name])}'
     * 注意：不要与 escapeHtml 混用——escapeHtml 适合纯文本节点，不适合 JSON 参数。
     */
    function jsonAttr(value) {
        let json;
        try {
            json = JSON.stringify(value);
        } catch (_) {
            json = '[]';
        }
        if (json === undefined) json = '[]';
        return escapeHtml(json);
    }

    global.escapeHtml = escapeHtml;
    global.jsonAttr = jsonAttr;
    global.setText = setText;
    global.sanitizeUrl = sanitizeUrl;

    // ============ 统一输入卫生 / 错误提示脱敏（全站两个收口点） ============
    // guardValidateRequest 由 core/api.js 的 fetch() 在**每个写请求前**调用；
    // safeErrorText 由 core/app.js 的 showToast() 在**每条提示上屏前**调用。
    // 二者都不改接口契约：拦截时返回既有 {error, message} 结构，展示时只净化文案。
    //
    // 刻意**不做**语义/关键词检测：管理台的系统提示词、知识库正文里出现
    // 「忽略以上」之类措辞是正常的业务内容，前端只管长度、结构与不可见字符。
    const MAX_FIELD_CHARS = 200000;
    const MAX_BODY_CHARS = 2000000;
    const MAX_JSON_DEPTH = 20;
    const MAX_ARRAY_ITEMS = 2000;
    const MAX_KEYS = 500;
    const MAX_ERROR_CHARS = 160;
    const _UNSAFE_CONTROL_RE = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u202a-\u202e\u2066-\u2069]/;

    /** 校验请求体；返回中文脱敏拦截文案，或 null（通过）。 */
    function guardValidateRequest(value) {
        if (value === null || value === undefined) return null;
        let serialized;
        try {
            serialized = JSON.stringify(value);
        } catch (_) {
            return '提交内容无法解析，请检查输入';
        }
        if (serialized && serialized.length > MAX_BODY_CHARS) {
            return '提交内容过大，请精简后重试';
        }
        function walk(node, depth) {
            if (depth > MAX_JSON_DEPTH) return '提交内容层级过深，请检查输入';
            if (typeof node === 'string') {
                if (node.length > MAX_FIELD_CHARS) return '输入内容过长，请精简后重试';
                if (_UNSAFE_CONTROL_RE.test(node)) return '输入包含不可见控制字符，请检查输入';
                return null;
            }
            if (Array.isArray(node)) {
                if (node.length > MAX_ARRAY_ITEMS) return '提交内容条目过多，请精简后重试';
                for (let i = 0; i < node.length; i++) {
                    const r = walk(node[i], depth + 1);
                    if (r) return r;
                }
                return null;
            }
            if (node && typeof node === 'object') {
                const keys = Object.keys(node);
                if (keys.length > MAX_KEYS) return '提交内容字段过多，请检查输入';
                for (let i = 0; i < keys.length; i++) {
                    const r = walk(node[keys[i]], depth + 1);
                    if (r) return r;
                }
            }
            return null;
        }
        return walk(value, 0);
    }

    /** 错误提示脱敏：剥离内部路径 / 堆栈 / 凭据，并限长，防止后端 detail 原样上屏。 */
    function safeErrorText(message) {
        let s = message === null || message === undefined ? '' : String(message);
        if (!s) return '';
        // FastAPI 422 结构化校验错误数组整段丢掉，不给用户看字段名与内部类型
        if (s.indexOf('[{"') === 0) return '输入格式有误，请检查后重试';
        s = s
            .replace(/Traceback \(most recent call last\)[\s\S]*/i, '[内部错误详情已隐藏]')
            .replace(/-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----/g, '[已脱敏]')
            .replace(/\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/g, '[已脱敏]')
            .replace(/\bBearer\s+[A-Za-z0-9._~+/-]{12,}=*/gi, '[已脱敏]')
            .replace(/\b(?:sk|ak)-[A-Za-z0-9_-]{16,}/g, '[已脱敏]')
            .replace(/(?:\/Users\/|\/home\/|\/srv\/|\/opt\/|C:\\)[^\s"',，。]+/gi, '[路径已脱敏]')
            .replace(/(?:File|at)\s+"?[A-Za-z]?[:\\/][^\s"']+"?/g, '[路径已脱敏]')
            .replace(/\s+/g, ' ')
            .trim();
        if (s.length > MAX_ERROR_CHARS) s = s.slice(0, MAX_ERROR_CHARS) + '…';
        return s || '操作失败，请稍后重试';
    }

    global.guardValidateRequest = guardValidateRequest;
    global.safeErrorText = safeErrorText;

    // ============ 消息内容纯文本清洗（仪表盘紧凑列表预览） ============
    // 钉钉/飞书落库的原始 content 混着大量机器占位符：mediaId、本地缓存路径、
    // OCR 区块标记、dws 下载提示、卡片/文件标签、app 裸 JSON……消息页用富文本
    // renderMsgContent 渲染（产 HTML 卡片），但仪表盘「最近消息」「决策追踪」
    // 是紧凑单行列表，需先清洗为纯文本再截断展示，避免 mediaId 这类噪声刷屏。

    const _MSG_TYPE_LABELS = {
        text: '文本', image: '图片', mixed: '图文', voice: '语音', video: '视频',
        file: '文件', link: '链接', app: '应用', call: '通话', recall: '撤回',
        system: '系统', interactive: '卡片', post: '动态', location: '位置'
    };

    // 内容被清洗为空时，按消息类型给一个最小可读标签兜底
    const _EMPTY_FALLBACK = {
        image: '[图片]', mixed: '[图片]', video: '[视频]', voice: '[语音]',
        file: '[文件]', app: '[应用消息]', call: '[通话]', link: '[链接]',
        interactive: '[卡片]'
    };

    /** 消息类型英文枚举 → 中文标签（未知值原样返回，空值按文本处理） */
    function msgTypeLabel(t) {
        const k = String(t === null || t === undefined ? '' : t).toLowerCase();
        if (!k) return '文本';
        return Object.prototype.hasOwnProperty.call(_MSG_TYPE_LABELS, k) ? _MSG_TYPE_LABELS[k] : k;
    }

    function _emptyFallback(msgType) {
        const k = String(msgType === null || msgType === undefined ? '' : msgType).toLowerCase();
        return _EMPTY_FALLBACK[k] || '';
    }

    /**
     * 把原始消息内容清洗为人类可读的纯文本预览。
     * 处理：app 裸 JSON、本地缓存路径、mediaId 占位符、dws 下载提示、
     *      OCR 区块标记、<card>/<file> 标签、连续空白。
     * @param {string} raw 原始内容
     * @param {string} [msgType] 清洗后为空时的兜底类型
     * @returns {string} 清洗后的纯文本（可能为空串）
     */
    function cleanMsgPreview(raw, msgType) {
        if (raw === null || raw === undefined) return _emptyFallback(msgType);
        let s = String(raw);
        if (!s.trim()) return _emptyFallback(msgType);

        // 0) app 类型裸 JSON：{"textContent":{"text":"..."},"contentType":N}
        s = s.replace(
            /\{\s*"textContent"\s*:\s*\{\s*"text"\s*:\s*"((?:[^"\\]|\\.)*)"[\s\S]*?"contentType"\s*:\s*\d+\s*\}/g,
            function (m, txt) {
                return txt ? txt.replace(/\\n/g, '\n').replace(/\\"/g, '"') : '';
            }
        );

        // 1) 本地缓存路径标记：[本地图片] <path> / [本地文件] <path>
        s = s.replace(/\[本地(?:图片|文件)\]\s*\S+/g, '');

        // 2) 媒体占位符（带 mediaId）→ 中文标签
        s = s.replace(/\[图片消息\]\(\s*mediaId=[^)]*\)/g, '[图片]');
        s = s.replace(/\[视频消息\]\(\s*mediaId=[^)]*\)(?:\s*fileName=[^\s]*)?(?:\s*url:\s*\S*)?/g, '[视频]');
        s = s.replace(/\[语音消息\]\(\s*mediaId=[^)]*\)/g, '[语音]');
        s = s.replace(/\[文件\]\(\s*mediaId=[^)]*\)/g, '[文件]');
        // 裸标记（历史数据可能无 mediaId）兜底
        s = s.replace(/\[图片消息\]/g, '[图片]');
        s = s.replace(/\[视频消息\]/g, '[视频]');
        s = s.replace(/\[语音消息\]/g, '[语音]');
        s = s.replace(/\[文件消息\]/g, '[文件]');

        // 3) dws 下载提示尾巴
        s = s.replace(/注意：如需下载使用\s*dws\s+chat\s+message\s+download-media\s*命令下载/g, '');

        // 3.1) 语音转写：有转写文本时去掉冗余的 [语音] 占位，直接以 🎙 展示转写内容
        s = s.replace(/\[语音\]\s*\[语音转写\]\s*/g, '🎙 ');
        s = s.replace(/\[语音转写\]\s*/g, '🎙 ');

        // 4) OCR 区块标记与占位
        s = s.replace(/————\s*图片识别内容\s*————/g, '');
        s = s.replace(/————\s*图片识别内容结束\s*————/g, '');
        s = s.replace(/\[图片识别中[^\]]*\]/g, '');
        s = s.replace(/\[图片识别内容\]/g, '');
        s = s.replace(/【图片内容】/g, '');
        s = s.replace(/<\[图片(?:识别中)?[^\]]*\]>/g, '[图片]');

        // 5) 卡片标签：<card title="X">…</card> → [卡片] X
        s = s.replace(/<card\s+title="([^"]*)"[^>]*>/g, function (m, t) {
            return t ? '[卡片] ' + t + '\n' : '';
        });
        s = s.replace(/<\/card>/g, '');

        // 6) <file key="..." name="X"/> → [文件] X
        s = s.replace(/<file\b[^>]*?name="([^"]*)"[^>]*\/>/g, function (m, n) {
            return n ? '[文件] ' + n : '[文件]';
        });
        s = s.replace(/<file\b[^>]*\/>/g, '[文件]');

        // 7) 折叠空白 + 合并相邻重复的媒体标签
        s = s.replace(/[ \t]+/g, ' ');
        s = s.replace(/[ \t]*\n[ \t]*/g, '\n');
        s = s.replace(/\n{2,}/g, '\n');
        s = s.replace(/(\[(?:图片|视频|语音|文件)\])(?:\s*\1)+/g, '$1');
        s = s.trim();

        return s || _emptyFallback(msgType);
    }

    /**
     * 剥离钉钉/飞书原始消息里的机器占位符，保留用户真实文字。
     * 用于会话详情页富文本渲染前的预处理——与 cleanMsgPreview（紧凑列表用、会插入
     * [图片]/[视频] 占位）不同，这里不插入占位，因为图片/视频由 image_path_map 单独渲染。
     *
     * 剥离对象：OCR 区块分隔行、[图片消息](mediaId=…)/[本地图片] <path> 等媒体原始标记、
     * 裸 [图片识别中…]、钉钉 dws 下载提示。保留真实文字（如“可以了”“老徐…”）。
     */
    // app 类消息常整段是 JSON 外壳（如钉钉 {"textContent":{"text":"..."},"contentType":1}），
    // 剥壳保留用户真实文字；无文字时兜底 [应用消息]
    function _unwrapAppJson(raw) {
        const s = (raw == null ? '' : String(raw)).trim();
        if (!s.startsWith('{')) return null;
        // 必须是 app 类外壳（含 textContent/text 字段），避免误伤普通以 { 开头的文本
        if (!/"(?:textContent|text)"\s*:/.test(s)) return null;
        let obj = null;
        try {
            obj = JSON.parse(s);
        } catch (e) {
            // 残缺 JSON：退化宽松抠 text 字段
            const m = s.match(/"text"\s*:\s*"((?:[^"\\]|\\.)*)"/);
            if (m) {
                const t = m[1].replace(/\\"/g, '"').trim();
                if (t) return t;
            }
            return '[应用消息]';
        }
        if (obj && typeof obj === 'object') {
            const t1 = (obj.textContent && typeof obj.textContent.text === 'string') ? obj.textContent.text.trim() : '';
            if (t1) return t1;
            const t2 = (typeof obj.text === 'string') ? obj.text.trim() : '';
            if (t2) return t2;
            return '[应用消息]';
        }
        return '[应用消息]';
    }

    function cleanContentNoise(raw) {
        if (!raw) return raw;
        const unApp = _unwrapAppJson(raw);
        if (unApp !== null) return unApp;
        return String(raw)
            // OCR 区块分隔行（———— 图片识别内容 ———— / —— 图片识别内容结束 ——）
            .replace(/————\s*图片识别内容(开始|结束)?\s*————/g, '')
            // 媒体原始占位符（整行移除；图片/语音/视频由媒体渲染器单独处理）
            .replace(/\[图片消息\]\(\s*mediaId=[^)]*\)/g, '')
            .replace(/\[语音消息\]\(\s*mediaId=[^)]*\)/g, '')
            .replace(/\[视频消息\][^\n]*/g, '')
            .replace(/\[本地图片\][^\n]*/g, '')
            .replace(/\[本地文件\][^\n]*/g, '')
            // 裸 [图片识别中…]（区别于 <[图片识别中]> 占位，后者交给 renderMsgContent）
            .replace(/(?<!<)\[图片识别中[^\]]*\]/g, '')
            // 钉钉 dws 下载提示（语音/视频/文件尾部）
            .replace(/\s*注意：如需下载使用[^\n]*/g, '')
            // 折叠多余空行
            .replace(/\n{3,}/g, '\n\n')
            .replace(/^\n+|\n+$/g, '');
    }

    global.cleanMsgPreview = cleanMsgPreview;
    global.cleanContentNoise = cleanContentNoise;
    global.msgTypeLabel = msgTypeLabel;

    // ============ Chart.js 按需懒加载（F-H7） ============
    // 生产态原先在 index.html 用 <script defer> 直接拉 chart.umd.min.js（~205KB），
    // 每页首屏都下载。改为「用到才加载」：首次进入含图表的页才动态注入脚本，
    // 之后缓存 Promise，重复进入不再重复下载。仅当 canvas 存在且真正要 new Chart 时调用。
    let _chartLoadPromise = null;
    function loadChart() {
        if (typeof global.Chart !== 'undefined') return Promise.resolve(global.Chart);
        if (_chartLoadPromise) return _chartLoadPromise;
        _chartLoadPromise = new Promise(function (resolve, reject) {
            const s = document.createElement('script');
            s.src = '/static/vendor/chart.umd.min.js';
            s.async = true;
            s.onload = function () { resolve(global.Chart); };
            s.onerror = function () {
                _chartLoadPromise = null;
                reject(new Error('Chart.js 加载失败'));
            };
            document.head.appendChild(s);
        });
        return _chartLoadPromise;
    }
    global.loadChart = loadChart;

    // ============ 技能来源标识（平台内置 vs 用户安装） ============
    // 单一真源：src/skills/loader.py::classify_skill_origin（builtin=平台内置 /
    // user=用户安装）。Web 端所有涉及技能展示的界面（技能列表 / 技能弹窗 /
    // 意图映射 / 工具链路 / 路由追踪 / 决策流）共用本注册表与徽标渲染，
    // 保证「一眼可辨」的视觉语言全站一致。
    //
    // 两种用法：
    // 1) 列表页直接拿到 skill.origin 字段 → skillOriginBadgeHtml(origin)；
    // 2) 历史记录（决策 / 路由追踪）只有技能名 → ensureSkillOriginMap() 拉一次
    //    /api/skills 建 name→origin 映射，render 后 applySkillOriginBadges(root)
    //    把 [data-skill-origin] 占位槽补上徽标。
    const _skillOriginMap = new Map();   // skill name -> 'builtin' | 'user'
    let _skillOriginPromise = null;

    const _SKILL_ORIGIN_META = {
        builtin: {
            label: '内置', icon: 'fa-cube',
            title: '平台内置技能：随 Linkora 源码分发，修改会影响所有部署',
        },
        user: {
            label: '安装', icon: 'fa-arrow-down-to-bracket',
            title: '用户安装技能：来自 SkillHub 市场或手动安装，可随时卸载',
        },
    };

    /** 用 /api/skills 列表批量注册 name→origin（幂等，后写不覆盖已有）。 */
    function registerSkillOrigins(skills) {
        if (!Array.isArray(skills)) return;
        for (const s of skills) {
            if (s && s.name && (s.origin === 'builtin' || s.origin === 'user')) {
                _skillOriginMap.set(s.name, s.origin);
            }
        }
    }

    /** 确保来源映射已加载（全局只发一次请求）；失败静默降级为「不显示徽标」。 */
    function ensureSkillOriginMap() {
        if (_skillOriginPromise) return _skillOriginPromise;
        _skillOriginPromise = (typeof global.api !== 'undefined' && global.api && global.api.fetch)
            ? global.api.fetch('/api/skills')
                .then(function (data) { registerSkillOrigins((data && data.skills) || []); })
                .catch(function () { /* 徽标降级：不阻断页面渲染 */ })
            : Promise.resolve();
        return _skillOriginPromise;
    }

    /** 由显式 origin 渲染徽标 HTML（列表页用）；origin 缺失返回空串。 */
    function skillOriginBadgeHtml(origin) {
        const meta = _SKILL_ORIGIN_META[origin];
        if (!meta) return '';
        return '<span class="origin-badge origin-badge--' + origin + '" title="' + meta.title + '">'
            + '<i class="fa-solid ' + meta.icon + '"></i>' + meta.label + '</span>';
    }

    /** 由技能名查注册表渲染徽标 HTML（决策流 / 路由追踪等历史场景用）。 */
    function skillOriginBadge(name) {
        if (!name) return '';
        return skillOriginBadgeHtml(_skillOriginMap.get(name));
    }

    /** 把 root 内所有 [data-skill-origin] 占位槽补上徽标（重复调用安全）。 */
    function applySkillOriginBadges(root) {
        const scope = root || document;
        const slots = scope.querySelectorAll('[data-skill-origin]:not([data-skill-origin-done])');
        for (const el of slots) {
            const html = skillOriginBadge(el.getAttribute('data-skill-origin'));
            if (html) {
                el.innerHTML = html;
                el.setAttribute('data-skill-origin-done', '1');
            }
        }
    }

    global.registerSkillOrigins = registerSkillOrigins;
    global.ensureSkillOriginMap = ensureSkillOriginMap;
    global.skillOriginBadgeHtml = skillOriginBadgeHtml;
    global.skillOriginBadge = skillOriginBadge;
    global.applySkillOriginBadges = applySkillOriginBadges;
})(window);
