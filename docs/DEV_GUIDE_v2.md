# POD Sync 系统开发指南（v2）

> **已过时（历史指南，基线 origin/main@ab0ff2a）**：主链已于 2026-12 迁移到 `console/`（PostgreSQL）+ Vue 前端（`frontend/`），旧 webapp 任务/调度/报表模块与 Jinja 页面已删除。当前架构、配置与历史数据红线以 `README.md` 和 `AGENTS.md` 为准；本文仅保留作为历史参考。
>
> **2026-12-18 重构后对照（正文中的旧路径、行号和流程仅代表旧基线）**：
> - 识别与 payload 规则已迁至 `domain/`，解析规则在 `clients/*/parse.py`；`phase1a/` 仅保留旧独立 CLI 与兼容重导出，活跃层禁止 import `phase1a`。
> - Odoo 写入已从 `webapp/odoo_push.py` 拆分为 `odoo/push.py`（门面/编排）+ `odoo/push_rules.py`（合并/门禁/评估规则）+ `odoo/client.py`（HTTP 协议），底层写入口为 `odoo.platform.push_tracking` → `POST /api/pod/trackings`。
> - 控制台推送在临时目录生成 payload 并在推送后清理，不再向 `phase1a/out/` 写全量 payload；`phase1a/out/` 遗留目录已清理，`console/retention.py` 仍按 7 天清理旧批次。
> - Odoo HTTP 超时由 `odoo.timeout_seconds` 读取（代码默认 90，`config.example.json` 与当前 `config.local.json` 已对齐 90）；`ops/audit_source_pod_links.py` 已删除，源 URL 由 `core/file_url.resolve_push_file_url` 在写入前拒绝，不会回退源链接。
> - 当前控制台无登录/会话认证（旧 `admin_password`/`enable_password_login`/CSRF 中间件描述不适用）；`./start` 默认端口 5176，前端为 `frontend/` 构建产物；调度在 `console/scheduler.py`，不写 `runtime/scheduler.log`。
> - 运维与巡检请使用当前脚本（如 `ops/check_data_retention.py`、`ops/verify_sync_integrity.py`、`ops/check_sync_status.py`、`ops/compact_sync_manifests.py`）；测试数量以当前仓库实际结果为准（当前主测试 239 项 + phase1a 40 项全部通过）。

> **适用范围**：本指南面向参与 `pod_sync` 仓库开发、部署、运维的人员。
> **基线**：`origin/main@ab0ff2a`（2026-11-19）。文中函数签名、行号、配置键均取自该基线的实际代码，改动代码后请在同一 PR 内同步更新对应条目。
> **与现有文档的分工**：`AGENTS.md` 写「红线与流程」，`CONTRIBUTING.md` 写「贡献规则」，`docs/CODE_ANALYSIS.md` 写「详尽逆向分析」。本指南是上位入口：先读这里建立心智模型，再按需下钻。

---

## 目录

