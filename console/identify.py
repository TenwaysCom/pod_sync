"""重跑 POD 识别。只读本地文件名，不访问 Odoo，也不下载。

``on_ready_rows`` 回调由调用方注入，用来对本次新识别/变化的唯一 key 文件
触发单条即时回写；识别模块本身仍不直接访问 Odoo。
"""

from __future__ import annotations

import sys
import threading

from clients.cmc_onedrive.parse import parse_cmc
from clients.emtc_gdrive.parse import parse_emtc
from clients.westerman_api.parse import parse_westerman
from console.db import connect
from domain.identification import build_direct_push_decision
from clients.common.burger_parse import parse_burger

_lock = threading.Lock()
_state = {
    "running": False,
    "updated": 0,
    "processed": 0,
    "total": 0,
    "message": "",
    "site_code": "",
    "connector_id": None,
}

PARSERS = {
    "cmc": parse_cmc,
    "emtc": parse_emtc,
    "westerman": parse_westerman,
    "burger": parse_burger,
}


def document_kind(value: str) -> str:
    key = (value or "").upper()
    if "RET" in key:
        return "ret"
    if key.startswith("OTHER"):
        return "other"
    return "out"


def decide(pickings: list[str], trackings: list[str]) -> dict:
    decision = build_direct_push_decision(
        {
            "inferred_picking_names": pickings,
            "inferred_tracking_numbers": trackings,
        }
    )
    keys = list(decision.get("direct_split_pickings") or [])
    key_type = decision.get("preferred_key_type") or ""
    if keys:
        key_type = "picking_name"
    elif decision.get("preferred_key"):
        keys = [decision["preferred_key"]]
    status = decision.get("status") or "needs_review"
    if status == "ready" and len(keys) > 1:
        message = "多单：" + "、".join(keys)
    elif decision.get("reason_message"):
        message = {
            "NO_IDENTIFIER_FOUND": "没有识别到出库单号或运单号",
            "MULTIPLE_PICKING_CANDIDATES": "多个出库单号，无法确定唯一主键",
            "MULTIPLE_TRACKING_CANDIDATES": "多个运单号，无法确定唯一主键",
        }.get(decision.get("reason_code") or "", decision["reason_message"])
    else:
        message = keys[0] if keys else ""
    return {
        "status": status,
        "key_type": key_type,
        "key": keys[0] if keys else "",
        "keys": keys,
        "message": message,
    }


def identify_status() -> dict:
    return dict(_state)


def start_reidentify(
    site_code: str,
    connector_id: str | None,
    *,
    instant_push: bool = False,
) -> dict:
    """Start a manual filename re-identification pass.

    Manual re-identification is local-only by default. Immediate Odoo writes
    stay on the sync/new-file path so clicking this button cannot unexpectedly
    mutate Odoo.
    """

    with _lock:
        if _state["running"]:
            raise RuntimeError("识别正在跑")
        _state.update(
            running=True,
            updated=0,
            processed=0,
            total=0,
            message="正在按文件名重新识别",
            site_code=site_code,
            connector_id=connector_id,
        )
    thread = threading.Thread(
        target=_run,
        args=(site_code, connector_id),
        kwargs={"instant_push": instant_push},
        name="pod-reidentify",
        daemon=True,
    )
    thread.start()
    return {"ok": True, "status": "running", "message": _state["message"]}


