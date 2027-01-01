# AI Actuarial Info Search

[English](README.md) | [简体中文](README.zh-CN.md)

AI Actuarial Info Search 是面向精算和保险研究场景的 FastAPI + React 文档智能平台，用于发现、下载、编目、转换、搜索并问答公开网站文档和浏览器上传的本地文件。

## 当前状态

`main` 已体现 2026 产品整合与飞书计划路线图的最终状态：

- **运行时：** FastAPI 是唯一 `/api/*` 权威入口；React/Vite 是唯一维护中的产品 UI。旧 server-rendered/Replit 时代工作流已退出当前产品。
- **安全/RBAC：** session/token 鉴权、细粒度权限、upload-batch 文件导入、公共 URL SSRF 防护、登录/注册限流，以及 Chat 文档上下文边界控制已启用。
- **客户产品面：** Dashboard 优先展示客户关心的来源、分类、来自后端 weekly summary 的最新周报新增、资料详情和问 Agent 入口；后台处理指标放在 admin/ops 页面，不再作为首页主内容。
- **Markdown 转换：** 由 `config/markdown_conversion.yaml` 和 Settings 管理工具顺序、格式路由、付费/API 工具开关和 tuning；付费/API 工具默认不自动触发。
- **采集自动化：** 支持配置站点爬取、搜索服务兜底、浏览器上传文件导入、typed 定时任务、`weekly_summary`、`full_pipeline`，以及 web-listening 规则 draft/validate/materialize。
- **周报新增：** `/api/weekly-updates` 和 `/api/weekly-updates/latest` 基于 `files.first_seen` 汇总新发现资料；默认 weekly task 使用 `relative_period: previous_week` 覆盖已完成的 UTC ISO 周。
- **RAG 和 Chat：** 标准向量 RAG 与 Agentic RAG 并存。Chat 已转为知识库优先体验，保留会话历史，支持标准多知识库 Chat 和单个 ready KB 的 Agentic 模式。
- **路线图完成：** Agentic RAG PR #133-#145、整合 PR #147-#154，以及飞书计划 managed PR-A 到 PR-I（#156-#164）均已合并；当前没有未完成的 managed-roadmap PR。

## 可插拔 CLI/API 流水线

所有核心流程能力都以可独立调用的 CLI 和/或 API 形式提供。每个处理阶段都复用同一领域服务，并通过稳定的 JSON 任务或资源契约定义输入输出，因此 React UI、内置流水线和外部自动化调用的是同一套能力。通用的 `task run` CLI 与 `POST /api/collections/run` API 可以启动单个阶段；采集、流水线控制、Embedding 覆盖率、知识库绑定、索引、Ready Data 和 Chat 也有各自聚焦的 CLI/API 资源。

```mermaid
flowchart LR
    CLI["CLI"] --> Contract["稳定的任务/资源<br/>JSON 契约"]
    API["FastAPI"] --> Contract
    UI["React UI"] --> API

    subgraph Acquisition["可插拔采集入口"]
        Scheduled["定时配置站点爬取"]
        OnDemand["按需站点或 URL 采集"]
        Search["搜索服务发现/兜底"]
        Upload["浏览器文件/文件夹上传"]
        WebPage["HTML 页面正文采集"]
    end

    Contract --> Scheduled
    Contract --> OnDemand
    Contract --> Search
    Contract --> Upload
    Contract --> WebPage
    Scheduled --> Source["统一保存的源文件<br/>+ 来源元数据"]
    OnDemand --> Source
    Search --> Source
    Upload --> Source
    WebPage --> Source
    Source --> Markdown["Markdown 转换"]
    Markdown --> Catalog["编目 + 分类"]
    Catalog --> Chunk["Chunk 生成"]
    Chunk --> Embedding["Embedding 生成"]
    Embedding --> Binding["KB 成员关系 +<br/>精确 Chunk Set 绑定"]
    Binding --> Index["KB 索引构建"]
    Index --> StandardChat["标准 RAG Chat KB"]
    Index --> Ready["Ready Data 构建<br/>校验 + 可选发布"]
    Ready --> AgenticChat["Agentic RAG Chat KB"]
```

采集层可以持续扩展。仓库已经支持配置化/定时站点爬取、直接 URL 采集、浏览器 upload-batch 文件导入、搜索服务兜底和 HTML 页面正文采集。新增采集器可以实现统一的 `BaseCollector` 输入输出契约；外部采集程序也可以产出同样的已保存文件和来源元数据契约，而不需要修改 Markdown 转换及后续阶段。

