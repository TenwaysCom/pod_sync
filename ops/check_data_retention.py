#!/usr/bin/env python3
"""Read-only sanity check for protected history data and POD link settings.

This script never deletes, truncates or migrates anything. It verifies that the
protected audit surfaces still exist before/after deployments:

- PostgreSQL audit tables: pod_files, sync_runs, push_logs, connector_status
- Runtime audit/state files: Odoo push history/pool, Burger ingest log,
  Westerman pod pull pool
- Storage root + ``pod_sync`` URL contract settings (base_url, signing secret)

Usage:
    ./venv/bin/python ops/check_data_retention.py
    ./venv/bin/python ops/check_data_retention.py --config config.local.json --strict
    ./venv/bin/python ops/check_data_retention.py --skip-db

Exit code is 0 unless ``--strict`` is given and required data/settings are
missing or unreadable.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.paths import resolve_project_path, resolve_storage_dir

HISTORY_TABLES = ("pod_files", "sync_runs", "push_logs", "connector_status")
RUNTIME_FILES = (
    "runtime/odoo_push/history.json",
    "runtime/odoo_push/push_pool.sqlite3",
    "runtime/burger_ingest/ingest.jsonl",
    "runtime/westerman/pod_pull_pool.sqlite3",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _file_status(path: Path) -> dict:
    status: dict = {"path": str(path), "exists": path.is_file()}
    if not status["exists"]:
        return status
    try:
        stat = path.stat()
        status["size_bytes"] = stat.st_size
        status["modified_at"] = datetime.fromtimestamp(
            stat.st_mtime, tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        status["readable"] = path.is_file()
    except OSError as exc:
        status["readable"] = False
        status["error"] = f"{type(exc).__name__}: {exc}"
    return status


def _check_postgres(issues: list[str], warnings: list[str]) -> dict:
    result: dict = {"status": "unavailable", "tables": {}}
    try:
        from console.db import connect, reset_connection
    except Exception as exc:  # pragma: no cover - dependency/environment specific
        result["error"] = f"{type(exc).__name__}: {exc}"
        warnings.append("PostgreSQL 检查不可用：无法导入 console.db")
        return result

    try:
        with connect() as conn:
            rows = conn.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name = ANY(%s)
                """,
                (list(HISTORY_TABLES),),
            ).fetchall()
            existing = {str(row["table_name"]) for row in rows}
            tables: dict = {}
            for table in HISTORY_TABLES:
                entry: dict = {"exists": table in existing}
                if table in existing:
                    try:
                        count_row = conn.execute(
                            f'SELECT COUNT(*) AS count FROM "{table}"'
                        ).fetchone()
                        entry["row_count"] = int(count_row["count"])
                    except Exception as exc:
                        entry["error"] = f"{type(exc).__name__}: {exc}"
                        issues.append(f"历史表 {table} 无法统计行数：{exc}")
                else:
                    issues.append(f"缺少历史表：{table}")
                tables[table] = entry
        result.update({"status": "ok", "tables": tables})
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        warnings.append(f"PostgreSQL 不可用：{type(exc).__name__}: {exc}")
    finally:
        try:
            reset_connection()
        except Exception:
            pass
    return result


def _check_config(config_arg: str, issues: list[str], warnings: list[str]) -> tuple[dict, Path | None]:
    config_path = resolve_project_path(config_arg, "config.local.json")
    result: dict = {
        "path": str(config_path),
        "exists": config_path.is_file(),
        "base_url_configured": False,
        "file_url_secret_configured": False,
        "download_base_dir_configured": False,
    }
    storage_dir: Path | None = None
    if not config_path.is_file():
        issues.append(f"未找到配置文件：{config_path}")
        return result, storage_dir
    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        issues.append(f"配置文件无法读取或解析：{config_path}: {exc}")
        return result, storage_dir

    pod_sync = cfg.get("pod_sync") if isinstance(cfg.get("pod_sync"), dict) else {}
    base_url = str(pod_sync.get("base_url") or "").strip()
    secret = str(pod_sync.get("file_url_secret") or "").strip()
    download = cfg.get("download") if isinstance(cfg.get("download"), dict) else {}
    base_dir = str(download.get("base_dir") or "").strip()
    result["base_url_configured"] = bool(base_url)
    result["file_url_secret_configured"] = bool(secret)
    result["download_base_dir_configured"] = bool(base_dir)
    if not base_url:
        issues.append("pod_sync.base_url 未配置，历史链接可能无法生成")
    if not secret:
        warnings.append(
            "pod_sync.file_url_secret 未配置：链接不带签名；若线上已启用签名请勿清空"
        )
    try:
        storage_dir = resolve_storage_dir(str(config_path))
        result["storage_dir"] = str(storage_dir)
        result["storage_dir_exists"] = storage_dir.is_dir()
        if not storage_dir.is_dir():
            issues.append(f"POD 存储目录不存在：{storage_dir}")
    except Exception as exc:
        result["storage_dir_error"] = f"{type(exc).__name__}: {exc}"
        issues.append(f"无法解析 POD 存储目录：{exc}")
    return result, storage_dir


def check_data_retention(*, config_path: str = "config.local.json", skip_db: bool = False) -> dict:
    issues: list[str] = []
    warnings: list[str] = []
    config_info, _storage_dir = _check_config(config_path, issues, warnings)

    runtime_files = {}
    for relative in RUNTIME_FILES:
        path = PROJECT_ROOT / relative
        info = _file_status(path)
        runtime_files[relative] = info
        if not info["exists"]:
            issues.append(f"缺少保留的 runtime 文件：{relative}")

    postgres = (
        {"status": "skipped", "tables": {}}
        if skip_db
        else _check_postgres(issues, warnings)
    )

    return {
        "checked_at": _utc_now(),
        "project_root": str(PROJECT_ROOT),
        "config": config_info,
        "postgres": postgres,
        "runtime_files": runtime_files,
        "issues": issues,
        "warnings": warnings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only check of protected pod_sync history data"
    )
    parser.add_argument("--config", default="config.local.json")
    parser.add_argument("--skip-db", action="store_true")
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args()

    report = check_data_retention(config_path=args.config, skip_db=args.skip_db)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.strict and report["issues"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