- [0. 一分钟速览](#0-一分钟速览)
- [1. 系统全景](#1-系统全景)
- [2. 仓库结构与模块职责](#2-仓库结构与模块职责)
- [3. 数据模型](#3-数据模型)
- [4. 环境搭建](#4-环境搭建)
- [5. 配置体系](#5-配置体系)
- [6. 开发流程](#6-开发流程)
- [7. 常见改动 How-to](#7-常见改动-how-to)
- [8. 部署与运维](#8-部署与运维)
- [9. 代码规范与工程红线](#9-代码规范与工程红线)
- [10. 测试策略](#10-测试策略)
- [11. 故障排查手册](#11-故障排查手册)
- [12. 已知技术债与路线图](#12-已知技术债与路线图)
- [附录](#附录)

---

## 0. 一分钟速览

POD Sync 是一条**「从云盘/WMS 拉取签收单 → 解析标识符 → 匹配 Odoo 出库单 → 把 POD 链接写回 Odoo」**的自动化流水线，外加一个给业务人员用的 Web 控制台。

三个必须记住的事实：

1. **五个数据源、五套状态机、一个写入出口**。任何改动先确定它落在哪一环，不能跨层直连。
2. **一切写操作都必须可重入**。同步/推送都在定时任务里反复跑，重复执行是常态，不是异常。
3. **线上是 nohup 起的裸 uvicorn，没有守护进程，没有 `--reload`**。改完代码必须重启进程才生效（见 [8.2](#82-重启与守护)）。

```text
数据源 ──► 标准化下载 ──► 解析/匹配 ──► 门禁/池 ──► 写 Odoo ──► 报表/告警
CMC      clients/cmc_onedrive     phase1a/       webapp/      webapp/
EMTC     clients/emtc_gdrive      phase1a_pod/   odoo_push.py reporting.py
Westerman clients/westerman_api
Burger   webapp/burger_ingest.py（人工上传入口）
```

---

## 1. 系统全景

### 1.1 业务目标

| 能力 | 输入 | 输出 | 面向谁 |
|---|---|---|---|
| 自动下载 POD | 各承运商云盘 / WMS 中的签收单 | `storage/pod/<来源>/...` + `_integrity/` 清单 | 内部 |
| 文件名解析 | POD 文件名 | 运单号（tracking）/ 出库单号（picking） | 内部 |
| Odoo 回填 | 解析结果 + 匹配结果 | `stock.tracking` 的 POD 链接 | 财务、客诉 |
| 差异对账 | Odoo 出库单 vs 本地 POD | 「缺 POD」报表 | 业务运营 |
| 人工兜底 | 浏览器上传 / 补录 | 同上（Burger 入口） | 业务运营 |

### 1.2 运行形态

单一 FastAPI 应用（`webapp.app:app`），监听 `0.0.0.0:8123`，进程内跑一个调度线程。页面是服务端渲染的 Jinja2 模板 + 原生 JS。**没有前端构建步骤，没有数据库迁移框架，没有消息队列。**

- 生产地址：`https://pod.eleways.online`
- 生产主机：`eleways-172-16-40-156`，目录 `/home/turbo/pod_sync`
- 进程模型：1 个 uvicorn worker（无 `--workers`），长任务走任务系统

### 1.3 数据流详解

#### 阶段 A：下载（download）

每个数据源有自己的 `probe.py`，遵守统一契约：

```python
# clients/<source>/probe.py 的公共形状
def load_config() -> dict: ...             # config.local.json 对应段 + CLI 参数
def list_remote_files(...) -> list[dict]   # 列出远端文件元数据
def download_file(...) -> dict: ...        # 落盘 + 写 manifest + 校验 sha256
```

落盘后**必须**调用 `clients/common/sync_integrity.py` 的 `build_manifest_entry()` / `append_manifest_entry()` 写入 `storage/pod/_integrity/<来源>/<source>.jsonl`，再 `verify_manifest_entry()` 做本地完整性校验；校验不通过直接 `raise SystemExit`。

manifest 行的实测结构（CMC 实例）：

```json
{
  "manifest_version": 1, "source": "onedrive", "warehouse": "CMC",
  "source_file_id": "...", "source_path": "Tenways-CMC POD/2023 POD/POD-WHOUT07111.png",
  "file_name": "POD-WHOUT07111.png", "mime_type": "image/png",
  "source_size": 73861, "verify_remote_size": true,
  "source_modified_time": "...", "source_created_time": "...",
  "source_drive_id": "...", "source_url": "...",
  "downloaded_via": "graph_content", "downloaded_at": "...",
  "local_path": ".../storage/pod/CMC/2023 POD/POD-WHOUT07111.png",
  "local_size": 73861, "sha256": "70be5bf2..."
}
```

> **约定**：manifest 是**追加写**的，同一文件重复下载追加新行而非覆盖。消费方必须按 `source_file_id` 取最后一条；历史膨胀用 `ops/compact_sync_manifests.py` 压缩。

#### 阶段 B：解析与匹配（parse / match）

所有文件名识别正则集中在 `phase1a/phase1a_pod/parsing.py`，分两组：

- **tracking 正则**（第 39 行起）：精确匹配运单号，如 `(?<![A-Z0-9])WHOUT\d{4,}[A-Z]?(?![A-Z0-9])`，**不允许分隔符**。
- **picking 正则**（第 56 行起）：面向出库单号，允许 `[-_ /]` 分隔符，如 `WCB2B[-_ /]?OUT[-_ /]?\d{4,}[A-Z]?(?![A-Z0-9])`。

前后 `(?<![A-Z0-9])` / `(?![A-Z0-9])` 是**必须保留**的边界断言，否则 `WHOUT1234` 会误匹配 `WHOUT12345` 的前缀。

匹配优先级（**务必按这个顺序**）：

1. 先查 `stock.tracking`——通过索引 `runtime/odoo_push/odoo_pod_index.json`（tracking_number → picking_name）
2. 未命中再查 `stock.picking.carrier_tracking_ref`
3. 跨承运商命中已合并进 `matched`，不再有独立分类

`has_stock_tracking_pod` 字段通过交叉引用 `runtime/stock_tracking_pod_picking_ids.json` 标记已推送记录。

Phase 1A 有两种模式：`parse_only` 只提取标识符不匹配；`scope_match` 需配 `odoo_scope_path` 才生成推送 payload。

#### 阶段 C：门禁与池（gate / pool）

Westerman 是唯一有「池」的源：它的 POD 不是下载来的，而是**按运单号逐单向 WMS 查询**，代价高，必须去重限流。

`runtime/westerman/pod_pull_pool.sqlite3`：

```sql
CREATE TABLE pod_pull_pool (
  shipment_reference TEXT PRIMARY KEY NOT NULL,   -- 运单号，天然幂等键
  odoo_picking_id    TEXT,
  tracking_number    TEXT,
  picking_state      TEXT,
  wms_status         TEXT,
  pull_state         TEXT NOT NULL DEFAULT 'pending'
      CHECK (pull_state IN ('pending','checking','waiting_pod','downloaded',
                            'retry','failed','expired','completed')),
  push_state         TEXT NOT NULL DEFAULT 'not_ready'
      CHECK (push_state IN ('not_ready','pending','pushed','needs_review',
                            'failed','completed')),
  first_seen_at      TEXT NOT NULL,
  last_checked_at    TEXT,
  ...
);
```

> **状态契约**：`checking` 表示「已租给某工作进程，结果未知」，租约过期后**必须重新回查**，不能假定失败。

#### 阶段 D：写回 Odoo（push）

唯一出口是 `webapp/odoo_push.py`（3141 行，全仓最复杂的单文件）。核心职责：

1. 从候选集构建推送计划（`_refresh_incremental_push_plan`，:1308）
2. 池门禁（`_filter_westerman_items_by_pool`，:498 / `_evaluate_push_pool_candidate`，:1142）
3. 逐条推送（`push_single_item`，:2256 → `_push_payload_unlocked`，:1717）
4. 写回（`write_tracking_pod`，:1684 / `create_stock_tracking`，:1699）
5. 落审计（`POD_INDEX_SUCCESS_STATUSES = {"pushed_tracking","created_tracking","skipped_same"}`，:50）

推送状态取值：

| `status` | 含义 | 是否算成功 |
|---|---|---|
| `pushed_tracking` | 已写入已有 tracking 的 POD 字段 | ✅ |
| `created_tracking` | 新建 tracking 后写入 | ✅ |
| `skipped_same` | 目标已一致，无需写 | ✅ |
| `pending` | 前置条件未满足，稍后重试 | ❌ 但非失败 |
| `superseded` | 被更新的候选取代 | ❌ |
| `source_not_enabled` | 源未启用 | ❌ |
| `cross_source_conflict` | 多源冲突，需人工裁决 | ❌ |
| `blocked` / `failed` / `not_applicable` | 失败 / 不适用 | ❌ |

增量推送池 `webapp/odoo_push_pool.py`（684 行）：

```sql
CREATE TABLE odoo_push_pool (
  candidate_key TEXT PRIMARY KEY,
  provider_identity TEXT NOT NULL,
  key_type TEXT NOT NULL, key_value TEXT NOT NULL,
  fingerprint TEXT NOT NULL,        -- 内容指纹：不变说明候选没变，可跳过重算
  item_json TEXT NOT NULL,          -- 原始候选快照
  generation TEXT NOT NULL,         -- 轮次标识：旧轮租约不得覆盖新轮
  state TEXT NOT NULL DEFAULT 'pending'
      CHECK(state IN ('pending','leased','completed','retry','review','failed')),
  first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
  next_attempt_at TEXT,
  attempt_count INTEGER NOT NULL DEFAULT 0,
  consecutive_failure_count INTEGER NOT NULL DEFAULT 0,
  last_status TEXT, last_error_code TEXT,
  lease_owner TEXT, lease_until TEXT,
  completed_at TEXT
);
```

**`generation` + `fingerprint` 是这套池的灵魂**：`generation` 变了说明是新一轮扫描，旧轮还持租约的 worker 不能覆盖；`fingerprint` 不变说明候选内容没变，可跳过重算。

#### 阶段 E：报表（report）

`webapp/reporting.py`、`webapp/odoo_missing_report.py`、`webapp/odoo_pod_compare.py`、`webapp/annual_pod_report.py`。

> ⚠️ **性能红线**：`/report` 当前耗时 **14.2 秒**，是最大的体验短板。往该页加东西前先确认是否走缓存。

---

## 2. 仓库结构与模块职责

```text
pod_sync/
├── clients/                 # 数据源适配器，每子目录一个来源，互不 import
│   ├── common/              #   sync_integrity.py（manifest）等共享件
│   ├── cmc_onedrive/        #   CMC：OneDrive / Microsoft Graph
│   ├── emtc_gdrive/         #   EMTC：Google Drive
│   └── westerman_api/       #   Westerman：逐单查询 WMS
├── phase1a/                 # 解析与匹配
│   ├── run_phase1a.py       #   独立入口（可脱离 webapp 跑）
│   ├── phase1a_pod/         #   parsing.py / pipeline.py / westerman_gate.py / dashboard.py
│   └── tests/
├── webapp/                  # FastAPI 应用（唯一服务进程）
│   ├── app.py               #   路由 + 鉴权 + 组装（1942 行）
│   ├── pipeline_runner.py   #   流水线编排（1059 行）
│   ├── odoo_push.py         #   Odoo 写入核心（3141 行）
│   ├── odoo_push_pool.py    #   增量推送池
│   ├── odoo_reconcile_cache.py  # 对账缓存（1032 行）
│   ├── scheduler.py         #   进程内调度线程
│   ├── jobs.py / actions.py #   后台任务与页面动作
│   ├── file_browser.py / signed_urls.py   # 文件浏览与签名 URL
│   ├── reporting.py / *_report.py         # 各类报表
│   ├── static/ templates/   # 无构建步骤
│   └── ...
├── ops/                     # 一次性脚本与巡检，不进主流程
│   ├── verify_sync_integrity.py       # 完整性校验
│   ├── check_sync_status.py           # 同步状态巡检
│   ├── compact_sync_manifests.py      # manifest 压缩
│   ├── refresh_remote_counts.py
├── tests/                   # 33 个测试文件，432 个用例
├── docs/                    # CODE_ANALYSIS.md 等
├── storage/pod/             # 下载落地 + _integrity/ 清单（不进 git）
├── phase1a/out/             # 运行产出（不进 git，118G 且无清理）
├── runtime/                 # 池库、日志、快照、会话密钥（不进 git）
├── start                    # 启动脚本（端口 8123）
├── config.example.json      # 配置模板（进 git）
└── config.local.json        # 真实配置（不进 git，含明文凭据）
```

### 2.1 依赖方向（**单向，违反即视为设计缺陷**）

```text
webapp  ──►  clients  ──►  clients/common
   │            │
   └────────►  phase1a/phase1a_pod
```

- `clients/*` **不得** import `webapp/*`——适配器要能被 CLI 单独跑（`python3 clients/cmc_onedrive/probe.py --limit 1`）。
- `phase1a/*` **不得** import `webapp/*`——同样要可独立执行。
- `webapp/*` 可以 import 两者，这是唯一组装层。
- `ops/*` 可以 import 一切，但**不能被反向 import**。

### 2.2 文件热度表（改动风险等级）

| 等级 | 文件 | 行数 | 说明 |
|---|---|---|---|
| 🔴 极高 | `webapp/odoo_push.py` | 3141 | 写回唯一出口，必跑 `tests/test_webapp_odoo_push.py`(3707 行) |
| 🔴 极高 | `webapp/app.py` | 1942 | 路由 + 鉴权，影响全站 |
| 🟠 高 | `webapp/emtc_reconcile.py` | 1729 | EMTC 对账 |
| 🟠 高 | `clients/cmc_onedrive/probe.py` | 1362 | CMC 下载 |
| 🟠 高 | `phase1a/phase1a_pod/pipeline.py` | 992 | 解析主流程 |
| 🟡 中 | `clients/westerman_api/pool.py` | 1107 | 池状态机 |
| 🟡 中 | `webapp/pipeline_runner.py` | 1059 | 编排 |
| 🟢 低 | `ops/*`、`docs/*` | — | 工具与文档 |

---

## 3. 数据模型

四类持久化，职责严格区分。

### 3.1 文件系统（唯一事实来源）

| 路径 | 内容 | 进 git |
|---|---|---|
| `storage/pod/<来源>/...` | 下载的 POD 原文件 | ❌ |
| `storage/pod/_integrity/<来源>/*.jsonl` | 完整性清单 | ❌ |
| `phase1a/out/<批次>/` | 单次运行产出（含 `odoo_backfill_payload.json`） | ❌ |
| `runtime/` | 池库、日志、快照、`odoo_pod_index.json`、`.session_secret` | ❌ |

**POD 文件本体永远是事实来源**，库里只是索引。任何「库里有大文件」的判断都要能回落到文件系统校验。

### 3.2 SQLite 池

| 库 | 表 | 用途 |
|---|---|---|
| `runtime/westerman/pod_pull_pool.sqlite3` | `pod_pull_pool` / `pod_pool_meta` | Westerman 逐单拉取去重与限流 |
| `runtime/odoo_push/push_pool.sqlite3` | `odoo_push_pool` / `odoo_push_pool_meta` | 增量推送候选池 |

都是**单文件 SQLite + 租约**模式：`lease_owner` / `lease_until` 做进程间互斥。⚠️ 服务器 SQLite 是 **3.26.0**，`ALTER TABLE ... DROP COLUMN` 需要 ≥3.35，**不要在迁移里用它**。

### 3.3 Odoo（外部系统）

**写的是 `stock.tracking`（来自 `tw_stock_tracking` 模块），不是 `stock.picking.x_studio_pod_link`。**

`config.example.json` 里仍保留 `push_model: "stock.picking"` / `push_field: "x_studio_pod_link"`，那是**兼容遗留键**，`webapp/odoo_push.py` 开头已明确写死「`stock.picking.x_studio_pod_link` 不再作为 POD 目标」。查 picking 仍用 `push_model`（`search_picking`，:1606；:1618 读取该键），但**写回永远走 `stock.tracking`**。

`get_local_file_url()` 生成 `{pod_sync.base_url}/storage/files/{编码路径}`；只有 `base_url` 缺失或本地路径不在 `base_dir` 下才回退源 URL。

**去重逻辑**：只有现有 URL **完全一致**才跳过。URL 变了（远端变本地）会触发 HTTP 推送更新。修改已推送的旧记录 → 重跑一次 pipeline。

读路径：Odoo 平台 HTTP 接口 `POST /api/querydeluxe/query`（读取并刷新本地对账缓存）与 `POST /api/pod/trackings`（写回）；协议见 `pod_platform_api.md`。

### 3.4 内存 / 进程态

调度计划、候选快照（`refresh_*_snapshot`）、会话（签名 cookie）。**进程重启即丢失**，所以任何「已处理」标记必须落池或落文件，不能只放内存。

---

## 4. 环境搭建

### 4.1 本地

```bash
git clone git@github.com:TenwaysCom/pod_sync.git
cd pod_sync
python3 -m venv venv
./venv/bin/pip install -r requirements.txt -r requirements-dev.txt
cp config.example.json config.local.json    # 然后填凭据
./start                                      # 默认端口 8123
```

> **Windows 开发者注意**：本机 `core.autocrlf=true`，服务器是 `input`。提交前确认没有整文件换行 diff。

### 4.2 服务器

- 主机 `eleways-172-16-40-156`，用户 `turbo`，目录 `/home/turbo/pod_sync`
- Python **3.10.15**，位于 `/home/turbo/Python-3.10.15/bin`
- ⚠️ **非交互 SSH 的 PATH 里没有 `python3`**，跑任何 Python 命令前先：

```bash
export PATH=/home/turbo/Python-3.10.15/bin:$PATH
```

否则 `python3: command not found` 会造成假失败（曾把 `test_webapp_jobs` 误判为 failure）。

### 4.3 依赖基线

`requirements.lock` 锁定并验证可运行的组合：

```
fastapi 0.136.1 / uvicorn 0.46.0 / httpx 0.28.1
Jinja2 3.1.6   / requests 2.33.1 / python-multipart 0.0.27
```

升级任一项前跑全量测试，`pip check` 必须无冲突。

---

## 5. 配置体系

### 5.1 加载顺序

`config.example.json`（模板，进 git）→ `config.local.json`（真实值，不进 git）→ 环境变量 / CLI 参数覆盖。代码中经 `load_config()` 合并，`get_odoo_cfg()` 返回 `full_cfg.get("odoo", {})`。

### 5.2 配置段清单

| 段 | 关键键 | 说明 |
|---|---|---|
| `download` | `base_dir` | 下载根目录 |
| `pod_sync` | `base_url` / `file_url_secret` | 对外地址与签名密钥（见 5.4） |
| `cmc_onedrive` | `drive_id` / `shared_url` / `root_item_id` / `root_path` / `warehouse` / `timeout_seconds` / `refresh_token` | 根目录三选一 |
| `emtc_gdrive` | `folder_id` / `shared_drive_id` / `warehouse` | — |
| `burger_ingest` | `odoo_url` / `max_upload_bytes` / `allowed_extensions` / `push_immediately` | 人工上传入口 |
| `westerman_api` | `api_mode` / `candidate_*` / `pool_*` / `*_retry_hours` / `*_retry_seconds` | 候选筛选与池行为 |
| `odoo` | `active` / `environments.<env>.base_url` / `api_token` / `app_key` / `app_secret` / `timeout_seconds` | 平台 HTTP 环境配置 |
| `odoo_push` | `incremental_pool_enabled` / `pool_path` / `batch_limit` / `lease_seconds` / `*_retry_hours` | — |
| `odoo_reconcile` | `cache_path` / `incremental_overlap_seconds` / `full_refresh_interval_hours` / `target_carrier_ids` | 对账缓存 |
| — | `admin_password` / `enable_password_login` | 鉴权（见 5.5） |

### 5.3 ⚠️ 超时配置的坑（真实案例）

`webapp/odoo_push.py:192`：

```python
timeout = int(odoo_cfg.get("timeout_seconds", 30))
```

调用方传入的 `odoo_cfg` 来自 `get_odoo_cfg()`（:100），即 `config.local.json` 的 `odoo` 段。**生产环境该段没有 `timeout_seconds` 键**（已在 `config.example.json` 里改成 90 但未进入 `odoo` 段），所以实际生效的是 Python 默认值。

修改这类默认值时必须**同时**改 `config.example.json` 和代码默认值，否则改了配置也不生效。

### 5.4 文件 URL 与签名

- `pod_sync.base_url` **必须配置**，否则生成不了指向本地 storage 的 URL（会回退到源 URL）。
- `pod_sync.file_url_secret` **可选**。**不配时 storage 文件公开可读**，生成的 URL 不带签名 token。生产环境请务必确认这一项的状态。

### 5.5 鉴权现状

`webapp/app.py:528` 的 `auth_middleware` 实际行为：

1. `/api/burger/pod` 直接放行（外部调用方无会话）
2. `/storage/files/*`：若 `_storage_requires_signature()` 为假 → 放行；否则需登录或有效签名，否则 303 跳 `/login`
3. **若 `ENABLE_PASSWORD_LOGIN` 为假 → 所有其余请求直接放行**（`:540-541`）。这是 AGENTS.md 说的「无登录认证」的实现方式。
4. 只有 `ENABLE_PASSWORD_LOGIN` 为真时，才启用 password 登录、CSRF（POST/PUT/PATCH/DELETE 需 `_is_valid_csrf`）、`admin_password` 会话。

会话：`SESSION_COOKIE = "pod_sync_session"`（:116），`_encode_session`(:162) / `_decode_session`(:167)，密钥来自 `POD_SYNC_SECRET_KEY` 或 `runtime/.session_secret`（:142）。

> 多 worker 时 `./start` 会用 `runtime/webapp_secret` 设置 `POD_SYNC_SECRET_KEY` 保证密钥一致；直接 `uvicorn --workers N` 则持久化到 `runtime/.session_secret`。

---

## 6. 开发流程

> 自 `ab0ff2a` 起仓库采用 **Issue 驱动** 流程。权威来源：`AGENTS.md`「需求改动流程」章节、`CONTRIBUTING.md`、`.github/ISSUE_TEMPLATE/change_request.md`。**生产服务器还没拉这个 commit，先 `git pull`。**

### 6.1 标准流程

1. **开 Issue**：用 `change_request` 模板写「问题与目标」。验收条件按「前置条件 / 操作 / 可观察结果」填写。独立需求单独建单；同一需求的调整继续更新原 Issue，并追加日期、原因、影响，保留演变记录。
2. **建分支**：从 `main` 切，`fix/<issue>-<slug>` 或 `feat/<issue>-<slug>`。
3. **开发**：遵守第 9 节红线。开发开始、范围变化、验证完成、交付时更新 Issue。
4. **自测**：`pytest` / `unittest`（第 10 节），关键路径补用例。
5. **PR**：描述里写 `Refs #<issue>`，列出**回滚方式**与**影响面**。
6. **合并**：CI 绿 + 至少一人 review。
7. **发布**：[8.2](#82-重启与守护)。**分别记录本地验证 / 合并 / 部署三种状态，不能把测试通过写成已部署。**

### 6.2 分支

`main` 是唯一长期分支，生产即 main（事实上的 trunk-based）。历史分支 `codex/issue-driven-workflow`（`2b210e9`）**已并入 main**，不要再从它切分支。

### 6.3 提交信息

沿用既有 `type: 中文描述 (#PR)` 风格：

```
docs: 建立 Issue 驱动的需求改动流程 (#2)
fix: 修正 Odoo 推送超时默认值 (#12)
```

### 6.4 GitHub 不可用时

先在本地文件保留 Issue 草稿和进度，继续可执行的本地工作；恢复访问后补建或同步 Issue，并在交付说明中标出未同步内容。

---

## 7. 常见改动 How-to

### 7.1 新增一个数据源

1. 建 `clients/<newsrc>/probe.py`，实现 `load_config()` / `list_remote_files()` / `download_file()`。
2. `download_file()` 末尾必须 `build_manifest_entry()` + `append_manifest_entry()` + `verify_manifest_entry()`，校验失败 `raise SystemExit`。
3. `config.example.json` 增加段，同步 `config.local.json`。
4. `webapp/pipeline_runner.py` 增加 `<newsrc>_sync` 步骤并挂到合适位置（见附录 B 的顺序）。
5. 确认 `phase1a/phase1a_pod/parsing.py` 现有正则能覆盖新命名；不能就在**该文件**加正则，别散落别处。
6. 补 `tests/test_<newsrc>_*.py`：正常下载、manifest 写入、校验失败回滚。

### 7.2 新增一个 Odoo 写入字段

1. `config.example.json` 的 `odoo` 段加键。
2. `webapp/odoo_push.py` 的 `_push_payload_unlocked()`（:1717）里加写入逻辑，**复用** `write_tracking_pod()`（:1684），不要另写一套 `execute_kw`。
3. 若新增成功态，同步更新 `POD_INDEX_SUCCESS_STATUSES`（:50）。
4. 补 `tests/test_webapp_odoo_push.py` 用例。

### 7.3 调整文件名识别规则

**只改 `phase1a/phase1a_pod/parsing.py`**：

- 新正则必须带前后边界断言 `(?<![A-Z0-9])` / `(?![A-Z0-9])`
- 明确进 tracking 组还是 picking 组：需匹配带分隔符写法 → picking 组
- 必须补反例用例（`WHOUT12345` 不能被 `WHOUT1234` 匹配到）

### 7.4 新增一个页面

1. `webapp/app.py` 加路由，注意鉴权路径（见 5.5）。
2. `webapp/templates/` 加模板、`webapp/static/` 加资源（无构建步骤，直接引用）。
3. 重活走任务系统（`jobs.py` / `actions.py`），不要阻塞请求线程——`/report` 14.2 秒就是教训。

### 7.5 凭据轮换

`refresh_token` / `api_key` / `admin_password` 都在 `config.local.json`（权限 `600`）。流程：改文件 → **重启进程**（启动时读入内存）。改了不重启不生效。

---

## 8. 部署与运维

### 8.1 当前生产实况（**必读**）

| 项 | 现状 | 风险 |
|---|---|---|
| 启动方式 | `nohup ./venv/bin/python -m uvicorn webapp.app:app --host 0.0.0.0 --port 8123 &` | 机器重启即停 |
| 进程守护 | **无** systemd / supervisor / crontab | 崩溃无人拉起 |
| `--reload` | **未开启** | 改代码必须手动重启 |
| 已运行时长 | 20 天未重启（截至 2026-12-09） | 内存/句柄泄漏不可见 |
| 磁盘 | 78%（194G/250G，剩 57G） | `phase1a/out` 118G，**约 74 天写满** |

### 8.2 重启与守护

```bash
ssh eleways-172-16-40-156
cd /home/turbo/pod_sync
export PATH=/home/turbo/Python-3.10.15/bin:$PATH
git pull --ff-only
git status --short                      # 必须干净
ps -ef | grep 'uvicorn webapp.app:app' | grep -v grep
kill <PID>
nohup ./venv/bin/python -m uvicorn webapp.app:app --host 0.0.0.0 --port 8123 \
  >> runtime/uvicorn.log 2>&1 &
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8123/
```

> **待办 P1**：补 systemd unit（`Restart=always`）。在此之前每次重启都要人工确认进程起来了。

### 8.3 磁盘治理（P1）

`phase1a/out` 每天新增约 **770M**，249 个运行目录，**配置无 retention 项，代码无自动清理**，只有页面「删除运行」按钮。

- 任务日志有保留策略：默认 30 天（`POD_SYNC_JOB_RETENTION_DAYS`，设 `0` 关闭），可在「任务与历史」页手动选保留天数。
- `phase1a/out` **没有**同类机制，需人工清理或新增 `ops/prune_runs.py` + cron。

`runtime/scheduler.log` 也**无轮转**（`webapp/scheduler.py:22` `DEFAULT_LOG_PATH = PROJECT_ROOT / "runtime" / "scheduler.log"`），建议改 `RotatingFileHandler`。

### 8.4 环境变量开关

| 变量 | 默认 | 说明 |
|---|---|---|
| `POD_SYNC_SECRET_KEY` | 文件 | 会话签名密钥 |
| `POD_SYNC_MAX_DOWNLOAD_BYTES` | 200MB | 单文件上传限制，`0`=不限 |
| `POD_SYNC_MAX_CONCURRENT_JOBS` | 2 | 并发任务上限 |
| `POD_SYNC_JOB_TIMEOUT_SECONDS` | 6 小时 | 单任务最长运行 |
| `POD_SYNC_JOB_RETENTION_DAYS` | 30 | 任务日志保留天数，`0`=关闭 |

### 8.5 日志位置

| 文件 | 内容 |
|---|---|
| `runtime/scheduler.log` | 调度线程（**无轮转**） |
| `runtime/uvicorn.log` | uvicorn 输出（建议全部重定向于此） |
| `phase1a/out/<批次>/*.log` | 单次运行日志 |

---

## 9. 代码规范与工程红线

### 9.1 硬红线（Review 一票否决）

1. **不得跨层 import**：`clients/*`、`phase1a/*` 不能 import `webapp/*`。
2. **不得新增第二个 Odoo 写入口**：写 `stock.tracking` 只能走 `webapp/odoo_push.py` 的 `write_tracking_pod()` / `create_stock_tracking()`。
3. **不得跳过 manifest**：任何新下载路径都要写 `_integrity/*.jsonl`。
4. **不得把状态只放内存**：已处理标记必须落池/落文件，否则重启后重复处理。
5. **不得在 SQLite 迁移里用 `DROP COLUMN`**：服务器 3.26.0 不支持。
6. **不得在请求线程里做长任务**：`/report` 已 14.2 秒，别再往上加。
7. **不得把源 URL 当作 POD 链接写入**：`resolve_push_file_url`（:169）会拒绝；修复历史数据走 `ops/audit_source_pod_links.py --repair`。

### 9.2 风格约定

- Python 3.10+，全程类型标注，新文件照抄 `from __future__ import annotations` 的既有写法。
- 时间统一 UTC ISO8601 字符串（`2026-11-19T07:42:50Z`），**不用本地时区**。
- 时间列一律 `TEXT`，不存 Unix 时间戳。
- 状态值用**小写下划线字符串**并配 `CHECK` 约束。
- 中文注释、中文提交信息是既有惯例，保持。

### 9.3 已知代码卫生问题（顺手可清）

| 位置 | 问题 |
|---|---|
| `webapp/pipeline_runner.py:16` | 未使用 import |
| `webapp/reporting.py:3`、`:9` | 未使用 import（含 `json`） |
| `webapp/annual_pod_report.py:9`、`:11` | 未使用 import（含 `json`） |
| `webapp/app.py:42` | `refresh_odoo_missing_snapshot` 导入未用 |
| `webapp/app.py:68` | `refresh_pod_odoo_compare_snapshot` 导入未用 |
| `phase1a/phase1a_pod/pipeline.py:2` | `defaultdict` 导入未用 |
| `tests/test_webapp_remote_counts.py:1` | `json` 导入未用 |
| `runtime/westerman/pool.sqlite3` | 0 字节空文件，疑似误建，可删 |

---

## 10. 测试策略

### 10.1 运行

```bash
export PATH=/home/turbo/Python-3.10.15/bin:$PATH   # 服务器上必须

# 全量（推荐）
./venv/bin/python -m pytest -q

# 或按 AGENTS.md 的 unittest 方式
python3 -m unittest tests/test_webapp_odoo_push.py
python3 -m unittest discover -s phase1a/tests
```

基线：**432 个用例，1 error / 0 failure**。

### 10.2 已知环境性失败

`tests/test_westerman_pool.py:60`：

```sql
ALTER TABLE pod_pull_pool DROP COLUMN consecutive_failure_count
```

服务器 SQLite **3.26.0** < 3.35，不支持 `DROP COLUMN`。这是**环境能力不足，不是代码缺陷**（该文件与 `origin/main` 逐字节一致，上游 CI 通过）。服务器上跑测试时当已知项忽略；本地用 3.35+ 应通过。

### 10.3 改动前必跑的用例

| 测试文件 | 行数 | 覆盖 |
|---|---|---|
| `tests/test_webapp_odoo_push.py` | 3707 | 推送全链路——**改 `odoo_push.py` 必跑** |
| `tests/test_drive_downloads.py` | 1693 | 下载与 manifest |
| `phase1a/tests/test_phase1a_pipeline.py` | 1571 | 解析主流程 |
| `tests/test_webapp_actions.py` | 1373 | 页面动作 |
| `tests/test_westerman_pool.py` | — | 池状态机 |

### 10.4 冒烟

```bash
for p in / /phase1a /jobs /files /sync; do
  printf '%s %s\n' "$p" "$(curl -s -o /dev/null -w '%{http_code} %{time_total}s' http://127.0.0.1:8123$p)"
done
```

基线：全部 200，均 <0.2s（`/report` 除外，14.2s）。

---

## 11. 故障排查手册

### 11.1 页面 500 / 进程挂了

```bash
ps -ef | grep uvicorn | grep -v grep
tail -100 runtime/uvicorn.log
tail -100 runtime/scheduler.log
```

无守护 → 按 [8.2](#82-重启与守护) 拉起。

### 11.2 「改了配置不生效」

按顺序查：

1. 改的是 `config.local.json` 还是 `config.example.json`？（后者只是模板）
2. 进程重启了吗？（**无 `--reload`**）
3. 这个键**真的被读了吗**？见 [5.3](#53-️-超时配置的坑真实案例)——配置段里没有的键，生效的是代码默认值。
4. 对比时间戳：`ps -ef -o lstart= -p <PID>` 与 `stat -c '%y' webapp/xxx.py`，**文件比进程新 = 改动没生效**。

### 11.3 下载了但没写进 Odoo

1. 看 `storage/pod/_integrity/<来源>/*.jsonl` 最后几行，确认落盘且校验通过。
2. 看 `runtime/odoo_push/push_pool.sqlite3` 中该候选的 `state`：
   - `leased` + `lease_until` 已过期 → worker 崩了，租约未释放
   - `review` → 需人工裁决（常见 `cross_source_conflict`）
   - `retry` / `failed` → 看 `last_status` / `last_error_code` / `consecutive_failure_count`，超阈值会退避到 `retry_max_seconds`(86400)
3. 用 `preflight_payload()`（:3008）单独预检，无副作用。
4. 若链接写成了远端源 URL → `ops/audit_source_pod_links.py --repair`。

### 11.4 Westerman 拉不到 POD

| `pull_state` | 含义 | 处理 |
|---|---|---|
| `pending` | 待处理 | 正常，等下一轮 |
| `checking` | **已租给 worker，结果未知** | **租约过期后重新回查，不能假定失败** |
| `waiting_pod` | WMS 里还没有 | 按 `no_pod_retry_hours` 退避 |
| `retry` | 上次失败在退避 | 看 `next_attempt_at` |
| `expired` | 超出重试窗口 | 需人工介入 |
| `failed` | 终态失败 | 查日志 |

### 11.5 CMC OneDrive 翻页 400

`_get_collection_page` 对带 skiptoken 的 400 已重试最多 5 次。大文件夹的**永久性编码错误**仍可能失败 ，此时需按 `root_dir` 缩小扫描范围或换 `root_item_id` 模式。

### 11.6 磁盘快满

```bash
df -h /home
du -sh /home/turbo/pod_sync/phase1a/out /home/turbo/pod_sync/runtime /home/turbo/pod_sync/storage
```

清理 `phase1a/out` 最老的批次（或页面「删除运行」）。**不要动 `storage/pod`**——那是事实来源。

---

## 12. 已知技术债与路线图

### 12.1 高优先

| # | 问题 | 影响 | 建议 |
|---|---|---|---|
| 1 | `/report` 耗时 14.2s | 业务几乎不可用 | 走缓存或异步生成，先加埋点定位慢查询 |
| 2 | `phase1a/out` 无 retention，约 74 天写满 | 磁盘满导致全站故障 | 加保留窗口或 `ops/prune_runs.py` + cron |
| 3 | 无进程守护 | 重启/崩溃即停服 | systemd unit，`Restart=always` |
| 4 | 超时配置不生效（5.3） | 改配置无效，易误判 | 统一 `timeout_seconds` 读取入口 |
| 5 | `file_url_secret` 未配时 storage 公开可读 | 数据外泄风险 | 生产必须配置签名密钥并确认 |

### 12.2 中优先

| # | 问题 | 建议 |
|---|---|---|
| 6 | `webapp/odoo_push.py` 3141 行 | 按「计划 / 门禁 / 执行 / 写回」拆子模块，保持对外签名不变 |
| 7 | `webapp/app.py` 1942 行 | 路由按领域拆 router |
| 8 | `runtime/scheduler.log` 无轮转 | 改 `RotatingFileHandler` |
| 9 | 明文凭据在 `config.local.json` | 迁移到环境变量或密钥管理；轮换现有凭据 |
| 10 | `tests/test_westerman_pool.py:60` 依赖 SQLite 3.35 | 改写成不依赖 `DROP COLUMN` 的迁移写法 |

### 12.3 低优先

- 清理 [9.3](#93-已知代码卫生问题顺手可清) 列的未用 import
- 删除 `runtime/westerman/pool.sqlite3`（0 字节残留）
- 梳理 `docs/CODE_ANALYSIS.md`（1541 行）与本指南的分工，避免内容漂移

---

## 附录

### A. `webapp/odoo_push.py` 函数速查

| 函数 | 行号 | 职责 |
|---|---|---|
| `get_odoo_cfg` | :100 | 取 `config["odoo"]` 段 |
| `resolve_push_file_url` | :169 | 解析 POD 链接，拒绝源 URL |
| `connect_odoo` | :188 | 建立连接，读 `timeout_seconds` |
| `_filter_westerman_items_by_pool` | :498 | 用 POD 池过滤候选 |
| `_coalesce_push_items` | :826 | 候选合并去重 |
| `_evaluate_push_pool_candidate` | :1142 | 单候选是否进推送池 |
| `_refresh_incremental_push_plan` | :1308 | 刷新增量推送计划 |
| `search_picking` | :1606 | 查 `stock.picking`（用 `push_model`） |
| `search_stock_tracking_by_picking_id` | :1654 | 按 picking 查 `stock.tracking` |
| `write_tracking_pod` | :1684 | 写 `stock.tracking` 的 POD 字段 |
| `create_stock_tracking` | :1699 | 新建 `stock.tracking` |
| `_push_payload_unlocked` | :1717 | 推送核心（已持锁） |
| `push_payload` | :2222 | 加锁包装 |
| `push_single_item` | :2256 | 单条推送入口 |
| `preflight_payload` | :3008 | 无副作用预检 |

### B. 流水线步骤（`webapp/pipeline_runner.py`）

```
westerman_sync → westerman_pool_gate → cmc_sync → emtc_sync
  → phase1a → phase1a_payload / odoo_push_payload → odoo_push → odoo_missing
```

两类降级标记：`soft_failed_steps`（可继续）、`business_attention_steps`（需业务关注但不算故障）。

### C. 常用命令

```bash
# 进程 / 时间戳
ps -ef -o pid,lstart,cmd | grep 'uvicorn webapp.app:app' | grep -v grep

# 磁盘
df -h /home && du -sh /home/turbo/pod_sync/phase1a/out

# 池现状
sqlite3 runtime/odoo_push/push_pool.sqlite3 \
  "SELECT state, COUNT(*) FROM odoo_push_pool GROUP BY state;"
sqlite3 runtime/westerman/pod_pull_pool.sqlite3 \
  "SELECT pull_state, COUNT(*) FROM pod_pull_pool GROUP BY pull_state;"

# 独立探测
python3 clients/cmc_onedrive/probe.py --config config.local.json --limit 1

# Phase 1A 单独跑
cd phase1a && python3 run_phase1a.py --config examples/phase1a_from_sync.example.json

# 完整性校验 / 状态巡检 / manifest 压缩
python3 ops/verify_sync_integrity.py --config config.local.json
python3 ops/check_sync_status.py --config config.local.json
python3 ops/compact_sync_manifests.py --config config.local.json

# 审计并修复已推送的远端源 URL
python3 ops/audit_source_pod_links.py --config config.local.json --repair
```

### D. 相关文档

| 文档 | 内容 |
|---|---|
| `AGENTS.md` | 需求改动流程、项目概述、Odoo 推送与匹配要点、环境变量 |
| `CONTRIBUTING.md` | 研发指南与 technical-writing 写作规则（`ab0ff2a` 新增） |
| `.github/ISSUE_TEMPLATE/change_request.md` | 需求 Issue 模板 |
| `docs/CODE_ANALYSIS.md` | 详尽逆向分析与代码地图 |
| `README.md` | 快速上手、Westerman 池 `checking` 状态约定 |

---

*本指南基线 `origin/main@ab0ff2a`。代码变更导致本文失效时，请在同一个 PR 内更新对应章节，并按 `Refs #<issue>` 关联。*
