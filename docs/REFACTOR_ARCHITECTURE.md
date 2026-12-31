# POD Sync 重构架构文档

> **已过时（历史分析）**：文中 XML-RPC / QueryDeluxe 64/65 / `odoo_read_backends.py` 等内容已于 2026-12 移除；当前 Odoo 对接统一走平台 HTTP 接口，见 `pod_platform_api.md` 与 `README.md`。

> **文档性质**：目标架构设计 + 现状诊断 + 迁移路线。
> **基线代码**：`origin/main@ab0ff2a`（2026-11-19）。文中所有「现状」结论均来自该基线的实际代码与生产运行状态，标 🟡 的为待确认项。
> **文档定位**：本文描述**未来要变成什么样子**；`docs/DEV_GUIDE_v2.md` 描述**今天是什么样子**。重构完成后两文合并。
> **登录与鉴权**：按需求方说明，将在重构后另行补充，本文不将其纳入重构范围，只在 [§5.4](#54-鉴权层占位) 预留扩展点。

---

## 目录

1. [背景与目标](#1-背景与目标)
2. [现状诊断](#2-现状诊断)
3. [目标架构](#3-目标架构)
4. [领域模型](#4-领域模型)
5. [分层与契约设计](#5-分层与契约设计)
6. [数据与状态设计](#6-数据与状态设计)
7. [模块拆分映射（现状 → 目标）](#7-模块拆分映射现状--目标)
8. [迁移路线](#8-迁移路线)
9. [质量保障](#9-质量保障)
10. [风险与回退](#10-风险与回退)
11. [待决策事项](#11-待决策事项)

---

## 1. 背景与目标

### 1.1 背景

POD Sync 是一条「**从云盘 / WMS 拉取签收单 → 解析标识符 → 匹配 Odoo 出库单 → 把 POD 链接写回 Odoo**」的自动化流水线，外加一个面向业务人员的 Web 控制台。系统自上线以来稳定运行（生产进程曾连续 20 天未重启），432 个测试用例通过，但其代码结构是按「按功能堆叠」的方式演化的，已经出现明显的结构性债务（见第 2 章）。

### 1.2 重构的触发原因

不是「代码不好看」，而是四个具体的工程问题：

| 问题 | 具体表现 | 代价 |
|---|---|---|
| 改动半径失控 | 改一个推送字段要读 3141 行的 `odoo_push.py` | 新人上手成本高，review 时间长 |
| 重复实现 | 同一工具函数在 3~5 个模块各有一份 | 修 bug 要改多处，改漏就出线上问题 |
| 无稳定契约 | 数据源、解析、写入三者通过「共用同一个 config dict」隐式耦合 | 新增数据源 / 改规则时容易踩到无关模块 |
| 可测试性差 | 业务逻辑与 FastAPI 路由、文件路径、Odoo 连接混在一起 | 单元测试只能靠大量 monkeypatch |

### 1.3 重构目标（可验收）

| 编号 | 目标 | 验收方式 |
|---|---|---|
| G1 | 核心模块单文件 ≤ 400 行 | `wc -l` 检查 |
| G2 | 业务逻辑零 `webapp` 依赖 | 静态 import 检查 + CI 守卫 |
| G3 | 单一配置加载入口 | 全仓 `config.local.json` 文本引用点仅 1 处 |
| G4 | 消除重复工具函数 | 同名函数在跨模块出现次数 = 0（白名单除外） |
| G5 | 数据源可插拔 | 新增第 6 个数据源不改动核心代码（仅注册） |
| G6 | 业务逻辑纯函数化 | 解析 / 门禁 / 组装层单元测试无需任何 IO mock |
| G7 | 现有 432 个用例全绿，对外行为不变 | 回归测试 + 生产冒烟 |

### 1.4 非目标（明确不做）

- ❌ **不换技术栈**：继续用 FastAPI + Jinja2 + SQLite，不引入前端框架、消息队列、ORM、数据库迁移框架。
- ❌ **不改数据语义**：池表结构、manifest 格式、Odoo 写入目标保持不变。
- ❌ **不拆分服务**：仍是单体 + 进程内调度线程。拆微服务会引入分布式事务，收益远小于成本。
- ❌ **不在本期补登录**：按需求方说明另行规划。

---

## 2. 现状诊断

### 2.1 量化现状

Python 总计 **46,562 行**，全仓 58,301 行。关键模块：

| 文件 | 行数 | 顶层定义数 | 结论 |
|---|---|---|---|
| `webapp/odoo_push.py` | 3141 | 59 | 🔴 职责过载：连接 + 计划 + 门禁 + 执行 + 写回 + 审计 |
| `webapp/app.py` | 1942 | 26 | 🔴 路由 + 鉴权 + 业务组装 混在一起 |
| `webapp/emtc_reconcile.py` | 1729 | 74 | 🔴 对账 + 报表 + 文件操作 |
| `clients/cmc_onedrive/probe.py` | 1362 | 67 | 🟠 CLI + 配置 + 下载 + 分页 + manifest |
| `clients/westerman_api/pool.py` | 1107 | 11 | 🟠 池状态机（类为主，可接受） |
| `webapp/pipeline_runner.py` | 1059 | 11 | 🟠 编排逻辑内联 |
| `webapp/odoo_reconcile_cache.py` | 1032 | 36 | 🟠 缓存 + 连接 + 配置 |
| `phase1a/phase1a_pod/pipeline.py` | 992 | 25 | 🟠 解析 + 匹配 + payload 生成 |
| `webapp/odoo_pod_compare.py` | 911 | 31 | 🟠 对比 + 快照 + xlsx |

### 2.2 五个结构性问题（有代码证据）

#### 问题 1：`webapp/actions.py` 是**事实上的基础设施层**，但它的名字和行为完全不相符

**证据**：15 个模块 import 它，其中 13 个只是为了拿 `PROJECT_ROOT`、`resolve_project_path`、`resolve_storage_dir`：

```
app.py:15           burger_ingest.py:24    emtc_reconcile.py:13
file_odoo_push.py:8 jobs.py:15             odoo_missing_report.py:27
odoo_pod_compare.py:12  odoo_pull.py:16    odoo_push.py:28
odoo_push_pool.py:23    odoo_reconcile_cache.py:14  phase1a_runs.py:11
pipeline_runner.py:30   remote_counts.py:6  scheduler.py:266
```

而 `webapp/actions.py:8-9` 同时定义了：

```python
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SYNC_CONFIG_REL = "config.local.json"
```

**后果**：
- `odoo_push.py:28` 为了一个路径解析函数，把整个 `actions.py` 链式拖入——这直接构成了对 `webapp` 包的硬依赖，使「业务逻辑零 webapp 依赖」（G2）无法达成。
- `actions.py:70` 的 `resolve_storage_dir()` 会**读 config 文件**才能返回存储目录（`json.loads(resolved_config.read_text())`），把一个纯路径问题变成了 IO 问题。

> **这是重构最关键的一刀**：把「路径 / 配置 / 常量」从 `actions.py` 里剥离成独立的 `core` 层，`actions.py` 只保留真正的「页面动作」。完成后 `clients`、`phase1a`、`core` 三者都无需 import `webapp`。

#### 问题 2：配置加载有 **4 份实现**，且都没有集中入口

**证据**：

| 位置 | 实现 |
|---|---|
| `webapp/odoo_push.py:95` | `def load_config(config_path: str) -> dict` |
| `webapp/odoo_reconcile_cache.py:96` | `def load_config(config_path: str = "config.local.json") -> dict` |
| `webapp/odoo_pull.py:23` | `def load_config(config_path: str) -> dict` |
| `webapp/actions.py:75/376/518/569`、`scheduler.py:189`、`pipeline_runner.py:121/252`、`burger_ingest.py:486`、`jobs.py:451` | 直接 `json.loads(path.read_text())` 裸读 |

**后果**：
- 各模块对**缺失键的默认值**自行决定，导致同一个语义有多个默认数（典型：`odoo_push.py:192` 默认 30、`odoo_read_backends.py:27` 默认 60，而 `config.example.json` 写 90）。生产事故正是这里发生的。
- 无法在任何地方做「配置校验」，配错只能在运行时炸。

#### 问题 3：重复工具函数散布各处

`webapp` 内跨模块同名函数（真实扫描结果）：

| 函数 | 出现位置（模块数） |
|---|---|
| `_utc_now` | 5：odoo_missing_report / odoo_pod_compare / odoo_push_history / odoo_reconcile_cache / scheduler |
| `_parse_datetime` | 5：emtc_reconcile / odoo_missing_report / odoo_pod_compare / odoo_reconcile_cache / reporting |
| `_resolve_tracking_number` | 3：emtc_reconcile / odoo_missing_report / reporting |
| `_load_stock_tracking_pod_picking_ids` | 3：annual_pod_report / odoo_pod_compare / reporting |
| `_local_file_context` | 3：emtc_reconcile / odoo_pod_compare / phase1a_runs |
| `_float_percent` | 3：odoo_missing_report / odoo_pod_compare / reporting |
| `_canonicalize` | 2：emtc_reconcile / odoo_pod_compare |
| `_ensure_directory` | 2：odoo_missing_report / odoo_pod_compare |
| `_detail_sort_key` | 2：odoo_missing_report / odoo_pod_compare |
| `_summarize_push_result` | 2：burger_ingest / file_odoo_push |
| `load_config` | 3（见问题 2） |

`_parse_datetime` 有 5 份实现是**最高危**的：时间解析口径不一致会直接导致「是否已过期」「租约是否有效」的判断出错。

#### 问题 4：业务逻辑与 IO 强耦合

`webapp/odoo_push.py` 的 `load_config` 被 **4 处**调用（:1547 / :1729 / :2291 / :2649），意味着「推送一条记录」这个业务动作内部会**重复读盘 4 次配置**，并且每次都重新解析 JSON。这既低效，也让单元测试必须准备真实文件。

同理 `resolve_storage_dir()` 每次调用都读配置（`actions.py:70-80`），而它被 `emtc_reconcile`、`phase1a_runs`、`odoo_pod_compare` 多处调用。

#### 问题 5：分层方向是正确的，但被 `webapp` 内的环形依赖打穿了

**好的部分**（已确认无违规）：

```
clients/*        → 从不 import webapp ✅
phase1a/*        → 从不 import webapp ✅
```

**坏的部分**：`webapp` 内部是一个密集的网，而不是分层的塔：

```
odoo_push.py:29  → odoo_reconcile_cache
odoo_push.py:30  → odoo_push_pool
odoo_reconcile_cache.py:14 → actions
odoo_read_backends.py:8  → odoo_reconcile_cache      ← 缓存层反向依赖读后端
jobs.py:15       → actions
actions.py       → (无业务依赖，但承载基础设施)
reporting.py:8,9 → odoo_missing_report, odoo_pod_compare  ← 报表依赖报表
odoo_pod_compare.py:12-16 → actions, odoo_missing_report, phase1a_runs, pod_sources, xlsx_utils
```

`reporting.py` 依赖两个具体报表模块，说明「报表聚合」没有抽象，是硬编码的集合。

### 2.3 诊断结论

现状的核心问题**不是文件太长**，而是：

> **缺少一个「共享内核」（core）层**。因为缺少它，`actions.py` 被迫兼任基础设施，配置被各处各自读，工具函数被各处各自写，而所有业务模块为了拿路径和配置，不得不导入 `webapp`。

因此重构的主线是：**先抽 core，再拆 webapp，最后插件化数据源**——顺序不能变，因为后两步都依赖 core 提供契约。

---

## 3. 目标架构

### 3.1 分层总览

```text
┌──────────────────────────────────────────────────────────────┐
│  web (FastAPI)                                               │
│  routes/  templates/  static/  auth(占位)                    │
│  职责：HTTP 协议、模板渲染、表单校验、鉴权                      │
└───────────────────────────┬──────────────────────────────────┘
                            │ 只调用 application 用例
┌───────────────────────────▼──────────────────────────────────┐
│  application                                                  │
│  use_cases/   orchestration/   reports/                       │
│  职责：编排流程、事务边界、任务调度                              │
└───────────────────────────┬──────────────────────────────────┘
                            │ 只调用 domain 服务与 core 契约
┌───────────────────────────▼──────────────────────────────────┐
│  domain                                                       │
│  parsing/  matching/  gate/  push/  reconcile/                │
│  职责：纯业务规则，无 IO、无框架、无全局状态                      │
└───────────────────────────┬──────────────────────────────────┘
                            │ 依赖 core 的抽象（Protocol）
┌───────────────────────────▼──────────────────────────────────┐
│  core                                                         │
│  config/  paths/  time/  locks/  manifest/  errors/  types/   │
│  职责：共享内核，被所有层依赖，自身不依赖任何上层                │
└───────────────────────────▲──────────────────────────────────┘
                            │ 实现 core 的端口协议
┌──────────────────────────────────────────────────────────────┐
│  adapters                                                     │
│  sources/ (cmc, emtc, westerman, burger)   odoo/              │
│  storage/  pools/  indexes/                                   │
│  职责：与外部世界交互，实现「端口」定义                         │
└──────────────────────────────────────────────────────────────┘
```

### 3.2 依赖规则（可静态检查）

```text
web          → application, core
application  → domain, core, adapters（仅通过依赖注入）
domain       → core   （绝不 import adapters / web / application）
core         → 无（只用标准库）
adapters     → core   （绝不 import domain / web / application）
```

**四条铁律**：

1. `core/` 不 import 任何其他包。
2. `domain/` 不 import `adapters/`、`web/`、`application/`；只依赖 `core/` 的 `Protocol` 定义。
3. `adapters/` 不 import `domain/`（适配器只实现端口，不懂业务）。
4. `web/` 不直接调用 `adapters/`（必须经过 `application/`）。

> 这四条规则可用一行 `import-linter` 契约或 30 行自写 AST 脚本在 CI 中强制执行（见 [§9.3](#93-架构守卫)）。

### 3.3 目录结构（目标态）

```text
pod_sync/
├── core/                       # 共享内核（不依赖任何上层）
│   ├── config.py               #   唯一配置加载入口 + 校验 + 类型化访问
│   ├── paths.py                #   路径解析（纯函数，不读盘）
│   ├── timeutil.py             #   UTC 时间解析/格式化（唯一口径）
│   ├── locks.py                #   文件锁（从 sync_integrity 拆出）
│   ├── manifest.py             #   manifest 读写 + 校验
│   ├── errors.py               #   统一异常体系
│   ├── constants.py            #   状态枚举、来源注册表
│   └── ports.py                #   Protocol 定义（端口）
│
├── domain/                     # 纯业务逻辑
│   ├── parsing/
│   │   ├── tracking.py         #   运单号正则
│   │   ├── picking.py          #   出库单号正则
│   │   └── filename.py         #   文件名 → 标识符
│   ├── matching/
│   │   ├── resolver.py         #   匹配优先级（tracking → picking）
│   │   └── payload.py          #   回填 payload 组装
│   ├── gate/
│   │   └── westerman.py        #   Westerman 门禁规则
│   ├── push/
│   │   ├── planner.py          #   推送计划生成
│   │   ├── policy.py           #   去重、冲突、状态判定
│   │   └── executor.py         #   执行（依赖 ports.OdooWriter）
│   └── reconcile/
│       └── diff.py             #   对账差异计算
│
├── adapters/                   # 外部世界
│   ├── sources/
│   │   ├── base.py             #   SourceAdapter 基类 + 注册表
│   │   ├── cmc_onedrive.py
│   │   ├── emtc_gdrive.py
│   │   ├── westerman.py
│   │   └── burger.py
│   ├── odoo/
│   │   ├── xmlrpc_client.py
│   │   ├── writer.py           #   唯一写入实现
│   │   ├── reader.py           #   xmlrpc / querydeluxe 读后端
│   │   └── index.py            #   odoo_pod_index.json
│   ├── storage/
│   │   └── local_fs.py         #   文件落盘、浏览、签名 URL
│   └── pools/
│       ├── westerman_pool.py
│       └── push_pool.py
│
├── application/                # 用例与编排
│   ├── use_cases/
│   │   ├── sync_source.py
│   │   ├── run_phase1a.py
│   │   ├── push_to_odoo.py
│   │   └── build_report.py
│   ├── orchestration/
│   │   ├── pipeline.py         #   流水线步骤定义
│   │   └── scheduler.py
│   └── reports/
│       ├── missing_pod.py
│       ├── pod_odoo_compare.py
│       ├── emtc_reconcile.py
│       └── annual.py
│
├── web/                        # HTTP 层
│   ├── app.py                  #   组装与生命周期（目标 ≤ 200 行）
│   ├── routes/
│   │   ├── pages.py
│   │   ├── api.py
│   │   ├── storage.py
│   │   └── burger_webhook.py
│   ├── jobs.py                 #   后台任务（仅调度，不含业务）
│   ├── auth/                   #   占位（见 §5.4）
│   ├── templates/ static/
│   └── ...
│
├── ops/                        # CLI 工具（复用 core/domain/adapters）
├── tests/
│   ├── unit/                   #   domain/core，零 IO mock
│   ├── integration/            #   adapters，临时目录 + 假 HTTP
│   └── e2e/                    #   用例级，含 web 冒烟
├── storage/  runtime/  phase1a/out/   # 数据目录（保留现有布局）
└── start  config.example.json
```

> **关键约定**：`storage/`、`runtime/`、`phase1a/out/` 的磁盘布局**完全不变**。重构不迁移任何生产数据，因此可以随时回退。

### 3.4 与现状的对应关系（一图看懂）

| 现状 | 目标 | 动作 |
|---|---|---|
| `webapp/actions.py` 中的 `PROJECT_ROOT` / `resolve_*` | `core/paths.py` | 抽出 |
| 4 份 `load_config` + 各处裸读 | `core/config.py` | 合并 |
| 5 份 `_utc_now` / `_parse_datetime` | `core/timeutil.py` | 合并 |
| `clients/common/sync_integrity.py` 中的 `exclusive_file_lock` | `core/locks.py` | 抽出 |
| `clients/common/sync_integrity.py` 中的 manifest 部分 | `core/manifest.py` | 抽出 |
| `phase1a/phase1a_pod/parsing.py` | `domain/parsing/*` | 拆分 |
| `phase1a/phase1a_pod/westerman_gate.py` | `domain/gate/westerman.py` | 平移 |
| `webapp/odoo_push.py`（3141 行） | `domain/push/*` + `adapters/odoo/*` + `application/use_cases/push_to_odoo.py` | **主要战场** |
| `webapp/app.py`（1942 行） | `web/app.py` + `web/routes/*` | 拆分 |
| `webapp/pipeline_runner.py` | `application/orchestration/pipeline.py` | 重构 |
| `webapp/scheduler.py` | `application/orchestration/scheduler.py` | 平移 |
| `webapp/*_report.py`、`reporting.py` | `application/reports/*` | 归并 |
| `clients/*/probe.py` | `adapters/sources/*.py` | 适配到端口 |
| `webapp/actions.py`（真正剩下的） | `web/actions.py` | 只留页面动作 |

---

## 4. 领域模型

### 4.1 核心概念

| 概念 | 定义 | 关键约束 |
|---|---|---|
| **Source（来源）** | 一个提供 POD 的系统，如 CMC / EMTC / Westerman / Burger | 有唯一 `source_id`，可启停 |
| **RemoteFile** | 远端文件元数据 | 必带 `source_id`、`source_file_id`、`size`、`modified_at` |
| **LocalFile** | 已落盘的文件 | 必带 `sha256`、`manifest_ref` |
| **Identifier（标识符）** | 从文件名解析出的 `tracking_number` 或 `picking_name` | 二者至少其一 |
| **Candidate（候选）** | 「这个标识符应该指向这个 LocalFile」的待办断言 | 有 `fingerprint` 用于去重 |
| **Match（匹配结果）** | 候选 + Odoo 侧命中记录 | 有 `match_kind`：`tracking` / `picking` / `cross_carrier` |
| **PushPlan（推送计划）** | 一批 Match + 执行策略 | 可重入、幂等 |
| **PullState / PushState** | 池状态机 | 见 §6.2 |

### 4.2 聚合边界

```text
Source ──1:N── RemoteFile ──(下载)──> LocalFile ──(解析)──> Identifier
                                                                │
                                                          (匹配)
                                                                ▼
                                                             Match ──(门禁)──> Candidate
                                                                │
                                                          (计划/执行)
                                                                ▼
                                                        PushResult ──> Pool 状态
```

**聚合根**：`Match`。所有状态变更都以 Match 为单位，池表的一行对应一个 Match 的持久化视图。

### 4.3 统一状态机

已确认的**两条独立状态轴**（POD 拉取、推送）保持分离，不合并：

```text
pull_state:  pending → checking → waiting_pod → downloaded → completed
                       └→ retry → failed / expired

push_state:  not_ready → pending → pushed / needs_review → completed
                              └→ failed
```

**设计要点**：`checking` 必须表达为「已租出、结果未知」，由租约过期驱动回查，**不可**在超时后直接判失败。这是现有系统的正确设计，重构必须原样保留（有回归测试保护）。

### 4.4 推送结果的领域终态

`PushResult.status` 收敛为明确枚举，由 `domain/push/policy.py` 判定：

| 终态 | 语义 | 计入成功 |
|---|---|---|
| `PUSHED_EXISTING` | 写入已有 tracking | ✅ |
| `PUSHED_CREATED` | 新建 tracking 后写入 | ✅ |
| `SKIPPED_IDENTICAL` | 已一致 | ✅ |
| `PENDING_RETRY` | 前置未满足 | — |
| `SUPERSEDED` | 被更新候选取代 | — |
| `SOURCE_DISABLED` | 源未启用 | — |
| `CONFLICT_MANUAL` | 多源冲突需人工 | — |
| `BLOCKED` / `FAILED` / `NOT_APPLICABLE` | 失败/不适用 | — |

> 现状这些是**字符串散落**在 `odoo_push.py` 各处（含 `POD_INDEX_SUCCESS_STATUSES` 字面量集合，:50）。目标是用 `StrEnum` 收口，同时保留 `.value` 与旧字符串完全一致，保证存量数据可读。

---

## 5. 分层与契约设计

### 5.1 core 层

#### 5.1.1 `core/config.py` —— 唯一配置入口

```python
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

@dataclass(frozen=True)
class OdooConfig:
    url: str
    db: str
    uid: int
    api_key: str
    push_model: str = "stock.picking"
    timeout_seconds: int = 30

@dataclass(frozen=True)
class WestermanConfig:
    enabled: bool
    api_mode: str
    pool_path: Path
    pool_batch_limit: int
    lease_seconds: int
    timeout_seconds: int
    # ...

@dataclass(frozen=True)
class AppConfig:
    root: Path
    storage_dir: Path
    odoo: OdooConfig
    westerman: WestermanConfig
    # ...

class ConfigLoader(Protocol):
    def load(self, path: str | Path | None = None) -> AppConfig: ...
```

**三条硬要求**：

1. **只此一处**读取 `config.local.json`。其他任何模块都接收 `AppConfig`。
2. **加载即校验**：缺必填项直接抛 `ConfigError` 并指明键路径，而不是在业务逻辑深处 `KeyError`。
3. **默认值集中定义**：`timeout_seconds` 这类默认值只有一处，杜绝「30 / 60 / 90 三个数并存」。

> 这是 G3 与「超时配置坑」的根治方案。

#### 5.1.2 `core/paths.py` —— 纯路径函数

```python
def resolve_project_path(root: Path, raw: str | None, default_rel: str) -> Path
def resolve_storage_dir(root: Path, base_dir: str | None) -> Path
```

**与现状的区别**：函数**接收 `root` 与 `base_dir` 参数，不自己去读配置**。这样 `domain` 与 `adapters` 都能用，也无需 import `webapp`。

#### 5.1.3 `core/timeutil.py` —— 单一时间口径

```python
def utc_now() -> datetime
def parse_iso(s: str) -> datetime      # 统一接受 Z / +00:00 / 无时区
def to_iso(dt: datetime) -> str        # 恒输出 ...Z
```

替代现有的 5 份 `_utc_now` 和 5 份 `_parse_datetime`。

#### 5.1.4 `core/ports.py` —— 端口协议

```python
class OdooWriter(Protocol):
    def write_pod(self, ref: PodRef, url: str) -> WriteOutcome: ...
    def create_tracking(self, ref: PodRef, url: str) -> WriteOutcome: ...

class OdooReader(Protocol):
    def find_by_tracking(self, tn: str) -> list[OdooRecord]: ...
    def find_by_picking(self, name: str) -> list[OdooRecord]: ...

class SourceAdapter(Protocol):
    source_id: str
    def list_files(self, since: datetime | None) -> Iterable[RemoteFile]: ...
    def download(self, f: RemoteFile, dest: Path) -> DownloadResult: ...

class PodPool(Protocol):
    def lease(self, keys: list[str], owner: str, ttl_s: int) -> list[PoolRow]: ...
    def mark(self, key: str, state: str, **fields) -> None: ...
```

> `domain/` 只 import 这些 Protocol，不 import 任何具体实现——这就是「业务逻辑可纯函数测试」的支点（G6）。

### 5.2 domain 层

**铁律：`domain/` 内不得出现 `open()`、`Path.read_text`、`requests`、`xmlrpc`、`sqlite3`、`fastapi`。**

#### 5.2.1 正则注册表（解决 `parsing.py` 硬编码）

现状 `phase1a/phase1a_pod/parsing.py` 用两个模块级元组分别装 tracking 正则（:39）与 picking 正则（:56），顺序即优先级。目标改成**数据驱动**：

```python
@dataclass(frozen=True)
class Pattern:
    name: str
    regex: re.Pattern[str]
    kind: Literal["tracking", "picking"]
    priority: int

TRACKING_PATTERNS: tuple[Pattern, ...] = (
    Pattern("whout",     compile_tracking(r"WHOUT\d{4,}[A-Z]?"), "tracking", 10),
    Pattern("wcb2b_out", compile_tracking(r"WCB2BOUT\d{4,}[A-Z]?"), "tracking", 20),
    # ...
)

def extract_identifiers(filename: str) -> list[Identifier]: ...
```

- 边界断言 `(?<![A-Z0-9])` / `(?![A-Z0-9])` 由 `compile_tracking()` 统一加，**禁止**手写时漏掉。
- 新增规则 = 加一行 `Pattern`，不碰逻辑代码。

#### 5.2.2 推送执行器

```python
def execute_plan(
    plan: PushPlan,
    writer: OdooWriter,
    pool: PodPool,
    clock: Clock,
) -> Iterator[PushResult]:
    ...
```

`domain/push/executor.py` 只描述「**应该做什么**」，`adapters/odoo/writer.py` 负责「**怎么调用 XML-RPC**」。这样 `executor` 用假 writer 即可测完所有分支，无需网络与文件。

#### 5.2.3 门禁规则

`evaluate_westerman_pool_gate()` 现有签名保留，但入参改为 `(Match, GatePolicy)` 纯数据结构，时间从 `clock` 注入而非 `datetime.now()`。

### 5.3 application 层

#### 5.3.1 流水线声明式化

现状 `webapp/pipeline_runner.py` 把步骤写死在 1059 行里。目标：

```python
@dataclass(frozen=True)
class Step:
    name: str
    fn: Callable[["Context"], StepResult]
    soft_fail: bool = False
    attention: bool = False
    requires: tuple[str, ...] = ()

PIPELINE: tuple[Step, ...] = (
    Step("westerman_sync",      sync_westerman, requires=()),
    Step("westerman_pool_gate", gate_westerman, requires=("westerman_sync",)),
    Step("cmc_sync",            sync_cmc),
    Step("emtc_sync",           sync_emtc),
    Step("phase1a",             run_phase1a,   requires=("cmc_sync", "emtc_sync")),
    Step("phase1a_payload",     build_payload, requires=("phase1a",)),
    Step("odoo_push_payload",   build_push_payload, requires=("phase1a",)),
    Step("odoo_push",           push_odoo,     requires=("phase1a_payload",)),
    Step("odoo_missing",        build_missing, attention=True),
)
```

好处：步骤顺序、依赖、降级策略成为**可读数据**；新增步骤不改编排器；`requires` 可用于并行与断点续跑。

> 现有 `soft_failed_steps` / `business_attention_steps` 两个降级标记语义保留。

#### 5.3.2 报表统一接口

现状 `reporting.py` 硬编码依赖 `odoo_missing_report` 和 `odoo_pod_compare`。目标：

```python
class Report(Protocol):
    report_id: str
    def build(self, ctx: "Context", params: ReportParams) -> ReportData: ...
```

报表自注册，`application/reports/__init__.py` 汇总成列表，`reporting` 只遍历。

### 5.4 鉴权层占位

按需求方说明，登录逻辑后续补充。本架构**预留但不实现**，只保证三件事：

1. `web/auth/` 包存在，内含 `interface.py` 定义：

```python
class Authenticator(Protocol):
    def identify(self, request: Request) -> Principal | None: ...
class Authorizer(Protocol):
    def can(self, principal: Principal, action: Action) -> bool: ...
```

2. `web/app.py` 只挂一个 `AuthMiddleware` 占位，默认策略为 `AllowAllAuthenticator`——**行为与今天完全一致**，重构不引入任何鉴权回归。
3. `Action` 枚举预留：`VIEW_PAGES`、`RUN_SYNC`、`RUN_PUSH`、`UPLOAD_POD`、`DELETE_RUN`、`VIEW_STORAGE`。

> 这样后续补登录时，代码只改 `web/auth/` 的实现与装配，**不触碰任何 domain / application 代码**。

### 5.5 数据源插件化

```python
# adapters/sources/base.py
class BaseSourceAdapter:
    source_id: str
    def __init__(self, cfg: AppConfig, http: HttpClient): ...

REGISTRY: dict[str, type[BaseSourceAdapter]] = {}
def register(cls): REGISTRY[cls.source_id] = cls; return cls

# adapters/sources/cmc_onedrive.py
@register
class CmcOneDriveSource(BaseSourceAdapter):
    source_id = "cmc_onedrive"
```

新增数据源 = 新建一个文件 + 加 `@register` + 在 `config.example.json` 加段。核心流水线**零改动**（G5）。

---

## 6. 数据与状态设计

### 6.1 存储不变性承诺

| 数据 | 位置 | 重构期是否变更 |
|---|---|---|
| POD 原文件 | `storage/pod/<来源>/...` | ❌ 不变 |
| 完整性清单 | `storage/pod/_integrity/<来源>/*.jsonl` | ❌ 格式不变 |
| Phase1A 产出 | `phase1a/out/<批次>/` | ❌ 不变 |
| Westerman 池 | `runtime/westerman/pod_pull_pool.sqlite3` | ❌ 表结构不变 |
| 推送池 | `runtime/odoo_push/push_pool.sqlite3` | ❌ 表结构不变 |
| 索引与快照 | `runtime/odoo_push/odoo_pod_index.json` 等 | ❌ 不变 |

> **这是能安全回退的根本原因**：新旧代码读写同一批文件，回退只需切回旧进程。

### 6.2 状态机（保持不变，仅收口枚举）

见 [§4.3](#43-统一状态机)。重构只做两件事：

1. 状态字面量 → `StrEnum`，`.value` 与现有字符串逐字一致。
2. 所有状态流转收敛到 `adapters/pools/*.py`，业务层不得直接 `UPDATE ... SET state`。

### 6.3 并发与锁

现状有三把锁，语义要保持：

| 锁 | 现有实现 | 目标位置 |
|---|---|---|
| Odoo 变更全局锁 | `ODOO_MUTATION_LOCK_PATH` + `exclusive_file_lock`（`sync_integrity.py`） | `core/locks.py` |
| 调度器内存锁 | `scheduler.tick()` 全程持 `self._lock` | `application/orchestration/scheduler.py` |
| 池租约 | `lease_owner` / `lease_until` | `adapters/pools/*.py` |

**要求**：`core/locks.py` 只提供 `exclusive_file_lock(path, timeout)` 一个原语，不掺业务。锁的**获取点**必须在 `application` 层显式可见，不能在 domain 内部隐式加锁。

### 6.4 幂等性契约

所有写操作必须满足：

| 操作 | 幂等键 | 重复执行结果 |
|---|---|---|
| 下载 | `source_file_id` | 追加一条 manifest，文件内容 sha256 相同 |
| 入池 | `shipment_reference` / `candidate_key` | 更新而非新增 |
| 推送 | `candidate_key + fingerprint` | 返回 `SKIPPED_IDENTICAL` |
| 报表快照 | `report_id + date` | 覆盖 |

> 重构中任何新增写路径都必须在 PR 里声明幂等键，缺一不予合并。

---

## 7. 模块拆分映射（现状 → 目标）

### 7.1 `webapp/odoo_push.py`（3141 行）拆分方案 ⭐

这是重构的核心。按**现有函数的行号区间**给出归属：

| 现状内容（行号） | 目标模块 | 说明 |
|---|---|---|
| `TimeoutTransport` / `TimeoutSafeTransport`（:54-92） | `adapters/odoo/xmlrpc_client.py` | 纯传输 |
| `load_config`（:95-97） | ❌ 删除 → `core/config.py` | 消灭第 1 份实现 |
| `get_odoo_cfg`（:100-101） | ❌ 删除 → `AppConfig.odoo` | 类型化 |
| `get_local_file_url`（:104-） | `adapters/storage/local_fs.py` | URL 生成属存储适配器 |
| `resolve_push_file_url`（:169） | `domain/push/policy.py` | 规则判定（拒绝源 URL） |
| `connect_odoo`（:188） | `adapters/odoo/xmlrpc_client.py` | 连接 |
| `_filter_westerman_items_by_pool`（:498） | `domain/gate/westerman.py` | 门禁 |
| `_coalesce_push_items`（:826） | `domain/push/planner.py` | 合并去重 |
| `_evaluate_push_pool_candidate`（:1142） | `domain/push/policy.py` | 候选判定 |
| `_refresh_incremental_push_plan`（:1308） | `application/use_cases/push_to_odoo.py` | 编排 |
| `search_picking`（:1606） | `adapters/odoo/reader.py` | 查询 |
| `search_stock_tracking_by_picking_id`（:1654） | `adapters/odoo/reader.py` | 查询 |
| `write_tracking_pod`（:1684） | `adapters/odoo/writer.py` | **唯一写入口之一** |
| `create_stock_tracking`（:1699） | `adapters/odoo/writer.py` | **唯一写入口之一** |
| `_push_payload_unlocked`（:1717） | `domain/push/executor.py` | 核心流程 |
| `push_payload`（:2222） | `application/use_cases/push_to_odoo.py` | 加锁包装 |
| `push_single_item`（:2256） | `domain/push/executor.py` | 单条执行 |
| `preflight_payload`（:3008） | `application/use_cases/push_to_odoo.py` | 预检用例 |
| `POD_INDEX_SUCCESS_STATUSES`（:50） | `core/constants.py` | 常量收口 |

**拆分后的预期规模**：`adapters/odoo/` 约 700 行，`domain/push/` 约 800 行，`application/use_cases/push_to_odoo.py` 约 300 行。合计仍约 1800 行，但**每一块都可独立测试**。

> ⚠️ 拆分时**不能顺手改逻辑**。第一版要求「逐函数搬运 + 改 import」，行为零变化；优化留到 G1 达成之后。

### 7.2 `webapp/app.py`（1942 行）拆分方案

| 现状内容 | 目标 |
|---|---|
| 模块级常量、会话编解码（:116-186） | `web/auth/session.py`（占位保留） |
| `auth_middleware`（:528-） | `web/auth/middleware.py`（默认 AllowAll） |
| 页面路由 | `web/routes/pages.py` |
| `/storage/files/*` | `web/routes/storage.py` |
| `/api/burger/pod` | `web/routes/burger_webhook.py` |
| 其余 JSON API | `web/routes/api.py` |
| 应用装配 / 生命周期 | `web/app.py`（目标 ≤ 200 行） |

### 7.3 `webapp/actions.py`（594 行）拆分方案

| 现状内容 | 目标 |
|---|---|
| `PROJECT_ROOT`（:8）、`DEFAULT_*_REL`（:9-10） | `core/paths.py` / `core/constants.py` |
| `UI_DEFAULTS`、`*_OPTIONS`（:12-53） | `web/ui_options.py` |
| `resolve_project_path`（:56）/ `resolve_optional_project_path`（:64）/ `resolve_storage_dir`（:70） | `core/paths.py`（改为纯函数，不读盘） |
| 其余页面动作（:81-594） | `web/actions.py`（保留，目标 ≤ 300 行） |

> 完成后 `actions.py` 不再被任何非 `web` 模块依赖，问题 1 解决。

### 7.4 其他模块

| 现状 | 目标 | 备注 |
|---|---|---|
| `webapp/pipeline_runner.py`（1059） | `application/orchestration/pipeline.py` + `application/use_cases/*` | 声明式（§5.3.1） |
| `webapp/scheduler.py`（409） | `application/orchestration/scheduler.py` | 日志改 `RotatingFileHandler` |
| `webapp/emtc_reconcile.py`（1729） | `application/reports/emtc_reconcile.py` + `adapters/storage/` | 拆掉内联文件操作 |
| `webapp/odoo_reconcile_cache.py`（1032） | `adapters/odoo/reconcile_cache.py` | 消除反向依赖 |
| `webapp/odoo_pod_compare.py`（911） | `application/reports/pod_odoo_compare.py` | — |
| `webapp/reporting.py`（646） | `application/reports/__init__.py` | 改为 Report 注册表 |
| `clients/cmc_onedrive/probe.py`（1362） | `adapters/sources/cmc_onedrive.py` + CLI 入口 | 实现 `SourceAdapter` |
| `clients/westerman_api/pool.py`（1107） | `adapters/pools/westerman_pool.py` | 实现 `PodPool` |
| `phase1a/phase1a_pod/parsing.py` | `domain/parsing/*` | 正则注册表化 |
| `phase1a/phase1a_pod/pipeline.py`（992） | `domain/matching/*` + `application/use_cases/run_phase1a.py` | — |
| `clients/common/sync_integrity.py` | `core/manifest.py` + `core/locks.py` | 拆分 |

---

## 8. 迁移路线

### 8.1 总体策略：**绞杀者模式（Strangler Fig）**

不推倒重来，而是**逐步长出新结构、旧代码逐步变薄**，每个阶段都可独立上线、独立回退。

```text
阶段0 基线 → 阶段1 core → 阶段2 domain → 阶段3 adapters
                                              → 阶段4 application
                                                              → 阶段5 web
```

### 8.2 阶段划分

| 阶段 | 内容 | 产出 | 验收 | 预计工作量 |
|---|---|---|---|---|
| **P0** | 建立基线：补 import-linter 规则（仅报告不阻断）、固化冒烟脚本、记录 `/report` 耗时基线 | CI 报告 | 无行为变化 | 1 天 |
| **P1** | **抽 `core/`**：config / paths / timeutil / locks / manifest / constants / errors | 新包 + 旧调用点改为转发 | 432 用例绿，`load_config` 只剩 1 份 | 3~5 天 |
| **P2** | **抽 `domain/`**：parsing → matching → gate → push policy → executor | 纯业务包 | domain 单测无需 IO mock | 5~8 天 |
| **P3** | **抽 `adapters/`**：odoo writer/reader、sources、pools、storage | 外部世界隔离 | 所有接口经 Protocol | 5~8 天 |
| **P4** | **抽 `application/`**：pipeline 声明式、use_cases、reports 注册表 | 编排层 | 流水线可配、报表可插 | 4~6 天 |
| **P5** | **拆 `web/`**：routes 分离、app.py 瘦身、auth 占位 | 轻 web 层 | `app.py` ≤ 200 行 | 3~4 天 |
| **P6** | **收尾**：删旧文件、清重复函数、补架构守卫（阻断模式）、更新文档 | 清爽仓库 | G1~G7 全部达成 | 2~3 天 |

合计约 **23~35 人天**，建议按阶段各开 Issue，逐个 PR 合并。

### 8.3 关键顺序约束

```text
P1（core）必须是第一步
  └─ 因为 P2/P3 的 domain/adapters 都需要 core 的 config 与 Protocol
     └─ P2（domain）必须早于 P3（adapters）
        └─ 因为 adapters 要实现的 Protocol 由 domain 的使用方定义
P4 依赖 P2+P3，P5 依赖 P4。
```

**绝不允许并行跳阶段**：缺少 core 就直接拆 `odoo_push.py`，会立刻陷入「拆出来的模块还是得 import webapp」的死局。

### 8.4 每阶段的上线方式

每个阶段结束时：

1. 全量测试绿（本地 SQLite ≥ 3.35；服务器 3.26 下允许 `test_westerman_pool.py:60` 为已知 error）。
2. 生产部署走「低峰期重启」，见 `docs/DEV_GUIDE_v2.md` §8.2。
3. 冒烟：`/`、`/phase1a`、`/jobs`、`/files`、`/sync` 全 200，`/report` 不劣于 14.2 秒基线。
4. 观察 24 小时：调度器正常轮转、池状态无异常堆积、无重复推送。
5. 观察期结束后才允许开始下一阶段。

### 8.5 并行策略

若有多人参与：

- **同一阶段内可并行**：如 P2 中 parsing / gate / push policy 三个子包由不同人负责，互不冲突。
- **跨阶段不并行**：后来者必须等前一阶段的接口冻结。
- **`adapters/odoo/writer.py` 的接口**必须在 P2 期间就冻结（因为 domain 要依赖它），P3 只是实现。

---

## 9. 质量保障

### 9.1 测试金字塔（目标）

| 层 | 现有 | 目标 | 说明 |
|---|---|---|---|
| unit（domain/core） | 少 | **≥ 60%** | 纯函数，无 IO mock |
| integration（adapters） | 中 | **≥ 30%** | 临时目录 + 假 HTTP 服务 |
| e2e（application/web） | 多 | ≤ 10% | 冒烟为主 |

现状的 432 个用例主要集中在 e2e/integration 层（`test_webapp_odoo_push.py` 3707 行），重构中**这些用例必须保持门禁作用**——它们是「行为不变」的唯一证明。

### 9.2 重构期的测试纪律

1. **先加测试，再动代码**：拆 `odoo_push.py` 前，确保每个待拆函数的成功/失败分支都有用例。
2. **禁止为了让测试通过而改测试**：若确因签名变化需要调整，在 PR 中标注 `test-change` 并说明理由。
3. **黄金样本**：用一份真实的 `odoo_backfill_payload.json` + 假 Odoo 服务，跑「推送 → 结果」的端到端断言，作为行为基准。

### 9.3 架构守卫

在 CI 中加一个约 30 行的 AST 检查脚本 `ops/check_architecture.py`：

```python
RULES = [
    ("core",      ()),                       # core 不 import 任何包内模块
    ("domain",    ("adapters", "web", "application")),
    ("adapters",  ("domain", "web", "application")),
    ("web",       ("adapters",)),            # web 不直连 adapters
]
```

P0 阶段以 **warning** 运行（收集现状违规数），P6 阶段切换为 **error**（阻断合并）。

### 9.4 观测性

重构不应牺牲可观测性，反而应改善：

| 指标 | 现状 | 目标 |
|---|---|---|
| 调度轮次耗时 | 日志 | 结构化日志 + 每步耗时 |
| 推送成功率 | 池表查询 | 按 status 汇总指标 |
| `/report` 耗时 | 无 | 加计时埋点（同时解决性能问题定位） |
| 锁等待 | 无 | `exclusive_file_lock` 记录等待时长 |

### 9.5 Definition of Done（每个 PR）

- [ ] 只做一件事，diff 可控
- [ ] 架构守卫无新增违规
- [ ] 相关测试补全并通过
- [ ] 若涉及行为变化，在 PR 描述中显式声明并有回归用例
- [ ] 更新 `docs/DEV_GUIDE_v2.md` 中受影响的行号/路径

---

## 10. 风险与回退

### 10.1 风险清单

| 风险 | 概率 | 影响 | 缓解 |
|---|---|---|---|
| 拆分时悄悄改变行为 | 中 | 高（POD 丢失/重复推送） | 逐函数搬运不改逻辑；黄金样本端到端断言 |
| 阶段间长期停在半重构态 | 中 | 中（两套结构并存，认知负担） | 每阶段必须有明确退出条件；不允许「结构性半成品」跨阶段留存 |
| 生产环境 SQLite 版本差异 | 低 | 低 | 已知：3.26 不支持 `DROP COLUMN`，重构不涉及 schema 变更 |
| `/report` 14 秒拖累测试 | 中 | 低 | 重构不改报表逻辑；单独 Issue 处理 |
| 磁盘 74 天写满打断重构 | 低 | 高 | 先行处理 retention（独立于本重构的 P1 运维项） |
| 单人负责导致知识不分散 | 高 | 中 | 每阶段 PR 至少一人 review，文档随阶段更新 |

### 10.2 回退策略

**逐阶段可回退**，因为：

1. 数据布局完全不变（§6.1）——回退不需数据迁移。
2. 每个阶段结束都部署一次并观察——回退到上一个 commit 即可。
3. 旧模块在新模块稳定前**不删除**（而是改为转发调用），P6 才统一删除。

```text
P1 期间：core/config.py 存在，odoo_push.load_config 改为 return load_app_config(...)
         → 回退只需还原这 1 个函数
P2 期间：domain/push/ 存在，odoo_push 内部调用转发
         → 回退只需还原转发层
```

### 10.3 不可回退点

只有 **P6（删除旧文件）** 是单向的。执行前必须满足：

- [ ] 所有阶段已完成并在生产稳定运行 ≥ 2 周
- [ ] 全量测试绿
- [ ] 架构守卫 error 模式通过
- [ ] 主干打 tag 备份

---

## 11. 待决策事项

以下问题需要在开工前由需求方确认，会直接影响架构：

| # | 问题 | 影响 | 建议 |
|---|---|---|---|
| D1 | **`/report` 14.2 秒要不要在重构中一并解决？** | 若一并做，需在 application 层引入缓存契约；若不做，重构后仍需单独 Issue | 建议**单独处理**，重构不混入性能优化 |
| D2 | **`phase1a/out` 的 retention 策略** | 影响 `application/use_cases` 是否要引入「生命周期管理」概念 | 建议**单独处理**，用 `ops/prune_runs.py` + cron |
| D3 | **登录与鉴权的具体方案**（单点？密码？角色？） | 本文只做了 Protocol 占位（§5.4）；若已知要 RBAC，`Action` 枚举可提前细化 | 需需求方明确后再细化 |
| D4 | **是否允许引入 `import-linter` 等开发依赖** | 影响 §9.3 的实现方式 | 若不允许，用自写 AST 脚本（约 30 行） |
| D5 | **重构是否包含 Odoo 读后端统一**（xmlrpc / QueryDeluxe 双路径） | 现状 `odoo_read_backends.py:27` 另有一套默认值 | 建议包含，纳入 P3 |
| D6 | **人力与节奏**：单人串行还是多人并行 | 决定 §8.5 是否启用 | 建议 2 人：一人 core+domain，一人 adapters+application |
| D7 | **生产 SQLite 是否升级**（3.26 → ≥3.35） | 升级后 `test_westerman_pool.py:60` 可全绿，且解锁更多 schema 能力 | 建议列为本重构的独立运维项 |

---

## 附录 A：重构前后对比速查

| 维度 | 现状 | 目标 |
|---|---|---|
| 最大文件 | `odoo_push.py` 3141 行 | 任一核心文件 ≤ 400 行 |
| 配置加载实现 | 4 份 + 11 处裸读 | 1 份（`core/config.py`） |
| `_utc_now` / `_parse_datetime` | 各 5 份 | 各 1 份（`core/timeutil.py`） |
| 依赖 `webapp` 的非 web 模块 | `clients`/`phase1a` = 0；`webapp` 内部环形 | 全仓分层单向 |
| 新增数据源 | 改 4~6 处 | 新增 1 文件 + 注册 |
| 新增流水线步骤 | 改 1059 行编排器 | 加 1 行 `Step(...)` |
| domain 层单测 | 需 IO mock | 无需 mock |
| 鉴权 | 无（配置开关控制） | `web/auth/` Protocol 占位，后续可插 |

## 附录 B：目标包依赖矩阵

| ↓ 依赖 → | core | domain | adapters | application | web |
|---|---|---|---|---|---|
| **core** | — | | | | |
| **domain** | ✅ | — | | | |
| **adapters** | ✅ | | — | | |
| **application** | ✅ | ✅ | ✅ | — | |
| **web** | ✅ | | | ✅ | — |

✅ = 允许；空白 = 禁止（CI 守卫）。

---

*本文基线 `origin/main@ab0ff2a`。重构开工前请先完成 [§11](#11-待决策事项) 的 D1–D7 决策，并以本文为基础拆分为各阶段 Issue。*
