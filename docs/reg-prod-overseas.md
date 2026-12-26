# 两站法规与产品接入

主站负责邮箱会话、每日 AI 次数、模型和网关。法规服务负责发布包、目录、检索、引用和快照校验。两站使用同一内容版本，各自保存账号、应用数据库、会话、凭据和使用次数。

## 本机隔离验证

先验证本站接口和 Caddy 配置，再用同版法规制品联验。用独立的 PostgreSQL 16 测试库运行 `python -m pytest -q --no-cov tests/test_reg_prod_turn_quota.py tests/test_fastapi_reg_prod_endpoints.py tests/test_fastapi_read_endpoints.py`。测试库由 `POSTGRES_TEST_URL` 指定。网关夹具在断网容器里通过回环地址运行两个服务。用 `python tests/fixtures/reg_prod_gateway_smoke.py` 重放，环境需有 Caddy 和 libzstd。可用 `CADDY_BIN` 指定 Caddy。夹具检查两个规范 Host、匿名拒绝、旧 ETag、受保护转发、状态码和压缩响应的解码一致性。

正式制品隔离联验时，每站的主站 API 使用各自的应用数据和发布版本。市场服务通过只读账号连接本站独立的 PostgreSQL 16 发布库或发布视图。导入同版发布包两次，回读版本、快照、校验和、撤回清单、目录、正文和检索片段。验证市场容器可访问 `http://api:5000`，网关可访问 `http://reg-prod:5192`。两个服务只在站点私网监听，市场数据导入与主站应用迁移分别执行。

本地前端可使用 `REG_PROD_LOCAL=1`。开发代理把门户请求送到 `REG_PROD_GATEWAY_TARGET`，默认 `http://127.0.0.1:5194`。在该地址使用同一 Caddy 门禁片段。将 `CADDY_REG_PROD_AUTH_UPSTREAM` 指向本机主站 API，将 `CADDY_REG_PROD_MARKET_UPSTREAM` 指向本机市场服务。`API_PROXY_TARGET` 仍指向本站 API。

## 按站点接线

| 项目 | 国内 | 海外 |
| --- | --- | --- |
| 规范来源 | `https://aiactuary.cn` | `https://www.aiinforsearch.com` |
| 前端构建 | `REG_PROD_ENABLED=1 ROBOTS_OVERSEAS=0`，沿用国内备案及爬虫配置 | `REG_PROD_ENABLED=1 ROBOTS_OVERSEAS=1`，沿用海外爬虫配置 |
| 模型 | 数据库现有 chatbot 的 DeepSeek Chat Completions | 数据库现有 chatbot 的 OpenAI GPT-6 Responses |
| Caddy | 通用 Compose 设置 `CADDY_REG_PROD_ROUTES=/etc/caddy/reg-prod.caddy` | 外部 Caddy 挂载本仓 `Caddyfile.reg-prod` 和 `Caddyfile.overseas-detail`，按下述位置插入 |

