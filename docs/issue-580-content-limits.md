# 双站阅读、下载和成功注册限额

## 计数口径

| 操作 | 观察起点 | 去重键 |
| --- | --- | --- |
| 阅读 | 8 篇 / 15 秒，60 篇 / 小时，200 篇 / 日 | 通过验证的邮箱账号或凭证，和本站文件的规范 URL |
| 下载 | 50 份 / 日 | 同一主体和已记录的原件 SHA-256。缺有效摘要时使用文件的规范 URL |
| 成功注册 | 3 个 / 小时，5 个 / 日 | 可信代理规则解析出的 IP 和实际创建的账号 |

UTC 窗口是固定半开区间。15 秒窗从每分钟的 00、15、30、45 秒开始，小时窗从整点开始，日窗从 00:00 开始。读取和下载按实际响应具备准入条件的时间归属原窗口，成功注册在提交账号及审计记录的短事务内确定窗口。相邻窗边界可以先后各用一次额度。资料详情全文、Markdown、含正文的预览、原件预览和中英文完整解读共用阅读键。相同凭证的 Cookie 和 Token 请求头共用计数。下载按原件单计，同摘要异址合并。Range、If-Range、文件响应、既有权限、AI 配额及 5 次 / 分钟的认证短时保护沿用既有路径。

原有解读管理列表继续要求 `markdown.read` 和 `markdown.write`。省略 `file_url` 和 `interpretation_id` 时，获授权的管理者仍可一次获取至多 100 篇完整稿件，该管理操作不占普通阅读额度。按任一标识读取完整解读时，管理者继续按同一规则计量。

成功交付以应用将完整非空 HTTP 200 或有效 206 响应交给 ASGI 服务器为准。注册以数据库提交为准。地址无效时在指标中记为出口未知，避免把不同网络合并到一个执行桶。ASGI 无法证明终端收到每字节，进程在最后一次发送和数据库确认之间退出也可能漏记。执行期按主体和操作在短事务中临时占位，每 30 秒续约，租期 120 秒。发送失败或断开时释放本次预留，进程退出后租期到期再回收。大文件传输期间无需持有数据库连接。临时占位冲突的 `Retry-After` 为 2 秒，已交付额度用尽时取需要等待的最长窗口。执行期预留查询失败返回可重试的 503。注册的计量锁单次等待上限为 500 毫秒，超时计入计量故障。观察态继续提交账号及原审计，执行态回滚两者并返回可重试的 503。观察期故障是连续性验收证据的一部分。

## 观察

1. 单站先确认 #579 的实际运行制品和现有权限，以真实代理链验证邮箱 Cookie、凭证 Cookie 和请求头。核对 `TRUST_PROXY`、`TRUSTED_PROXY_CIDRS`、`caddy-md-harvest` 的实际启用状态、日志路径、过滤条件和计数窗口。Fail2ban 请求数与应用去重数分别记录。保存两站当前正常读取、下载和注册的对照数据。
2. 在两站分别为该运行版本配置 `CONTENT_LIMIT_SITE=china` 或 `overseas`，以及独立、稳定、至少 32 字节的私有 `CONTENT_LIMIT_KEY`。设置 `CONTENT_LIMIT_MODE=observe`，保持 `CONTENT_LIMIT_CALIBRATION` 为空。正常 API 启动后记录实际构建 SHA 和有效模式。回读私有指标状态，并确认模拟超过建议值仍不会因新增规则收到 429。
3. 用已有 `logs.system.read` 权限访问 `GET /api/metrics/content-limits?start=<UTC ISO>&end=<UTC ISO>`，区间最长 14 天，`end` 必须早于读取时刻。UTC 日边界适合整窗对比，窗口两端未覆盖的请求会影响区间内预计命中。响应记录按操作和状态汇总应用交付耗时、体积及准入耗时。另记录应用真实首字节、总耗时、请求数、传输大小、缓存、数据库时间及样本量，确认实际线上采集范围。指标中 `p95_ms` 为后端应用开始至最后一帧的耗时，注册记录 API 操作至计量写入前的耗时。`p95_admission_ms` 为新增准入操作的耗时。
4. `windows` 的去重分布和重复数来自实际交付。预计命中按已交付请求的起始时间顺序回放，并按当前报告阈值同时检查适用窗口。模拟按顺序即时准入，不包含并发传输的临时占位。只有通过所有窗口的请求才会更新模拟额度。`projected_hits` 计入同一次判定中导致拒绝的各个窗口。`projected_request_hits` 对每次拒绝只计一次，另给各操作小计。非 UTC 零点开始的报告会用本站留存的当日更早请求填充窗口，只统计所选期间的命中。回放每批读取最多 1,000 条事件，同一时刻只维护一个账号和一种操作的窗口集合。较大报告可按 UTC 日分段。
5. `egress` 按同出口当日已观测的不同阅读或下载账号数分段。从 UTC 零点取到所选报告结束时间，汇总值仅计所选期间内的事件。每段显示实际阅读请求、同一短窗内对已交付文档的整次重复、成功注册，以及分别预计拒绝的阅读、下载和注册请求。地址未知单列为 `unknown`，无法确认的出口日数和单出口最高注册数为 `null`。未知地址的成功注册可见，且不纳入按 IP 的预计拒绝。报告以脱敏的共享网络案例评估是否需要调整门槛。
6. 数据库每 30 秒写入心跳，按 UTC 分钟聚合。`health` 按构建、模式和站点密钥版本汇总。对照 `first_100_coverage_gaps`、每分钟覆盖、故障日志、运行状态及受控样本，确认两站分别连续至少 168 小时。重启保留计数及已写心跳。出现缺口、计量故障或代理误识时，补足连续有效区间。将确认后的聚合结果在 14 天保留期内保存到私有验收记录。

