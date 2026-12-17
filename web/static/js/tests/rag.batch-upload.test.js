// RAG 批量上传「选中一个文件却出现两条」回归测试。
// 根因有二：
//   1) addBatchFiles 去重取错字段（f.name / f.size，实际结构为 { file, ... }）；
//   2) app.js 的 input 事件委托未排除 file input，浏览器选完文件派发
//      input + change 两次，handleBatchFileSelect 被调用两遍。
// 经典脚本用 window.eval 加载，顶层 function 即 window 全局。
import { describe, it, expect, beforeAll, vi } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

const read = (rel) => fs.readFileSync(path.resolve(__dirname, rel), 'utf8');

beforeAll(() => {
  // iconize 正常由 icons.js 注入；这里给最小实现，避免渲染列表时 NPE。
  globalThis.iconize = window.iconize = (s) => s;
  // batchUploadFiles 是 rag.js 内部的 let，不挂 window；在同一 eval 作用域内追加访问器。
  window.eval(read('../pages/rag.js') + `
    window.__batchFiles = () => batchUploadFiles;
    window.__resetBatch = () => { batchUploadFiles.length = 0; };
  `);

  // app.js 整段加载依赖 loadKeywords 等页面全局，这里只截取「事件委托」那段
  // （runAction + click/change/input 三个监听器），正是本测试要验证的逻辑。
  const app = read('../core/app.js');
  const a = app.indexOf('function runAction(e, attr) {');
  const b = app.indexOf("document.addEventListener('input',", a);
  const c = app.indexOf('}, false);', b) + '}, false);'.length;
  if (a < 0 || b < 0 || c < b) throw new Error('app.js 事件委托代码结构变化，请更新本测试');
  window.eval(`
    window.Linkora = window.Linkora || {};
    window.Linkora.actions = window.Linkora.actions || {};
    const L = window.Linkora;
  ` + app.slice(a, c));
});

describe('批量上传文件入列去重', () => {
  it('同名同大小的文件重复添加只保留一条', () => {
    window.__resetBatch();
    const f = { name: '电脑更换原则.md', size: 6246 };
    window.addBatchFiles([f, f, { name: '电脑更换原则.md', size: 6246 }]);
    expect(window.__batchFiles().length).toBe(1);
  });

  it('不同文件（含仅大小不同）仍全部入列', () => {
    window.__resetBatch();
    window.addBatchFiles([
      { name: 'a.md', size: 100 },
      { name: 'a.md', size: 200 },
      { name: 'b.pdf', size: 100 },
    ]);
    expect(window.__batchFiles().length).toBe(3);
  });
});

describe('file input 事件委托不双发', () => {
  it('input 不分发、change 仅分发一次', () => {
    const input = document.createElement('input');
    input.type = 'file';
    input.setAttribute('data-action', 'testFilePick');
    input.setAttribute('data-args', '["@event"]');
    document.body.appendChild(input);
    const spy = vi.fn();
    window.testFilePick = spy;

    input.dispatchEvent(new Event('input', { bubbles: true }));
    expect(spy).toHaveBeenCalledTimes(0);
    input.dispatchEvent(new Event('change', { bubbles: true }));
    expect(spy).toHaveBeenCalledTimes(1);

    input.remove();
  });
});
