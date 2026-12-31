# AGENTS.md

## 需求改动流程

- 开始新增需求、缺陷修复或行为调整前，按 [研发指南](CONTRIBUTING.md) 创建或复用 GitHub Issue。独立需求单独建单，同一需求的调整继续更新原 Issue。
- 在 Issue 的“问题与目标”中维护当前需求。按“前置条件、操作、可观察结果”填写验收条件。需求变化时追加日期、原因及影响，保留需求演变记录。
- 开发开始、范围变化、验证完成和交付时更新 Issue。记录已完成工作、下一步和阻塞原因。
- 交付前补齐使用方法、验证结果和关联 commit。提交消息用 `Refs #<编号>` 引用 Issue，推送后将 commit 链接补到 Issue。
- Issue、PR、提交消息和新增文档使用 technical-writing 风格。填写 Issue 前，读取 [研发指南的写作规则](CONTRIBUTING.md#按-technical-writing-风格填写记录)。
- 分别记录本地验证、合并和部署状态。不能把测试通过写成已部署。满足验收条件后再关闭 Issue。
- GitHub 不可用时，先在本地文件保留 Issue 草稿和进度，继续可执行的本地工作。恢复访问后补建或同步 Issue，并在交付说明中标出未同步内容。

## 项目概述

`pod_sync` 是 POD（Proof of Delivery）同步系统。从 CMC OneDrive、EMTC Google Drive、Westerman API 拉取签收单到本地，识别运单号或出库单号，把本地 POD 链接写回 Odoo `stock.tracking`，并在新控制台里完成对账、手动回写和规则配置。

## 分层与目录结构

依赖方向由 `tests/test_import_boundaries.py` 静态守卫：`core` 零上层依赖；`domain` 为纯业务规则；`odoo` 不依赖 `console`/`webapp`/`phase1a`；`console`、`clients`、`ops` 不依赖 `webapp`；活跃层均不依赖旧 `phase1a`。

- `core/` — 基础工具：路径、配置读取、时间、HMAC 链接签名/脱敏、文件 URL、JSON/CSV I/O
- `domain/` — 纯业务规则：识别/字段推断（`parsing.py`）、识别去重与 payload 构造（`identification.py`）、Westerman 门禁（`westerman_gate.py`）
- `clients/` — 三家来源的下载客户端与文件名解析器（`clients/*/parse.py`），共享逻辑在 `clients/common/`（含 Burger webhook 解析 `burger_parse.py`）
- `odoo/` — Odoo 平台集成：`platform.py` 查询接口、`client.py` 推送 HTTP 协议、`push_rules.py` 推送评估/合并/池计划规则、`push.py` 推送门面与批次编排、`push_pool.py`、`push_history.py`、`reconcile_cache.py`、`pull.py`
- `console/` — 控制台后端：PostgreSQL 存储（`schema.sql`）、本地状态导入、识别与即时回写、下载编排 `download_pipeline.py`、临时 payload 生成 `push_payload.py`、推送编排 `push_service.py`、对账、调度与清理
- `webapp/` — FastAPI 传输层 `webapp.app:app`，提供 `/api/*` 和 `/storage/files/{relative_path}`，以及 Burger 上传入口；`pipeline_runner.py` 仅为兼容 CLI 入口
- `frontend/` — Vue 3 前端源码（`frontend/src`），构建产物在 `frontend/dist`
- `phase1a/` — 旧 Phase 1A 独立 CLI/报告实现，仅为兼容保留；活跃层禁止 import
- `ops/` — 运维检查脚本（同步状态、完整性校验、远端数量刷新、数据保留巡检 `check_data_retention.py`）
- `storage/pod/` — 本地 POD 文件存储 + `_integrity/` 完整性清单
- `runtime/` — 运行时数据（PostgreSQL 连接串 `database_url`、Westerman 拉取池、Odoo 对账缓存、推送池、推送历史、Burger 上传日志）
- `tests/`、`phase1a/tests/` — 回归测试

## 数据流转

1. `console/sync_service.py` 触发同步时调用 `console/download_pipeline.py`，仅编排 Westerman、CMC、EMTC 三家下载到 `storage/pod/`（`webapp/pipeline_runner.py` 是兼容 CLI 包装）。
2. `console/importer.py` 把本地 manifest、Westerman 池和文件状态导入 PostgreSQL（`pod_files`、`sync_runs` 等）。
3. `console/identify.py` 通过 `domain.identification`/`domain.parsing` 识别出库单号/运单号并回填 `pod_files`；唯一命中可由 `console/instant_push.py` 即时回写 Odoo，失败项放回定时增量池。
4. 同步末尾由 `console/push_payload.py` 在临时目录生成待推送 payload/summary（不读 `phase1a/examples/`，不写 `phase1a/out/`），`console/push_service.py` 编排推送并记录 `runtime/odoo_push/history.json`；`odoo.push` 通过平台 `POST /api/pod/trackings` 写入 `stock.tracking`，HTTP 协议在 `odoo/client.py`，候选合并/池门禁/评估规则在 `odoo/push_rules.py`，推送状态记录在 `runtime/odoo_push/push_pool.sqlite3`。
5. Odoo 读取走 `POST /api/querydeluxe/query`，本地对账缓存由 `odoo/reconcile_cache.py` 维护在 `runtime/odoo_reconcile/odoo_reconcile.sqlite3`。
6. `console/scheduler.py` 按站点在 PostgreSQL `site_settings` 中配置的时间每日触发同步；`console/retention.py` 每日清理 7 天前的 `phase1a/out/` 旧批次目录。

## 历史数据契约（不可破坏）

- **历史 POD 链接**：Odoo 中保存的链接格式是 `{pod_sync.base_url}/storage/files/{relative_path}`（配置了密钥时附带 `?token=`）。token 是相对路径和 `pod_sync.file_url_secret` 的 HMAC-SHA256，没有过期时间。不要移动/重命名 `storage/pod/` 内已有文件，不要修改 `pod_sync.base_url`、`pod_sync.file_url_secret` 或 `/storage/files/{relative_path:path}` 路由规则。
- **PostgreSQL 历史日志**：`pod_files`、`sync_runs`、`push_logs`、`connector_status` 只增不删；不要对这些表执行 `DELETE`、`TRUNCATE` 或 `DROP`。
- **runtime 历史文件**：保留 `runtime/odoo_push/history.json`、`runtime/odoo_push/push_pool.sqlite3`、`runtime/burger_ingest/ingest.jsonl`、`runtime/westerman/pod_pull_pool.sqlite3`。
- **清理边界**：`console/retention.py` 只允许删除 `phase1a/out/` 下超过 7 天的日期批次目录，不能触碰 `storage/pod/`、PostgreSQL 或上述 runtime 文件。新控制台推送在临时目录生成 payload，由 `console.push_service` 推送后立即清理，不再向 `phase1a/out/` 写入。
- 回归测试 `tests/test_history_contract.py`、`tests/test_console_push_payload.py` 锁定以上约束；只读巡检使用 `ops/check_data_retention.py --strict`。

## 旧代码清理约束

已经删除、不要再引用或重建以下旧模块与旧页面：

- `webapp/` 旧页面/任务/报表模块：`jobs.py`、`scheduler.py`、`reporting.py`、`emtc_reconcile.py`、`file_odoo_push.py`、`phase1a_runs.py`、`annual_pod_report.py`、`xlsx_utils.py`、`pod_sources.py`、`odoo_missing_report.py`、`odoo_pod_compare.py`
- 旧 Jinja 模板（`webapp/templates/`、`webapp/static/`）
- `webapp/actions.py` 中的旧命令构建函数（`build_*_command`、`load_*_snapshot`）
- `webapp/pipeline_runner.py` 只做三家下载的兼容 CLI 包装，不再包含 Phase 1A、Odoo 推送和报表刷新步骤
- `webapp/` 下已抽离的旧 Odoo/签名/动作模块（`odoo_platform.py`、`odoo_reconcile_cache.py`、`odoo_push_pool.py`、`odoo_push_history.py`、`odoo_pull.py`、`odoo_push.py`、`signed_urls.py`、`burger_parse.py`、`remote_counts.py`）：实现已迁入 `odoo/`、`core/`、`clients/common/`，不要再在 `webapp/` 重建或反向 import
- 活跃层（`console`、`clients`、`odoo`、`core`、`webapp`、`ops`）不要 import `phase1a`；`phase1a/examples/phase1a_from_sync.example.json` 仅供旧 CLI 使用

## 常用命令

```bash
# 启动 Web 控制台（默认端口 5176）
./start

# 构建前端（修改 frontend/src 后）
cd frontend && npm install && npm run build

# 仅执行三家来源下载编排（兼容 CLI 包装）
./venv/bin/python webapp/pipeline_runner.py --config config.local.json --cmc-workers 5 --emtc-workers 5

# 单独探测某个来源
./venv/bin/python clients/cmc_onedrive/probe.py --config config.local.json --limit 1

# Phase 1A 独立解析（旧 CLI，新主链不依赖）
cd phase1a && ../venv/bin/python run_phase1a.py --config examples/phase1a_from_sync.example.json

# 完整性校验 / 同步状态检查 / 历史数据保留巡检（只读）
./venv/bin/python ops/verify_sync_integrity.py --config config.local.json
./venv/bin/python ops/check_sync_status.py --config config.local.json --source all
./venv/bin/python ops/check_data_retention.py --strict

# 测试
./venv/bin/python -m unittest discover -s tests
./venv/bin/python -m unittest discover -s phase1a/tests
```

## 配置

- 本地配置：`config.local.json`（不提交到 git），模板：`config.example.json`
- 关键配置段：`pod_sync`、`download`、`cmc_onedrive`、`emtc_gdrive`、`westerman_api`、`uk_cmc_onedrive`、`burger_ingest`、`odoo`（含 `active` 与 `environments`）、`odoo_push`、`odoo_reconcile`
- PostgreSQL 连接串：环境变量 `POD_SYNC_DATABASE_URL` 或 `runtime/database_url`
- `pod_sync.base_url` 必须配置，才能生成指向本地 storage 的 URL
- `pod_sync.file_url_secret` 可选。不配时 storage 文件公开可读，生成的 URL 不带签名 token；一旦配置不要随意更换或清空
- 测试/切换 Odoo 环境只改 `odoo.active`（`test` / `production`），不要改历史链接相关配置

## Odoo 推送与匹配

- 通过平台 `POST /api/pod/trackings` 写入 **`stock.tracking`**（`tw_stock_tracking` 模块），不是 `stock.picking.x_studio_pod_link`
- `get_local_file_url()` 生成 `{base_url}/storage/files/{编码路径}`。本地 POD 链接是唯一允许写入 Odoo 的目标：`base_url` 缺失、本地路径不在 `base_dir` 下或本地文件不存在时拒绝推送，不会回退到源 URL（`resolve_push_file_url` 只返回拒绝原因）
- **去重逻辑**：只有现有 URL **完全一致** 时才跳过。URL 变了会触发 UPDATE 覆盖
- 修改已推送的旧记录：重跑同步或等待增量推送池按目标 URL 变化更新
- **tracking_number 匹配优先级**：先查 `stock.tracking`，未命中再查 `stock.picking.carrier_tracking_ref`
- **跨承运商命中**已合并到 `matched`；`has_stock_tracking_pod` 字段交叉引用 `runtime/stock_tracking_pod_picking_ids.json`
- 写入前必须实时检查 Odoo，命中多条不写，宁可暂时不写也不能写错出库单

## 注意事项

- **无登录认证**：控制台接口当前不校验登录态；Burger 上传入口由 `webapp/burger_ingest.py` 校验自己的 token
- **调度器**：`console/scheduler.py` 挂在 FastAPI lifespan 中，每 20 秒检查站点计划时间并每天清理一次旧输出；设置 `POD_SYNC_DISABLE_SCHEDULER=1` 可关闭（测试或维护时使用）
- **CMC OneDrive 翻页 400**：`_get_collection_page` 对带 skiptoken 的 400 错误重试最多 5 次；大文件夹永久性编码错误仍可能失败
- **Westerman**：候选刷新必须是最近且完整的 `complete`，否则 Westerman 自动写入关闭；单号 `probe.py` 只用于诊断
- **文件下载限制**：默认单文件 200MB，可用 `POD_SYNC_MAX_DOWNLOAD_BYTES` 调整（0=不限制）
- **数据修改前**：先检查是否符合上面的历史数据契约；新增历史相关逻辑时补充 `tests/test_history_contract.py`
