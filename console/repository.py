from __future__ import annotations

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from console.catalog import CONNECTORS, SITES
from console.db import connect, init_db

HONG_KONG = ZoneInfo("Asia/Hong_Kong")
PAGE_SIZES = {20, 50, 100}
PUSH_STATUSES = ("pending", "needs_review", "failed", "pushed")
IDENTIFY_STATUSES = ("pending", "needs_review", "ready")
_FILE_SEARCH_COLUMNS = (
    "f.file_name",
    "f.relative_path",
    "f.odoo_picking_name",
    "f.identified_key",
    "f.identified_keys",
    "f.source_file_id",
)
_SEARCH_SPLIT_RE = re.compile(r"[\s,，;；]+")
_SEARCH_SEPARATOR_RE = re.compile(r"[\s/／\\_-]+")
_NORMALIZED_IDENTIFY_SQL = (
    "CASE WHEN COALESCE(f.identify_status, '') = '' THEN 'pending' "
    "ELSE f.identify_status END"
)


def normalize_page(page: int, page_size: int) -> tuple[int, int, int]:
    size = page_size if page_size in PAGE_SIZES else 20
    current = page if isinstance(page, int) and page >= 1 else 1
    return current, size, (current - 1) * size


def initialize() -> None:
    init_db()
    with connect() as conn:
        for site in SITES:
            conn.execute(
                """
                INSERT INTO sites (code, name) VALUES (%(code)s, %(name)s)
                ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name
                """,
                site,
            )
            conn.execute(
                """
                INSERT INTO site_settings (site_code) VALUES (%(code)s)
                ON CONFLICT (site_code) DO NOTHING
                """,
                site,
            )
        for item in CONNECTORS:
            conn.execute(
                """
                INSERT INTO connectors (
                    id, site_code, code, name, method, warehouse, reserved
                ) VALUES (
                    %(id)s, %(site_code)s, %(code)s, %(name)s, %(method)s,
                    %(warehouse)s, %(reserved)s
                )
                ON CONFLICT (id) DO UPDATE SET
                    name = EXCLUDED.name,
                    method = EXCLUDED.method,
                    warehouse = EXCLUDED.warehouse,
                    reserved = EXCLUDED.reserved
                """,
                item,
            )
            conn.execute(
                """
                INSERT INTO connector_status (connector_id)
                VALUES (%(id)s)
                ON CONFLICT (connector_id) DO NOTHING
                """,
                item,
            )
        _ensure_file_columns(conn)
        _abandon_stale_runs(conn)
        conn.commit()


def _abandon_stale_runs(conn) -> None:
    """Close sync_runs left in "running" by a previous process.

    Otherwise the site looks busy forever and manual/scheduled syncs are
    rejected with "这个站点已有同步在运行" until someone edits the database.
    """

    rows = conn.execute(
        """
        UPDATE sync_runs
        SET status = 'failed',
            message = CASE
                WHEN COALESCE(message, '') = '' THEN '服务重启，同步被中断'
                ELSE message || '；服务重启，同步被中断'
            END,
            finished_at = COALESCE(finished_at, NOW())
        WHERE status = 'running'
        RETURNING connector_id
        """
    ).fetchall()
    for row in rows:
        if row["connector_id"]:
            conn.execute(
                """
                UPDATE connector_status
                SET last_sync_status = 'failed',
                    last_sync_message = '服务重启，同步被中断'
                WHERE connector_id = %s
                """,
                (row["connector_id"],),
            )


