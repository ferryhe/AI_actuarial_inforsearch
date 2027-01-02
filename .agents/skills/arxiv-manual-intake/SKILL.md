---
name: arxiv-manual-intake
description: 按用户直接提供的官方 arXiv 单篇论文链接采集全稿，核对版本和首发日期，归入 arXiv 来源并按项目规则进行双语编目与两站发布核验。
---

# arXiv 人工采集

只处理用户在本次任务明确给出的 `https://arxiv.org/abs/…`、`/html/…` 或 `/pdf/…` 论文链接。arXiv 有独立 Sources 卡和 `arxiv` 来源键。保持在轮换、目录扫描、RSS 和自动重试之外。同步已入库资料或日期可以重试，不重新访问 arXiv。

1. 核对[论文编号和版本](https://info.arxiv.org/help/arxiv_identifier.html)。去掉追踪参数。用户指定 `vN` 时保留该版；未指定时，从官方摘要页确认本次采集的明确版本，再使用该版本的 PDF。仅跟进本篇同编号的官方摘要和正文链接。可用 PDF 优先，官方 HTML 确有完整正文时可作替代。
2. 复用 Hub 的单篇原件采集及转换流程。原件用版本化 URL、SHA-256 和 Hub 版本号核对，保存用户给出的链接和对应官方摘要页。重复提交复用同一原件；新版本另记。PDF 或 HTML 仅返回摘要时报告全文待补。
3. 原发日期采用同一论文编号官方提交历史的 v1 日期。后续版本日期另记。保留官方证据，用 `publication_date_hub.register_operator_publication_date` 向该精确 Hub 版本登记，并用 `catalog_original_publications` 回读。无确切证据时回执列为待核。
4. 复用项目的双语摘要、关键词和分类流程。仅符合发布规则的资料进入国内和海外站。发布后同步日期，分别用公开资料搜索、来源筛选和详情核对 `source_key=arxiv`、版本和日期。
5. 在两站来源动态核对该篇的美东首次收录日。正常周报按对应周的首次收录记录归集，并根据已核实的原发日期区分近期发表、历史补录和待核。
