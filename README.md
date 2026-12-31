# pod_sync

`pod_sync` 是 POD（Proof of Delivery）同步系统：从 CMC OneDrive、EMTC Google Drive、Westerman API 下载签收单到本地，识别运单号或出库单号，把本地 POD 链接写回 Odoo `stock.tracking`，并通过控制台完成对账、手动回写和识别规则管理。

## 当前架构

代码按依赖方向分层，由 `tests/test_import_boundaries.py` 做静态 import 边界守卫：

- **`core/`**：零上层依赖的基础工具（路径、配置读取、时间、HMAC 链接签名/脱敏、文件 URL、JSON/CSV I/O）
- **`domain/`**：纯业务规则（文件名识别与字段推断 `domain/parsing.py`、识别/去重/payload 构造 `domain/identification.py`、Westerman 拉取池门禁 `domain/westerman_gate.py`）
- **`clients/`**：外部来源适配与解析（`clients/cmc_onedrive`、`clients/emtc_gdrive`、`clients/westerman_api`、`clients/uk_cmc_onedrive`，共享逻辑在 `clients/common/`）
- **`odoo/`**：Odoo 平台集成层（`odoo/platform.py` 查询接口、`odoo/client.py` 推送 HTTP 协议、`odoo/push_rules.py` 推送评估/合并规则、`odoo/push.py` 推送门面与批次编排、`odoo/push_pool.py`、`odoo/push_history.py`、`odoo/reconcile_cache.py`、`odoo/pull.py`）
- **`console/`**：控制台业务逻辑与编排（PostgreSQL 存储、导入、识别、`download_pipeline.py` 下载编排、`push_payload.py` 临时 payload 生成、`push_service.py` 每轮推送编排、即时回写、对账、调度、清理）
- **`webapp/`**：FastAPI 传输层（`webapp.app:app`、`/api/*`、`/storage/files/{relative_path:path}`、Burger 上传入口、`pipeline_runner.py` 兼容 CLI）
- **`frontend/`**：Vue 3 单页应用，页面包含连接器、同步文件、对账、识别规则、同步记录、系统设置；顶部栏支持简体中文 / English 切换并记住偏好，文案字典在 `frontend/src/i18n.js`
- **`phase1a/`**：旧 Phase 1A 独立 CLI/报告实现，仅为兼容保留；活跃层不得 import `phase1a`
- **数据库**：PostgreSQL，连接串来自环境变量 `POD_SYNC_DATABASE_URL` 或 `runtime/database_url`；表结构见 `console/schema.sql`
- **文件存储**：`storage/pod/`，Odoo 通过 `/storage/files/{relative_path}` 读取
- **调度**：`console/scheduler.py` 按站点在系统设置中的时间每日触发同步，并每日清理 7 天前的 `phase1a/out/` 旧批次目录；设置 `POD_SYNC_DISABLE_SCHEDULER=1` 可关闭
- **历史文档**：`docs/CODE_ANALYSIS.md`、`docs/REFACTOR_ARCHITECTURE.md` 是重构前的历史分析，实际架构以本文件与 `AGENTS.md` 为准

## 核心文档

- [AGENTS.md](AGENTS.md)：开发流程、目录约定与历史数据红线
- [POD 同步系统项目交接文档](docs/HANDOVER.md)：业务规则与运维交接
- [通过 Issue 跟踪需求改动](CONTRIBUTING.md)

## 目录

- `core/`：路径、配置、时间、签名、I/O 等基础工具
- `domain/`：识别、payload 规则、Westerman 门禁等纯业务逻辑
- `clients/`：按来源拆分的下载客户端与文件名解析器（`clients/*/parse.py`）
- `odoo/`：Odoo 平台 HTTP 查询/推送、推送池与历史、对账缓存
- `console/`：PostgreSQL 控制台后端（导入、识别、即时/定时回写、对账、调度、清理）
- `frontend/`：Vue 3 前端源码与构建配置
- `webapp/`：FastAPI 入口、API 路由、`/storage/files` 路由、Burger 上传入口、调度接入
- `phase1a/`：旧文件名解析/匹配批处理 CLI（活跃主链不依赖）
- `ops/`：运维检查命令（同步状态、完整性校验、远端数量刷新、数据保留巡检）
- `storage/pod/`：本地 POD 存储与 `_integrity/` 完整性清单
- `runtime/`：运行时数据（PostgreSQL 连接串、Westerman 池、Odoo 对账缓存、推送池与历史、Burger 上传日志）
- `tests/`、`phase1a/tests/`：测试

