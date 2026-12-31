// models.asr.render.test.js — 模型状态页 TinyASR 卡片渲染断言
// 验证：状态徽标 / 依赖体检 / 平台开关 / 未就绪安装引导（含复制按钮）/ 试转写入口（禁用态）/ 转义
import { describe, it, expect, beforeAll } from 'vitest';

let renderAsrCard;

beforeAll(async () => {
  await import('../core/util.js'); // escapeHtml 跨文件依赖（生产实现）
  await import('../pages/models.js');
  renderAsrCard = window.renderAsrCard;
  expect(typeof renderAsrCard).toBe('function');
});

const BASE = {
  state: 'ready', ready: true, enabled: true, lang: 'zh', timeout_seconds: 60,
  model: 'TinyASR zh（INT4 Zipformer）',
  runtime: '本地 Rust CLI + ffmpeg（离线，无需联网）',
  model_dir: '/data/models/tinyasr', size_bytes: 37200000,
  checks: { ffmpeg: true, cli: true, model: true, vad: true }, missing: [],
  platforms: { dingtalk: true, feishu: false },
  install_hint: 'bash scripts/setup_tinyasr.sh',
  max_upload_bytes: 10 * 1024 * 1024,
};

describe('renderAsrCard 语音转写模型卡', () => {
  it('ready：展示模型信息、依赖勾选、平台开关与可用的试转写入口', () => {
    const html = renderAsrCard(BASE);
    expect(html).toContain('语音转写模型 (TinyASR)');
    expect(html).toContain('已就绪');
    expect(html).toContain('TinyASR zh（INT4 Zipformer）');
    expect(html).toContain('✓ ffmpeg');
    expect(html).toContain('✓ tinyasr-cli');
    expect(html).toContain('✓ zh.tzf 模型');
    expect(html).toContain('✓ silero_vad.onnx');
    expect(html).toContain('钉钉 开');
    expect(html).toContain('飞书 关');
    expect(html).toContain('35.5 MB');
    expect(html).toContain('data-action="asrFileChosen"');
    expect(html).toContain('data-action="asrRunTest"');
    // 就绪态：文件选择未禁用，且不出现安装引导
    expect(html).not.toMatch(/id="asr-test-file"[^>]*\sdisabled/);
    expect(html).not.toContain('asrCopyInstallCmd');
  });

  it('not_ready：列出缺失依赖并给安装命令与复制按钮，试转写禁用', () => {
    const html = renderAsrCard({
      ...BASE, state: 'not_ready', ready: false,
      checks: { ffmpeg: false, cli: false, model: true, vad: true },
      missing: ['ffmpeg', 'cli'], size_bytes: 0,
    });
    expect(html).toContain('未就绪');
    expect(html).toContain('✗ ffmpeg');
    expect(html).toContain('✗ tinyasr-cli');
    expect(html).toContain('缺少：ffmpeg、cli');
    expect(html).toContain('bash scripts/setup_tinyasr.sh');
    expect(html).toContain('data-action="asrCopyInstallCmd"');
    expect(html).toMatch(/id="asr-test-file"[^>]*\sdisabled/);
    expect(html).toMatch(/data-action="asrRunTest"[^>]*\sdisabled/);
  });

  it('disabled：提示去系统配置开启，不展示安装引导', () => {
    const html = renderAsrCard({ ...BASE, state: 'disabled', enabled: false });
    expect(html).toContain('已禁用');
    expect(html).toContain('语音转写已关闭');
    expect(html).not.toContain('asrCopyInstallCmd');
  });

  it('模型目录等字段 HTML 转义（不注入原始标签）', () => {
    const html = renderAsrCard({ ...BASE, model_dir: '<img src=x onerror=alert(1)>' });
    expect(html).not.toContain('<img src=x');
    expect(html).toContain('&lt;img src=x onerror=alert(1)&gt;');
  });
});