采集之后的各阶段既可以独立运行，也可以由外部编排器按需要组合。产品目前已经提供一条受支持的端到端自动流程：**定时采集 → Markdown → 编目/分类 → Chunk + Embedding → 已配置的 KB 成员关系/绑定 → KB 索引 + Ready Data → Chat KB**。内置 baton 是一条固定、可观察的组合，不是通用 DAG 编辑器。配置好知识库组成、Chunk Profile、绑定策略和 Embedding Identity 后，一轮自动采集可以继续生成已提交的 KB 索引和通过校验的 Ready Data 候选版本。标准 RAG 使用已提交的索引；启用 Ready Data 自动发布后，Agentic RAG 使用已发布版本。

这种拆分让后续升级保持局部化：采集器、转换引擎、分类器、Chunker、Embedding Provider、KB 索引/Ready Data Builder 或 Chat 检索策略都可以单独替换或升级，只需继续遵守该阶段的输入输出契约。

## 功能集

### 发现、导入和编目

- 爬取精算和保险组织网站。
- 通过 Brave/SerpAPI 等搜索服务扩展发现范围。
- 下载 PDF、Word、PowerPoint、Excel 和 HTML 来源。
- 通过浏览器选择并上传本地文件/文件夹。
- 使用 SHA-256 去重，并增量生成摘要、关键词和分类。
- 基于新发现文件生成 weekly update 摘要。

### Markdown 转换

- 使用本地或 API 引擎将文档转换为 Markdown。
- 通过 `config/markdown_conversion.yaml` 或 Settings 配置转换行为。
- 按格式路由工具、调整 scan/page 限制，并让付费/API 工具保持 opt-in。

### Web-listening 规则

- 根据来源 URL 和采集目标生成 `web-listening-agent-rule.v1` YAML 草稿。
- 在应用前校验 rule YAML。
- 将校验后的规则 materialize 为 acquisition profile、定时 `full_pipeline` monitor task、section selection 和 monitor scope 配置。

### RAG、Agentic RAG 和 Chat

- 管理 RAG 知识库、文件、分类、chunk profile 和索引任务。
- 使用标准向量 RAG 与知识库对话。
- 单次文档对比最多选择 3 个文档来源。
- 为知识库构建 `general`、`regulation`、`formula` 三种 Agentic RAG `ready_data` 清单。
- 在 Chat 中使用 Agentic RAG，对单个 ready KB 返回确定性证据、结构化引用和可检查 tool trace。
- 直接使用 ready-data summary、title、section、relation、formula、table、calculation-term 工具。

### 管理和运维

- 从 Settings 保存 AI/search provider credential 为数据库加密凭据。
- 通过 React UI 管理站点、schedule、任务、日志、用户、安全设置、模型目录和知识库。
- 生产密钥放在 `.env`/环境变量和加密 DB credential 中，不提交到 YAML。

## 快速开始

### 环境要求

- uv，最低支持 Python 3.13。开发和生产镜像使用 3.14，CI 同时测试 3.13 和 3.14。
- PostgreSQL 16 服务和应用数据库
- Node.js `^20.19.0` 或 `>=22.12.0`，用于 Vite 7 前端工具链
- 使用 OpenDataLoader PDF 转换时，`PATH` 中需要 Java 11+
- 启用 session 登录时需要 `FASTAPI_SESSION_SECRET`
- provider credential 存入数据库时需要稳定的 `TOKEN_ENCRYPTION_KEY`

### 启动 API

```bash
uv sync --locked
export DATABASE_URL='postgresql://<user>:<password>@127.0.0.1:5432/ai_actuarial'
uv run --locked python -m ai_actuarial api --host 127.0.0.1 --port 8000
```

用 `uv run --locked ruff check` 检查代码和导入顺序，用 `uv run --locked ruff format` 格式化。修改依赖后运行 `uv lock` 并提交锁文件。可用 `uv run --locked --python 3.13 python -m pytest` 验证最低版本。

运行时会初始化版本化 PostgreSQL schema。数据库凭据放在私有进程环境或
secret store。文件数据与 PostgreSQL 分开保存：在当前配置中设置绝对路径
`paths.data`（或 `DATA_DIR`），例如 `D:/AI_actuarial_inforsearch/data`。

### 启动 React UI

```bash
npm install
npm run dev
```

浏览器打开 `http://127.0.0.1:5173`。Vite 会把 `/api/*` 代理到 `http://127.0.0.1:8000`。

如果 `http://127.0.0.1:5173/` 返回 `404`，通常说明另一个 Node/Vite 进程占用了该端口。请在本仓库目录运行 `npm run dev`，并使用 Vite 输出的地址。

## 核心配置

当前有四类配置来源：