def _ensure_file_columns(conn) -> None:
    columns = {
        "source_url": "TEXT NOT NULL DEFAULT ''",
        "downloaded_at": "TIMESTAMPTZ",
        "identified_key": "TEXT NOT NULL DEFAULT ''",
        "identified_key_type": "TEXT NOT NULL DEFAULT ''",
        "identified_keys": "TEXT NOT NULL DEFAULT ''",
        "identify_status": "TEXT NOT NULL DEFAULT ''",
        "identify_message": "TEXT NOT NULL DEFAULT ''",
        "push_reason": "TEXT NOT NULL DEFAULT ''",
    }
    existing = {
        row["column_name"]
        for row in conn.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_name = 'pod_files'
            """
        ).fetchall()
    }
    for name, definition in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE pod_files ADD COLUMN {name} {definition}")


def list_connectors(site_code: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT c.id, c.site_code, c.code, c.name, c.method, c.warehouse,
                   c.reserved, s.last_sync_at, s.last_sync_status, s.last_sync_message,
                   t.sync_hour, t.sync_minute, t.timezone
            FROM connectors c
            JOIN connector_status s ON s.connector_id = c.id
            JOIN site_settings t ON t.site_code = c.site_code
            WHERE c.site_code = %s
            ORDER BY CASE c.code
                WHEN 'cmc' THEN 1
                WHEN 'emtc' THEN 2
                WHEN 'westerman' THEN 3
                WHEN 'burger' THEN 4
                WHEN 'uk_cmc' THEN 1
                ELSE 9
            END
            """,
            (site_code,),
        ).fetchall()
    return [_public_connector(row) for row in rows]