数据库在 PostgreSQL 16 的现有命名空间增加 API 自管表，核心迁移编号保持原值。每 30 秒小批清理过期预留、一日前的计数键及 14 日前的观察事件。心跳保留 14 日，已验证校准凭据保留最近一份以支持重启。表只写本站带用途隔离的 HMAC 键、时间、计数和服务指标。公开证据只使用分组结果，不带账号、IP、文件地址、凭证、日志原文或正文。

## 校准、启用和回退

等两站都通过观察后，记录各站建议值、最终阈值、依据、观察区间、实际版本、证据索引及批准日期。用外部运行配置目录下的批准 JSON 承载记录，以下为结构示意。观察结束时间必须晚于开始至少 168 小时，启用不能早于批准。

```json
{
  "rule_version": 1,
  "approval": "approved-decision-reference",
  "approved_at": "2026-01-08T01:00:00Z",
  "enable_at": "2026-01-08T02:00:00Z",
  "sites": {
    "china": {
      "observed_from": "2026-01-01T00:00:00Z",
      "observed_to": "2026-01-08T00:00:00Z",
      "observed_sha": "full-40-character-git-sha",
      "key_version": "from-private-metrics",
      "continuous": true,
      "proxy_verified": true,
      "evidence": "private-evidence-reference",
      "reason": "site-specific-calibration-decision",
      "thresholds": {
        "read": {"15": 8, "3600": 60, "86400": 200},
        "download": {"86400": 50},
        "register": {"3600": 3, "86400": 5}
      }
    },
    "overseas": {"...": "same fields, with its own evidence and thresholds"}
  }
}
```

在批准日期后，按批准顺序逐站在现有外部环境文件 `/etc/aiinforsearch/production.env` 写入 `CONTENT_LIMIT_MODE=enforce` 和 `CONTENT_LIMIT_CALIBRATION=/app/runtime-config/<批准文件>`，重新创建 API 容器以读取新环境。应用要求两站资料齐全以及本站批准版本的连续心跳。检查有效模式确为 `enforce`，然后用受控样本核对首次和重复阅读、共享出口已有账号、原件 Range、需要等待的 429 和恢复时间。经审核的开 PR 制品可先取得观察证据，正式启用和回退抽检完成后再关闭 #580。

回退使用同一运行制品。在该站外部环境文件把 `CONTENT_LIMIT_MODE` 改回 `observe`，再执行以下同镜像重新创建步骤。普通 `docker compose restart api` 会保留原容器环境。正式发布助手运行完会清理第三份临时 Compose 文件，以下步骤从现有运行容器恢复相同的数据与配置挂载。沿用当前站的正式部署环境和既有部署锁，执行前核对正在运行的 API 为该站已获批准的制品。

```bash
(
  set -euo pipefail
  umask 077
  unset CONTENT_LIMIT_MODE CONTENT_LIMIT_CALIBRATION
  before=$(docker inspect --format '{{.Id}}' ai-api)
  project=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$before")
  release=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$before")
  image_ref=$(docker inspect --format '{{.Config.Image}}' "$before")
  image_id=$(docker inspect --format '{{.Image}}' "$before")
  test -n "$project"
  test -f "$release/docker-compose.override.yml"
  test "$(docker image inspect --format '{{.Id}}' "$image_ref")" = "$image_id"
  RUNTIME_CONFIG_DIR=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/app/runtime-config"}}{{.Source}}{{end}}{{end}}' "$before")
  export RUNTIME_CONFIG_DIR API_IMAGE="$image_ref"
  runtime_override=$(mktemp /run/aiinforsearch-limit-mode.XXXXXX.json)
  trap 'rm -f -- "$runtime_override"' EXIT
  docker inspect "$before" | python3 -c '
import json, sys
running = json.load(sys.stdin)[0]
assert running["Config"]["Labels"]["com.docker.compose.service"] == "api"
mounts = {mount["Destination"]: mount for mount in running["Mounts"]}
assert mounts["/app/runtime-config"]["Type"] == "bind"
env = dict(setting.split("=", 1) for setting in running["Config"]["Env"] if "=" in setting)
api = {"volumes": [], "environment": {key: env[key] for key in ("CONFIG_PATH", "API_IMAGE_DIGEST") if key in env}}
override = {"services": {"api": api}}
for target in ("/app/data", "/app/runtime-config"):
    mount = mounts[target]
    volume = {"type": mount["Type"], "target": target, "read_only": not mount["RW"]}
    if mount["Type"] == "volume":
        volume["source"] = "existing-api-data"
        override["volumes"] = {"existing-api-data": {"external": True, "name": mount["Name"]}}
    elif mount["Type"] == "bind":
        volume.update(source=mount["Source"], bind={"create_host_path": False})
    else:
        raise ValueError("Unsupported API mount")
    api["volumes"].append(volume)
with open(sys.argv[1], "w") as output:
    json.dump(override, output)
' "$runtime_override"
  compose=(docker compose --project-name "$project" --project-directory "$release"
    --env-file /etc/aiinforsearch/production.env -f "$release/docker-compose.yml"
    -f "$release/docker-compose.override.yml" -f "$runtime_override")
  "${compose[@]}" config --quiet
  "${compose[@]}" up -d --no-deps --no-build --pull never --force-recreate api
  after=$("${compose[@]}" ps -q api)
  test "$before" != "$after"
  test "$(docker inspect --format '{{.Image}}' "$after")" = "$image_id"
)
```

待本站 API 健康后，通过私有指标核准生效模式并检查确切构建。回退验证新增 429 消失，继续检查 #579 的未授权正文权限、正常已授权读取和原有 AI 配额。保留数据库及站点密钥，已有成功计数和观察证据可以继续核对。
