# 本机采集与双端发布运行指南

本指南对应跟踪代码 `ai_actuarial.local_collection_runtime`。CLI 默认输出 JSON，`--json` 可显式声明机器读取。离线日报默认 JSON；`--format markdown` 可输出精简中文摘要。所有命令均从仓库根目录运行；本地私有配置默认路径为 `reports/local-automation-state/config.local.json`，共享示例为 [local-runtime-config.example.json](local-runtime-config.example.json)。不要把 DSN、密钥或登录态复制到示例文件。

## 准备与只读检查

配置文件的 `schema_version` 为 1，需提供 `data_root`、`state_root`、`hub_connection_file` 和 `targets`。Hub 连接文件仅允许保存在本地私有目录。`targets.china.host` 与 `targets.overseas.host` 使用已授权的 SSH 主机别名；可选 `sudo: true` 为 Docker 命令添加 `sudo -n`（现有中国主机需要），`container` 默认为 `ai-api`，`timeout_seconds` 默认为 21600。每次 SSH 调用使用 `BatchMode=yes`、`ServerAliveInterval=30` 和 `ServerAliveCountMax=3`：长时间无输出的原生任务期间每 30 秒发送一次 SSH keepalive，若连续 3 次未获响应，约 90 秒后按现有失败路径报错；六小时 subprocess 超时保持不变。Keepalive 只维持/检测连接，不确认目标写入；Swiss60 现场的确切网络掉点未被证明。只有实际 worker 返回的逐项 ACK 以及 Ready 回读会更新成功状态，SQL/索引探针不能替代 ACK。登录后的本机 Codex CLI 以 Luna/high 运行模型补全；也可用 `codex_executable` 指向已认证可执行文件。

```powershell
python -m ai_actuarial.local_collection_runtime preflight --config reports/local-automation-state/config.local.json --json
python -m ai_actuarial.local_collection_runtime plan --date 2026-10-25 --json
python -m ai_actuarial.local_collection_runtime preflight --config reports/local-automation-state/config.local.json --remote --json
```

`preflight` 不运行采集或写入目标，会读取 Hub schema/status、AI backlog 和当前目标 profile/capacity。若 schema 显示待迁移，先完成独立 review，再显式应用待迁移的 Hub 版本（当前为 v6）：

```powershell
python -m ai_actuarial.local_collection_runtime apply-hub-schema --config reports/local-automation-state/config.local.json --json
```

已有 live capture 和不可变 snapshot 合同保持。Hub v6 追加来源入口的 `capture_kind`、每日有界 `evidence_json` 和 SHA-256，保留旧目录证据；新运行时须先通过 v6 预检查。目标仍使用应用库 schema6 的既有卡片/动态合同，不要求改变服务器 API/UI。历史 annotations/exclusions 由迁移前 shape check 保护。

目标文件的 `source_site` 原样保留来源提供的名称：历史 v16 记录可能是机构显示名称（例如 `Actuarial Association of Europe (AAE)`），新采集记录使用注册表 `site_id`。两者都不是需要统一成 slug 的外键；未知历史来源保持 `null`，不得从 URL 推断。

## 小流量单站试跑

先做下载和候选预览，再用同一 URL 小流量试跑。`--article-limit 1` 将历史积压的富信息工作限制为一篇。本轮成功下载的原件当轮处理。`--exact-url` 用于复核已知来源 URL，抓取仍经过站点 host、include/exclude、robots 与内容验证。

```powershell
python -m ai_actuarial.local_collection_runtime run-site --site soa-ai-bulletin-focused --date 2026-10-25 --preview --request-limit 3 --article-limit 1 --json
python -m ai_actuarial.local_collection_runtime run-site --site soa-ai-bulletin-focused --date 2026-10-25 --request-limit 3 --article-limit 1 --json
```

实现/回归测试也覆盖 IAA 当前论文和 CAS secondary-AI PDF，可按相同入口做低流量验收：

PDF 转换允许 pypdf 可用空密码解锁的公开文件；确实需要用户密码的文件仍记录为转换失败。页数和提取 Markdown 大小继续受运行时上限约束。

```powershell
python -m ai_actuarial.local_collection_runtime run-site --site iaa --date 2026-10-25 --exact-url https://actuaries.org/app/uploads/2026/10/AITF_Professional_Considerations_Paper_Final_Approved.pdf --source-page-url https://actuaries.org/paper/professional-considerations-for-actuaries-interacting-with-artificial-intelligence/ --article-limit 1 --preview --json
python -m ai_actuarial.local_collection_runtime run-site --site cas --date 2026-10-25 --exact-url https://forum.casact.org/article/74931-nonlife-insurance-risk-classification-using-categorical-embedding.pdf --article-limit 1 --preview --json
```

单站预览会读取已有正式状态，执行有界来源 GET，并可以缓存经哈希核验的原件。预览中的基线更新、游标和回执待发项只使用临时状态。正式单站运行才推进状态、写入回执并执行 Hub、模型和两端 Storage/native KB/Ready。默认每站每轮最多 30 个 HTTP 请求且请求间隔至少 0.5 秒（瑞士站的 60 请求例外见下文）。正式运行状态与原件 CAS 使用本地 `state_root`/`data_root`。