- `config/sites.yaml`：非密钥运行配置，包括站点、路径、AI routing、RAG、搜索、schedule、feature switches 和 web-listening materialized 配置。
- `config/markdown_conversion.yaml`：Markdown 转换工具顺序、格式路由、付费工具开关和 tuning。
- 数据库加密 credential：provider API key、base URL 等，从 Settings 管理。
- `.env` / 进程环境：部署密钥和生产级显式覆盖项。

不要把 provider API key 提交到 YAML，也不要长期放在 `.env`。建议从 Settings 保存为加密 credential，再在 `sites.yaml` 中绑定稳定 credential id，例如 `openai:llm:instance:default`。

重要变量：

- `FASTAPI_SESSION_SECRET`：session 登录必需。
- `TOKEN_ENCRYPTION_KEY`：解密数据库 provider credential 必需，必须保持稳定。
- `BOOTSTRAP_ADMIN_TOKEN`：可选的本地/admin 恢复 token。
- `FASTAPI_CORS_ORIGINS`：部署后允许访问 API 的浏览器 origin。
- `TRUST_PROXY`：只有当 API 只能被可信反向代理直连时才设为 `true`。
- `CONFIG_WRITE_AUTH_TOKEN`：兼容 token，除非明确需要 `X-Auth-Token`，否则可不启用。

鉴权、全局日志、文件删除、限流、CSRF、错误详情和安全响应头等功能开关在 `config/sites.yaml -> features` 中，也可以从 Settings 修改。如果进程环境变量设置了同名部署覆盖，Settings 会将该值标记为 locked。

PostgreSQL 是唯一应用运行时数据库。通过 `DATABASE_URL` 或
`database.url_env` 配置连接串。SQLite 文件只由显式
`schema import-sqlite-v16` 迁移命令读取。独立的 `paths.data`（或
`DATA_DIR`）控制下载、日志、上传批次、RAG artifact 和任务历史，与数据库位置无关。

## 鉴权和权限

- `features.require_auth=true`：用户必须通过 session 或 token 登录。
- `features.require_auth=false`：访客只读。
- 运行任务、管理 schedule、写 settings、下载、删除文件、写站点配置都需要对应权限。
- `operator` 可以管理站点。`files.import.server` 只保留给 admin-only 的服务器文件系统辅助能力，不属于普通浏览器上传流程。
- 本地 admin 恢复 token 可通过 `BOOTSTRAP_ADMIN_TOKEN` 配置；真实 token 不要提交到仓库。

## 文件导入和任务

普通用户导入文件时，应在浏览器中选择文件或文件夹。前端会从用户自己的机器 staging upload batch，服务端不会读取用户电脑上的任意路径。

`type=file` collection run 必须带 `upload_batch_id`。只传 `directory_path` 的请求会被拒绝；不要把任意服务器路径导入写成普通 operator 工作流。

在 **Tasks -> Configured Tasks** 中，`parameters` 必须是合法 JSON。支持的 interval 包括 `daily`、`weekly`、`daily at 02:00`、`every 6 hours`、`every 30 minutes`。

常见任务参数：

```json
{}
```

只对某个已配置站点做 catalog：

```json
{
  "site": "Society of Actuaries (SOA)",
  "batch": 50,
  "max_chars": 12000,
  "retry_errors": false
}
```

运行某个已配置站点的爬取：

```json
{
  "site": "Casualty Actuarial Society (CAS)"
}
```

运行已完成 UTC ISO 周的 weekly summary：

```json
{
  "relative_period": "previous_week",
  "max_files": 500
}
```

## Agentic RAG

Agentic RAG 是建立在现有 catalog、chunks、知识库注册表和 Chat 产品之上的结构化证据层。它不替代标准向量 RAG；当前两种模式并存：

| 模式 | 入口 | 数据依赖 | 主要约束 |
| --- | --- | --- | --- |
| 标准 RAG | `/api/chat/query` 默认 `rag_mode` | 向量索引和检索 chunk | 允许多知识库和直接选中文档上下文 |
| Agentic RAG Chat | `/api/chat/query` 且 `rag_mode="agentic"` | 一个 ready KB manifest | 必须且只能选择一个 ready KB；不能混用直接文档上下文 |
| Agentic read APIs | `/api/agentic-rag/*` | KB manifest 或允许的显式 `output_dir` | 返回确定性工具结果/答案 |

知识库带有 `manifest_profile`：

| Profile | 主要 artifact | 适用场景 |
| --- | --- | --- |
| `general` | `doc_catalog.jsonl`、`sections.jsonl`、`ready_data_manifest.json` | 通用研究/内部文档 |
| `regulation` | 通用 artifact，加 aliases、summaries、structured sections、relations | 法规、标准、合规文档 |
| `formula` | regulation artifact，加 formula cards、structured tables、calculation terms | 精算公式和计算密集型文档 |

