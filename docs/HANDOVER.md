# POD 同步系统项目交接文档

> 更新时间：2026-12-18<br>
> 生产地址：`https://pod.eleways.online`  
> Git：`git@github.com:TenwaysCom/pod_sync.git`  
> 生产目录：现有日志显示为 `/home/turbo/pod_sync`，接手时应到服务器确认

本文给产品、开发和运维共同使用。这里只说明接手系统真正需要知道的内容，不保存任何密码、token、API key 或私钥。

> 当前架构说明（2026-12-18）：主链已分层迁移为 `core/`（基础工具）、`domain/`（纯业务规则）、`clients/`（来源适配）、`odoo/`（平台接口与推送池/历史）、`console/`（PostgreSQL 控制台业务与编排）+ Vue 前端（`frontend/`），由 `webapp/app.py` 提供接口与 `/storage/files` 文件访问；`phase1a/` 仅保留旧独立 CLI。旧任务系统、旧调度器、旧 Jinja 页面和旧报表模块已删除。当前架构与历史数据红线以 `README.md`、`AGENTS.md` 为准，本文保留业务规则与运维交接信息。

## 1. 系统做什么

系统处理 CMC、EMTC、Westerman 三家仓库/承运商的 POD（签收凭证）：

```text
获取 POD → 保存和校验文件 → 识别出库单/运单号
→ 检查 Odoo 唯一目标 → 写入 Odoo → 刷新对账
```

| 来源 | 获取方式 | 主要匹配依据 |
| --- | --- | --- |
| CMC | OneDrive | 文件名中的出库单号 |
| EMTC | Google Drive | tracking number |
| Westerman | Westerman API | Odoo 候选出库单和 shipment reference |

完整流程：

1. 控制台触发同步时，`console/download_pipeline.py` 先处理 Westerman 待拉取池，再同步 CMC、EMTC（`webapp/pipeline_runner.py` 仅是兼容 CLI 包装）。
2. POD 下载到 `storage/pod/`，并登记完整性 manifest。
3. `console/importer.py` 把本地 manifest、Westerman 池和文件状态导入 PostgreSQL `pod_files` 等表。
4. `console/identify.py` 通过 `domain.identification`/`domain.parsing` 识别出库单号或 tracking number；唯一命中可由 `console/instant_push.py` 即时回写 Odoo，失败项回到定时增量池。
5. 推送前实时查询 Odoo，确认来源正确且只有一个目标；`console/push_payload.py` 在临时目录生成 payload 与 summary，`console/push_service.py` 编排并调用 `odoo.push`（HTTP 协议在 `odoo/client.py`，合并/门禁/评估规则在 `odoo/push_rules.py`）写入 `stock.tracking` 的 POD 字段，推送结束后清理临时目录。
6. Odoo 的 `tw_stock_tracking` 模块按条件汇总到 `stock.picking`。
7. 对账页面读取 PostgreSQL 与新控制台接口；`console/scheduler.py` 按站点设置每日触发同步并清理旧输出。

重要：本系统实际写的是 `stock.tracking`，不是直接写 `stock.picking.x_studio_pod_link`。

## 2. 关键业务规则

### CMC、EMTC

- 只下载新增或发生变化的文件；
- 已下载且本地完整的文件会跳过；
- 文件缺失、大小或 hash 不一致时禁止推送；
- 单一来源失败时，其他来源仍可继续。

### Westerman

Westerman 先从 Odoo 找出需要继续查询 POD 的出库单，再放入 SQLite 池：

| 状态 | 含义 |
| --- | --- |
| `waiting_pod` | API 正常，但暂时没有 POD，后续自动再查 |
| `retry` | 网络、限流或临时错误，等待重试 |
| `downloaded` | POD 已下载，可进入识别和推送 |
| `completed` | Odoo 已完成，不再查询 |
| `expired` | 已不属于候选范围 |

候选刷新必须是最近且完整的 `complete`。如果是 `failed/truncated/stale`，Westerman 自动写入会关闭，但 CMC、EMTC 不受影响。单号 `probe.py` 只用于诊断，不能绕过池作为正式流程。

### Odoo 防错和幂等

- CMC、EMTC、Westerman 只能匹配各自 carrier 范围；
- tracking number 优先查 `stock.tracking`，未命中才 fallback 到 picking；
- 命中多条时不写，绝不能自动选第一条；
- 多来源对同一个目标发生冲突时转人工处理；
- Odoo 已有完全相同的 POD 和完成状态时跳过；
- URL 相同但状态不完整时补齐状态；新的有效本地 URL可以更新旧链接；
- 写入前必须实时检查 Odoo，不能只相信缓存。

原则：宁可暂时不写，也不能把 POD 写错出库单。

## 3. 日常怎么使用

主要页面：

