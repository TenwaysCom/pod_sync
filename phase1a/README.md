# Phase 1A（旧独立识别 CLI）

Phase 1A 曾是同步流水线的识别步骤。**当前控制台主链不再调用它**：共享的识别、payload 构造和 Westerman 门禁已经迁入 `domain/` 与 `core/`，控制台推送直接读取 `config.local.json` 的 manifest 并在临时目录生成 payload。

- 实际共享实现：`domain/identification.py`、`domain/parsing.py`、`domain/westerman_gate.py`、`core/io_utils.py`、`core/time.py`
- `phase1a_pod/pipeline.py` 仅保留旧报告 CLI（`run_phase1a`）并重导出 `domain` 函数用于兼容旧测试与调用
- `phase1a_pod/parsing.py`、`phase1a_pod/matching.py` 为旧导入路径兼容层

文件名规则不在这个包里：

- CMC：`clients/cmc_onedrive/parse.py`
- EMTC：`clients/emtc_gdrive/parse.py`
- Westerman：`clients/westerman_api/parse.py`
- Burger：`clients/common/burger_parse.py`
- UK CMC：`clients/uk_cmc_onedrive/parse.py`（尚未接通，不复用 CMC 规则）

`examples/phase1a_from_sync.example.json` 仅供旧 CLI 使用。新控制台不再读取该示例配置，也不再向 `phase1a/out/` 持续写入约 157MB 的全量 `odoo_backfill_payload.json`（`console/push_payload.py` 使用临时目录并在推送后清理）。`phase1a/out/` 中已有文件是历史遗留产物，可按需人工清理，不影响历史日志与 Odoo 历史链接。