`run-site --exact-url` 只捕获经过本站规则验证的指定 URL，并保留既有同站重定向处理；CIA 的 `/news/` HTML 文章经现有正文提取流程入库，不跟进其链接。其他精确 URL 保留既有文件下载路径。精确重放不会注入普通站点发现种子，也不会改变普通发现游标。

`run-site --preview` 返回码为 0（已观察阶段成功，目标 Ready 状态保持 unknown）、2（观察到失败）或 3（观察到部分完成）；预览不把未执行的下游阶段当成失败或成功。实际 `run-site` 仍以最终回执区分成功与非成功，分别返回 0 和 2。

默认 `--request-limit 30`，其他站点最多显式设到 30。瑞士站可将单次 HTTP 上限设到 60；抓取仍按原 0.6 秒站点间隔，限额时保存 frontier/cursor，不能发出第 61 个请求。本轮下载的原件随采集状态记录待处理，并在本轮进入转换、入库及编目；若运行中断，下次优先续做未尝试的原件。处理失败仍记录具体错误并按原流程重试。历史积压继续按游标轮转，每轮最多做 24 篇既有 Hub 复用或目标重试，再独立选择最多 8 篇需要模型补全的文章。回执在 `downloaded.request_budget` 保存 `used`、`cap`、`paused` 和 `frontier_remaining`；`new_versions`/`enriched.pending_count` 及离线日报显示本站未完成文章中本轮未选中的数量；`--exact-url` 仍显示本站积压减去本次精确 URL 实际选中数，不会处理其他文章。该计数是调度提示：不包含本轮已选中但仍失败、等待目标确认或 Ready 的文章，也不能单独证明整个队列已清空；需结合阶段错误和 target ack/Ready 状态判断。纯预算暂停仍为 `partial`，但不占失败研究名额；伴随的真实来源、模型或目标错误仍按各自失败阶段报告。

本次修复使用了以下经过核验的站点入口和旧 frontier 修补：CIA 的 `cia-ica` 从 `/publications/` 与公开 WordPress `news` REST 队列发现资料；新闻 page 1 在后续轮次保持刷新，即使分页或 story 仍待处理。`cia-research-publications` 仍只监控出版物。只有公开 `dl_file.php` 同时带 `p` 和 `fid` 时才视作附件，并继续拒绝 `/private-files/`；CCA 使用 `/professional-resources/papers` 与 `/professional-resources/technical-resource-library-main`；SOA 删除已确认返回 404 的 `/research/soa-research/` seed，并在下一次普通发现时从已保存队列和重试队列移除该地址；法国站使用当前 `/se-documenter/memoires/memoires-d-actuariat-4651` 和 `/se-documenter/supports-des-presentations-39`，再识别真实 `doc_id > 1` 的公开文件链接。法国已保存前沿会保留已消费前缀和其他待处理资料，只移除已观察到的失效 memoir 路径；当前 memoir 列表若尚未成功访问，会在一次性 v2 修补中先于待处理附件检查，之后仍按原附件优先顺序轮转。兼容修补不重置历史已存文章。

```powershell
python -m ai_actuarial.local_collection_runtime run-site --site cia-research-publications --date 2026-10-27 --article-limit 1 --preview --json
python -m ai_actuarial.local_collection_runtime run-site --site cca --date 2026-10-27 --article-limit 1 --preview --json
python -m ai_actuarial.local_collection_runtime run-site --site france --date 2026-10-27 --article-limit 1 --preview --json
python -m ai_actuarial.local_collection_runtime run-site --site swiss-association-of-actuaries --date 2026-10-27 --request-limit 60 --article-limit 8 --preview --json
```

移除 `--preview` 才会执行完整 Hub、模型、目标和回执流程。`--request-limit 60` 仅对 `swiss-association-of-actuaries` 有效；其他站点传入大于 30 的值会失败。

## 日常与目标 backlog

```powershell
python -m ai_actuarial.local_collection_runtime run-daily --date 2026-10-25 --preview --json
python -m ai_actuarial.local_collection_runtime run-daily --date 2026-10-25 --json
python -m ai_actuarial.local_collection_runtime reconcile-targets --limit 10 --json
python .agents/skills/local-actuarial-flow/scripts/local_flow.py report --date 2026-10-25 --receipts reports/local-automation-state/receipts --json
python .agents/skills/local-actuarial-flow/scripts/local_flow.py report --date 2026-10-25 --receipts reports/local-automation-state/receipts --format markdown
```