| 页面 | 用途 |
| --- | --- |
| 连接器 | 查看站点下各来源状态并触发同步 |
| 同步文件 | 查看/筛选文件、识别结果、手动回写和单文件历史 |
| 对账 | 查看 Odoo 缺 POD、POD 找不到 Odoo、未命中与歧义项 |
| 识别规则 | 查看识别规则与识别状态 |
| 同步记录 | 查看每轮同步的步骤、统计和原始日志 |
| 系统设置 | 设置每日同步时间、批量大小、密钥与 Odoo 环境等 |

站点启用每日计划后，不需要每天手动同步。日常只需要：

1. 查看最近一次同步是否完成；
2. 检查三家来源有没有真实失败；
3. 看业务待处理数量是否突然增加；
4. 在总结对账处理未命中、多条命中和人工确认；
5. 抽查新记录能否在 Odoo 打开正确 POD。

### 怎么理解任务状态

| 状态 | 含义 |
| --- | --- |
| 成功 | 程序和业务均完成 |
| 成功，有待处理 | 程序正常，但有未找到、重复命中或人工确认 |
| 成功但有警告 | 主业务完成，报告等辅助步骤有警告 |
| 部分完成 | 有真实技术步骤失败，其他成功结果已保留 |
| 失败 | 关键步骤无法安全执行 |

例如：

```text
completed=35153
not_found=3929
ambiguous=642
needs_review=438
failed=0
```

这不是程序报错。35153 条已完成，5009 条属于业务待处理，对应推送结果里的业务待处理数（`push_logs` / 推送池状态可查）。只有 `failed>0`、`technical_failure_count>0`，或者出现 provider、文件、门禁异常时，才是真实技术失败。

## 4. 配置、运行和部署

真实配置是 `config.local.json`，不会提交 Git；模板是 `config.example.json`。

| 配置段 | 用途 |
| --- | --- |
| `pod_sync` | 生产域名和文件签名 |
| `download` | POD 存储目录和 hash 校验 |
| `cmc_onedrive` / `emtc_gdrive` | 云盘凭据和目录 |
| `westerman_api` | token、候选池和重试 |
| `odoo` | 平台 HTTP 接口地址、`active` 环境与凭据 |
| `odoo_reconcile` | Odoo 缓存和 carrier 映射 |

配置注意事项：

- `pod_sync.base_url` 必须是生产可访问域名；
- `download.base_dir` 不能随意修改，否则历史 POD 可能找不到；
- AWS 正式环境通常不使用本地 `127.0.0.1:7890` 代理；
- Odoo 读写统一走平台 HTTP 接口（`odoo.environments[odoo.active]` 配置 `base_url` 与凭据）；XML-RPC 与旧 QueryDeluxe 64/65 已移除；
- 调度时间保存在 PostgreSQL `site_settings`（系统设置页修改），旧 `runtime/scheduler.json` 不再生效；
- PostgreSQL 连接串来自 `POD_SYNC_DATABASE_URL` 或 `runtime/database_url`；
- 真实配置、token 和签名 URL不能放进 Git、issue 或普通聊天。

常用命令：

```bash
# 本地启动
cd <部署目录> && ./start

# 仅三家来源下载编排（识别与 Odoo 回写由控制台同步触发）
venv/bin/python webapp/pipeline_runner.py --config config.local.json \
  --cmc-workers 5 --emtc-workers 5 --westerman-workers 3

# 完整性检查
venv/bin/python ops/verify_sync_integrity.py --config config.local.json

# 历史数据保留巡检（只读，校验历史表、runtime 文件、storage 与链接配置）
venv/bin/python ops/check_data_retention.py --strict

# 测试
venv/bin/python -m unittest discover -s tests
venv/bin/python -m unittest discover -s phase1a/tests
```

生产部署：

1. 记录当前 commit，确认测试通过；
2. 备份 config、scheduler 和 Westerman pool；
3. 暂停 scheduler，等待正在写 Odoo 的任务结束；
4. 在 `/home/turbo/pod_sync` 拉取代码并安装 `requirements.lock`；
5. 使用生产现有的 systemd/supervisor/tmux/container 方式重启；
6. 检查页面、Odoo 连接、Westerman gate，并跑一轮安全预检；
7. 验证正常后恢复 scheduler。

不要通过清空 `runtime/` 或 `storage/` 解决部署问题。代码已更新但页面仍旧时，检查真实运行目录、PID、重启命令和反向代理 upstream。

## 5. 备份和常见故障

必须备份：

| 数据 | 默认位置 |
| --- | --- |
| 真实配置 | `config.local.json` |
| PostgreSQL 连接串 | `runtime/database_url`（或环境变量） |
| PostgreSQL 历史表 | `pod_files`、`sync_runs`、`push_logs`、`connector_status` |
| POD 和 manifest | `storage/pod/` |
| Westerman 池 | `runtime/westerman/pod_pull_pool.sqlite3` |
| 推送池与历史 | `runtime/odoo_push/` |

