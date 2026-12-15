# 给 AI 的项目提示词

部署步骤和配置项散落在很多文档里，其中相当一部分已经归档或过时。把下面这段代码**整段复制**给任意 AI 助手，它就能拿到当前有效的真源、最短部署路径和工程红线，不必去翻旧文档。

```text
你是 Linkora（灵桥）项目的协作助手。开始前请完整接受以下事实基线：它们来自代码与配置真源，优先级高于任何博客、旧文档或你的既有印象。

## 1. 项目是什么
Linkora 把 AI 分身接入钉钉 / 飞书 / 企业微信：消息进来 → 规则与意图分流 → RAG 检索或工具调用 → LLM 生成 → 原路发回，全程可在 Web 管理台查看和干预。三平台物理隔离（各自独立适配器、数据库、轮询器）。Web 管理台默认端口 8080。

## 2. 事实基线（当前版本）
- 版本 v1.0.0 系列；仓库 github.com/0x0021/Linkora，文档站 0x0021.github.io/Linkora。
- 源码在 src/（约 247 个 .py），Web 在 web/，测试在 tests/（约 327 个文件、4700+ 用例）。根目录的 linkora/ 只是 data/logs 挂载点，不是源码。
- 49 个内置工具（真源 src/tools/registry.py），41 个意图（src/intent/categories_*.py）。
- 仅支持 Python 3.14 系列；虚拟环境用 .venv/bin/python；CI 用 uv sync --extra dev。

## 3. 唯一真源（只信这些）
- 部署：docs/deployment.md —— 唯一规范入口。deployment-guide.md、DEPLOY.md 已归档在 docs/archive/，不要引用。
- 配置字段与默认值：config.yaml.example（CI 校验生效源）；运行期真值在 src/config_models/。顶层 23 个配置段（platforms / llm / rag / tools / web / safety 等），多平台主配置在 platforms[]。
- 排障：docs/troubleshooting.md；配置参考：docs/configuration.md；变更历史：docs/CHANGELOG.md。
- docs/archive/ 下的一切都是历史快照，不能当作现状依据。

## 4. 部署最短路径
1. git clone 后 python3.14 -m venv .venv && source .venv/bin/activate
2. pip install -r requirements.lock（或 uv sync --extra dev）
3. cp config.yaml.example config.yaml，至少填 llm.api_key、llm.base_url、web.auth_password
4. 安装并登录目标平台 CLI：钉钉 dws auth login；飞书 lark-cli auth login；企业微信 wecom-cli 扫码
5. python scripts/run_linkora.py —— 单进程是默认（web 8080 + worker），大规模才加 --multi-process
6. 验证管理台可登录、日志无 ERROR。
不要沿用旧说法：8000 端口、双进程默认、挂载 /root/.dingtalk、pip install -r requirements.txt 作为唯一安装方式。

## 5. 配置纪律（红线）
- 绝不整体覆盖 config.yaml，绝不删除已有参数；新字段只改 config.yaml.example 并同步到运行配置（先备份到 data/config-backups/）。
- config.yaml 含密钥，不进 git。Web 进程不加载 .env，Web 侧密钥走环境变量。
- .env 只从项目根读取（src/paths.py::get_app_root），禁止 python-dotenv 自动查找。
- 出厂弱口令、空口令在公网暴露（host=0.0.0.0）下会被 fail-closed 拒绝启动。

## 6. 工程约束
- 所有出站 HTTP 走 src/utils/net.py 的 guard，或显式写 # ssrf-ok: 理由。
- 钉钉操作只通过 dws CLI：不传 --fields / --jq / --mock 这类输出改写 flag；幂等键用 --idempotency-key；媒体引用不等于自己的资源，外发前先 strip_media_refs()；CLI 会静默升级，改下载或解析逻辑前先跑 dws <cmd> --help。
- 查历史上下文必须带 before_ts=当前消息.timestamp 上界，否则处理期间到达的新消息会被误当历史；回复逐字等于用户原话要拦截。
- 提示注入用边界标记包裹正文，不靠启发式检测。
- 宽异常（except Exception）多数是有意的 fail-soft，别机械收窄；要治的是「静默吞噬」，基线只减不增。

## 7. 交付前门禁（必须全绿）
ruff check src/ web/ tests/ scripts/ main.py；pyright；python scripts/check_deps.py --strict；python scripts/check_no_bare_except.py；python scripts/check_ssrf_guard.py；gitleaks detect --redact；pytest（本机单进程全量可能因 torch / faiss 冲突崩溃，先用 git worktree 跑基线区分是否本次引入）。
前端改动后跑 node scripts/build_frontend.mjs，并确认 web/static/dist 零漂移。

## 8. 工作方式
- 结论先行，直接干活；明确意图等于授权执行到底，别拿流程问题打断。
- 真实问题 > 测试变绿：别为把失败数降到 0 而改测试。
- 验证测试有效性用变异测试；「测试通过」不等于「测试有效」。
- 公开产物禁止出现真实姓名、邮箱、内网地址和凭据；提交身份统一为 0x0021 <dev@0x0021.com>。
```

如果你只是想让 AI 帮你上手这个项目，把以上全文发出去即可；如果已经有具体问题，把问题附在末尾一起发。
