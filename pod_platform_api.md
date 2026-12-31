# POD 平台调用 Odoo（EU）

POD 平台读 Odoo、把文件地址写回 Odoo，都走 HTTP。不要再调用 `/xmlrpc/2/object`，也不要调用已删除的 `/api/querydeluxe/64/data` 和 `/api/querydeluxe/65/data`。

Burger 方向相反：Odoo 把 PDF 推到 POD 平台的 `POST /api/burger/pod`。那条不在本文范围内。

承运商对应关系：

| 来源 | 写入时怎么标明 | `delivery.carrier.delivery_type` |
|---|---|---|
| CMC | `"delivery_type": "cmc"` | `cmc` |
| EMTC | `"delivery_type": "spare"` | `spare` |
| Westerman | `"delivery_type": "westman"` | `westman` |
| Burger | `"allow_create": true`，不要传 `delivery_type` | 不按承运商过滤 |

`pod_link` 写 POD 平台自己的文件地址，不写 OneDrive 或 Google Drive 的原链接。

两套凭据不要混用：

| 用途 | 凭据 | 请求头 |
|---|---|---|
| 连通检查 `GET /api/pod/health`、回写 `POST /api/pod/trackings` | Odoo 系统参数 `pod.api_token` | `X-Pod-Token` |
| 只读查询 `POST /api/querydeluxe/query` | QueryDeluxe 应用的 App Key 和 App Secret | `X-App-Key`、`X-Timestamp`、`X-Signature` |

回写不使用 App Secret。`pod.api_token` 还没配好时，连通检查和回写都会 401，平台应等 token 到了再做这两件事。

---

## 1. 回写 `stock.tracking`

```
POST {BASE_URL}/api/pod/trackings
Content-Type: application/json
X-Pod-Token: <系统参数 pod.api_token>
X-Pod-Client: pod-platform
```

`X-Pod-Token` 与系统参数 `pod.api_token` 逐字相同。这不是 QueryDeluxe 的 App Secret。请求头没带 `X-Pod-Token`、Odoo 侧 token 还是空的、或两边不相等，都返回 HTTP 401，正文 `error` 为 `unauthorized`。

连通检查用同一把 token：

```
GET {BASE_URL}/api/pod/health
X-Pod-Token: <系统参数 pod.api_token>
```

不带 `X-Pod-Token` 时返回 401，`error` 为 `unauthorized`。带对了才返回 HTTP 200，正文 `status` 为 `ok`。token 没到之前不要把健康检查或回写当成已接通。

### 1.1 请求字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `pod_link` | string | 必填。本系统文件地址 |
| `pod_time` | string | 文件时间，UTC，`YYYY-MM-DD HH:MM:SS`。不传则用当前 UTC。`2026-12-16T08:00:00Z` 也可以 |
| `tracking_number` | string | 有运单号就传。新建时只有非空才会写入 |
| `picking_name` | string | 出库单号。`picking` 同义。有运单号时这条只在运单匹配失败后才用到，而且运单路径找的是 `carrier_tracking_ref`，不是出库单号 |
| `delivery_type` | string | `cmc`、`spare`、`westman` 之一 |
| `allow_create` | boolean | Burger 固定传 JSON 布尔 `true`。字符串 `"true"` 不算 |

CMC、EMTC、Westerman 必须传 `delivery_type`，不能同时传 `allow_create: true`。Burger 必须传 `allow_create: true`，不能传 `delivery_type`。两边都要有 `pod_link`，以及 `tracking_number` 或 `picking_name` 至少一个。

出库单号两种写法都会试，例如 `WCB2BOUT22114` 和 `WCB2B/OUT/22114`。同样支持 `WCB2C/OUT`、`WDB2B/OUT`、`WBB2B/OUT`、`WBB2C/OUT`、`WBB2B/RET`、`WCB2B/RET`、`WRB2B/RET`、`Other/`、`WH/OUT`。

### 1.2 匹配顺序