`phase1a/out/` 是旧 Phase 1A 中间产物，新控制台已不再向其中写入全量 payload（`console/push_payload.py` 使用临时目录并在推送后清理）；该目录遗留文件可按需人工清理，也可继续由 `console/retention.py` 按 7 天清理，不影响历史日志和历史链接，可不备份。`runtime/odoo_reconcile/` 可以重建。备份 SQLite 时应暂停写入或使用 SQLite backup，不能漏掉 WAL；PostgreSQL 历史表不要清空或删除。部署或维护后可用 `venv/bin/python ops/check_data_retention.py --strict` 做只读巡检。

常见问题：

- Westerman 有 retry 但 `checked=0`：先看 `due_count`，通常只是没到 `next_check_at`；
- AWS 出现 `ProxyError`：检查 `proxy_url` 和服务环境代理变量；
- tracking 已有 POD，但 picking 没变：检查其他 tracking 和 Odoo `tw_stock_tracking` 汇总逻辑；
- tracking/picking 命中多条：交给 Odoo 数据负责人处理，不要改成取第一条；
- `sync_runs` 长期 running：查看同步记录、运行日志和进程，重启前先确认是否正在写 Odoo；
- 对账缓存刷新失败但 POD 已写：对账缓存可以重建，先核对 Odoo 再重跑同步或刷新缓存。

如果怀疑发生错误匹配：立即关闭调度器（设置 `POD_SYNC_DISABLE_SCHEDULER=1` 或使用维护方式停掉同步）或停用 Odoo 回写，保留同步记录、`sync_runs`、push history 和 tracking ID；修复后先小批量验证，再恢复。不要删除 POD、manifest、历史表或 pool。

## 6. 接手时必须补齐

下面的信息放在公司内部受控文档中，只记录凭据保管位置，不记录凭据本身：

| 项目 | 必填内容 |
| --- | --- |
| AWS/SSH | 账号、Region、实例、堡垒机和密钥保管人 |
| 生产服务 | 服务管理器名称、重启命令、监听端口 |
| 网络 | Nginx/ALB、DNS、TLS 续期方式 |
| GitHub | 权限、发布审批人、当前生产 commit |
| 凭据 | CMC、EMTC、Westerman、Odoo、Web 密码的密码库位置 |
| 备份 | 位置、周期、保留时间和恢复负责人 |
| 监控 | 日志、磁盘、进程和任务失败告警接收人 |
| 联系人 | 三家来源、Odoo、产品和 AWS 负责人 |
| Odoo 模块 | `tw_stock_tracking` 生产版本和发布负责人 |

接手人应亲自完成：

- [ ] 登录服务器，找到真实进程、代码版本和重启方式；
- [ ] 打开控制台并解释主要页面；
- [ ] 运行完整性检查和一个已知 Westerman probe；
- [ ] 触发一次同步并查看同步记录；
- [ ] 在测试环境验证一次唯一命中的 POD 回写；
- [ ] 能区分“成功，有待处理”和真实失败；
- [ ] 暂停并恢复 scheduler；
- [ ] 完成一次代码更新、回滚和隔离恢复演练。

## 7. 接手开发需要知道

主要代码位置：

| 功能 | 位置 |
| --- | --- |
| 基础工具（路径/配置/签名/I/O） | `core/` |
| 识别规则、payload 构造、Westerman 门禁 | `domain/`（`parsing.py`、`identification.py`、`westerman_gate.py`） |
| 三家下载客户端与文件名解析 | `clients/` |
| 文件完整性、Burger 解析 | `clients/common/` |
| 控制台后端（导入、识别、下载/推送编排、对账、调度） | `console/`（`download_pipeline.py`、`push_payload.py`、`push_service.py`） |
| 前端页面 | `frontend/` |
| Odoo 查询/推送、推送池/历史、对账缓存 | `odoo/`（`platform.py`、`client.py`、`push.py`、`push_rules.py`、`reconcile_cache.py`） |
| FastAPI 入口、API/storage 路由、Burger 上传 | `webapp/` |
| 旧 Phase 1A 独立 CLI（活跃主链不依赖） | `phase1a/` |
| 运维工具 | `ops/` |

当前已知风险：

1. runtime、SQLite 和文件锁是单机设计，多服务器部署前必须改造共享状态。
2. Odoo 推送已使用增量推送池（`runtime/odoo_push/push_pool.sqlite3`），首次部署需要按配置批量校验历史记录。
3. manifest、`storage/pod`、PostgreSQL 历史表和 `runtime/` 日志会持续增长，需要容量监控与归档策略；不要用清空历史表或 POD 文件的方式释放空间。
4. 旧 XML-RPC 与 QueryDeluxe 64/65 兼容代码已移除，统一走平台 HTTP 接口（见 `pod_platform_api.md`）。
5. 生产服务管理、备份和告警不在 Git 中，必须由实际负责人完成交接。

后续修改同步、匹配或推送时，必须保留文件完整性、来源隔离、Westerman 门禁、Odoo 实时唯一性、幂等，以及历史链接和历史日志的兼容性约束（见 `AGENTS.md`）。
