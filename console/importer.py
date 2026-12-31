from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from console.catalog import WAREHOUSE_CONNECTOR
from console.db import connect
from core.paths import PROJECT_ROOT, resolve_storage_dir

POOL_STATUS = {
    "completed": "pushed",
    "review": "needs_review",
    "failed": "failed",
    "retry": "pending",
    "pending": "pending",
    "leased": "pending",
}

_MANIFEST_UPSERT_SQL = """
    INSERT INTO pod_files (
        site_code, connector_id, source_file_id, file_name,
        relative_path, sha256, size_bytes, source_url, downloaded_at
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (connector_id, source_file_id) DO UPDATE SET
        file_name = EXCLUDED.file_name,
        relative_path = EXCLUDED.relative_path,
        sha256 = EXCLUDED.sha256,
        size_bytes = EXCLUDED.size_bytes,
        source_url = EXCLUDED.source_url,
        downloaded_at = EXCLUDED.downloaded_at,
        updated_at = NOW(),
        identified_key = CASE
            WHEN pod_files.file_name IS DISTINCT FROM EXCLUDED.file_name THEN ''
            ELSE pod_files.identified_key
        END,
        identified_key_type = CASE
            WHEN pod_files.file_name IS DISTINCT FROM EXCLUDED.file_name THEN ''
            ELSE pod_files.identified_key_type
        END,
        identified_keys = CASE
            WHEN pod_files.file_name IS DISTINCT FROM EXCLUDED.file_name THEN ''
            ELSE pod_files.identified_keys
        END,
        identify_status = CASE
            WHEN pod_files.file_name IS DISTINCT FROM EXCLUDED.file_name THEN ''
            ELSE pod_files.identify_status
        END,
        identify_message = CASE
            WHEN pod_files.file_name IS DISTINCT FROM EXCLUDED.file_name THEN ''
            ELSE pod_files.identify_message
        END
"""

_POOL_UPDATE_SQL = """
    UPDATE pod_files
    SET push_status = %s,
        odoo_picking_name = CASE
            WHEN manual_bind THEN odoo_picking_name
            WHEN %s <> '' THEN %s
            ELSE odoo_picking_name
        END,
        push_reason = %s,
        updated_at = NOW()
    WHERE connector_id = %s
      AND source_file_id = %s
      AND manual_bind = FALSE
"""

_POOL_DUPLICATE_SQL = """
    UPDATE pod_files f
    SET push_status = t.push_status,
        odoo_picking_name = CASE
            WHEN f.manual_bind THEN f.odoo_picking_name
            WHEN t.odoo_picking_name <> '' THEN t.odoo_picking_name
            ELSE f.odoo_picking_name
        END,
        push_reason = t.push_reason,
        updated_at = NOW()
    FROM push_rel t
    WHERE f.connector_id = t.connector_id
      AND f.relative_path = t.relative_path
      AND f.relative_path <> ''
      AND f.manual_bind = FALSE
      AND (
          f.push_status IS DISTINCT FROM t.push_status
          OR f.push_reason IS DISTINCT FROM t.push_reason
          OR (t.odoo_picking_name <> '' AND f.odoo_picking_name IS DISTINCT FROM t.odoo_picking_name)
      )
"""

# File signatures let a no-op refresh skip reading multi-megabyte manifests
# and re-applying tens of thousands of identical rows.
_manifest_state: dict = {"signature": None, "total": 0}
_pool_state: dict = {"signature": None, "applied": False}


def _merged_pool_state(states: list[str]) -> str:
    """Combine candidate-level pool states into one deterministic file state."""

    if states and all(state == "completed" for state in states):
        return "completed"
    if any(state == "review" for state in states):
        return "review"
    if any(state == "failed" for state in states):
        return "failed"
    return "retry"


def import_local_state() -> dict:
    """Load manifests and previous push records so files are not downloaded or pushed again."""

    storage = resolve_storage_dir()
    manifests = _import_manifests(storage)
    pool_updates = _import_push_pool(storage)
    history = _import_push_history()
    return {
        "files": manifests["total"],
        "changed": manifests["changed"],
        "pool_updates": pool_updates,
        "history_rows": history,
    }


