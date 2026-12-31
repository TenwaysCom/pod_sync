# webapp

FastAPI 入口、文件访问与 Odoo 平台基础设施。新控制台业务接口实现在 `console/`，前端源码在 `frontend/`。

## 模块

- `app.py`：应用入口。提供控制台接口（`/api/*`）、前端静态文件（`frontend/dist`）和 `/storage/files/{relative_path:path}` 文件访问。
- `pipeline_runner.py`：三家来源的下载编排（Westerman、CMC、EMTC），由 `console/sync_service.py` 调用。
- `odoo_push.py`：Odoo 平台 HTTP 查询/回写、`get_local_file_url()` 生成 `/storage/files/...` 链接、增量推送池对接。
- `odoo_push_pool.py`：增量推送池（`runtime/odoo_push/push_pool.sqlite3`）。
- `odoo_reconcile_cache.py`：Odoo 对账缓存（`runtime/odoo_reconcile/odoo_reconcile.sqlite3`）。
- `odoo_platform.py`：平台 HTTP 签名查询与回写客户端。
- `odoo_push_history.py`：推送历史（`runtime/odoo_push/history.json`）。
- `burger_ingest.py` / `burger_parse.py`：Burger 上传入口及解析。
- `signed_urls.py` / `file_browser.py`：storage 相对路径签名与安全文件解析。
- `odoo_pull.py`：旧的 Odoo POD 索引读写，仍被单条推送成功后的索引更新引用；新主链对账不依赖它。
- `remote_counts.py`：远端文件数量统计。
- `actions.py`：共享路径与默认配置常量。

## 边界与约束

- 不要改变 `/storage/files/{relative_path:path}` 的路由、签名算法与 `storage/pod/` 路径布局，历史 Odoo 链接依赖它们（详见根目录 `AGENTS.md` 的“历史数据契约”）。
- 当前无登录认证；`/api/burger/ingest` 由 `burger_ingest.py` 校验自己的 token。
- 启动方式、配置、测试命令见根目录 `README.md`。
- 旧 Jinja 页面、旧任务/调度/报表模块已于 2026-12 删除，不要再引用。