1. 有运单号：按 `stock.tracking.tracking_number` 精确匹配。CMC / EMTC / Westerman 再要求 `picking_id.carrier_id.delivery_type` 等于上面的值。Burger 不过滤承运商。
2. 命中多条：不自动选，HTTP 409，`result` 为 `ambiguous`。
3. 命中一条，且 `pod_link` 相同、`pod_time` 已有、`pod_state` 为 `pod`、`api_state` 为 `completed`：不写库，HTTP 200，`result` 为 `unchanged`。
4. 命中一条但不满足上一条：覆盖 `pod_link`、`pod_state=pod`、`api_state=completed`、`pod_time`。原运单号非空时不改运单号。
5. 运单号没有命中跟踪记录：用该运单号精确匹配 `stock.picking.carrier_tracking_ref`。CMC / EMTC / Westerman 同样带承运商条件。
6. 没有运单号：按出库单号的两种写法匹配 `stock.picking.name`，承运商条件同上。
7. 出库单多于一张，或这张出库单下跟踪记录多于一条：不自动选，HTTP 409，`result` 为 `ambiguous`。
8. 出库单下恰好一条跟踪记录：覆盖这一条。
9. 出库单下没有跟踪记录：只有 Burger 新建。新建写入 `picking_id`；请求里有运单号才写 `tracking_number`，否则留空。CMC、EMTC、Westerman 返回 HTTP 409，`result` 为 `create_not_allowed`。
10. 出库单也找不到：HTTP 404，`result` 为 `not_found`。

接口不直接改 `stock.picking.x_studio_pod_link`。一张出库单下每一条 `stock.tracking` 都有 `pod_link` 和 `pod_time` 时，Odoo 才把最新的 POD 汇总回这张出库单，并把 `wms_status` 设为 `pod`。还有一条跟踪没有 POD 时，出库单上的旧链接保持不动。

### 1.3 示例

CMC 按运单号覆盖：

```json
{
  "pod_link": "https://pod.example/files/cmc/1001.pdf",
  "pod_time": "2026-12-16 08:00:00",
  "tracking_number": "1Z999AA10123456784",
  "delivery_type": "cmc"
}
```

Westerman 按出库单号，出库单下已有一条跟踪记录：

```json
{
  "pod_link": "https://pod.example/files/westerman/10.pdf",
  "pod_time": "2026-12-16 09:30:00",
  "picking_name": "WDB2BOUT10",
  "delivery_type": "westman"
}
```

Burger 新建，运单号留空：

```json
{
  "pod_link": "https://pod.example/files/burger/13435.pdf",
  "pod_time": "2026-12-16 10:00:00",
  "picking_name": "WBB2B/OUT/13435",
  "allow_create": true
}
```

### 1.4 响应

成功和业务拒绝的正文都带 `request_id`、`log_id`。

写入或新建，HTTP 200：

```json
{
  "result": "updated",
  "tracking": {
    "id": 501,
    "picking_id": 9001,
    "picking": "WCB2B/OUT/22114",
    "tracking_number": "1Z999AA10123456784",
    "pod_link": "https://pod.example/files/cmc/1001.pdf",
    "pod_time": "2026-12-16 08:00:00",
    "pod_state": "pod",
    "api_state": "completed",
    "delivery_type": "cmc",
    "write_date": "2026-12-16 08:00:05"
  },
  "picking_updated": true,
  "picking_pod": {
    "x_studio_pod_link": "https://pod.example/files/cmc/1001.pdf",
    "x_studio_pod_time": "2026-12-16 08:00:00",
    "wms_status": "pod"
  }
}
```

`result` 为 `created` 或 `updated`。`picking_updated` 为 `false` 表示出库单还没汇总，通常是因为同单还有跟踪记录没有 POD。

已是这份文件，HTTP 200，`result` 为 `unchanged`。不要把它当成失败重试。