def get_connector(connector_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT c.id, c.site_code, c.code, c.name, c.method, c.warehouse,
                   c.reserved, s.last_sync_at, s.last_sync_status, s.last_sync_message,
                   t.sync_hour, t.sync_minute, t.timezone
            FROM connectors c
            JOIN connector_status s ON s.connector_id = c.id
            JOIN site_settings t ON t.site_code = c.site_code
            WHERE c.id = %s
            """,
            (connector_id,),
        ).fetchone()
    return _public_connector(row) if row else None


def _like_pattern(value: str) -> str:
    escaped = (
        value.replace("!", "!!")
        .replace("%", "!%")
        .replace("_", "!_")
    )
    return f"%{escaped}%"


def split_file_search_terms(query: str) -> list[str]:
    """Split a search box value into unique, bounded AND terms."""

    terms: list[str] = []
    seen: set[str] = set()
    for token in _SEARCH_SPLIT_RE.split((query or "").strip()):
        token = token.strip()
        if not token:
            continue
        key = token.upper()
        if key in seen:
            continue
        seen.add(key)
        terms.append(token)
        if len(terms) >= 8:
            break
    return terms


def _search_variants(term: str) -> list[str]:
    """Generate common picking/tracking separator spellings for one term."""

    variants = [term]
    pieces = [piece for piece in _SEARCH_SEPARATOR_RE.split(term) if piece]
    if len(pieces) > 1:
        seen = {term.upper()}
        for separator in ("/", "-", "_", " "):
            candidate = separator.join(pieces)
            if candidate.upper() in seen:
                continue
            seen.add(candidate.upper())
            variants.append(candidate)
            if len(variants) >= 4:
                break
    return variants


def build_file_search_clauses(query: str) -> tuple[list[str], list]:
    """Build parameterized SQL clauses for multi-term, multi-field search.

    Every term must match at least one of the file/identifier/path fields;
    separator variants make ``WCB2B-OUT-22114`` find ``WCB2B/OUT/22114``.
    """

    clauses: list[str] = []
    params: list = []
    for term in split_file_search_terms(query):
        field_clauses: list[str] = []
        for variant in _search_variants(term):
            pattern = _like_pattern(variant)
            for column in _FILE_SEARCH_COLUMNS:
                field_clauses.append(f"{column} ILIKE %s ESCAPE '!'")
                params.append(pattern)
        clauses.append("(" + " OR ".join(field_clauses) + ")")
    return clauses, params


def _initialize_status_counts() -> dict:
    return {
        "total": 0,
        "push": {status: 0 for status in PUSH_STATUSES},
        "identify": {status: 0 for status in IDENTIFY_STATUSES},
    }


def list_files(
    site_code: str,
    *,
    statuses: list[str] | None,
    identify_statuses: list[str] | None = None,
    connector_id: str | None,
    query: str,
    date_from: str | None = None,
    date_to: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    base_clauses = ["f.site_code = %s"]
    base_params: list = [site_code]
    if connector_id:
        base_clauses.append("f.connector_id = %s")
        base_params.append(connector_id)
    search_clauses, search_params = build_file_search_clauses(query)
    base_clauses.extend(search_clauses)
    base_params.extend(search_params)
    if date_from:
        base_clauses.append("(f.downloaded_at AT TIME ZONE 'Asia/Hong_Kong')::date >= %s")
        base_params.append(date_from)
    if date_to:
        base_clauses.append("(f.downloaded_at AT TIME ZONE 'Asia/Hong_Kong')::date <= %s")
        base_params.append(date_to)

    clauses = list(base_clauses)
    params = list(base_params)
    selected = [item for item in (statuses or []) if item in PUSH_STATUSES]
    # An empty selection means "all statuses" (clearing the filter must not
    # produce an always-empty table).
    if selected:
        clauses.append("f.push_status = ANY(%s)")
        params.append(selected)
    selected_identify = [
        item for item in (identify_statuses or []) if item in IDENTIFY_STATUSES
    ]
    if selected_identify:
        clauses.append(f"({_NORMALIZED_IDENTIFY_SQL}) = ANY(%s)")
        params.append(selected_identify)

    current, size, offset = normalize_page(page, page_size)
    where = " AND ".join(clauses)
    base_where = " AND ".join(base_clauses)
    count_sql = f"""
        SELECT COUNT(*) AS total
        FROM pod_files f
        JOIN connectors c ON c.id = f.connector_id
        WHERE {where}
    """
    status_sql = f"""
        SELECT COALESCE(NULLIF(f.push_status, ''), 'pending') AS push_status,
               {_NORMALIZED_IDENTIFY_SQL} AS identify_status,
               COUNT(*) AS total
        FROM pod_files f
        JOIN connectors c ON c.id = f.connector_id
        WHERE {base_where}
        GROUP BY 1, 2
    """
    sql = f"""
        SELECT f.id, f.connector_id, c.name AS connector_name, c.reserved,
               f.file_name, f.relative_path, f.push_status, f.push_reason,
               f.odoo_picking_name, f.source_url, f.downloaded_at, f.identified_key,
               f.identified_key_type, f.identified_keys, f.identify_status,
               f.identify_message, f.manual_bind, f.sha256, f.updated_at
        FROM pod_files f
        JOIN connectors c ON c.id = f.connector_id
        WHERE {where}
        ORDER BY f.downloaded_at DESC NULLS LAST, f.file_name, f.id
        LIMIT %s OFFSET %s
    """
    status_counts = _initialize_status_counts()
    with connect() as conn:
        total = int(conn.execute(count_sql, params).fetchone()["total"])
        rows = conn.execute(sql, [*params, size, offset]).fetchall()
        for row in conn.execute(status_sql, base_params).fetchall():
            count = int(row["total"] or 0)
            push_status = row["push_status"]
            identify_status = row["identify_status"]
            status_counts["total"] += count
            status_counts["push"][push_status] = (
                int(status_counts["push"].get(push_status) or 0) + count
            )
            status_counts["identify"][identify_status] = (
                int(status_counts["identify"].get(identify_status) or 0) + count
            )
    return {
        "files": [_public_file(row) for row in rows],
        "total": total,
        "page": current,
        "page_size": size,
        "status_counts": status_counts,
    }


def get_file(file_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT f.id, f.site_code, f.connector_id, c.name AS connector_name,
                   c.code AS connector_code, c.warehouse, c.reserved,
                   f.file_name, f.relative_path, f.push_status, f.push_reason,
                   f.odoo_picking_name, f.source_url, f.downloaded_at, f.identified_key,
                   f.identified_key_type, f.identified_keys, f.identify_status,
                   f.identify_message, f.manual_bind, f.updated_at
            FROM pod_files f
            JOIN connectors c ON c.id = f.connector_id
            WHERE f.id = %s
            """,
            (file_id,),
        ).fetchone()
    return dict(row) if row else None


def save_rebind(file_id: int, picking_name: str, status: str, message: str) -> None:
    with connect() as conn:
        row = conn.execute(
            """
            UPDATE pod_files
            SET odoo_picking_name = %s,
                manual_bind = TRUE,
                push_status = %s,
                push_reason = '',
                updated_at = NOW()
            WHERE id = %s
            RETURNING site_code, file_name
            """,
            (picking_name, status, file_id),
        ).fetchone()
        if row:
            conn.execute(
                """
                INSERT INTO push_logs (
                    site_code, pod_file_id, file_name, odoo_picking_name,
                    trigger, status, message
                ) VALUES (%s, %s, %s, %s, 'manual', %s, %s)
                """,
                (row["site_code"], file_id, row["file_name"], picking_name, status, message),
            )
        conn.commit()