向本站 API 与市场容器以受保护的运行变量提供同一 `REG_PROD_INTERNAL_TOKEN`。市场容器不配置模型供应商或 API 密钥。按法规服务 [#67](https://github.com/ferryhe/US-actuarial-regulations/issues/67) 的协议设置 `REG_PROD_PUBLIC_ORIGIN`。在主站网关将国内 www 指向不带 www 的规范地址，海外根域指向 www，保留请求 URI。分别从规范域和别名测试首次导航及已登录回跳。

国内通用网关挂载门禁片段时继续使用原 gzip/zstd 规则。海外实际网关以 `import /etc/caddy/reg-prod.caddy` **替换**原来直转市场的规则，放在同一规范域的 API 和 SPA fallback 前。通用 HTML 缓存头需排除市场 HTML，让门禁片段的 `private, no-store` 生效。沿用原访问日志格式时用 Caddy 字段过滤器删除 `request>headers>X-Reg-Prod-Turn`。在原 API 处理段保留原有 GET 压缩名单，增加 `import /etc/caddy/overseas-detail.caddy`。该片段仅挑选详情和 Markdown GET，接受带编码原文网址的路径。测试 gzip、zstd、identity、Vary 和原上游已压缩的响应。验证 Caddy 配置与绑定文件，并在隔离实例观测授权检查和市场访问的次数和耗时。

如果海外站已有 `handle_errors`，将 `Caddyfile.reg-prod` 的 `@regProdProxyUnavailable` 匹配器和同名 `handle` 分支并入能处理 502 的现有块，放在通用兜底前。导入的路由片段保留 `reg_prod_proxy` 标记；移出其中待合并的 `handle_errors` 块。只有进入法规代理后产生的网关 502 会映射成 503。上游明确送出的状态、网关超时和其他模块错误继续按原路径处理。

## 调用契约

地球 `/reg_prod`、`/reg_prod/`、其共用静态资源与精确 `GET /api/v1/reg-prod/markets` 公开。市场页、备用页、专属静态资源和其余数据接口都先核对本站有效邮箱会话，再读取或重验证缓存。未登录的页面进入邮箱登录。登录与注册之间保留本站目标，成功后整页进入门户。Token 身份走已有主站流程，市场入口要求邮箱账号。

Caddy 用原会话、`X-Forwarded-Method` 和 `X-Forwarded-Uri` 调用私网 `GET /_internal/reg-prod/access`。成功返回 204。`us` 和 `hk` 市场的版本问答 POST 在成功校验会话后签发 `X-Reg-Prod-Turn`。网关清除客户端提供的值，仅将签发值和可信 `X-Reg-Prod-IP` 送到市场，保留原请求方法、URL、JSON、Content-Type 与 `X-Reg-Prod-Snapshot`。Cookie、Authorization、X-Auth-Token、X-API-Token 留在本站。公开网关不得发布 `/_internal/reg-prod/*`。

香港地图入口由市场接口的状态控制。只有市场服务报告 `HK` 为 `open` 时，地图才提供 `/reg_prod/hk` 入口。开通前先部署兼容主站和网关，再通过受保护的市场服务验证香港发布、登录回跳和新旧版本引文。市场概览若返回 FastAPI 旧接口 410，先确认实际站点加载了法规路由片段，并核对市场上游。

市场先校验问题、版本、快照和可用证据，再发送 `Authorization: Bearer <REG_PROD_INTERNAL_TOKEN>`、同一 `X-Reg-Prod-Turn` 和 `Content-Type: application/json`。追问使用新凭证。

| 私网 POST | JSON 请求 | JSON 成功响应 |
| --- | --- | --- |
| `/_internal/reg-prod/generate` | `step` 为 plan、draft 或 review，`system`、`input`、`reasoning_effort` 为 low、medium 或 high。旧包可选传入 1–8192 的整数 `max_output_tokens` | `text`、`input_tokens`、`output_tokens` |
| `/_internal/reg-prod/answer` | `question`、`locale` 为 en 或 zh、`records` 数组 | `answer`、`input_tokens`、`output_tokens` |

简答正文上限 256 KiB，调用时限 32 秒。多步请求上限 1 MiB，单步时限 180 秒，调用方要留出转发、凭据读取和响应处理时间。旧字段 `max_output_tokens` 只用于主站读取并验证旧包请求。两条接口均省略供应商的输出上限参数，由模型自身限制决定生成长度。OpenAI Responses 保留思考级别和证据。DeepSeek 显式设置 thinking，low 关闭，medium 与 high 启用并指定 high。两条接口要求非空完整输出，返回供应商报告的原始整数用量。供应商截断时返回 503，主站不自动重试。[OpenAI 请求协议](https://developers.openai.com/api/reference/python/resources/responses/methods/create) · [DeepSeek 请求协议](https://api-docs.deepseek.com/api/create-chat-completion/) · [DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)

主站首次调用模型前原子扣 1 次。凭证有效期 15 分钟。一次提问的并发步骤与重放共用同一扣额结果，每一步重新核对账号启用状态。读取、无效问题和生成之前的快照冲突不扣。已进入生成后的失败计费，调用方不自动重发。UTC 每天刷新，管理员重置与 Chat、Assistant 共用已使用次数。读者通过 `GET /api/user/me` 查询用量。

保持 401（身份或凭证缺失及失效）、403（身份无资格）、409（市场快照冲突）、422（内部 JSON 无效）、429（额度或短时限流，保留 `Retry-After`）和 503（生成或校验不可用）。供应商超时沿用 503，门户同时保留自身总时限。429 保留原状态和重试时间，读者仍可浏览。

## 开通及回退顺序

1. 采用同一问题和证据，分别验证国内 DeepSeek 与海外 OpenAI。核对 Quick、Deep、追问、单篇引用、版本、用量、模型调用次数及耗时。使用兼容 [#69](https://github.com/ferryhe/US-actuarial-regulations/issues/69) 的制品，核对超过 8,192 token 且完整结束的输出可以通过两端，并保留供应商截断的拒绝行为。用 NAIC Model 275 第 6 节复核披露追问及三步之后的 503，用 Assurity Critical Illness PRO 的 30 天犹豫期核对产品证据。分别记录真实模型与夹具结果。
2. 每次只接线一站。切换前暂时关闭旧市场问答。用更新后的主站迁移和模型接口、已支持提问凭证的法规制品以及新网关一起完成隔离验证。确认市场使用主站的日额，保留短时限流和并发保护。完成对应站点验收后再开放下级入口。
3. 问答故障时让网关临时对市场问答返回 503，保留浏览。门禁故障时关闭受保护市场路由，保留地球和公开市场概览以及主站其余功能。回退时继续阻止旧匿名市场路由，不删除账号、额度和已导入内容。海外压缩可以独立移除 `overseas-detail` import。市场数据按其发布流程回退。
