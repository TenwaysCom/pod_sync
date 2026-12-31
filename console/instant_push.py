"""单条即时回写 Odoo。

新文件识别出唯一 key（运单号 / 出库单号）后，直接用 QueryDeluxe 的定向
过滤查询（``pod_scope_trackings(tracking=...)`` / ``pod_scope_pickings(name=...)``）
确认线上目标唯一，随后立刻调用 ``POST /api/pod/trackings``。整个过程
不依赖 Odoo 对账缓存和定时整池评估。

任何无法确认唯一或写入失败的情况都不改动本地「已完成」状态，直接放回
定时整池逻辑处理。Westerman 仍需经过拉取池 gate，Burger 有独立的收文件
即时推送，因此这里只处理 CMC / EMTC。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from clients.common.sync_integrity import ODOO_MUTATION_LOCK_PATH, exclusive_file_lock
from console.db import connect
from console.repository import insert_push_log, mark_file_pushed
from core.paths import DEFAULT_SYNC_CONFIG_REL, resolve_storage_dir
from odoo.platform import (
    OdooPlatformError,
    active_environment,
    fetch_scope_pickings,
    fetch_scope_trackings,
    push_tracking,
)
from odoo.push import (
    POD_INDEX_SUCCESS_STATUSES,
    _display_picking_name_for_search,
    _http_detail_from_response,
    _http_tracking_body,
    _payload_lookup_key,
    get_odoo_cfg,
    load_config,
)
from odoo.reconcile_cache import resolve_source_delivery_types

INSTANT_CONNECTORS = {
    "cmc": {"provider": "cmc", "source_type": "onedrive", "warehouse": "CMC"},
    "emtc": {"provider": "emtc", "source_type": "gdrive", "warehouse": "EMTC"},
}
LOCAL_SIBLING_CONNECTORS = ("eu:cmc", "eu:emtc", "eu:westerman")
SUCCESS_OUTCOMES = {
    "created_tracking": "created",
    "pushed_tracking": "updated",
    "skipped_same": "unchanged",
}


def _fresh_stats() -> dict:
    return {
        "eligible": 0,
        "attempted": 0,
        "success": 0,
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "deferred": 0,
        "skipped": 0,
    }


def summarize_instant_push(stats: dict | None) -> str:
    """Return one short sync-message sentence for the instant push outcome."""

    if not isinstance(stats, dict):
        return ""
    success = int(stats.get("success") or 0)
    fallback = int(stats.get("deferred") or 0) + int(stats.get("skipped") or 0)
    if not success and not fallback:
        return ""
    parts = []
    if success:
        parts.append(
            f"成功 {success} 条（新写 {int(stats.get('created') or 0)}，"
            f"覆盖 {int(stats.get('updated') or 0)}，"
            f"未变 {int(stats.get('unchanged') or 0)}）"
        )
    if fallback:
        parts.append(f"回退定时 {fallback} 条")
    return "；即时回写 Odoo：" + "，".join(parts)


def _report(progress, message: str) -> None:
    if progress is None:
        return
    try:
        progress(message)
    except Exception:
        pass


def _iso_utc(value) -> str | None:
    if value in (None, ""):
        return None
    if hasattr(value, "astimezone"):
        parsed = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    else:
        text = str(value).strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
    return (
        parsed.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _odoo_picking_name(value: str) -> str:
    raw = str(value or "").strip()
    if "/" in raw:
        return raw
    return _display_picking_name_for_search(raw) or raw


def _manifest_path(storage_root: Path, row: dict, spec: dict) -> Path:
    warehouse = str(row.get("warehouse") or "").strip() or spec["warehouse"]
    return storage_root / "_integrity" / warehouse / f"{spec['source_type']}.jsonl"


def _load_manifest_records(
    candidates: list[tuple],
    storage_root: Path,
) -> dict[tuple[str, str], dict]:
    """Load only the manifest rows needed for this batch.

    Manifest files are large (tens of MB); scanning the raw text for the target
    ``source_file_id`` substrings avoids JSON-decoding ~200k unrelated lines.
    """

    requests: dict[Path, tuple[str, set[str]]] = {}
    for row, spec, _key_type, _key in candidates:
        source_file_id = str(row.get("source_file_id") or "").strip()
        if not source_file_id:
            continue
        path = _manifest_path(storage_root, row, spec)
        existing = requests.get(path)
        if existing is None:
            requests[path] = (spec["source_type"], {source_file_id})
        else:
            existing[1].add(source_file_id)
    records: dict[tuple[str, str], dict] = {}
    recency: dict[tuple[str, str], tuple] = {}
    for path, (source_type, ids) in requests.items():
        try:
            fh = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line_number, line in enumerate(fh, start=1):
                if not line.strip():
                    continue
                if not any(token in line for token in ids):
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                source_file_id = str(record.get("source_file_id") or "").strip()
                if source_file_id not in ids:
                    continue
                key = (source_type, source_file_id)
                stamp = (
                    str(record.get("downloaded_at") or ""),
                    str(record.get("source_modified_time") or ""),
                    line_number,
                )
                if key not in records or stamp >= recency[key]:
                    records[key] = record
                    recency[key] = stamp
    return records


def _has_local_sibling(row: dict, key: str) -> bool:
    """Skip when another local ready file claims the same Odoo lookup key.

    Multiple documents for one target need the deterministic latest-document
    coalescing and cross-source conflict checks in the scheduled pool. Any
    doubt about local DB state also falls back to that pool.
    """

    try:
        with connect() as conn:
            found = conn.execute(
                """
                SELECT 1
                FROM pod_files
                WHERE site_code = %s
                  AND id <> %s
                  AND identify_status = 'ready'
                  AND connector_id = ANY(%s)
                  AND (
                      identified_key = %s
                      OR %s = ANY(string_to_array(identified_keys, '|'))
                  )
                LIMIT 1
                """,
                (
                    str(row.get("site_code") or "eu"),
                    int(row.get("id") or 0),
                    list(LOCAL_SIBLING_CONNECTORS),
                    key,
                    key,
                ),
            ).fetchone()
    except Exception:
        return True
    return bool(found)


def _build_item(
    row: dict,
    spec: dict,
    manifest_record: dict | None,
    storage_root: Path,
) -> tuple[dict | None, bool]:
    key_type = str(row.get("identified_key_type") or "")
    key = str(row.get("identified_key") or "").strip()
    warehouse = str(row.get("warehouse") or "").strip() or spec["warehouse"]
    if manifest_record is not None:
        try:
            from console.push_payload import build_payload_items_for_record

            decision, items = build_payload_items_for_record(
                manifest_record,
                source_name=warehouse,
                source_type=spec["source_type"],
            )
        except Exception:
            return None, False
        if (
            decision.get("status") != "ready"
            or decision.get("direct_split_pickings")
            or len(items) != 1
        ):
            return None, False
        item = items[0]
        if (
            item.get("identifier_status") != "ready"
            or item.get("preferred_key_type") != key_type
            or item.get("preferred_key") != key
        ):
            return None, False
        return item, True

    # No manifest record: still allow the single-item write using the
    # pod_files row. The item is not written into the scheduled push pool
    # because its fingerprint cannot be guaranteed to match the full payload.
    relative_path = str(row.get("relative_path") or "").strip()
    if not relative_path:
        return None, False
    local_path = storage_root / relative_path
    if not local_path.is_file():
        return None, False
    source_file_id = str(row.get("source_file_id") or "").strip()
    item = {
        "payload_item_id": f"{source_file_id or row.get('id')}::{key}",
        "identifier_status": "ready",
        "preferred_key_type": key_type,
        "preferred_key": key,
        "primary_picking_name": key if key_type == "picking_name" else None,
        "primary_tracking_number": key if key_type == "tracking_number" else None,
        "picking_name": key if key_type == "picking_name" else None,
        "tracking_number": key if key_type == "tracking_number" else None,
        "source_name": warehouse,
        "source_type": spec["source_type"],
        "source_file_id": source_file_id,
        "source_path": relative_path,
        "file_name": row.get("file_name") or local_path.name,
        "file_url": row.get("source_url") or "",
        "local_path": str(local_path),
        "source_modified_at": _iso_utc(row.get("downloaded_at")),
    }
    return item, False


def _lookup_unique_online(
    full_cfg: dict,
    item: dict,
    delivery_type: str,
) -> dict | None:
    key_type, key_value = _payload_lookup_key(item)
    if key_type == "tracking_number":
        rows = fetch_scope_trackings(
            full_cfg,
            delivery_type=delivery_type,
            tracking=str(key_value or ""),
        )
    elif key_type == "picking_name":
        rows = fetch_scope_pickings(
            full_cfg,
            delivery_type=delivery_type,
            name=_odoo_picking_name(str(key_value or "")),
        )
    else:
        return None
    matches = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        row_delivery_type = str(row.get("delivery_type") or "").strip().lower()
        if delivery_type and row_delivery_type and row_delivery_type != delivery_type.lower():
            continue
        matches.append(row)
    if len(matches) != 1:
        return None
    return matches[0]


def _mark_pool_completed(
    full_cfg: dict,
    item: dict,
    status: str,
    *,
    config_path: str = DEFAULT_SYNC_CONFIG_REL,
) -> None:
    try:
        from odoo.push import _prepare_push_pool_candidates
        from odoo.push_pool import OdooPushPool, resolve_push_pool_settings

        settings = resolve_push_pool_settings(full_cfg, config_path=config_path)
        if not settings.get("enabled"):
            return
        candidates = _prepare_push_pool_candidates([item], full_cfg)
        if len(candidates) != 1:
            return
        candidate = candidates[0]
        pool = OdooPushPool(settings["pool_path"])
        generation = pool.current_generation() or "instant"
        pool.refresh_candidates([candidate], generation=generation)
        pool.set_evaluation(
            candidate["candidate_key"],
            state="completed",
            status=status,
            delay_seconds=settings["completed_audit_seconds"],
        )
    except Exception as exc:
        print(
            f"[instant-push] pool update failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )


def _record_success(
    *,
    full_cfg: dict,
    env: dict,
    row: dict,
    item: dict,
    response: dict,
    mapped: dict,
    outcome: str,
    manifest_backed: bool,
    config_path: str,
) -> None:
    key_type, key_value = _payload_lookup_key(item)
    picking_name = (
        str(item.get("preferred_key") or "") if key_type == "picking_name" else ""
    )
    tracking = response.get("tracking") if isinstance(response.get("tracking"), dict) else {}
    try:
        mark_file_pushed(int(row["id"]), picking_name)
    except Exception as exc:
        print(
            f"[instant-push] local status update failed for file {row.get('id')}: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
    target_label = str(mapped.get("target_name") or key_value or "")
    result_code = str(response.get("result") or mapped.get("status") or outcome)
    message = f"即时回写 Odoo（{env.get('label') or env.get('name') or ''}）：{result_code}"
    if target_label:
        message += f" {target_label}"
    try:
        insert_push_log(
            site_code=str(row.get("site_code") or "eu"),
            file_name=str(row.get("file_name") or ""),
            picking_name=picking_name or str(tracking.get("picking") or ""),
            trigger="instant",
            status="pushed",
            message=message[:500],
            origin_key=None,
            pod_file_id=int(row["id"]) if row.get("id") is not None else None,
        )
    except Exception as exc:
        print(
            f"[instant-push] history log failed for file {row.get('id')}: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
    if manifest_backed:
        _mark_pool_completed(
            full_cfg,
            item,
            str(mapped.get("status") or "pushed_tracking"),
            config_path=config_path,
        )


def _instant_push_one(
    *,
    full_cfg: dict,
    env: dict,
    row: dict,
    spec: dict,
    key_type: str,
    key: str,
    delivery_types: dict[str, str],
    storage_root: Path,
    manifest_record: dict | None,
    config_path: str,
) -> str:
    provider = spec["provider"]
    delivery_type = str(delivery_types.get(provider) or "").strip().lower()
    if not delivery_type:
        return "deferred"
    item, manifest_backed = _build_item(row, spec, manifest_record, storage_root)
    if item is None:
        return "deferred"
    item_key_type, item_key = _payload_lookup_key(item)
    if (
        item_key_type not in {"tracking_number", "picking_name"}
        or not item_key
        or item_key_type != key_type
        or str(item.get("preferred_key") or "") != key
    ):
        return "deferred"
    try:
        target = _lookup_unique_online(full_cfg, item, delivery_type)
    except OdooPlatformError as exc:
        print(
            f"[instant-push] lookup failed for {row.get('file_name')}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return "deferred"
    except Exception as exc:
        print(
            f"[instant-push] lookup error for {row.get('file_name')}: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return "deferred"
    if target is None:
        return "deferred"
    body, error = _http_tracking_body(full_cfg, item)
    if error or not body:
        return "deferred"
    with exclusive_file_lock(ODOO_MUTATION_LOCK_PATH):
        try:
            response = push_tracking(full_cfg, body)
        except OdooPlatformError as exc:
            print(
                f"[instant-push] write failed for {row.get('file_name')}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return "deferred"
        except Exception as exc:
            print(
                f"[instant-push] write error for {row.get('file_name')}: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return "deferred"
        mapped = _http_detail_from_response(item, body, response)
        status = str(mapped.get("status") or "")
        if status not in POD_INDEX_SUCCESS_STATUSES:
            print(
                f"[instant-push] Odoo rejected {row.get('file_name')}: "
                f"status={status} http={response.get('_http_status') or 0}",
                file=sys.stderr,
                flush=True,
            )
            return "deferred"
        outcome = SUCCESS_OUTCOMES.get(status, "updated")
        _record_success(
            full_cfg=full_cfg,
            env=env,
            row=row,
            item=item,
            response=response,
            mapped=mapped,
            outcome=outcome,
            manifest_backed=manifest_backed,
            config_path=config_path,
        )
        return outcome


def instant_push_rows(
    rows: list[dict],
    *,
    site_code: str = "eu",
    config_path: str = DEFAULT_SYNC_CONFIG_REL,
    progress=None,
) -> dict:
    """Try one immediate single-item Odoo push per newly identified row.

    Returns counters; failures and doubts simply stay on the scheduled pool
    path without modifying local push state.
    """

    stats = _fresh_stats()
    if not rows or site_code != "eu":
        return stats
    normalized_rows = [dict(row) for row in rows if isinstance(row, dict)]
    if not normalized_rows:
        return stats
    try:
        full_cfg = load_config(config_path)
    except Exception:
        stats["deferred"] += len(normalized_rows)
        return stats
    try:
        env = active_environment(full_cfg)
    except Exception:
        env = None
    odoo_cfg = get_odoo_cfg(full_cfg)
    if (
        odoo_cfg.get("enabled") is not True
        or env is None
        or not env.get("api_token")
        or not env.get("app_key")
        or not env.get("app_secret")
    ):
        stats["deferred"] += len(normalized_rows)
        return stats
    try:
        delivery_types = resolve_source_delivery_types(full_cfg)
        storage_root = resolve_storage_dir(config_path)
    except Exception:
        stats["deferred"] += len(normalized_rows)
        return stats

    candidates: list[tuple[dict, dict, str, str]] = []
    for row in normalized_rows:
        if row.get("manual_bind"):
            stats["skipped"] += 1
            continue
        code = str(row.get("connector_code") or "").strip().lower()
        spec = INSTANT_CONNECTORS.get(code)
        if spec is None:
            stats["skipped"] += 1
            continue
        key_type = str(row.get("identified_key_type") or "")
        key = str(row.get("identified_key") or "").strip()
        keys = [
            part.strip()
            for part in str(row.get("identified_keys") or "").split("|")
            if part.strip()
        ]
        if (
            str(row.get("identify_status") or "") != "ready"
            or key_type not in {"tracking_number", "picking_name"}
            or not key
            or len(keys) != 1
            or keys[0] != key
        ):
            stats["skipped"] += 1
            continue
        if _has_local_sibling(row, key):
            stats["skipped"] += 1
            continue
        candidates.append((row, spec, key_type, key))
    stats["eligible"] = len(candidates)
    if not candidates:
        return stats

    manifest_records = _load_manifest_records(candidates, storage_root)
    total = len(candidates)
    for index, (row, spec, key_type, key) in enumerate(candidates, start=1):
        _report(progress, f"正在即时回写 Odoo（{index}/{total}）…")
        stats["attempted"] += 1
        source_file_id = str(row.get("source_file_id") or "").strip()
        try:
            outcome = _instant_push_one(
                full_cfg=full_cfg,
                env=env,
                row=row,
                spec=spec,
                key_type=key_type,
                key=key,
                delivery_types=delivery_types,
                storage_root=storage_root,
                manifest_record=manifest_records.get((spec["source_type"], source_file_id)),
                config_path=config_path,
            )
        except Exception as exc:
            print(
                f"[instant-push] unexpected error for {row.get('file_name')}: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            outcome = "deferred"
        if outcome in {"created", "updated", "unchanged"}:
            stats["success"] += 1
            stats[outcome] += 1
        else:
            stats["deferred"] += 1
    return stats