def list_history(
    site_code: str,
    *,
    runs_page: int = 1,
    runs_page_size: int = 20,
    logs_page: int = 1,
    logs_page_size: int = 20,
) -> dict:
    run_page, run_size, run_offset = normalize_page(runs_page, runs_page_size)
    log_page, log_size, log_offset = normalize_page(logs_page, logs_page_size)
    with connect() as conn:
        run_total = int(
            conn.execute(
                "SELECT COUNT(*) AS total FROM sync_runs WHERE site_code = %s",
                (site_code,),
            ).fetchone()["total"]
        )
        runs = conn.execute(
            """
            SELECT id, connector_id, trigger, status, message, started_at, finished_at
            FROM sync_runs
            WHERE site_code = %s
            ORDER BY started_at DESC, id DESC
            LIMIT %s OFFSET %s
            """,
            (site_code, run_size, run_offset),
        ).fetchall()
        log_total = int(
            conn.execute(
                "SELECT COUNT(*) AS total FROM push_logs WHERE site_code = %s",
                (site_code,),
            ).fetchone()["total"]
        )
        logs = conn.execute(
            """
            SELECT id, file_name, odoo_picking_name, trigger, status, message, created_at
            FROM push_logs
            WHERE site_code = %s
            ORDER BY created_at DESC, id DESC
            LIMIT %s OFFSET %s
            """,
            (site_code, log_size, log_offset),
        ).fetchall()
    return {
        "sync_runs": [_stamp(row) for row in runs],
        "sync_total": run_total,
        "sync_page": run_page,
        "sync_page_size": run_size,
        "push_logs": [_stamp(row) for row in logs],
        "push_total": log_total,
        "push_page": log_page,
        "push_page_size": log_size,
    }


def get_settings(site_code: str) -> dict:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM site_settings WHERE site_code = %s",
            (site_code,),
        ).fetchone()
    if not row:
        raise KeyError(site_code)
    return {
        "site_code": row["site_code"],
        "sync_hour": row["sync_hour"],
        "sync_minute": row["sync_minute"],
        "batch_size": row["batch_size"],
        "retry_interval_hours": row["retry_interval_hours"],
        "timezone": row["timezone"],
    }


def update_settings(
    site_code: str,
    *,
    sync_hour: int,
    sync_minute: int,
    batch_size: int,
    retry_interval_hours: int,
) -> dict:
    with connect() as conn:
        conn.execute(
            """
            UPDATE site_settings
            SET sync_hour = %s,
                sync_minute = %s,
                batch_size = %s,
                retry_interval_hours = %s
            WHERE site_code = %s
            """,
            (sync_hour, sync_minute, batch_size, retry_interval_hours, site_code),
        )
        conn.commit()
    return get_settings(site_code)


def record_sync_run(
    site_code: str,
    connector_id: str | None,
    trigger: str,
    status: str,
    message: str,
    *,
    started_at: datetime | None = None,
) -> int:
    with connect() as conn:
        row = conn.execute(
            """
            INSERT INTO sync_runs (site_code, connector_id, trigger, status, message, started_at, finished_at)
            VALUES (%s, %s, %s, %s, %s, COALESCE(%s, NOW()), CASE WHEN %s = 'running' THEN NULL ELSE NOW() END)
            RETURNING id
            """,
            (site_code, connector_id, trigger, status, message, started_at, status),
        ).fetchone()
        if connector_id:
            conn.execute(
                """
                UPDATE connector_status
                SET last_sync_at = NOW(),
                    last_sync_status = %s,
                    last_sync_message = %s
                WHERE connector_id = %s
                """,
                (status, message[:500], connector_id),
            )
        conn.commit()
    return int(row["id"])


def update_sync_run_message(run_id: int, message: str) -> None:
    """Update only the progress message of a running sync run."""

    with connect() as conn:
        conn.execute(
            """
            UPDATE sync_runs
            SET message = %s
            WHERE id = %s AND status = 'running'
            """,
            (message[:1000], run_id),
        )
        conn.commit()