| HTTP | `result` 或 `error` | 平台侧 |
|---|---|---|
| 200 | `created` / `updated` | 成功 |
| 200 | `unchanged` | 成功，无需再写 |
| 400 | `pod_link_required`、`invalid_pod_time`、`invalid_delivery_type`、`delivery_type_and_allow_create`、`missing_scope`、`missing_lookup_key` | 请求不合法，修正后再发 |
| 401 | `unauthorized` | 没带 `X-Pod-Token`，或和系统参数 `pod.api_token` 不一致。这把不是 App Secret |
| 404 | `not_found` | 现在没有可写的出库单或跟踪记录，可以稍后重试 |
| 409 | `ambiguous` | 多条，人工处理。看 `tracking_ids`、`picking_ids` |
| 409 | `create_not_allowed` | 出库单在，但没有跟踪记录，且不是 Burger。不要新建 |
| 500 | `write_failed` | 可重试 |

---

## 2. 只读查询

对账缓存和 Westerman 待拉清单用 QueryDeluxe。签名和金蝶查询相同，用的是 App Key / App Secret，不是回写那把 `pod.api_token`。

```
POST {BASE_URL}/api/querydeluxe/query
Content-Type: application/json
X-App-Key: <QueryDeluxe 应用的 app_key>
X-Timestamp: <unix 秒>
X-Signature: <hex HMAC-SHA256>
```

凭据在 Odoo「QueryDeluxe 查询接口 → 应用凭据」创建。时间戳默认 300 秒内有效，过期返回 401。若开启了 IP 白名单，来源 IP 必须在白名单内，否则 403。

响应是 gzip。`requests` 会自动解压。

签名原文，四段用换行拼接：

```
{timestamp}
{app_key}
{query_key}
{canonical_params}
```

`canonical_params` 是 **params 对象** 的 JSON：key 排序、无空格、`ensure_ascii`。`query_key` 不放进这段 JSON，它单独占签名的第三段。

```python
import hashlib
import hmac
import json
import time

def canonical_params(params):
    return json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

def sign(app_secret, timestamp, app_key, query_key, params):
    payload = "%s\n%s\n%s\n%s" % (timestamp, app_key, query_key, canonical_params(params))
    return hmac.new(app_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()

timestamp = str(int(time.time()))
params = {"delivery_type": "", "id_gt": 0, "request_id": "pod-20261217-0001"}
headers = {
    "X-App-Key": app_key,
    "X-Timestamp": timestamp,
    "X-Signature": sign(app_secret, timestamp, app_key, "pod_carriers", params),
    "Content-Type": "application/json",
}
# POST body: {"query_key": "pod_carriers", "params": params}
```

成功：

```json
{
  "request_id": "pod-20261217-0001",
  "code": 200,
  "message": "Success",
  "record_count": 3,
  "data": []
}
```

失败时没有 `data`，`code` 与 HTTP 状态一致：400 参数、401 签名、403 IP、404 `query_key` 不存在、500 执行失败。

SQL 里出现的占位符每次都要传。不过滤时字符串传 `""`，整数传 `0`。少传会 400 `Missing parameters`。

公共类型：

| 参数 | JSON 类型 | 取值 |
|---|---|---|
| `request_id` | string | 建议每次请求一个标识，原样回在响应里 |
| `delivery_type` | string | `""`、`cmc`、`spare`、`westman` |
| `has_pod` | string | `""` 不过滤，`"1"` 已有 `pod_link`，`"0"` 没有 |
| `write_from` / `write_to` | string | `""` 或 `YYYY-MM-DD HH:MM:SS`，UTC |
| `id_gt` / `picking_id` | number | 大于等于 0 的整数。不要传字符串 |
| `name` / `tracking` | string | `""` 或精确值 |
| `limit` | number | 可选。每页行数，整数 1~5000，不传默认 100 |

每页最大行数默认为 100，可用 `limit` 指定 1~5000 行，按 `id` 升序。下一页把 `id_gt` 设成上一页最后一行的 `id`，直到 `record_count` 小于本次请求的页大小（未传 `limit` 时按 100）。`limit` 超过 5000 或不是 1~5000 的整数时返回 400 `Invalid limit`。

`pod_pickings`、`pod_trackings` 是另一套按仓库连接器过滤的查询（同样支持可选 `limit`），不是这次对账的数据源。请用下面五个 `query_key`。

