"""Platform HTTP protocol helpers for Odoo POD writes.

Builds ``POST /api/pod/trackings`` request bodies, maps HTTP responses to push
detail records, and executes a single item write. Orchestration, locking and
CLI entry points stay in ``odoo.push``.
"""
from __future__ import annotations

from datetime import datetime

from core.file_url import resolve_push_file_url
from odoo.push_rules import (
    _is_burger_payload_item,
    _payload_expected_delivery_type,
    _payload_lookup_key,
)


def _iso_to_odoo_datetime(iso_str: str | None) -> str | None:
    """Convert ISO datetime (e.g. 2025-12-17T08:59:37Z) to Odoo Datetime format."""
    if not iso_str:
        return None
    try:
        # Parse ISO format and output as YYYY-MM-DD HH:MM:SS (UTC)
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


def _http_tracking_body(full_cfg: dict, item: dict) -> tuple[dict, str | None]:
    """Build one POST /api/pod/trackings body from a ready payload item.

    CMC/EMTC/Westerman must send ``delivery_type`` and must never send
    ``allow_create``. Burger must send JSON boolean ``allow_create: true`` and
    must not send ``delivery_type``.
    """
    file_url, file_url_error, _source = resolve_push_file_url(
        full_cfg,
        local_path=item.get("local_path"),
        source_file_url=item.get("file_url"),
    )
    if not file_url:
        return {}, file_url_error or "missing local file_url"
    key_type, key_value = _payload_lookup_key(item)
    body: dict = {"pod_link": file_url}
    pod_time = _iso_to_odoo_datetime(item.get("source_modified_at"))
    if pod_time:
        body["pod_time"] = pod_time
    tracking_number = str(
        item.get("primary_tracking_number") or item.get("tracking_number") or ""
    ).strip()
    picking_name = str(
        item.get("primary_picking_name") or item.get("picking_name") or ""
    ).strip()
    if key_type == "tracking_number" and key_value:
        tracking_number = tracking_number or key_value
    elif key_type == "picking_name" and key_value:
        picking_name = picking_name or key_value
    if tracking_number:
        body["tracking_number"] = tracking_number
    if picking_name:
        body["picking_name"] = picking_name
    if _is_burger_payload_item(item):
        body["allow_create"] = True
    else:
        delivery_type = _payload_expected_delivery_type(full_cfg, item)
        if not delivery_type:
            return {}, "missing delivery_type"
        body["delivery_type"] = delivery_type
    return body, None


def _http_detail_from_response(item: dict, body: dict, response: dict) -> dict:
    from odoo.platform import as_int

    status_code = int(response.get("_http_status") or 0)
    result = str(
        response.get("result") or response.get("error") or response.get("message") or ""
    )
    tracking = response.get("tracking") if isinstance(response.get("tracking"), dict) else {}
    payload_key_type, payload_key_value = _payload_lookup_key(item)
    if payload_key_type in {"tracking_number", "picking_name"}:
        key_type = payload_key_type
        key_value = payload_key_value
    else:
        key_type = "tracking_number" if body.get("tracking_number") else "picking_name"
        key_value = body.get("tracking_number") or body.get("picking_name") or ""
    detail = {
        "payload_item_id": item.get("payload_item_id", ""),
        "source": item.get("source_name", "unknown"),
        "key_type": key_type,
        "key_value": key_value,
        "file_url": body.get("pod_link"),
        "status": "failed",
        "target_model": "stock.tracking",
        "target_id": as_int(tracking.get("id")) or None,
        "target_name": tracking.get("picking") or tracking.get("tracking_number"),
        "error": None,
        "retryable": False,
        "odoo_url": None,
        "transport": "http",
    }
    if "picking_updated" in response:
        detail["picking_updated"] = bool(response.get("picking_updated"))
    if result in {"created", "updated"} and status_code == 200:
        detail["status"] = "created_tracking" if result == "created" else "pushed_tracking"
    elif result == "unchanged" and status_code == 200:
        detail["status"] = "skipped_same"
    elif result == "ambiguous" or status_code == 409 and result != "create_not_allowed":
        if key_type == "tracking_number":
            detail["status"] = "multiple_tracking_matches"
        else:
            detail["status"] = "multiple_picking_matches"
        detail["error"] = "Odoo 返回多条匹配，需要人工处理"
        detail["target_id"] = response.get("tracking_ids") or response.get("picking_ids")
    elif result == "create_not_allowed":
        detail["status"] = "needs_review"
        detail["error"] = "出库单下没有跟踪记录，接口仅允许 Burger 新建"
    elif result == "not_found" or status_code == 404:
        detail["status"] = (
            "tracking_not_found" if key_type == "tracking_number" else "picking_not_found"
        )
        detail["retryable"] = True
        detail["error"] = "Odoo 里现在没有可写的出库单或跟踪记录"
    else:
        detail["status"] = "failed"
        detail["retryable"] = status_code >= 500 or status_code == 0
        detail["error"] = str(
            response.get("error") or response.get("message") or result or "write_failed"
        )
    return detail


def _push_payload_item_http(full_cfg: dict, item: dict, *, dry_run: bool, push_tracking) -> dict:
    from odoo.platform import OdooPlatformError

    key_type, key_value = _payload_lookup_key(item)
    source = item.get("source_name", "unknown")
    source_file_url = item.get("file_url", "")
    local_path = item.get("local_path", "")
    file_url, file_url_error, file_url_source = resolve_push_file_url(
        full_cfg,
        local_path=local_path,
        source_file_url=source_file_url,
    )
    detail = {
        "payload_item_id": item.get("payload_item_id", ""),
        "source": source,
        "key_type": key_type,
        "key_value": key_value,
        "file_url": file_url,
        "file_url_source": file_url_source,
        "source_file_url": source_file_url,
        "local_path": local_path,
        "status": "pending",
        "target_model": None,
        "target_id": None,
        "target_name": None,
        "error": None,
        "retryable": False,
        "transport": "http",
    }
    if item.get("_odoo_push_pool_key"):
        detail["pool_candidate_key"] = item["_odoo_push_pool_key"]
    if key_type not in {"tracking_number", "picking_name"}:
        detail["status"] = "missing_required"
        detail["error"] = "missing or invalid preferred_key_type"
        return detail
    if not key_value:
        detail["status"] = "missing_required"
        detail["error"] = "missing preferred_key"
        return detail
    if not file_url:
        detail["status"] = "missing_required"
        detail["error"] = file_url_error or "missing local file_url"
        # A later download can make the same payload safely retryable.
        detail["retryable"] = True
        return detail
    body, error = _http_tracking_body(full_cfg, item)
    if error:
        detail["status"] = "missing_required"
        detail["error"] = error
        return detail
    if dry_run:
        detail["status"] = "dry_run_tracking"
        detail["request"] = body
        return detail
    try:
        response = push_tracking(full_cfg, body)
    except OdooPlatformError as exc:
        response = {"_http_status": exc.status_code or 0, "error": str(exc)}
    except Exception as exc:  # transport edge cases still become one item failure
        response = {"_http_status": 0, "error": f"{type(exc).__name__}: {exc}"}
    mapped = _http_detail_from_response(item, body, response)
    detail.update(
        {
            "status": mapped["status"],
            "target_model": mapped.get("target_model"),
            "target_id": mapped.get("target_id"),
            "target_name": mapped.get("target_name"),
            "error": mapped.get("error"),
            "retryable": mapped.get("retryable") is True,
        }
    )
    if "picking_updated" in mapped:
        detail["picking_updated"] = mapped["picking_updated"]
    return detail