每日计划为六项 baseline、最多两个不同失败重试；hold 保留位置但不执行。每次目标写入按 URL/Hub version/content fingerprint 单独确认；中国 AI 与 all 两个现有 KB 使用各自已配置 profile，海外只更新 AI KB。失败的文章 acknowledgement、chunk/embed/binding 与 Ready 阶段可单独续跑，目标之间不互相代替。只有有序 `categories[0].key == "AI"` 的 Hub 版本能进入 AI serving bucket；第二至第四类及其证据继续原样保存在 Hub enrichment 中。实时、缓存、历史 backlog、pending 重试和 target worker 都复核同一首类规则。目标容量使用原生 80% gate。旧全量替换脚本、清空/重建旧目录和向量复制不属于本运行入口。

`run-daily --preview` 从已有回执生成计划，状态和回执都保留原样。若需查看某一站的栏目差分，使用 `run-site --preview`。

06:00 的每站真实采集在处理 Hub 后生成对应卡片的双语日动态，不额外访问来源或调用模型，常规 30 次访问预算不变。若取得相同范围的完整目录快照，优先展示其可信的增删/改名比较；其余页面、接口和文件读取形成限定范围的采集摘要，分别说明首次纳入每日观察的网址、响应内容变化、Hub 首次入库和历史积压，不推断原站发布日期、全站无变化或移除。只有成功读取并校验的内容可作为观察，失败或零成功读取不生成虚假动态。

自 2026-12-13 起，30 张卡覆盖 32 个监控项。SOA focused 归 AI 卡，普通 SOA 研究须有明确 AI URL 或来源页归属才进入 AI 卡。旧档案中的 IABA/EAA 结构监测和 Istituto hold 是历史状态。SIA 的当年及历史 FAC 目录分别建基线，合用一张来源卡。IABA、EAA 正常轮转，Istituto 旧卡及原始记录只留存于历史库。每日证据绑定运行、监控项、卡片、美东日期和原件 SHA。按同卡同日去重聚合，后到的目录重试保留独立证据。中国与海外分别确认，只重试未确认目标，失败或缺配置的更新保留 pending。文章入库和 Ready 以各自回执为准。

页面/接口证据另存有界 `request_scope` 哈希，复用 frontier 的栏目、父项、内容类型和分页身份；只有同 URL、同请求范围才能比较响应 SHA。不同 POST 分页即使响应相同也分别计页面观察，但网址首次观察仍按 URL 去重。旧页面证据缺少请求范围时仅保留计数和网址历史，不补造范围或作为内容变化基线；其不可变证据与 SHA 保持原样。

目录暂不可用时，仍可按已留存的待办采集正文。回执、单双语报告及周报保留早期发现的父页、原件哈希、栏目和运行号。当前版本来源按本轮核验或精确原件证据单列。

`run-daily` JSON 带整轮 `elapsed_seconds`，每站回执另存站点耗时和采集漏斗。要让离线报告区分“已运行但回执缺失”，将当次 stdout 以 UTF-8 JSON 保存，并用同日期参数传给 helper：