CLI 构建 ready-data 清单：

```bash
uv run --locked python -m ai_actuarial.agentic_rag.ready_data_builder --kb-id <kb-id> --profile formula --validate
```

运行确定性 eval smoke：

```bash
uv run --locked python -m ai_actuarial.agentic_rag.eval --mode agentic --cases eval/agentic_cases.jsonl --output-dir eval/fixtures/agentic_ready_data --profile formula --json
```

更多 profile、API、UI 行为、存储路径和 eval 命令见 [Agentic RAG Guide](docs/guides/AGENTIC_RAG.md)。

## 安全状态

- 生产安全值应通过服务器本地环境变量配置，见 [Production Security Config](docs/guides/PRODUCTION_SECURITY_CONFIG.md)。
- 限流由 FastAPI middleware 实现，见 [Rate Limiting](docs/rate-limit-config.md)。
- Chat/RAG 选中文档上下文会被限制大小，并在进入 LLM 前标记为不可信。
- 公共 URL 抓取会检查 unsafe scheme、私有/保留 IP、重定向目标变化和 DNS/IP 漂移。
- 登录/注册页对限流和系统错误显示友好提示，不暴露内部异常。

维护中的安全清单见 [Security Policy](SECURITY.md)。

## 项目结构

```text
AI_actuarial_inforsearch/
├─ ai_actuarial/           # Python 核心包和 FastAPI API
├─ client/                 # React + TypeScript 前端
├─ config/                 # YAML 配置
├─ data/                   # 默认本地文件和 artifact；PostgreSQL 独立运行
├─ doc_to_md/              # 文档转 Markdown 引擎
├─ docs/                   # 当前文档和历史归档
├─ scripts/                # 维护脚本
├─ tests/                  # Python 和源码级测试
├─ vite.config.ts          # Vite 开发服务器和构建配置
├─ package.json            # Node 依赖和脚本
└─ pyproject.toml, uv.lock # Python 依赖和锁定版本
```

## 诊断

诊断 secret/credential 状态，且不输出明文密钥：

```bash
uv run --locked python scripts/diagnose_secrets_runtime.py --json
```

生成 `TOKEN_ENCRYPTION_KEY`：

```bash
uv run --locked python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

## 构建和测试

```bash
npm run build
npm run dead-code:check
uv run --locked python scripts/quality_gate.py
uv run --locked python -m pytest tests/test_fastapi_entrypoint.py tests/test_fastapi_no_flask_runtime.py tests/test_react_fastapi_authority.py tests/test_fastapi_react_cleanup.py -q
uv run --locked python -m pytest tests/test_fastapi_auth_endpoints.py tests/test_auth_react_source.py tests/test_fastapi_chat_endpoints.py tests/test_tasks_react_source.py -q
uv run --locked python -m pytest tests/test_markdown_conversion_config.py tests/test_web_listening_rule.py tests/test_weekly_updates.py tests/test_task_runtime_full_pipeline.py -q
uv run --locked python -m pytest tests/agentic_rag/test_eval.py tests/agentic_rag/test_planner_agentic_loop.py -q
uv run --locked python -m ai_actuarial.agentic_rag.eval --mode agentic --cases eval/agentic_cases.jsonl --output-dir eval/fixtures/agentic_ready_data --profile formula --json
```

## 更多说明

- [Documentation Index](docs/README.md)
- [Architecture](docs/ARCHITECTURE.md)
- [死代码和统一质量门](docs/dead-code.md)
- [API Migration Status](docs/API_MIGRATION_STATUS.md)
- [AI Provider Credentials](docs/guides/AI_PROVIDER_CREDENTIALS.md)
- [AI Model Catalog](docs/guides/AI_MODEL_CATALOG.md)
- [Agentic RAG Guide](docs/guides/AGENTIC_RAG.md)
- [文章来源规范字典与精确修正](docs/SOURCE_REGISTRY.md)
- [Rate Limiting](docs/rate-limit-config.md)
- [Production Security Config](docs/guides/PRODUCTION_SECURITY_CONFIG.md)
- [Service Start Guide](docs/guides/SERVICE_START_GUIDE.md)
- [历史文档归档](docs/archive/README.md)

## 输出文件

- 下载文件：`data/files/`
- PostgreSQL：通过 `DATABASE_URL` 或 `database.url_env` 配置
- 下载、Agentic Ready Data、应用日志和任务历史：位于 `paths.data` 指定的数据根目录