### 2.1 `pod_carriers`

停用的承运商也返回。必须能看到 `cmc`、`spare`、`westman`；某个类型一行都没有，说明 Odoo 上这个承运商不可见，对账应停下来。

参数：`request_id`、`delivery_type`、`id_gt`、`limit`（可选）。

```json
{
  "query_key": "pod_carriers",
  "params": {"request_id": "pod-carriers-1", "delivery_type": "", "id_gt": 0}
}
```

列：`id`、`name`、`delivery_type`、`active`。

### 2.2 `pod_outgoing_types`

参数：`request_id`、`id_gt`、`limit`（可选）。

```json
{
  "query_key": "pod_outgoing_types",
  "params": {"request_id": "pod-types-1", "id_gt": 0}
}
```

列：`id`、`code`。`code` 固定为 `outgoing`。一行都没有则对账停下来。

### 2.3 `pod_scope_pickings`

出库类型，且承运商属于 `cmc`、`spare`、`westman`。`x_studio_pod_link` 只用来判断 Odoo 上是否已有旧 POD，回写不会改它。

参数：`request_id`、`delivery_type`、`name`、`tracking`、`write_from`、`write_to`、`id_gt`、`limit`（可选）。

全量第一页：

```json
{
  "query_key": "pod_scope_pickings",
  "params": {
    "request_id": "pod-pickings-1",
    "delivery_type": "",
    "name": "",
    "tracking": "",
    "write_from": "",
    "write_to": "",
    "id_gt": 0
  }
}
```

增量把 `write_from`、`write_to` 设成窗口，例如 `"2026-12-16 00:00:00"`。`tracking` 匹配的是 `carrier_tracking_ref`。`name` 是出库单号的精确值，这里不会自动把 `WCB2BOUT22114` 转成带斜杠的写法。

列：`id`、`name`、`carrier_id`、`carrier_name`、`delivery_type`、`picking_type_id`、`state`、`carrier_tracking_ref`、`x_studio_pod_link`、`date_done`、`scheduled_date`、`create_date`、`write_date`。

### 2.4 `pod_scope_trackings`

同一承运商范围内的跟踪记录。

参数：`request_id`、`delivery_type`、`tracking`、`picking_id`、`has_pod`、`write_from`、`write_to`、`id_gt`、`limit`（可选）。

```json
{
  "query_key": "pod_scope_trackings",
  "params": {
    "request_id": "pod-trackings-1",
    "delivery_type": "westman",
    "tracking": "",
    "picking_id": 0,
    "has_pod": "",
    "write_from": "2026-12-16 00:00:00",
    "write_to": "",
    "id_gt": 0
  }
}
```

列：`id`、`tracking_number`、`picking_id`、`picking_name`、`pod_link`、`pod_time`、`pod_state`、`api_state`、`write_date`、`carrier_id`、`delivery_type`。

`has_pod` 为 `"1"` 可用来收集已经写上 POD 的跟踪记录。

### 2.5 `pod_westerman_candidates`

Westerman 待拉清单。服务端固定这些条件，调用方不用再传状态或天数：

- 出库，`delivery_type = westman`
- `state` 为 `waiting`、`assigned`、`done`
- `wms_status` 为 `sent`、`partial_ref_back`、`ref_back`、`pod`
- `create_date` 在近 180 天（UTC）

参数：`request_id`、`has_pod`、`id_gt`、`limit`（可选）。

只要还没有 POD 的出库单：

```json
{
  "query_key": "pod_westerman_candidates",
  "params": {"request_id": "pod-west-1", "has_pod": "0", "id_gt": 0}
}
```

列：`id`、`name`、`state`、`wms_status`、`create_date`、`write_date`、`carrier_tracking_ref`、`has_pod_link`。

`has_pod` 为 `"0"` 时，该出库单下任意跟踪记录已有 `pod_link` 的行不会返回。`has_pod` 为 `""` 时两种都返回，用 `has_pod_link` 自己区分。