def finish_sync_run(run_id: int, status: str, message: str, connector_id: str | None) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE sync_runs
            SET status = %s, message = %s, finished_at = NOW()
            WHERE id = %s
            """,
            (status, message, run_id),
        )
        if connector_id:
            _write_connector_sync(conn, connector_id, status, message)
        conn.commit()


def note_connector_sync(connector_id: str, status: str, message: str) -> None:
    with connect() as conn:
        _write_connector_sync(conn, connector_id, status, message)
        conn.commit()


def _write_connector_sync(conn, connector_id: str, status: str, message: str) -> None:
    conn.execute(
        """
        UPDATE connector_status
        SET last_sync_at = NOW(),
            last_sync_status = %s,
            last_sync_message = %s
        WHERE connector_id = %s
        """,
        (status, message[:500], connector_id),
    )


def active_sync(site_code: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT id, connector_id, trigger, status, message, started_at,
                   (started_at < NOW() - INTERVAL '12 hours') AS stale
            FROM sync_runs
            WHERE site_code = %s AND status = 'running'
            ORDER BY started_at DESC
            LIMIT 1
            """,
            (site_code,),
        ).fetchone()
    return _stamp(row) if row else None


def claim_schedule(site_code: str, today: date) -> bool:
    with connect() as conn:
        row = conn.execute(
            """
            UPDATE site_settings
            SET last_scheduled_on = %s
            WHERE site_code = %s
              AND (last_scheduled_on IS NULL OR last_scheduled_on < %s)
            RETURNING site_code
            """,
            (today, site_code, today),
        ).fetchone()
        conn.commit()
    return row is not None


def due_sites(now: datetime) -> list[str]:
    local = now.astimezone(HONG_KONG)
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT site_code
            FROM site_settings
            WHERE sync_hour = %s AND sync_minute = %s
            """,
            (local.hour, local.minute),
        ).fetchall()
    claimed = []
    for row in rows:
        if claim_schedule(row["site_code"], local.date()):
            claimed.append(row["site_code"])
    return claimed


def upsert_pod_file(
    *,
    site_code: str,
    connector_id: str,
    source_file_id: str,
    file_name: str,
    relative_path: str,
    sha256: str | None,
    size_bytes: int | None,
) -> int:
    with connect() as conn:
        row = conn.execute(
            """
            INSERT INTO pod_files (
                site_code, connector_id, source_file_id, file_name,
                relative_path, sha256, size_bytes
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (connector_id, source_file_id) DO UPDATE SET
                file_name = EXCLUDED.file_name,
                relative_path = EXCLUDED.relative_path,
                sha256 = EXCLUDED.sha256,
                size_bytes = EXCLUDED.size_bytes,
                updated_at = NOW()
            RETURNING id
            """,
            (site_code, connector_id, source_file_id, file_name, relative_path, sha256, size_bytes),
        ).fetchone()
        conn.commit()
    return int(row["id"])


def mark_push_status(
    connector_id: str,
    source_file_id: str,
    status: str,
    picking_name: str,
) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE pod_files
            SET push_status = %s,
                odoo_picking_name = CASE
                    WHEN manual_bind THEN odoo_picking_name
                    WHEN %s <> '' THEN %s
                    ELSE odoo_picking_name
                END,
                updated_at = NOW()
            WHERE connector_id = %s
              AND source_file_id = %s
              AND manual_bind = FALSE
            """,
            (status, picking_name, picking_name, connector_id, source_file_id),
        )
        conn.commit()


def mark_file_pushed(file_id: int, picking_name: str = "") -> None:
    """Mark one file as pushed after an immediate single-item Odoo write."""

    picking = (picking_name or "").strip()
    with connect() as conn:
        conn.execute(
            """
            UPDATE pod_files
            SET push_status = 'pushed',
                push_reason = '',
                odoo_picking_name = CASE
                    WHEN manual_bind THEN odoo_picking_name
                    WHEN %s <> '' THEN %s
                    ELSE odoo_picking_name
                END,
                updated_at = NOW()
            WHERE id = %s
            """,
            (picking, picking, file_id),
        )
        conn.commit()