def _table_ready() -> bool:
    try:
        with connect() as conn:
            row = conn.execute("SELECT EXISTS (SELECT 1 FROM pod_files) AS ready").fetchone()
    except Exception:
        return False
    return bool(row and row["ready"])


def _manifest_signature(paths: list[Path]) -> tuple:
    signature = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        signature.append((str(path), stat.st_mtime_ns, stat.st_size))
    return tuple(signature)


def _import_manifests(storage: Path) -> dict:
    root = storage / "_integrity"
    if not root.is_dir():
        return {"total": 0, "changed": 0}
    paths = sorted(root.rglob("*.jsonl"))
    signature = _manifest_signature(paths)
    if signature == _manifest_state["signature"] and _table_ready():
        return {"total": _manifest_state["total"], "changed": 0}

    latest: dict[tuple[str, str], dict] = {}
    for path in paths:
        warehouse = path.parent.name
        connector_id = _connector_for_warehouse(warehouse)
        if not connector_id:
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            source_file_id = str(entry.get("source_file_id") or "").strip()
            if not source_file_id:
                continue
            entry["_connector_id"] = _connector_for_warehouse(str(entry.get("warehouse") or warehouse)) or connector_id
            latest[(entry["_connector_id"], source_file_id)] = entry
    rows = []
    for (connector_id, source_file_id), entry in latest.items():
        relative = _relative_path(storage, entry.get("local_path"), entry.get("file_name"))
        if not relative:
            continue
        rows.append(
            (
                connector_id.split(":", 1)[0],
                connector_id,
                source_file_id,
                str(entry.get("file_name") or Path(relative).name),
                relative,
                str(entry.get("sha256") or "") or None,
                _int_or_none(entry.get("local_size")),
                str(entry.get("source_url") or ""),
                _parse_time(entry.get("downloaded_at")),
            )
        )
    changed = _apply_manifest_rows(rows)
    _manifest_state.update(signature=signature, total=len(rows))
    return {"total": len(rows), "changed": changed}


def _apply_manifest_rows(rows) -> int:
    if not rows:
        return 0
    with connect() as conn:
        existing_rows = conn.execute(
            """
            SELECT connector_id, source_file_id, file_name, relative_path,
                   sha256, size_bytes, source_url, downloaded_at
            FROM pod_files
            """
        ).fetchall()
    existing = {(row["connector_id"], row["source_file_id"]): row for row in existing_rows}
    changed = []
    for row in rows:
        old = existing.get((row[1], row[2]))
        if old is None or _manifest_differs(old, row):
            changed.append(row)
    if not changed:
        return 0
    with connect() as conn:
        with conn.cursor() as cur:
            cur.executemany(_MANIFEST_UPSERT_SQL, changed)
        conn.commit()
    return len(changed)


def _manifest_differs(old: dict, row: tuple) -> bool:
    return (
        (old["file_name"] or "") != row[3]
        or (old["relative_path"] or "") != row[4]
        or (old["sha256"] or None) != row[5]
        or old["size_bytes"] != row[6]
        or (old["source_url"] or "") != row[7]
        or not _same_time(old["downloaded_at"], row[8])
    )


def _sqlite_signature(path: Path) -> tuple:
    signature = []
    for candidate in (path, path.with_name(path.name + "-wal")):
        try:
            stat = candidate.stat()
        except OSError:
            signature.append((candidate.name, 0, 0))
        else:
            signature.append((candidate.name, stat.st_mtime_ns, stat.st_size))
    return tuple(signature)


