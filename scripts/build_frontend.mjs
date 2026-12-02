// scripts/build_frontend.mjs
// 前端构建：将 40+ CSS 与 30+ 经典 <script> 合并为单 bundle，减少首屏请求数（~70 → 2）。
//
// 设计要点（与现有「经典 script 共享全局作用域」加载方式 100% 行为等价）：
//  - 经典 <script> 各自顶层作用域本就共享全局；直接按模板顺序拼接，除顶层同名
//    const/let/class 会冲突外完全等价。已审计确认无真实冲突（DOMAIN 等均在 IIFE 内）。
//  - 逐文件剥离顶层 'use strict' 指令，使整 bundle 统一为 sloppy（避免严格模式污染
//    导致的块级函数声明语义变化），与各 page 经典脚本当前默认行为一致。
//  - esbuild 仅作「压缩」（minify，非 bundle），不重命名顶层 function/var（外部引用未知），
//    故 window.switchPage 等全局桥接与 onclick="switchPage()" 内联处理器不受影响。
//  - 压缩同时生成 .map sourcemap（--sourcemap），便于在浏览器 DevTools 中调试 14.8k 行前端；
//    manifest.json 额外记录 cssMap / jsMap 文件名。
//  - 内容哈希文件名 → 长效缓存；api.py 读取 dist/manifest.json 注入 ?v= 版本号。
//  - drafts.js 为 type=module，不参与合并，仍单独加载（见 index.html）。
//
// 运行：npm run build:frontend  （需在项目根目录执行）