def reidentify(
    site_code: str,
    connector_id: str | None = None,
    *,
    only_missing: bool = False,
    track_progress: bool = False,
    on_ready_rows=None,
) -> int:
    """Re-run filename parsing and only write rows whose result changed.

    ``only_missing`` is used after a sync so newly imported files (empty
    identify_status) are identified without re-parsing all 80k+ rows.
    ``on_ready_rows`` receives the rows that just became uniquely ready.
    """

    clauses = ["f.site_code = %s", "c.reserved = FALSE"]
    params: list = [site_code]
    if connector_id:
        clauses.append("f.connector_id = %s")
        params.append(connector_id)
    if only_missing:
        clauses.append("(f.identify_status IS NULL OR f.identify_status = '')")
    sql = f"""
        SELECT f.id, f.site_code, f.connector_id, c.code AS connector_code,
               c.warehouse, f.source_file_id, f.file_name, f.relative_path,
               f.source_url, f.downloaded_at, f.odoo_picking_name,
               f.identified_key, f.identified_key_type, f.identified_keys,
               f.identify_status, f.identify_message, f.manual_bind
        FROM pod_files f
        JOIN connectors c ON c.id = f.connector_id
        WHERE {' AND '.join(clauses)}
        ORDER BY f.id
    """
    with connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    total = len(rows)
    if track_progress:
        _state.update(total=total, processed=0, updated=0)
    updates = []
    ready_rows: list[dict] = []
    processed = 0
    for row in rows:
        processed += 1
        parser = PARSERS.get(row["connector_code"])
        if parser is None:
            continue
        record = {
            "file_name": row["file_name"],
            "source_path": row["relative_path"],
            "local_path": row["relative_path"],
        }
        if row["connector_code"] == "burger":
            record["shipment_reference"] = row["odoo_picking_name"]
        pickings, trackings, _rest = parser(record)
        result = decide(list(pickings), list(trackings))
        values = (
            result["key"],
            result["key_type"],
            "|".join(result["keys"]),
            result["status"],
            result["message"][:500],
        )
        current = (
            row["identified_key"] or "",
            row["identified_key_type"] or "",
            row["identified_keys"] or "",
            row["identify_status"] or "",
            row["identify_message"] or "",
        )
        if values != current:
            updates.append((*values, row["id"]))
            if (
                result["status"] == "ready"
                and result["key_type"] in {"tracking_number", "picking_name"}
                and result["key"]
                and len(result["keys"]) == 1
            ):
                ready_rows.append(
                    {
                        "id": row["id"],
                        "site_code": row["site_code"],
                        "connector_id": row["connector_id"],
                        "connector_code": row["connector_code"],
                        "warehouse": row["warehouse"],
                        "source_file_id": row["source_file_id"],
                        "file_name": row["file_name"],
                        "relative_path": row["relative_path"],
                        "source_url": row["source_url"],
                        "downloaded_at": row["downloaded_at"],
                        "identified_key": result["key"],
                        "identified_key_type": result["key_type"],
                        "identified_keys": "|".join(result["keys"]),
                        "identify_status": result["status"],
                        "manual_bind": bool(row["manual_bind"]),
                    }
                )
        if track_progress and processed % 1000 == 0:
            _state.update(processed=processed, updated=len(updates))
    if track_progress:
        _state.update(processed=processed, updated=len(updates))
    if not updates:
        return 0
    statement = """
        UPDATE pod_files
        SET identified_key = %s,
            identified_key_type = %s,
            identified_keys = %s,
            identify_status = %s,
            identify_message = %s,
            updated_at = NOW()
        WHERE id = %s
    """
    with connect() as conn:
        with conn.cursor() as cur:
            cur.executemany(statement, updates)
        conn.commit()
    if ready_rows and on_ready_rows is not None:
        try:
            on_ready_rows(ready_rows)
        except Exception as exc:
            print(
                f"[identify] ready callback failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )
    return len(updates)


def _run(
    site_code: str,
    connector_id: str | None,
    *,
    instant_push: bool = False,
) -> None:
    instant_stats: dict = {}
    on_ready = None

    if instant_push:

        def on_ready(rows: list[dict]) -> None:
            from console.instant_push import instant_push_rows, summarize_instant_push

            stats = instant_push_rows(
                rows,
                site_code=site_code,
                progress=lambda message: _state.update(message=message),
            )
            instant_stats.update(stats)
            note = summarize_instant_push(stats)
            if note:
                _state.update(message=note.lstrip("；"))

    try:
        changed = reidentify(
            site_code,
            connector_id,
            track_progress=True,
            on_ready_rows=on_ready,
        )
        processed = int(_state.get("processed") or 0)
        if processed:
            message = f"已识别 {processed} 个文件，更新 {changed} 个"
        else:
            message = "没有需要识别的文件"
        if not instant_push:
            message += "（仅本地，不回写 Odoo）"
        updated = changed
    except Exception as exc:
        updated = 0
        message = str(exc)[:500]
    if instant_stats:
        from console.instant_push import summarize_instant_push

        message = (message + summarize_instant_push(instant_stats))[:1000]
    with _lock:
        _state.update(running=False, updated=updated, message=message)
