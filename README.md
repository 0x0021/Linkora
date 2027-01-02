<div align="center">

# 灵桥 · Linkora

**多平台 AI 智能连接中枢** —— 钉钉 / 飞书 / 企业微信，一个能读企业知识、会调工具、可人工审核的 AI 分身。

![Python](https://img.shields.io/badge/Python-%E2%89%A53.14-3776AB?logo=python&logoColor=white)![FastAPI](https://img.shields.io/badge/Web-FastAPI-009688?logo=fastapi&logoColor=white)![Platforms](https://img.shields.io/badge/平台-钉钉%20%7C%20飞书%20%7C%20企微-4a86e8)![Docker](https://img.shields.io/badge/部署-Docker%20Compose-2496ED?logo=docker&logoColor=white)
![CI](https://github.com/0x0021/Linkora/actions/workflows/ci.yml/badge.svg)![Release](https://img.shields.io/github/v/release/0x0021/Linkora?label=Release&color=blue)[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](https://github.com/the-shop/mitnc/blob/v1.1/LICENSE)

![Linkora · 灵桥](docs/assets/brand/linkora-hero-light.png#gh-light-mode-only)
![Linkora · 灵桥](docs/assets/brand/linkora-hero-dark.png#gh-dark-mode-only)

**管理台实拍**（姓名等个人信息已脱敏）

![Linkora Web 管理台](docs/assets/brand/linkora-web-preview.gif)

</div>

消息进来 → 规则 / 意图分流 → 命中知识库或调用工具 → LLM 生成回复 → 原路发回；全过程在 Web 管理台可查、可调、可审批。三平台各自独立适配、独立数据库、独立轮询器，数据物理隔离，可按平台独立启停。

## 快速开始

```bash
git clone <repo-url> linkora && cd linkora
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp config.yaml.example config.yaml   # 至少填 llm.api_key / llm.base_url、platforms[].adapter.cli_path
dws auth login                       # 飞书：lark-cli login；企微：wecom-cli login

.venv/bin/python scripts/run_linkora.py
# Web 管理台 → http://localhost:8080
```

Docker：`docker compose up -d`。默认单进程（`both`，Web 与轮询同进程，避免 SQLite 跨进程写锁争用）；大规模部署才加 `--multi-process`。后台常驻用 `nohup .venv/bin/python scripts/run_linkora.py > logs/$(date +%Y%m%d).log 2>&1 &`，停止用 `pkill -f run_linkora.py`。更多参数见 `scripts/run_linkora.py --help` 与 [部署指南](docs/deployment.md)。

## 核心能力

- **多平台接入**：钉钉 / 飞书 / 企微物理隔离到不同 SQLite 库；自动区分单聊 / 群聊 / 系统推送，消息编辑撤回同步、短时多条防抖合并。Web 与后台轮询可分离进程。
- **RAG 知识库**：PDF / Word / PPT / 图片 OCR / Markdown / URL / 钉钉文档 / 飞书文档 / 维基空间；BGE 本地离线向量 + BM25 混合重排；低置信度不强行作答，另支持「严格问答模式」，未命中直接返回固定「未收录」文案。
- **规则与工具**：关键词毫秒级命中、不走 LLM；41 个意图 + 49 个内置工具（`BUILTIN_TOOL_MANIFEST` 单一真源），覆盖消息、知识文档、组织人员、日程待办、审批、考勤、会议纪要、日志、语义检索等；黑白名单与路由决策可追溯。
- **Web 管理台（`:8080`）**：仪表盘、对话记录、知识库、规则配置、草稿审批、在线编辑 `config.yaml`、日志 / 健康检查 / 决策追踪 / 成本看板 / 对话摘要 / 安全防护页；7 款主题配色，登录令牌自动续期。
- **安全与智能增强**：入站提示词注入识别与边界隔离（不碰正常业务措辞）、回复密钥脱敏、频率控制与审计；跨会话长期记忆、图片 OCR、长对话异步摘要、语气人格抽取、定时同步备份；工作时间外未回复消息转个人待办与每日摘要主动触达（均默认关闭）。

## 配置

`config.yaml` 为运行期真源，Web 管理台同步读写、保存即生效；完整示例见 [config.yaml.example](config.yaml.example)，全部字段与默认值见 [配置参考](docs/configuration.md)。轮询参数在 `platforms[].poller` 按平台隔离（根级 `poller:` 仅作 legacy 兼容）。

## 项目结构

```
linkora/
├── main.py                 # 兼容门面；真实入口在 src/platform/lifecycle.py
├── scripts/run_linkora.py  # 启动器
├── config.yaml(.example)   # 核心配置 / 完整示例
├── src/                    # 平台运行时、IM 与 dws 适配器、LLM、记忆、工具、技能、意图、轮询器
├── web/                    # FastAPI 管理台（routers/ + static SPA）
├── docs/ · tests/ · data/ · logs/ · docker/
```

## 开发

```bash
.venv/bin/python -m pytest tests/ -q                       # 一律用项目内 .venv
KMP_DUPLICATE_LIB_OK=TRUE .venv/bin/python -m pytest tests/ -q  # macOS 上含 torch 的测试
npm run build:frontend                                     # 改前端后重建 dist
```

改 `src/` 后需重启 bot 生效；提交规范与新增工具登记见 [开发指南](docs/DEV_GUIDE.md) 与 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 文档

| 上手 | 理解系统 | 开发与参考 |
| --- | --- | --- |
| [配置参考](docs/configuration.md) | [架构设计](docs/architecture.md) | [开发指南](docs/DEV_GUIDE.md) |
| [部署指南](docs/deployment.md) | [设计总览](docs/design.md) | [长期记忆](docs/memory.md) |
| [常见问题](docs/faq.md) | [RAG 知识库](docs/rag.md) | [Web API](docs/web-api.md) |
| [给 AI 的部署指令](docs/ai-prompt.md) | [意图分类](docs/intent-model.md) · [工具清单](docs/tools.md) | [第三方组件声明](docs/third-party.md) |

## 许可与署名

自 v1.1.0 起基于 [MIT + No Capture License (MITNC-1.1)](https://github.com/the-shop/mitnc/blob/v1.1/LICENSE) 发布（v1.0.x 及更早为 GPL-3.0-or-later）；NC 指 No Capture，使用、修改、分发与商用均自由，详见 [LICENSE](LICENSE)。钉钉 `dws`、飞书 `lark-cli`、企微 `wecom-cli` 与 Tesseract OCR 由使用者自行安装，不随仓库分发；完整第三方组件清单见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

> 图标由 [Font Awesome Free 7.3.1](https://fontawesome.com/) 提供，© Fonticons, Inc.，依 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 授权使用；字体依 [SIL OFL 1.1](https://openfontlicense.org/) 授权，代码依 MIT 授权。
