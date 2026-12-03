# 日报、来源日志和周报对账样例

## 入口与统计口径

- 美东 06:00 简报使用 `python .agents/skills/local-actuarial-flow/scripts/local_flow.py report --date YYYY-MM-DD --receipts PATH --runtime-output PATH/run-daily.json --format markdown --language zh`。按本次运行清单及对应 v2 回执统计。将 `--language` 改为 `en` 可查看英文简报。
- 美东 09:00 前一日日报使用同一命令，日期取前一美东自然日。需要汇总该日所有运行时，省略 `--runtime-output`。
- 在 `/source-portals/iaba-official-site`、`/source-portals/eaa-official-site` 或 `/source-portals/istituto-historical-site` 展开指定日期的「本轮采集」，可按原运行号查看目录状态、条目、停点和各端实际入库日。意大利精算师协会的现行出版入口是 `/source-portals/italy-publications`。
- `/weekly` 使用国内发布快照的文件成员。两端读取同一发布包，`file_count`、原入库清单、日期和推荐顺序仍由原快照决定。新包的 `metadata.collection_material_intake_v1` 记录对应的资料与分项。文件成员未取得足够资料身份证据时，另外显示数量。

## 中英文呈现对照

下列回执使用脱敏的资料号，事件和临界时间对应隔离回放。资料 `42` 是同一份报告的介绍页和 PDF。两家来源均保留各自发现证据。

| 位置 | 原版 | 增补后 |
| --- | --- | --- |
| 日报执行摘要、统计和逐站记录 | 可见产出：下载 2 份；本地库新增 1。 | 国内首次收录 1 篇（近期原发 0、历史补录 1、待核或其他 0） · 海外首次收录 0 篇（近期原发 0、历史补录 0、待核或其他 0） |
| English daily report | Visible output: 2 files downloaded; 1 added to the local database. | China first intake: 1 (recent 0, backfill 1, pending or other 0) · Overseas first intake: 0 (recent 0, backfill 0, pending or other 0) |
| 中文周报 | 本期入库 2 条。 | 本期入库 2 条 · 对应首次收录资料 1 篇 · 近期原发 0 · 历史补录 1 · 待核或其他 0 |
| English weekly report | 2 collected records. | 2 collected records · First material intake: 1 · Recent 0 · Historical backfill 1 · Pending or other 0 |

| 事件 | 目标实际入库 UTC | 美东日报归属 | 资料数与原件数 |
| --- | --- | --- | --- |
| 国内首次收录 `42`，PDF 和介绍页有相同的确证时刻 | 2026-12-07 02:00 | 12 月 6 日 | 首次资料 1，原件 2。UTC 周报归入 12 月 7–13 日 |
| 海外首次收录 `42` | 2026-12-07 17:00 | 12 月 7 日 | 海外首次资料 1。国内与海外的首次相差 15 小时 |
| 原有资料下周补回介绍页，关联随后才确认 | 逐原件时间和确认时间分别记账 | 按目标实际入库的美东日 | 原资料仍归首次入库周。入附件周新增原件 1、补网页 1，首次资料 0；关联确认当天首次资料 0 |
| Istituto 旧站出现存档服务占位页 | 未入库 | 看来源卡的原观察日和停点 | 资料和新推荐均为 0 |

同一条确认可归到美东周日及下一个 UTC 周，按周汇总使用事件的 UTC 时间。ACK 的接收时间只表示何时收到该回执。缺失回执或旧回执没有资料统计时显示「未记录」。已确认资料但没有可用原发日期的条目计入「待核或其他」。

## 2026 年 11 月 23–29 日公开归档

国内和海外公开接口回读相同的快照 `weekly-aa19926c2ba342319c8fc3ece2f3f0b9`。文件成员均为 8，顺序和首次入库时间一致。两端近期原发均为 0，冻结推荐清单为空。

| 两站公开响应 | SHA-256 |
| --- | --- |
| 周报详情 | `fa2a8cc272cec724d048393af78e7185480144f40f458f23eeb0605e5192adf8` |
| 8 个文件成员 | `9dd2e554d75d25db8121a7a151b637eec0889087bbd957ce003b96df1327eb61` |
| 近期原发分项 | `47b6537e2ff5babb7da44ef447803aae9afee8bad337fea124520c2029ab3c8f` |

SOA DC Plans 原件在两站的首次入库均为 `2026-11-26T11:30:56.264427+00:00`。以官网 11 月 9 日原发做只读影子复算，间隔 17 天，分项从待核变为近期原发，影子近期原发总数为 1，文件成员仍为 8。上述哈希来自公开响应。生产内部 v1 发布包原始字节没有本机副本。 [SOA 出版页](https://www.soa.org/resources/research-reports/2026/ai-defined-contribution-plans/) · [国内周报](https://aiactuary.cn/api/weekly-updates/weekly-aa19926c2ba342319c8fc3ece2f3f0b9) · [海外周报](https://www.aiinforsearch.com/api/weekly-updates/weekly-aa19926c2ba342319c8fc3ece2f3f0b9)