def insert_push_log(
    *,
    site_code: str,
    file_name: str,
    picking_name: str,
    trigger: str,
    status: str,
    message: str,
    origin_key: str | None,
    pod_file_id: int | None = None,
) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO push_logs (
                site_code, pod_file_id, file_name, odoo_picking_name,
                trigger, status, message, origin_key
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (origin_key) DO NOTHING
            """,
            (site_code, pod_file_id, file_name, picking_name, trigger, status, message, origin_key),
        )
        conn.commit()


def _schedule_text(code: str, reserved: bool, hour: int, minute: int, timezone: str) -> str:
    if reserved:
        return "接通前不会拉取"
    if code == "burger":
        return "不按点拉取。对方调用收文件接口时写入"
    return f"每天 {int(hour):02d}:{int(minute):02d}（{timezone}）拉取一次"


def _public_connector(row: dict) -> dict:
    code = row["code"]
    return {
        "id": row["id"],
        "site_code": row["site_code"],
        "code": code,
        "name": row["name"],
        "method": row["method"],
        "warehouse": row["warehouse"],
        "reserved": row["reserved"],
        "connected": not row["reserved"],
        "schedule": _schedule_text(
            code,
            row["reserved"],
            row["sync_hour"],
            row["sync_minute"],
            row["timezone"],
        ),
        "last_pull_label": "上次接收" if code == "burger" else "上次拉取",
        "last_sync_at": _iso(row["last_sync_at"]),
        "last_sync_status": row["last_sync_status"],
        "last_sync_message": row["last_sync_message"],
    }


def file_history(file_id: int) -> dict | None:
    row = get_file(file_id)
    if row is None:
        return None
    with connect() as conn:
        logs = conn.execute(
            """
            SELECT id, trigger, status, message, odoo_picking_name, created_at
            FROM push_logs
            WHERE pod_file_id = %s
            ORDER BY created_at DESC
            LIMIT 50
            """,
            (file_id,),
        ).fetchall()
    events = []
    if row.get("downloaded_at"):
        events.append({"at": _iso(row["downloaded_at"]), "kind": "下载", "message": "供应商文件已落到本系统"})
    if row.get("identify_status"):
        events.append({
            "at": _iso(row["updated_at"]),
            "kind": "识别",
            "message": row.get("identify_message") or row.get("identified_keys") or row.get("identify_status"),
        })
    for log in logs:
        events.append({
            "at": _iso(log["created_at"]),
            "kind": "推送",
            "message": (
                f"{_push_log_status_label(log['status'])} "
                f"{log['odoo_picking_name']} {log['message']}"
            ).strip(),
        })
    return {"file_id": file_id, "file_name": row["file_name"], "events": events}


def _push_log_status_label(status: str) -> str:
    return {
        "pushed": "已推送",
        "completed": "已完成",
        "skipped": "已跳过",
        "failed": "失败",
        "needs_review": "需人工处理",
        "pending": "待推送",
        "ok": "成功",
    }.get(status, status or "记录")


def _public_file(row: dict) -> dict:
    pushed = row["push_status"] == "pushed"
    return {
        "id": row["id"],
        "connector_id": row["connector_id"],
        "connector_name": row["connector_name"],
        "file_name": row["file_name"],
        "relative_path": row["relative_path"],
        "source_url": row.get("source_url") or "",
        "downloaded_at": _iso(row.get("downloaded_at")),
        "identified_key": row.get("identified_key") or "",
        "identified_key_type": row.get("identified_key_type") or "",
        "identified_keys": row.get("identified_keys") or "",
        "identify_status": row.get("identify_status") or "",
        "identify_message": row.get("identify_message") or "",
        "pushed": pushed,
        "push_status": row["push_status"],
        "push_reason": row.get("push_reason") or "",
        "odoo_picking_name": row["odoo_picking_name"],
        "manual_bind": row["manual_bind"],
        "can_rebind": not row["reserved"] and row["connector_id"] != "eu:westerman",
        "updated_at": _iso(row["updated_at"]),
    }


def _stamp(row: dict) -> dict:
    payload = dict(row)
    for key, value in list(payload.items()):
        if isinstance(value, datetime):
            payload[key] = _iso(value)
    return payload


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(HONG_KONG).strftime("%Y-%m-%d %H:%M")