def _import_push_pool(storage: Path) -> int:
    pool_path = PROJECT_ROOT / "runtime" / "odoo_push" / "push_pool.sqlite3"
    if not pool_path.is_file():
        return 0
    signature = _sqlite_signature(pool_path)
    if _pool_state["applied"] and _pool_state["signature"] == signature and _table_ready():
        return 0
    try:
        conn = sqlite3.connect(f"file:{pool_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return 0
    grouped: dict[tuple[str, str], list[tuple[str, str, str, str]]] = {}
    try:
        rows = conn.execute(
            "SELECT state, item_json, last_status FROM odoo_push_pool"
        ).fetchall()
        for row in rows:
            try:
                item = json.loads(row["item_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            relative = _relative_path(storage, item.get("local_path"), item.get("file_name"))
            source_file_id = str(item.get("source_file_id") or "").strip()
            connector_id = _connector_for_item(item)
            if not connector_id or not source_file_id:
                continue
            state = str(row["state"] or "")
            last_status = str(row["last_status"] or "")
            picking = ""
            if item.get("preferred_key_type") == "picking_name":
                picking = str(item.get("preferred_key") or "")
            picking = picking or str(item.get("picking_name") or "")
            grouped.setdefault((connector_id, source_file_id), []).append(
                (state, picking, last_status, relative or "")
            )
    except sqlite3.Error:
        return 0
    finally:
        conn.close()
    updates = []
    for (connector_id, source_file_id), entries in grouped.items():
        merged_state = _merged_pool_state([state for state, _, _, _ in entries])
        picking = ""
        for state, candidate_picking, _last_status, _relative in entries:
            if not candidate_picking:
                continue
            if state == "completed":
                picking = candidate_picking
                break
            if not picking:
                picking = candidate_picking
        status = POOL_STATUS.get(merged_state, "pending")
        reason = ""
        if merged_state != "completed":
            for state, _picking, last_status, _relative in entries:
                if state == merged_state and last_status:
                    reason = last_status
                    break
            if not reason:
                for _state, _picking, last_status, _relative in entries:
                    if last_status:
                        reason = last_status
                        break
        relative = next((value for _state, _picking, _status, value in entries if value), "")
        updates.append((status, picking, picking, reason, connector_id, source_file_id, relative))
    changed = _apply_pool_updates(updates)
    _pool_state.update(signature=signature, applied=True)
    return changed


def _apply_pool_updates(updates) -> int:
    if not updates:
        return 0
    with connect() as conn:
        current_rows = conn.execute(
            """
            SELECT connector_id, source_file_id, relative_path, push_status,
                   odoo_picking_name, push_reason
            FROM pod_files
            WHERE manual_bind = FALSE
            """
        ).fetchall()
    current = {(row["connector_id"], row["source_file_id"]): row for row in current_rows}
    changed = []
    for status, picking, _picking, reason, connector_id, source_file_id, relative in updates:
        row = current.get((connector_id, source_file_id))
        if row is None:
            continue
        expected_picking = picking if picking else (row["odoo_picking_name"] or "")
        if (
            row["push_status"] == status
            and (row["push_reason"] or "") == reason
            and (row["odoo_picking_name"] or "") == expected_picking
        ):
            continue
        changed.append((status, picking, picking, reason, connector_id, source_file_id, relative))
    if not changed:
        return 0
    relative_updates = [
        (connector_id, relative, status, reason, picking)
        for status, picking, _picking, reason, connector_id, _source_file_id, relative in changed
        if relative
    ]
    with connect() as pg:
        with pg.cursor() as cur:
            cur.executemany(_POOL_UPDATE_SQL, [item[:6] for item in changed])
            if relative_updates:
                cur.execute(
                    """
                    CREATE TEMP TABLE push_rel (
                        connector_id TEXT,
                        relative_path TEXT,
                        push_status TEXT,
                        push_reason TEXT,
                        odoo_picking_name TEXT
                    ) ON COMMIT DROP
                    """
                )
                cur.executemany(
                    "INSERT INTO push_rel VALUES (%s, %s, %s, %s, %s)",
                    relative_updates,
                )
                cur.execute(_POOL_DUPLICATE_SQL)
        pg.commit()
    return len(changed)


def _import_push_history() -> int:
    history_path = PROJECT_ROOT / "runtime" / "odoo_push" / "history.json"
    records: list[tuple] = []
    if history_path.is_file():
        try:
            raw_records = json.loads(history_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw_records = []
        if isinstance(raw_records, list):
            for record in raw_records:
                if not isinstance(record, dict) or not record.get("push_id"):
                    continue
                message = (
                    f"完成 {record.get('completed', 0)}，"
                    f"失败 {record.get('failed', 0)}，"
                    f"待处理 {record.get('business_pending', 0)}"
                )
                records.append(
                    (
                        "eu",
                        None,
                        f"自动推送 {record.get('push_id')}",
                        "",
                        "auto",
                        str(record.get("status") or "unknown"),
                        message,
                        f"history:{record.get('push_id')}",
                    )
                )
    burger_dir = PROJECT_ROOT / "runtime" / "burger_ingest"
    if burger_dir.is_dir():
        for path in sorted(burger_dir.rglob("*.jsonl")):
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                request_id = str(entry.get("request_id") or "").strip()
                if not request_id:
                    continue
                records.append(
                    (
                        "eu",
                        None,
                        str(entry.get("file_name") or request_id),
                        str(entry.get("picking_name") or ""),
                        "auto",
                        str(entry.get("push_status") or "unknown"),
                        "Burger 收文件记录",
                        f"burger:{request_id}",
                    )
                )
    if not records:
        return 0
    sql = """
        INSERT INTO push_logs (
            site_code, pod_file_id, file_name, odoo_picking_name,
            trigger, status, message, origin_key
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (origin_key) DO NOTHING
    """
    with connect() as conn:
        with conn.cursor() as cur:
            cur.executemany(sql, records)
        conn.commit()
    return len(records)


def _connector_for_warehouse(warehouse: str) -> str | None:
    key = str(warehouse or "").strip().upper().replace("_", "-")
    if key in WAREHOUSE_CONNECTOR:
        return WAREHOUSE_CONNECTOR[key]
    if "UK" in key and "CMC" in key:
        return "uk:uk_cmc"
    return None


def _connector_for_item(item: dict) -> str | None:
    warehouse = str(item.get("source_name") or item.get("warehouse") or "")
    found = _connector_for_warehouse(warehouse)
    if found:
        return found
    provider = str(item.get("provider_identity") or item.get("source_type") or "").lower()
    return {
        "cmc": "eu:cmc",
        "onedrive": "eu:cmc",
        "emtc": "eu:emtc",
        "gdrive": "eu:emtc",
        "westerman": "eu:westerman",
        "burger": "eu:burger",
        "burger_api": "eu:burger",
    }.get(provider)


_ROOT_CACHE: dict[str, str] = {}


def _storage_root_text(storage: Path) -> str:
    key = str(storage)
    text = _ROOT_CACHE.get(key)
    if text is None:
        text = str(storage.resolve())
        _ROOT_CACHE[key] = text
    return text


def _relative_path(storage: Path, local_path, file_name) -> str | None:
    if local_path:
        root_text = _storage_root_text(storage)
        text = str(local_path)
        relative = None
        prefix = root_text + os.sep
        if text.startswith(prefix):
            relative = text[len(prefix):].replace(os.sep, "/")
        else:
            try:
                candidate = Path(text).resolve()
                rel = candidate.relative_to(Path(root_text))
                relative = rel.as_posix()
            except (OSError, ValueError):
                relative = None
        if relative and "_integrity" not in relative.split("/"):
            return relative
    name = str(file_name or "").strip()
    return name or None


def _parse_time(value):
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _same_time(left, right) -> bool:
    if left is None or right is None:
        return left is None and right is None
    if left.tzinfo is None:
        left = left.replace(tzinfo=timezone.utc)
    if right.tzinfo is None:
        right = right.replace(tzinfo=timezone.utc)
    return left == right


def _int_or_none(value) -> int | None:
    try:
        if value in (None, ""):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None