```powershell
$runLines = & python -m ai_actuarial.local_collection_runtime run-daily --date 2026-10-29 --json
[System.IO.File]::WriteAllText("reports/local-automation-state/daily/2026-10-29-run-daily.json", ($runLines -join "`n"), [System.Text.UTF8Encoding]::new($false))
python .agents/skills/local-actuarial-flow/scripts/local_flow.py report --date 2026-10-29 --receipts reports/local-automation-state/receipts --runtime-output reports/local-automation-state/daily/2026-10-29-run-daily.json --format markdown
```

`--runtime-output` 仅为日报补充执行、异常和总耗时证据，不改变回执或 case ledger。没有传运行输出时，无回执不能证明未运行；计划与实际收据站点仍分开显示。报告中的观察数会累加同日重试，唯一数按回执中的精确身份集合去重。旧回执没有的请求、页面、文件类型、转换或分类指标显示“未记录”，不能填成零。AI 首类仅读取运行时明确记录的首类候选，不能从旧版任意类别 AI 候选或日期推断。

06:00 运行清单的 `collection_quality` 留存确切原件的日期、网页页头和正文质检，以及两个目标各自的实际读回。每个来源每轮最多核查 100 个确切原件，包含最多 8 个之前尚未确认的重试。质检复用既有日期投影请求，从本机 Hub 和两站当前版本取证。两站读回、待确认和重试恢复分别呈现。09:00 日报沿用前日的运行清单，有检查而无异常时明确写 0 项。缺少对应的运行清单时标记未知。

### 人工采集原发日期

从 AI Brief 或用户提供的网址单独采集时，每篇在原件入 Hub 后按 URL、SHA-256 和版本号回读 `publication_date_hub.catalog_original_publications`。本地清单和双语注释的 `date_review_status=complete` 只供核对，不能证明 Hub 已登记原发日期。

原件无日级日期、证据冲突，或已有原站日期尚未登记时，查同版本 arXiv 官方 v1 页面、期刊文章页或直接链接该 PDF 的出版社报告页。保存官网网址、原文日期证据和网页快照哈希。按证据支持的精度，用 `publication_date_hub.register_operator_publication_date` 向已核验的精确原件登记，并再次回读 Hub。无法核实的日期保留待核，回执列明原因；采集和双语处理仍可继续。其他日期另记。

对符合发布规则且已经同步正文的版本，运行 `sync-dates`，分别使用国内和海外公开 API 核对列表及详情中的 `publication_date`。日期待核或站点读回未确认时，在回执逐篇注明；仅在 Hub 和应发布站点的值都核对一致后，报告日期已同步。

### 历史原件的精确修复

先用两站在用原件的 URL、SHA-256 和 Hub 版本号形成同批清单。日期预览和应用使用同组 `--version-id`，每批最多 100 项。保留预览 JSON 作为审批和复核依据。

```powershell
python -m ai_actuarial.local_collection_runtime backfill-dates --config <isolated-config.json> --version-id 11 --json
python -m ai_actuarial.local_collection_runtime backfill-dates --config <isolated-config.json> --version-id 11 --expect-preview <date-preview.json> --apply --json
python -m ai_actuarial.local_collection_runtime sync-dates --config <isolated-config.json> --json
```

正文修复使用逐原件 JSON。清单记录 `version_id`、`url`、`raw_sha256`、旧 Markdown 变体和 Hub 摘要哈希（`prior_markdown_text_variant_id`、`prior_bound_markdown_sha256`、`prior_annotation_result_sha256`）、候选正文相对路径和 UTF-8 SHA-256（`candidate_markdown_file`、`candidate_markdown_sha256`），以及 `recipe`、`run_id` 和既有富信息合同下经过校对的 `candidate_enrichment`。保存预览和应用回执到不同文件。

```powershell
python -m ai_actuarial.local_collection_runtime repair-original-derivative --config <isolated-config.json> --candidate <one-original.json> --json
python -m ai_actuarial.local_collection_runtime repair-original-derivative --config <isolated-config.json> --candidate <one-original.json> --apply-preview <derivative-preview.json> --receipt <apply-receipt.json> --json
```

预览记录各站旧稿、语言包、原件和索引锚点。应用按站核对当前身份和预览后是否有人工更正，再按原生流程写入变体、双语衍生内容、索引和 Ready 确认。中途中断时用同一预览和回执继续。只有活动索引的块确实指向新稿哈希，才记为 Ready。回退按预览锚点恢复旧 Hub 变体、目标衍生物和绑定，复验索引和两站读回。生产应用前需用在服版本演练，保留原件、旧注释、数据与活动发布的外部备份。

### 独立来源故障探索（web-listening 3.3.0）

来源站点失败且需要单独复现公开页面或附件时，可运行隔离安装的 `web-listening 3.3.0`。该版本要求 Python 3.12；从仓库私有目录选择这个明确的可执行文件，不调用全局 `web-listening` 0.1.0，不自动安装或升级：

```powershell
$exploreCli = 'C:\Project\AI_actuarial_inforsearch\reports\local-automation-tools\web-listening-3.3.0\venv\Scripts\web-listening.exe'
& $exploreCli list-exploration-tools --json
& $exploreCli read-page --url https://www.e-caa.org.cn/ --method http --output-dir reports/readable-local-flow/exploration/caa-http --allowed-domain www.e-caa.org.cn --timeout-seconds 30 --max-http-bytes 2097152 --json
& $exploreCli read-page --url https://www.e-caa.org.cn/ --method browser --browser-channel chrome --output-dir reports/readable-local-flow/exploration/caa-browser --allowed-domain www.e-caa.org.cn --max-requests 30 --max-dom-bytes 2097152 --max-http-bytes 2097152 --json
& $exploreCli download-file --url https://example.org/report.pdf --output-dir reports/readable-local-flow/exploration/pdf --allowed-domain example.org --max-bytes 41943040 --json
& $exploreCli extract-pdf --input reports/readable-local-flow/exploration/pdf/report.pdf --output-dir reports/readable-local-flow/exploration/pdf-text --source-url https://example.org/report.pdf --json
& $exploreCli collect --urls-file reports/readable-local-flow/exploration/urls.txt --kind page --method http --output-dir reports/readable-local-flow/exploration/collect --allowed-domain www.e-caa.org.cn --json
```

`read-page` 支持 `http` 或 `browser`；HTTP 示例是一条页面读取，用超时和响应字节上限控制；`--max-requests` 只限制浏览器路线，浏览器页面资源也占预算。只有静态 HTTP 无法呈现链接时才使用浏览器。`download-file`/`collect` 输出及 `extract-pdf` 文本都是本地探索证据。探索 CLI 不继承 formal AccessGateway 控制，也不调用本仓库 production bounded crawler；production crawler 自有站点 host/path 白名单和每站 30 HTTP 请求预算。探索命令只用于手动单来源故障调查，不批量执行，也不写 Hub、目标、日回执或 AI 候选。浏览器结果中的 attempt 记录可能包含未实际发送的拦截请求；不要把 attempt 行数当作 HTTP 请求数。探索结果和采集成功、Hub 新增、AI 首类发布统计完全分开。

### 发布日期投影与目标清理

目标 `files.published_time` 只从已验证的 `date_facts.publication_date.value` 投影。原始 ISO 精度保持为 `YYYY`、`YYYY-MM` 或 `YYYY-MM-DD`；缺失/unknown 对新记录保持 `null`，不得用 revision、document-version、事件日期、HTTP Last-Modified 或抓取日期补值。常规发布对日期或 enrichment-only 更新会重建完整索引与 Ready；原件 bytes、Markdown 和 KB membership 未变化时不重跑 chunk/embed。已有语言包、summary、keywords 和 `hub_binding` 等额外字段会保留；旧目标若已有发布日期而 Hub 发布日期未知，则保留目标值并报告为 `legacy_preserved_unverified`。

只对已存在的保留文件做批量类别/日期回填时，使用下面的独立 metadata-only 入口。它逐条核对目标 URL/raw SHA、目标现存 Markdown 与 Hub Markdown binding、AI 首类及有序分类/日期证据、目标既有 `published_time` 和完整 KB membership。它不会读取/传输原件，不创建或重分类文件，也不执行 chunk、embedding、索引或 Ready。已变更的 KB 会写入可恢复的 pending index-refresh ledger；随后同一目标的 `cleanup-targets --apply` 会合并这批 KB 和清理涉及的 KB，在全部回填及清理完成后每个 KB 刷新一次 index/Ready。每份 manifest 最多 100 条，按目标与批次拆开，dry-run 默认开启。

```powershell
python -m ai_actuarial.local_collection_runtime backfill-target-metadata --target overseas --manifest reports/local-automation-state/overseas-metadata-manifest-1.json --config reports/local-automation-state/config.local.json --json
python -m ai_actuarial.local_collection_runtime backfill-target-metadata --target overseas --manifest reports/local-automation-state/overseas-metadata-manifest-1.json --config reports/local-automation-state/config.local.json --apply --json
```

manifest 结构示例：

```json
{
  "schema_version": 1,
  "records": [
    {
      "url": "https://example.org/actuarial-ai-paper.pdf",
      "raw_sha256": "<64 lowercase hex characters>",
      "content_version_id": 123,
      "markdown_text_variant_id": 456,
      "markdown_sha256": "<64 lowercase hex characters>",
      "hub_markdown_sha256": "<64 lowercase hex characters>",
      "hub_markdown_sha256_kind": "raw_utf8",
      "source_primary_category": "AI",
      "categories": [
        {"key": "AI", "evidence": ["artificial intelligence"]},
        {"key": "Pricing", "evidence": ["insurance pricing"]}
      ],
      "date_facts": {
        "publication_date": {
          "semantic": "publication",
          "value": "2024-12",
          "precision": "month",
          "evidence": "Published December 2024",
          "location": "page 1"
        },
        "revision_date": null,
        "document_version_date": null
      },
      "date_review_status": "complete",
      "date_review_reason": null,
      "date_review_unresolved": [],
      "source_signature": "<64 lowercase hex characters>",
      "result_sha256": "<64 lowercase hex characters>",
      "expected_published_time": "2023-06"
    }
  ]
}
```

manifest 每条记录必须包含 `url`、`raw_sha256`、正整数 `content_version_id`/`markdown_text_variant_id`、`markdown_sha256`、`hub_markdown_sha256`/`hub_markdown_sha256_kind`、`source_primary_category: "AI"`、1–4 个有序 `categories`、三字段 `date_facts`、日期审核字段及 `source_signature`/`result_sha256`。正常注释的每类需有 1–3 条 exact quote evidence；仅对已存 Hub 注释中首类证据为空的 legacy 记录，可原样保留空数组。Hub 日期字段的语义映射为 `publication_date -> publication`、`revision_date -> revision`、`document_version_date -> document_version`，保留该语义值；`files.published_time` 只读取 `date_facts.publication_date.value`。目标 worker 会对每条回填或新发布记录重新计算 `result_sha256`；对当前 Hub writer 生成的新注释，也会按 content version、Markdown variant/hash 与 primary category 重新计算 `source_signature`。历史 v2 注释的签名使用旧输入，精简 manifest 不含重算它所需的字段，因此本机回填命令会在发往目标前按 exact URL/raw SHA 重新读取 Hub，并逐项比对版本、Markdown、类别、日期、签名和结果摘要；目标保留该历史签名原值，不声称在目标端重算了它。不得从 Markdown 猜引文或填入占位引文。`expected_published_time` 必须明确包含目标读回值（可为 `null`），防止 audit 后目标被并发修改；若重放时其值已等于同一份已验证的发布日期，命令接受幂等重试。回填只更新 native `hub_enrichment` 及已验证的 `files.published_time`，保留原来的 zh/en 包及所有 extra fields。已知日期按其 year/month/day 精度投影；未知日期保留已存在的旧值并标记 `legacy_preserved_unverified`，没有旧值则继续为 `null`。

`published_time` 是 native 文件字段；是否可按日期排序还取决于对应列表/API 的排序字段 allowlist。不要仅凭数据库列存在就承诺 UI 或 API 支持；先检查当前 endpoint allowlist。当前本机流程不改 UI/API 排序。

仅当父级清单逐条绑定了 exact URL、raw SHA、正整数 Hub `content_version_id` 和有序首类类别时，才能运行窄范围目标清理。中国和海外需使用各自从只读 inventory 生成的 manifest，不要把一端 URL 集合直接套到另一端。Hub reader 原样保留的历史首类证据可为空；其他类别仍需 1–3 条证据，不生成替代 quote。manifest schema 为：

```json
{
  "schema_version": 1,
  "records": [
    {
      "url": "https://example.org/research.pdf",
      "raw_sha256": "<64 lowercase hex characters>",
      "hub_evidence": {
        "content_version_id": 123,
        "url": "https://example.org/research.pdf",
        "raw_sha256": "<same SHA-256>",
        "primary_category": "Pricing",
        "categories": [
          {"key": "Pricing", "evidence": []},
          {"key": "AI", "evidence": ["exact source quote"]}
        ]
      }
    }
  ]
}
```

空数组只代表 Hub 中已持久化的 legacy 首类证据；manifest 仍须由精确 URL/raw-SHA/version 读回生成，并核对 ordered primary。不得仅凭空 evidence 直接扩大删除范围。

先使用默认 dry-run 核对每条目标 URL/SHA、当前 catalog 状态、KB membership、容量和已有 pending URL：

```powershell
python -m ai_actuarial.local_collection_runtime cleanup-targets --target china --manifest reports/local-automation-state/china-cleanup-manifest.json --config reports/local-automation-state/config.local.json --json
```

只有该只读报告逐条匹配后才加 `--apply`。命令会通过 native manager 从中国 `ai`/`all` 或海外 `ai` membership 移除精确 URL，用 `Storage.mark_file_deleted` 隐藏目标 catalog 记录，并用空 chunk URL 列表重建受影响的 native index/Ready。它不删除 Hub/CAS 原件、源历史、用户、聊天或模型。如果目标 URL 已不存在或已 retired，重放是幂等的；若 index/Ready 失败，命令会明确报告已完成的清理、pending KB 与错误，之后用相同 manifest 重试。若容量预检已达到 80% gate，命令在目标文件或 membership 修改前停止；运行中的 Ready 若之后遇到容量错误，也不会冒报成功。

Chunk/embed 恢复会针对当前 URL 幂等重跑原生 chunk generation，并把该任务返回的确切 `chunk_set_id` 列表与当前 KB `embedding_identity_key` 传给 embedding generation；不会按 URL/profile 在历史 ready sets 中猜选。该阶段失败时 pending URL 保留，重试完成 chunk、embedding 和 binding 后才继续完整 KB index 与 Ready。

## 两站周报本地同步

周报只由中国站现有周一 08:30（北京时间）任务生成。下面的本地 CLI 只读取指定的完整周报和中英文导读，不调用模型；它把同一快照、成员顺序、导读和三篇推荐卡片投影送到中国与海外。共享周报页面只在快照 ID 和成功导读生成时间匹配时使用这三条冻结投影。原始 API 卡片和文章目录仍使用各站本地数据，周报生成器也继续读取原始目录。海外导入前只检查三篇推荐文章在目标站仍有未删除的文章记录；缺失时保留旧周报和待同步内容，待现有文章同步补齐后重跑即可。发送前会把内容和每站 ACK 保存在本地 `state_root`，失败后重跑会重放同一内容；不会因传输重试重新生成导读。目标端事务失败时保留原有已发布周报。

流式周报发布要求目标部署提供非初始化的 `Storage.open_existing`；上线前须通过只读能力检查和默认路径验收，不得回退到会初始化 schema 的构造器。

先用只读预览查看即将同步的当前 UTC 周报：

```powershell
python -m ai_actuarial.local_weekly_publication preview --config reports/local-automation-state/config.local.json --json
```

自动运行入口选择最近一个已到生成时点的完整 UTC 周。周一 00:30Z 前会返回 `not_due`；之后在后续工作日运行也会补同步最近的已完成周，便于本地设备错过预定时点后追赶。目标尚未生成完整快照/导读时，最多等待 600 秒。首次手动迁移可明确指定完整周界限：

```powershell
python -m ai_actuarial.local_weekly_publication sync --config reports/local-automation-state/config.local.json --period-start 2026-10-26T00:00:00+00:00 --period-end 2026-11-02T00:00:00+00:00 --wait-seconds 600 --json
```

两站都确认同一周期的快照和栏目账本后，内容相同的重跑返回 `unchanged`。有补到的栏目回执或目标确认时，现有同步更新两站快照的 `collection_catalog_week_v1`，保留历史成员、推荐卡片和导读。预览只读取，失败返回非零状态并保留待重试内容。定时入口沿用本地自动化 owner。

如重试旧冻结包期间已有新栏目回执，先完成旧包的两站确认，再冻结新账本。本次返回 `pending` 和已确认的旧账本，下次同步新账本。成功及无更新结果展示相应确认包的账本。

`run-daily` 不是 Scheduler。日报 09:00 触发和任务开关继续沿用现有 automation owner；本地运行 CLI 不迁移或新建调度。首次真实写入和 automation 启用须由独立 review/验收流程批准。
## 栏目观察、回放与续跑

现有 06:00 轮换在采集资料前按本站栏目规则观察，随后处理栏目变化、归属可能明确的附件及历史队列。每项入口、语言、条目识别、外部附件范围和分页边界见 [运行时规则](../../../../ai_actuarial/collection_site_skills.py)。Ordine 新闻观察最近的三个目录页，技术文件和出版物各有独立范围。历史下载游标和目录分页分别保存。

以下命令使用隔离配置。观察模式保存本站原件和本地回执。正式采集用同一入口去掉 `--observe-only`，沿用已配置的 Hub 和目标端。

```powershell
python -m ai_actuarial.local_collection_runtime run-daily --observe-only --date 2026-12-02 --config <isolated-config.json> --json
python -m ai_actuarial.local_collection_runtime run-site --site italy --observe-only --date 2026-12-02 --config <isolated-config.json> --json
python -m ai_actuarial.local_collection_runtime replay-catalog --site italy --config <isolated-config.json> --json
```

`date_local` 是轮换计划日期。`observed_at` 是真实观察时间。跨日继续时保留已读页和停点，在原预算内续读，并按页复核保存的条目与分页。当复核跨日，再确认首尾边界。发现变化时从新边界开始盘点，旧的完整基线仍可回读。编号分页有缺口时先补读中间页，读不到则保留停点。离线回放校验 CAS 原件的 SHA-256、栏目条目及分页。指定 `--run-id` 可校验一轮已完成的历史快照。待核栏目列出停点，返回码 3。原站 HTTP、robots、跳转、附件和错误尝试共享本站预算。

SOA AI Bulletin 由 `soa-ai-bulletin-focused` 负责访问。同日计划有普通 `soa` 或 `soa-ai-topic-landing` 时，先执行责任项。两项使用责任项当日完成的栏目快照，回执保留原观察者、观察时间、运行号、执行号及原件 SHA-256，并分别保留各自发现该目录的来源。通过普通链接或旧队列发现的同一目录也使用此回执。缺少责任项当日快照时保留待核，本站继续其余栏目和队列。手动 `--exact-url` 可单独检查给定网址。其他共享栏目同一次 `run-daily` 只由先到的监控项读取一次。历史回执按归档规则读取。

每个来源先观察本站栏目，再处理增量及介绍页明确标明的主 PDF。最近 30 天内且已核实到日的原发可优先。现有基线之后刚出现的未知日期先核查，确认属于旧原发时走历史顺序。初建基线的未核实库存保留在历史队列。版次、原发、关系和发布资格分别核验。相关链接、附录及身份未明的文件不继承介绍页的优先级。

已有可执行历史任务时，普通 30 次轮转在同一个上限内保留最多 5 次用于历史。空闲次数由另一队列使用。目录、登录前置请求、robots、跳转、重试和正文占用同一上限。历史及增量队列、重试次数、历史游标随本地状态保存。极短试跑逐轮让两类工作取得机会。文章转换、分类和目标 Ready 沿用各自限额，资料仍按已核实的首类 AI 资格和独立目标确认发布。

切换日已有 IABA 或 EAA 旧监测回执时，现行资料回执在同一天独立记录，旧尝试可从 `legacy_monitor` 读回。日报按实际回执分别计入两种覆盖。纯预算停点仍进入常规轮转，实际目录或资料账错误仍进入失败重试。目录实读了直接附件时，只有既有原件与当前 URL 和 SHA-256 一致才可复用。

历史发现与父页原件保留在栏目快照。登记某个版本的来源时，使用当前完整栏目仍指向该网址的父页或有精确原件哈希的发现记录。缺页的范围继续待核，不据此判定旧链接撤下。

`catalog_runs` 通过运行号关联前后快照、网址、同址标签、目录父页、版本线索、历史剩余和资料事件。快照和待写回执一并落盘。中断后按原运行号补写差分。AAA Resource Center 使用本站的 `gp` 页号，旧版首页原件仍可回放，新范围从首页续建完整基线。未核实的同址译文提示保留在 `translation_reviews`，可从 `replay-catalog` 读回。独立网址上的译本照常进入原件、身份和日期核验。目录完整的历史余量只覆盖该栏目的已知库存，其他历史范围未知。

交 #523 时按公开来源和 `run_id` 交付 `catalog_runs`。新回执中的 `collection_progress`、`changed_remaining`、`history_remaining`、`retry_remaining`、`history_cursor` 和 `collection_stops` 描述本轮完成、剩余及续跑。范围未完整时 `known_history_remaining` 仍提供当前已知库存。网页与 PDF 各有 `material_events` 和自己的原件、Markdown、双端 ACK/Ready。补账使用原回执身份继续。日报和周报显示有数据的进度，旧回执仍按原字段展示。

### 冻结版本切换验收

1. 经授权后记录 06:00 轮转、09:00 日报和周报各自引用的当前工作树提交及脚本摘要。记录当前运行锁、配置路径、状态与回执范围。保留旧工作树和自动化入口的原值。对配置只记录路径和引用，私密连接文件留在原地。
2. 新提交使用独立冻结工作树、旧状态的可写副本和单独回执目录。先在隔离 Hub 和两站运行相同旧状态、相同固定原站样本的前后回放。核对旧回执和周报仍可读、预算分项总和、同址 PDF 与主件去重、历史游标、两站原件/正文/ACK/Ready，以及 Istituto 退出后旧卡不可见且历史回执可读。保留两份产物及摘要。
3. 切换时由自动化 owner 暂停新轮次，等现有锁释放，保留旧状态和已确认的目标回执，启用新冻结工作树。先看一轮；发现请求超限、丢队列或重复写入时暂停。用备份在独立目录复验旧工作树的回放入口和可读性，再恢复旧任务定义。新版回执和下游已确认记录单独保留用于对账。依据真实两站回执决定续跑水位，避免回滚时重复发布旧资料。完成一次带目标短暂停止及重试的演练后再批准正式切换。

09:00 日报的 `catalog_week` 提供七日汇总、逐资料回执和待核项。原件 ACK、正文转换、Hub 资料归属、各站资料与日期验证分别记录。核实独立 PDF 或网页正文后沿用其 #518 单件身份。介绍页、待验附件和关联冲突继续待核。国内和海外各用本地首次收录时间及原发证据。目标读回临时失败时，日报和周报保留该站同一版本的确切确认并标记待重试，后续如有冲突则以最新证据为准。日报 Markdown 和周报按资料分组，保留原件和各站确认。周报的「来源栏目回执」可查看栏目、变化链接、运行号和停点。延迟确认及 Ready 补账写入回执目录的 `catalog-material-followups.json`。跨期确认按原运行号回读，并在本期以迟到确认展示。各目标本期首见仍独立统计。

栏目完成和资料账对账分别报告。资料账临时读回失败时，日报与周报按原运行号显示待对账和已收到的补账项数。明确核对为零事件时显示已核对；未读回资料账的观察轮次保留未知。

遵循当前栏目规则的正式采集如报告成功，回执必须含明确的 `material_events` 数组。目标按同一成员的版本号、URL 和 SHA-256 核对原件与正文，资料首见仍从本站可证的资料成员计算。

先保存介绍页时，等主原件通过核验后才统计首次资料，并保留介绍页的原运行。已有已核实正文后新增介绍页按补件记录。跨期补账分别记录资料身份、原发和两目标各自确认的时间。日报和周报按本期取得的新证据显示迟到确认，暂时重试显示待对账，目标首见仍按本站的实际时间计。

现有栏目资料回执逐原件显示栏目变化或历史队列，同时在每个目标的确认行显示近期原发、历史原发或时效待核。目标本期首次收录按已精确确认的资料和本站首见独立去重。即使本轮只补介绍页，首次收录完整资料的目标仍计入本期；Hub 继续按本轮实际事件区分新增和补件。

澳大利亚 Thought Leadership 只从官网介绍页的主按钮识别官方内容子域的无后缀论文入口。附件使用同一站的 robots 和 HTTP 额度，按字节核验 PDF 并匹配封面及题名。缺件和错误响应保留待核。原发日期按原件证据读回；主副标题分列的公开报告要核对完整 PDF 元数据题名和封面两段后才采用原有封面日期口径。

澳洲官网 `Dialogue Paper` 封面若先列种类和独立出版月，再连续印出完整题名，需与 PDF 元数据及官网主入口题名相符才采用封面月份。栏目观察完整后，未采集的动态附件仍按原车道和 URL 去重计入余量。资料回执和周报来源保留实际版本的父页哈希和版本线索，早期发现继续查各自栏目快照。

## SOA 正式对照

`web-listening==3.3.0` 固定至 wheel SHA-256 `63a78084f854b0d9f23c0fc56ef3a104e1c248bfbf1e4e179f92d733751d76fa`。Linux 正式试跑依次使用 [精确范围](soa-catalog-monitor-scope.yaml) 和 [采集配置](soa-catalog-acquisition-profile.yaml)。安装后的实际命令以 3.3.0 自带的帮助为准。编译计划固定站点、技能版本、技能包 SHA、recipe、脚本 SHA 和 executor。Bootstrap 和增量运行共用状态库，清单以 `export-manifest --run-id 2` 导出。应同时核对父页、`page_link`、`file_link` 和 `item_state`。同址标签用本轮原 HTML 核对。

归档范围为官方 AI 研究报告目录的 `/resources/research-reports/` 链接。两份旧归档各含 61 个网址和 64 个网址与标签组合。2026-12-01 紧邻的正式两轮各为 62 和 68。旧归档到第 1 轮多出一个网址和三个旧址标签，正式第 1→2 轮差分为零。正式导出的 217 项包含目录导航。请求账本能核对两次目录访问，robots 另有计量限制。本站现行轮转遵守单次总 HTTP 上限并在报告中给出请求分项。