## 快速开始

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp config.example.json config.local.json
```

前端构建产物默认在 `frontend/dist`（不入 git），首次部署或修改 `frontend/src` 后执行：

```bash
cd frontend && npm install && npm run build && cd ..
```

准备 PostgreSQL，把连接串写入 `runtime/database_url`（权限收紧），或设置环境变量 `POD_SYNC_DATABASE_URL`。首次启动时控制台会自动建表并创建站点默认配置。

启动：

```bash
./start
```

默认监听 `0.0.0.0:5176`，可通过 `HOST`、`PORT` 环境变量调整。

## 本地配置

不要把真实配置提交进仓库。配置模板见 `config.example.json`，正式运行统一使用 `config.local.json`（权限建议 `600`）。

主要配置段：

- `pod_sync`：`base_url`（写入 Odoo 的本地链接域名）与可选的 `file_url_secret`（文件链接签名密钥）
- `download`：`base_dir`（默认 `./storage/pod`）与增量 hash 校验开关
- `cmc_onedrive`、`emtc_gdrive`、`westerman_api`、`uk_cmc_onedrive`：云盘 / Westerman 凭据与同步参数
- `burger_ingest`、`burger_api`：Burger 上传入口与来源配置
- `odoo`：`active`（`test` / `production`）与 `environments` 中各环境的 `base_url`、`api_token`、`app_key`、`app_secret`
- `odoo_reconcile`：对账缓存路径、增量间隔与 carrier 映射
- `odoo_push`：增量推送池路径、批次上限、重试与复核间隔

## 历史数据与链接保护

以下内容属于系统底线，清理或重构代码时不能破坏：

- `storage/pod/` 内已有文件不要移动、重命名或删除。
- Odoo 中的历史链接格式为 `{pod_sync.base_url}/storage/files/{relative_path}`（配置密钥时带 `?token=`）。签名 token 只依赖相对路径和 `pod_sync.file_url_secret`，没有过期时间；只要路径、`base_url` 和 `file_url_secret` 不变，历史链接可一直打开。
- PostgreSQL 历史表 `pod_files`、`sync_runs`、`push_logs`、`connector_status` 只增不删。
- `runtime/` 下的 `odoo_push/history.json`、`odoo_push/push_pool.sqlite3`、`burger_ingest/ingest.jsonl`、`westerman/pod_pull_pool.sqlite3` 不要清空。
- `console/retention.py` 只清理 `phase1a/out/` 下超过 7 天的旧批次目录。控制台新推送链路不再向 `phase1a/out/` 写全量 payload：`console/push_payload.py` 在临时目录生成 payload + summary，`console/push_service.py` 在推送结束后立即清理临时目录。

以上约束由 `tests/test_history_contract.py`、`tests/test_console_push_payload.py` 回归测试保护；部署或维护后可用只读巡检脚本确认：

```bash
./venv/bin/python ops/check_data_retention.py --strict
```

## 数据同步主流程

1. 控制台触发同步时，`console/sync_service.py` 调用 `console/download_pipeline.py` 只编排 Westerman、CMC、EMTC 三家下载到 `storage/pod/`（`webapp/pipeline_runner.py` 仅保留兼容 CLI）。单个来源失败不影响其他来源。
2. `console/importer.py` 将本地 manifest、Westerman 池与文件状态导入 PostgreSQL。
3. `console/identify.py` 通过 `domain.identification` / `domain.parsing` 识别出库单号/运单号；唯一命中的新文件可由 `console/instant_push.py` 即时回写 Odoo，失败项回到定时增量池。
4. 同步末尾 `console/push_payload.py` 在临时目录生成待推送 payload 与 summary（不依赖 `phase1a/examples/`，不写 `phase1a/out/`），由 `console/push_service.py` 编排，经 `odoo.push` 的增量池向 Odoo 写入 `stock.tracking` 的 POD 链接；`odoo/client.py` 负责 HTTP 协议构造与响应映射，`odoo/push_rules.py` 负责候选合并、池门禁与评估规则。
5. 对账读取 Odoo 时走平台 HTTP 接口，并通过 `runtime/odoo_reconcile/odoo_reconcile.sqlite3` 缓存，按 `write_date` 增量刷新。

说明：`phase1a/run_phase1a.py` 仍可独立运行旧 Phase 1A 批处理；控制台主链不再执行 Phase 1A 步骤，也不再把全量 payload 作为持久产物写入磁盘。`phase1a/out/` 中现存文件是旧链路的遗留目录，可按需人工清理，不影响受保护的历史日志与 Odoo 历史链接。

## Odoo 平台 HTTP 接口

Odoo 读取与写回统一走平台 HTTP 接口（协议说明见 `pod_platform_api.md`），不再使用 XML-RPC 或旧 QueryDeluxe 64/65：

- **查询**：`POST {odoo.environments[active].base_url}/api/querydeluxe/query`，使用 HMAC-SHA256 签名（`X-App-Key`、`X-Timestamp`、`X-Signature`），涉及 `pod_carriers`、`pod_outgoing_types`、`pod_scope_pickings`、`pod_scope_trackings`、`pod_westerman_candidates`。
- **推送**：`POST {odoo.environments[active].base_url}/api/pod/trackings`，使用 `X-Pod-Token` 与 `X-Pod-Client: pod-platform`。
- 环境由 `odoo.active` 选择，`odoo.environments` 支持 `test` / `production` 独立配置凭据。切换环境只改 `odoo.active`。

对账缓存只保留三家目标承运商（`spare` / `cmc` / `westman`）的出库单及关联 `stock.tracking`。增量推送池位于 `runtime/odoo_push/push_pool.sqlite3`：只有新增文件、目标 URL 变化、状态不完整或到期复核项才逐条写入 Odoo；未找到项默认 24 小时后复核，歧义项默认 7 天后复核，已完成项每 7 天通过一次全量缓存复核。需要关闭增量池时，可在 `config.local.json` 设置：

```json
{
  "odoo_push": {
    "incremental_pool_enabled": false
  }
}
```

## 测试

```bash
./venv/bin/python -m unittest discover -s tests
./venv/bin/python -m unittest discover -s phase1a/tests
./venv/bin/python ops/check_data_retention.py --strict
```

## 安全注意

- 控制台当前不提供登录认证，生产环境应只通过可信网络或反向代理访问。
- `config.local.json` 含 token/API key，权限建议 `600`，不要提交到 git 或写入 Issue。
- `pod_sync.file_url_secret` 配置后 `/storage/files/...` 需要匹配签名 token；不要随意更换或清空该密钥，否则历史已写入 Odoo 的链接会失效。
- 默认单文件下载上限 200MB，可用 `POD_SYNC_MAX_DOWNLOAD_BYTES` 调整，设为 `0` 关闭限制。