import { readFileSync, writeFileSync, mkdirSync, existsSync, readdirSync, unlinkSync, watch, mkdtempSync, rmdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { dirname, join, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = join(__dirname, '..');
const STATIC = join(ROOT, 'web', 'static');
const OUT = join(STATIC, 'dist');
const ESBUILD = join(ROOT, 'node_modules', '.bin', 'esbuild');

// ---- 加载顺序严格对齐 web/templates/index.html（head CSS + 底部脚本）----
const CSS_ORDER = [
  'css/icons.css',
  'css/bootstrap-override.css',
  'css/theme.css',
  'css/pages/persona.css',
  'css/base/variables.css',
  // 主题配色（accent）令牌：必须跟在 variables.css 之后（覆盖其 :root 品牌色定义）
  'css/theme-accent.css',
  'css/base/reset.css',
  'css/base/utilities.css',
  'css/layout/app-shell.css',
  'css/layout/dashboard.css',
  'css/components/panel.css',
  'css/components/table.css',
  'css/components/toast.css',
  'css/components/button.css',
  'css/components/form.css',
  'css/components/kpi.css',
  'css/components/chart.css',
  'css/components/badge.css',
  'css/pages/dashboard.css',
  'css/pages/messages.css',
  'css/pages/rag.css',
  'css/pages/rules.css',
  'css/pages/settings.css',
  'css/pages/keywords.css',
  'css/pages/gate_rules.css',
  'css/pages/metrics.css',
  'css/pages/models.css',
  'css/pages/simulate.css',
  'css/pages/dead_letters.css',
  'css/pages/logs.css',
  'css/pages/drafts.css',
  'css/pages/tools.css',
  'css/pages/intent.css',
  'css/pages/summaries.css',
  'css/pages/guard.css',
  'css/motion.css',
  // PC 端精简层：统一间距/字号/组件样式，去掉重复标题与装饰；仅 >=769px 生效
  'css/pages/compact-desktop.css',
  // 移动端响应式修复：置于最后，确保覆盖前面各页的桌面端栅格/间距规则
  'css/mobile.css',
];

// 经典脚本（非 module）顺序；app.js 必须最后（window.X=X 桥接引用各 page 全局函数）。
const JS_ORDER = [
  'js/icons.js',
  'js/theme.js',
  'js/core/api.js',
  'js/core/store.js',
  'js/core/logger.js',
  'js/core/util.js',
  'js/core/ui.js',
  'js/components/kpiCard.js',
  'js/components/chartCard.js',
  'js/components/dataTable.js',
  'js/components/decisionTable.js',
  'js/components/panel.js',
  'js/components/stateBadge.js',
  'js/components/cardValidator.js',
  'js/services/observabilityService.js',
  'js/services/routingQualityService.js',
  'js/services/dashboardReliabilityService.js',
  'js/pages/config.js',
  'js/pages/dead_letters.js',
  'js/pages/offhours_todos.js',
  'js/pages/dashboard.js',
  'js/pages/departments.js',
  'js/pages/intent.js',
  'js/pages/keywords.js',
  'js/pages/gate_rules.js',
  'js/pages/guard.js',
  'js/pages/messages.js',
  'js/pages/rag.js',
  'js/pages/skills.js',
  'js/pages/vector_status.js',
  'js/pages/routetrace.js',
  'js/pages/tools.js',
  'js/pages/persona.js',
  'js/pages/metrics.js',
  'js/pages/models.js',
  'js/pages/cost_quality.js',
  'js/pages/logs.js',
  'js/pages/summaries.js',
  'js/core/mobile_experience.js',
  'js/core/app.js',
  'js/core/onboarding.js',
  'js/pages/simulate.js',
];

function read(rel) {
  const p = join(STATIC, rel);
  if (!existsSync(p)) throw new Error(`构建缺失源文件: ${rel}`);
  return readFileSync(p, 'utf8');
}

function stripUseStrict(src) {
  // 仅剥离文件最开头的 'use strict' 指令（拼接后统一 sloppy，避免严格模式污染）
  return src.replace(/^\s*['"]use strict['"]\s*;?\s*/, '');
}

function concat(order, sep) {
  return order
    .map((rel) => `/* === ${rel} === */\n` + stripUseStrict(read(rel)))
    .join(sep);
}

function minify(code, loader) {
  if (!existsSync(ESBUILD)) {
    console.warn('[build] 未找到 esbuild，跳过压缩（仍输出未压缩 bundle）');
    return { code, map: null };
  }
  // 用临时文件而非 stdin 传递源码：超大拼接输入经 execFileSync 的 stdin 管道
  // 易触发 esbuild 死锁（父进程写 stdin 与读 stdout 互锁），落盘后由 esbuild 直接读文件最稳。
  const tmp = mkdtempSync(join(tmpdir(), 'lb-build-'));
  const srcPath = join(tmp, `in.${loader}`);
  const outPath = join(tmp, `out.${loader}`);
  writeFileSync(srcPath, code);
  try {
    // 传文件路径时 esbuild 按扩展名推断 loader（in.css/in.js），无需 --loader。
    // --sourcemap 生成独立 out.<loader>.map；压缩产物末尾带
    // //# sourceMappingURL=out.<loader>.map（CSS 为 /*# ... */），构建后再改写成最终文件名。
    execFileSync(ESBUILD, ['--minify', '--sourcemap', `--outfile=${outPath}`, srcPath], {
      maxBuffer: 1 << 28,
    });
    const minCode = readFileSync(outPath, 'utf8');
    let map = null;
    const mapPath = outPath + '.map';
    if (existsSync(mapPath)) map = normalizeMap(readFileSync(mapPath, 'utf8'), loader);
    return { code: minCode, map };
  } catch (e) {
    console.warn('[build] esbuild 压缩失败，回退未压缩：', e.message);
    return { code, map: null };
  } finally {
    for (const p of [srcPath, outPath, outPath + '.map']) {
      try { unlinkSync(p); } catch { /* ignore */ }
    }
    try { rmdirSync(tmp); } catch { /* ignore */ }
  }
}

// esbuild 会把输入文件的**绝对路径**写进 map.sources——而输入落在随机临时目录
// （/var/folders/.../lb-build-xxxx/in.js），导致每次构建 .map 都变、dist 永久漂移、
// CI 的「重建后 git diff --quiet」门禁失效。这里把 sources 规范化为稳定名。
// （不能用 --sourcefile：该开关仅对 stdin 输入生效，配文件输入会让 esbuild 报错回退未压缩。）
function normalizeMap(mapText, loader) {
  try {
    const m = JSON.parse(mapText);
    m.sources = (m.sources || []).map(() => `in.${loader}`);
    return JSON.stringify(m);
  } catch (e) {
    console.warn('[build] sourcemap 规范化失败，原样输出：', e.message);
    return mapText;
  }
}

function hashOf(s) {
  return createHash('sha256').update(s).digest('hex').slice(0, 12);
}

// ---- 单次构建：清理旧 bundle → 合并压缩(+sourcemap) → 写 manifest ----
function emit(name, min) {
  let code = min.code;
  if (min.map) {
    const mapName = name + '.map';
    writeFileSync(join(OUT, mapName), min.map);
    // 把压缩产物末尾的 sourceMappingURL 指向最终 map 文件名（原指向临时 out.* 名）
    code = code
      .replace(/\/\/# sourceMappingURL=.*$/m, `//# sourceMappingURL=${mapName}`)
      .replace(/\/\*# sourceMappingURL=.*\*\//, `/*# sourceMappingURL=${mapName} */`);
  }
  writeFileSync(join(OUT, name), code);
  return name;
}

function build() {
  if (existsSync(OUT)) {
    for (const f of readdirSync(OUT)) {
      if (f.startsWith('bundle.')) unlinkSync(join(OUT, f));
    }
  } else {
    mkdirSync(OUT, { recursive: true });
  }

  const cssMin = minify(concat(CSS_ORDER, '\n'), 'css');
  const cssName = `bundle.${hashOf(cssMin.code)}.css`;
  emit(cssName, cssMin);

  const jsMin = minify(concat(JS_ORDER, '\n;\n'), 'js');
  const jsName = `bundle.${hashOf(jsMin.code)}.js`;
  emit(jsName, jsMin);

  const manifest = {
    css: cssName,
    js: jsName,
    cssMap: cssMin.map ? cssName + '.map' : null,
    jsMap: jsMin.map ? jsName + '.map' : null,
  };
  writeFileSync(join(OUT, 'manifest.json'), JSON.stringify(manifest, null, 2));

  console.log(
    `[build] 完成：CSS ${CSS_ORDER.length} 文件 → ${cssName} (${cssMin.code.length} B)` +
      (cssMin.map ? ` + ${cssName}.map` : '') +
      `；JS ${JS_ORDER.length} 文件 → ${jsName} (${jsMin.code.length} B)` +
      (jsMin.map ? ` + ${jsName}.map` : '')
  );
}

const WATCH = process.argv.includes('--watch');
if (WATCH) {
  // 监听模式：监视 web/static 下任意 css/js 源码变更，防抖后自动重建 dist，
  // 让你或我本地改动前端后无需手动跑构建即可拿到最新编译产物（api.py 读 manifest 注入版本）。
  console.log('[build] 监听模式：监视 web/static 变动，自动重新编译前端…  (Ctrl+C 退出)');
  let timer = null;
  const trigger = () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      try {
        build();
      } catch (e) {
        console.error('[build] 重建失败：', e.message);
      }
    }, 120);
  };
  try {
    watch(
      STATIC,
      { recursive: true },
      (_event, filename) => {
        if (!filename) return;
        if (filename.startsWith('dist' + sep)) return; // 忽略产物自身写入
        if (!/\.(css|js)$/.test(filename)) return;
        trigger();
      }
    );
  } catch (e) {
    console.error('[build] 无法启动监听（当前平台不支持 recursive watch）：', e.message);
    process.exit(1);
  }
} else {
  build();
}
