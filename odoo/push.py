#!/usr/bin/env python3
"""Odoo 推送门面与批次编排。所有写入都通过平台 HTTP 接口 POST /api/pod/trackings 完成。

All POD data is written to stock.tracking (from tw_stock_tracking module).
The Odoo platform API matches one tracking row by tracking_number or
picking_name and applies the full POD state; picking aggregation is performed
by Odoo when every tracking row on that picking has a POD.

HTTP protocol construction/response mapping lives in ``odoo.client``; candidate
coalescing, pool gating and evaluation rules live in ``odoo.push_rules``. This
module keeps configuration, file locking, batch/single execution entry points,
preflight and compatibility exports for console callers and tests.

Usage:
    python -m odoo.push --config config.local.json --payload <odoo_backfill_payload.json> --dry-run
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

from clients.common.sync_integrity import ODOO_MUTATION_LOCK_PATH, exclusive_file_lock
from core.file_url import (
    explain_local_file_url_failure,
    get_local_file_url,
    resolve_push_file_url,
)
from core.signed_urls import redact_sensitive_data, redact_sensitive_text
from odoo.client import (
    _http_detail_from_response,
    _http_tracking_body,
    _iso_to_odoo_datetime,
    _push_payload_item_http,
)
from odoo.push_rules import (
    _cached_unique_target_has_exact_pod_url,
    _coalesce_push_items,
    _cross_source_conflict_detail,
    _display_picking_name_for_search,
    _evaluate_push_pool_candidate,
    _failed_push_result,
    _filter_westerman_items_by_pool,
    _finalize_push_results,
    _is_burger_payload_item,
    _is_cross_source_conflict,
    _is_westerman_payload_item,
    _item_matches_excluded_source,
    _looks_like_westerman_single_push,
    _merge_phase_westerman_gate_evidence,
    _merge_push_pool_summary,
    _new_push_results,
    _payload_document_sort_key,
    _payload_document_uid,
    _payload_expected_delivery_type,
    _payload_lookup_key,
    _payload_provider_identity,
    _prepare_push_pool_candidates,
    _push_pool_generation,
    _push_progress,
    _push_resolution_maps,
    _record_cross_source_conflict,
    _record_push_payload_detail,
    _refresh_incremental_push_plan,
    _tracking_has_complete_target_pod,
    get_odoo_cfg,
    payload_item_has_same_target_pod_url,
)


POD_INDEX_SUCCESS_STATUSES = {"pushed_tracking", "created_tracking", "skipped_same"}
ODOO_PUSH_LOCK_PATH = ODOO_MUTATION_LOCK_PATH


class _RedactingTee:
    """Mirror stdout to a file without persisting signed URL credentials."""

    def __init__(self, stdout, fh):
        self.stdout = stdout
        self.fh = fh

    def write(self, data):
        safe_data = redact_sensitive_text(data)
        result = self.stdout.write(safe_data)
        self.fh.write(safe_data)
        self.fh.flush()
        return result

    def flush(self):
        self.stdout.flush()
        self.fh.flush()


def load_config(config_path: str) -> dict:
    from core.config import load_project_config

    return load_project_config(config_path)[1]


def _utc_now_str() -> str:
    """Return current UTC time in Odoo Datetime format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _record_successful_single_push_in_index(
    *,
    result: dict,
    match_key: str,
    match_key_type: str,
    file_url: str,
    picking_id: int | None = None,
):
    if result.get("status") not in POD_INDEX_SUCCESS_STATUSES or not file_url:
        return
    try:
        from odoo.pull import update_saved_index

        tracking_number = match_key if match_key_type == "tracking_number" else None
        picking_name = match_key if match_key_type == "picking_name" else None
        target_name = result.get("target_name")
        if target_name and match_key_type == "picking_name":
            tracking_number = target_name
        elif target_name and match_key_type == "tracking_number":
            tracking_number = tracking_number or target_name

        def apply_update(index):
            index.add_row(
                tracking_number=tracking_number,
                picking_name=picking_name,
                pod_link=file_url,
                source_model="local_push",
            )
            index.updated_at = _utc_now_iso()

        if picking_id:
            update_saved_index(
                apply_update,
                coverage_picking_id=int(picking_id),
            )
        else:
            update_saved_index(apply_update)
    except Exception as exc:
        result["index_update_error"] = str(exc)


def build_payload_push_summary(
    *,
    config_path: str,
    payload_path: str,
    existing_index,
    source_filter: str | None = None,
) -> dict:
    """Build the non-mutating push-page counters from the real push gates.

    The UI must not count raw Phase documents as Odoo write targets. Apply the
    Westerman pool gate first, coalesce documents that share one singular
    ``stock.tracking.pod_link`` target, and only then compare the exact resolved
    target URL with the saved Odoo index.
    """

    full_cfg = load_config(config_path)
    payload = json.loads(Path(payload_path).read_text(encoding="utf-8"))
    items = [
        item
        for item in payload.get("items", [])
        if item.get("identifier_status") == "ready"
    ]
    if source_filter:
        items = [item for item in items if item.get("source_name") == source_filter]
    input_total = len(items)

    items, westerman_pool_filtered, westerman_gate = (
        _filter_westerman_items_by_pool(items, full_cfg, config_path)
    )
    westerman_pool_filtered, westerman_gate = (
        _merge_phase_westerman_gate_evidence(
            payload_path=payload_path,
            filtered_count=westerman_pool_filtered,
            gate=westerman_gate,
        )
    )
    eligible_document_count = len(items)
    selected_items, superseded_details = _coalesce_push_items(items)

    existing_count = 0
    cross_source_conflict_count = 0
    for item in selected_items:
        if _is_cross_source_conflict(item):
            cross_source_conflict_count += 1
            continue
        if payload_item_has_same_target_pod_url(item, existing_index, full_cfg):
            existing_count += 1

    selected_target_count = len(selected_items)
    summary = {
        "input_total": input_total,
        "eligible_document_count": eligible_document_count,
        "selected_target_count": selected_target_count,
        "coalesced_count": len(superseded_details),
        "superseded_count": len(superseded_details),
        "cross_source_conflict_count": cross_source_conflict_count,
        "manual_review_count": cross_source_conflict_count,
        "existing_count": existing_count,
        "missing_count": selected_target_count - existing_count,
        "pending_write_count": selected_target_count - existing_count,
        "westerman_pool_gate_status": westerman_gate.get("status", "unknown"),
        "westerman_pool_filtered": westerman_pool_filtered,
    }
    for key in (
        "candidate_refresh_status",
        "candidate_refresh_updated_at",
        "candidate_refresh_age_seconds",
        "candidate_refresh_max_age_hours",
    ):
        if key in westerman_gate:
            summary[f"westerman_{key}"] = westerman_gate[key]
    return summary


def _push_payload_http(
    *,
    config_path: str,
    payload_path: str,
    full_cfg: dict,
    dry_run: bool,
    limit: int,
    source_filter: str | None,
    excluded_source_types: set[str] | None,
    missing_only: bool = False,
    incremental_pool: bool = False,
    skip_existing: bool = True,
    progress=None,
) -> dict:
    payload = json.loads(Path(payload_path).read_text(encoding="utf-8"))
    items = [item for item in payload.get("items", []) if item.get("identifier_status") == "ready"]
    if source_filter:
        items = [item for item in items if item.get("source_name") == source_filter]
    input_total = len(items)
    source_excluded_items = []
    if excluded_source_types:
        excluded = {str(value).strip() for value in excluded_source_types if str(value).strip()}
        source_excluded_items = [
            item for item in items if _item_matches_excluded_source(item, excluded)
        ]
        items = [item for item in items if not _item_matches_excluded_source(item, excluded)]

    items, westerman_pool_filtered, westerman_gate = (
        _filter_westerman_items_by_pool(items, full_cfg, config_path)
    )
    westerman_pool_filtered, westerman_gate = _merge_phase_westerman_gate_evidence(
        payload_path=payload_path,
        filtered_count=westerman_pool_filtered,
        gate=westerman_gate,
    )
    eligible_document_count = len(items)
    items, superseded_details = _coalesce_push_items(items)
    selected_target_count = len(items)

    results = _new_push_results(0, westerman_pool_filtered, westerman_gate)
    results["input_total"] = input_total
    results["eligible_document_count"] = eligible_document_count
    results["selected_target_count"] = selected_target_count
    results["coalesced_count"] = len(superseded_details)
    results["superseded_count"] = len(superseded_details)
    results["cross_source_conflict_count"] = 0
    results["source_excluded"] = len(source_excluded_items)
    results["details"].extend(superseded_details)
    if not items:
        return results

    pool_context = None
    if incremental_pool:
        if dry_run:
            return _failed_push_result(
                "incremental Odoo push pool cannot be used with dry_run"
            )
        if missing_only:
            return _failed_push_result(
                "incremental Odoo push pool cannot be combined with missing_only"
            )
        plan = _refresh_incremental_push_plan(
            config_path=config_path,
            payload_path=payload_path,
            payload=payload,
            items=items,
            full_cfg=full_cfg,
            limit=limit,
            claim=True,
            progress=progress,
        )
        if plan is not None:
            claimed_items = []
            for candidate in plan["claimed"]:
                item = dict(candidate["item"])
                item["_odoo_push_pool_key"] = candidate["candidate_key"]
                claimed_items.append(item)
            items = claimed_items
            pool_context = {
                "pool": plan["pool"],
                "settings": plan["settings"],
                "lease_owner": plan["lease_owner"],
                "generation": plan["generation"],
                "refresh_stats": plan["refresh_stats"],
                "cache_stats": plan["cache_stats"],
                "evaluated_count": plan["evaluated_count"],
                "claimed_count": plan["claimed_count"],
                "recovered_lease_count": plan["recovered_lease_count"],
            }
            results["total"] = len(items)
            if not items:
                return _merge_push_pool_summary(
                    _finalize_push_results(results),
                    pool=plan["pool"],
                    generation=plan["generation"],
                    refresh_stats=plan["refresh_stats"],
                    cache_stats=plan["cache_stats"],
                    evaluated_count=plan["evaluated_count"],
                    claimed_count=plan["claimed_count"],
                    recovered_lease_count=plan["recovered_lease_count"],
                )

    missing_only_skipped = 0
    if missing_only and items:
        try:
            from odoo.reconcile_cache import (
                load_cached_push_resolution_state,
                refresh_reconcile_cache,
            )

            refresh_reconcile_cache(config_path=config_path, full_cfg=full_cfg, progress=progress)
            snapshot = load_cached_push_resolution_state(
                config_path=config_path,
                full_cfg=full_cfg,
            )
            if not snapshot.get("available"):
                raise RuntimeError("Odoo reconcile cache is not available")
            maps = _push_resolution_maps(snapshot)
            filtered_items = []
            for item in items:
                if _cached_unique_target_has_exact_pod_url(
                    item,
                    full_cfg=full_cfg,
                    maps=maps,
                ):
                    missing_only_skipped += 1
                    continue
                filtered_items.append(item)
            items = filtered_items
        except Exception as exc:
            print(
                "[MISSING_ONLY] Warning: reconcile cache unavailable; "
                f"keeping all items for the Odoo API: {exc}"
            )

    if limit > 0 and pool_context is None:
        items = items[:limit]
    results["total"] = len(items)
    results["skipped_existing"] = missing_only_skipped
    if not items:
        return _finalize_push_results(results)

    from odoo.platform import push_tracking

    total_items = len(items)
    _push_progress(progress, f"正在写入 Odoo（共 {total_items} 条）…")
    for index, item in enumerate(items, start=1):
        if index > 1 and (index % 10 == 0 or index == total_items):
            _push_progress(progress, f"正在写入 Odoo（{index}/{total_items}）…")
        if _is_cross_source_conflict(item):
            _record_cross_source_conflict(results, item)
            continue
        detail = _push_payload_item_http(
            full_cfg,
            item,
            dry_run=dry_run,
            push_tracking=push_tracking,
        )
        _record_push_payload_detail(results, detail)

    finalized = _finalize_push_results(results)
    if pool_context:
        details_by_key = {
            detail.get("pool_candidate_key"): detail
            for detail in results.get("details", [])
            if detail.get("pool_candidate_key")
        }
        for item in items:
            candidate_key = item.get("_odoo_push_pool_key")
            if not candidate_key:
                continue
            detail = details_by_key.get(candidate_key) or {
                "status": "failed",
                "retryable": True,
            }
            status = str(detail.get("status") or "failed")
            pool_status = (
                "not_found"
                if status in {"tracking_not_found", "picking_not_found"}
                else status
            )
            pool_context["pool"].finish_claim(
                candidate_key,
                lease_owner=pool_context["lease_owner"],
                status=pool_status,
                retryable=detail.get("retryable") is True,
                settings=pool_context["settings"],
            )
        return _merge_push_pool_summary(
            finalized,
            pool=pool_context["pool"],
            generation=pool_context["generation"],
            refresh_stats=pool_context["refresh_stats"],
            cache_stats=pool_context["cache_stats"],
            evaluated_count=pool_context["evaluated_count"],
            claimed_count=pool_context["claimed_count"],
            recovered_lease_count=pool_context["recovered_lease_count"],
        )
    return finalized


def _push_payload_unlocked(
    *,
    config_path: str,
    payload_path: str,
    dry_run: bool = False,
    limit: int = 0,
    source_filter: str | None = None,
    excluded_source_types: set[str] | None = None,
    skip_existing: bool = True,
    missing_only: bool = False,
    incremental_pool: bool = False,
    progress=None,
):
    from odoo.platform import active_environment

    full_cfg = load_config(config_path)
    odoo_cfg = get_odoo_cfg(full_cfg)
    if not odoo_cfg.get("enabled", False):
        return _failed_push_result("Odoo push is disabled in config")
    if active_environment(full_cfg) is None:
        return _failed_push_result(
            "Odoo HTTP target is not configured (missing base_url)"
        )
    return _push_payload_http(
        config_path=config_path,
        payload_path=payload_path,
        full_cfg=full_cfg,
        dry_run=dry_run,
        limit=limit,
        source_filter=source_filter,
        excluded_source_types=excluded_source_types,
        missing_only=missing_only,
        incremental_pool=incremental_pool,
        skip_existing=skip_existing,
        progress=progress,
    )


def push_payload(
    *,
    config_path: str,
    payload_path: str,
    dry_run: bool = False,
    limit: int = 0,
    source_filter: str | None = None,
    excluded_source_types: set[str] | None = None,
    skip_existing: bool = True,
    missing_only: bool = False,
    incremental_pool: bool = False,
    progress=None,
):
    """Serialize payload pushes so concurrent jobs cannot create duplicates."""

    with exclusive_file_lock(ODOO_PUSH_LOCK_PATH):
        try:
            result = _push_payload_unlocked(
                config_path=config_path,
                payload_path=payload_path,
                dry_run=dry_run,
                limit=limit,
                source_filter=source_filter,
                excluded_source_types=excluded_source_types,
                skip_existing=skip_existing,
                missing_only=missing_only,
                incremental_pool=incremental_pool,
                progress=progress,
            )
        except Exception as exc:
            result = _failed_push_result(
                f"Push preparation failed: {type(exc).__name__}: {exc}"
            )
    return redact_sensitive_data(result)


def push_single_item(
    *,
    config_path: str,
    match_key: str,
    match_key_type: str,
    file_url: str,
    local_path: str | None = None,
    source_name: str = "unknown",
    dry_run: bool = False,
):
    """Serialize a single POD mutation with every other Odoo push."""

    with exclusive_file_lock(ODOO_PUSH_LOCK_PATH):
        return _push_single_item_unlocked(
            config_path=config_path,
            match_key=match_key,
            match_key_type=match_key_type,
            file_url=file_url,
            local_path=local_path,
            source_name=source_name,
            dry_run=dry_run,
        )


def _push_single_item_unlocked(
    *,
    config_path: str,
    match_key: str,
    match_key_type: str,
    file_url: str,
    local_path: str | None = None,
    source_name: str = "unknown",
    dry_run: bool = False,
):
    """Push a single POD link to Odoo through the HTTP platform API."""
    from odoo.platform import OdooPlatformError, active_environment, as_int, push_tracking

    full_cfg = load_config(config_path)
    odoo_cfg = get_odoo_cfg(full_cfg)
    if not odoo_cfg.get("enabled", False):
        return {"ok": False, "error": "Odoo push is disabled in config"}
    if active_environment(full_cfg) is None:
        return {"ok": False, "error": "Odoo HTTP target is not configured (missing base_url)"}

    if _looks_like_westerman_single_push(
        source_name=source_name,
        local_path=local_path,
        match_key_type=match_key_type,
        match_key=match_key,
    ):
        return {
            "ok": False,
            "status": "blocked",
            "error_code": "WESTERMAN_SINGLE_PUSH_REQUIRES_POOL_PAYLOAD",
            "error": (
                "Westerman POD must use the pool-backed Phase payload; "
                "single-item Odoo push is not permitted."
            ),
        }

    final_url, file_url_error, file_url_source = resolve_push_file_url(
        full_cfg,
        local_path=local_path,
        source_file_url=file_url,
    )
    if not final_url:
        return redact_sensitive_data(
            {
                "ok": False,
                "match_key": match_key,
                "match_key_type": match_key_type,
                "file_url": "",
                "file_url_source": file_url_source,
                "source_file_url": file_url,
                "local_path": local_path,
                "status": "skipped",
                "target_model": None,
                "target_id": None,
                "target_name": None,
                "error": file_url_error or "missing local file_url",
            }
        )

    item = {
        "source_name": source_name,
        "local_path": local_path,
        "file_url": file_url,
        "preferred_key_type": match_key_type,
        "preferred_key": match_key,
        "identifier_status": "ready",
    }
    if match_key_type == "tracking_number":
        item["primary_tracking_number"] = match_key
    else:
        item["primary_picking_name"] = match_key

    result = {
        "ok": True,
        "match_key": match_key,
        "match_key_type": match_key_type,
        "file_url": final_url,
        "file_url_source": file_url_source,
        "source_file_url": file_url,
        "local_path": local_path,
        "status": "pending",
        "target_model": None,
        "target_id": None,
        "target_name": None,
        "error": None,
        "retryable": False,
        "transport": "http",
    }
    body, error = _http_tracking_body(full_cfg, item)
    if error:
        result.update({"ok": False, "status": "skipped", "error": error})
        return redact_sensitive_data(result)
    if dry_run:
        result["status"] = "dry_run_tracking"
        result["request"] = body
        return redact_sensitive_data(result)

    try:
        response = push_tracking(full_cfg, body)
    except OdooPlatformError as exc:
        result.update(
            {"ok": False, "status": "failed", "error": str(exc), "retryable": True}
        )
        return redact_sensitive_data(result)
    except Exception as exc:
        result.update(
            {
                "ok": False,
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
                "retryable": True,
            }
        )
        return redact_sensitive_data(result)

    mapped = _http_detail_from_response(item, body, response)
    status = mapped["status"]
    if status in {"tracking_not_found", "picking_not_found"}:
        status = "not_found"
    result["status"] = status
    result["ok"] = status in POD_INDEX_SUCCESS_STATUSES
    result["target_id"] = mapped.get("target_id")
    result["target_name"] = mapped.get("target_name")
    if mapped.get("target_id"):
        result["target_model"] = "stock.tracking"
    result["error"] = mapped.get("error")
    result["retryable"] = mapped.get("retryable") is True
    if "picking_updated" in mapped:
        result["picking_updated"] = mapped["picking_updated"]

    tracking = response.get("tracking") if isinstance(response.get("tracking"), dict) else {}
    picking_id = as_int(tracking.get("picking_id")) or None
    _record_successful_single_push_in_index(
        result=result,
        match_key=match_key,
        match_key_type=match_key_type,
        file_url=final_url,
        picking_id=picking_id,
    )
    return redact_sensitive_data(result)


def _incremental_preflight_result(
    *,
    config_path: str,
    payload_path: str,
    payload: dict,
    items: list[dict],
    full_cfg: dict,
    limit: int,
    metrics: dict,
    westerman_pool_filtered: int,
    westerman_gate: dict,
) -> dict | None:
    plan = _refresh_incremental_push_plan(
        config_path=config_path,
        payload_path=payload_path,
        payload=payload,
        items=items,
        full_cfg=full_cfg,
        limit=limit,
        claim=False,
    )
    if plan is None:
        return None
    summary = plan["summary"]
    states = summary["states"]
    statuses = summary["statuses"]
    completed = int(states.get("completed", 0) or 0)
    pending = int(states.get("pending", 0) or 0)
    retry = int(states.get("retry", 0) or 0)
    review = int(states.get("review", 0) or 0)
    failed = int(states.get("failed", 0) or 0)
    leased = int(states.get("leased", 0) or 0)
    invalid = int(statuses.get("missing_required", 0) or 0) + int(
        statuses.get("missing_local_file", 0) or 0
    )
    manual_review = max(
        0,
        review - int(statuses.get("missing_required", 0) or 0),
    )
    selected_for_run = min(pending, plan["settings"]["batch_limit"])
    if limit > 0:
        selected_for_run = min(selected_for_run, limit)
    result = {
        "ok": True,
        "status": "ok",
        "execution_status": "ok",
        "business_status": (
            "attention" if pending + retry + review + failed + leased else "complete"
        ),
        "business_pending": pending + retry + review + failed + leased,
        "attempted": 0,
        "completed": completed,
        "incomplete": pending + retry + review + failed + leased,
        "retryable": pending + retry + failed + leased,
        "manual_review": manual_review,
        "technical_failure_count": failed + leased,
        "server_version": "batch-cache",
        "total": selected_for_run,
        **metrics,
        "exact_url_count": completed,
        "pending_write_count": pending + retry + review + failed + leased,
        "selected_for_run_count": selected_for_run,
        "westerman_pool_gate_status": westerman_gate.get("status", "unknown"),
        "westerman_pool_filtered": westerman_pool_filtered,
        "ready_to_push_count": pending,
        "already_has_pod_count": completed,
        "not_found_count": int(statuses.get("not_found", 0) or 0),
        "invalid_count": invalid,
        "manual_review_count": manual_review,
        "preflight_error_count": failed + leased,
        "ready_to_push": [],
        "already_has_pod": [],
        "not_found": [],
        "invalid": [],
        "manual_review": [],
        "preflight_errors": [],
        "incremental_pool_enabled": True,
        "pool_path": summary["pool_path"],
        "pool_candidate_count": summary["total"],
        "pool_evaluated_count": plan["evaluated_count"],
        "pool_states": states,
        "pool_statuses": statuses,
        "pool_cache_generation": plan["cache_stats"].get("generation", 0),
        "pool_cache_refresh_kind": plan["cache_stats"].get("refresh_kind"),
        "details_omitted": True,
    }
    for key in (
        "candidate_refresh_status",
        "candidate_refresh_updated_at",
        "candidate_refresh_age_seconds",
        "candidate_refresh_max_age_hours",
    ):
        if key in westerman_gate:
            result[f"westerman_{key}"] = westerman_gate[key]
    return result


def _preflight_payload_unredacted(
    *,
    config_path: str,
    payload_path: str,
    limit: int = 0,
    source_filter: str | None = None,
    missing_only: bool = False,
    incremental_pool: bool = False,
):
    """Classify payload items using the local reconcile cache.

    The cache is refreshed from QueryDeluxe before classification, so this is
    read-only against Odoo and never performs live Odoo lookups. Unknown
    providers outside the cache scope are reported as ``pending_remote_lookup``
    and the Odoo HTTP API remains the final authority at push time.
    """
    from odoo.platform import active_environment

    full_cfg = load_config(config_path)
    odoo_cfg = get_odoo_cfg(full_cfg)
    if not odoo_cfg.get("enabled", False):
        return {"ok": False, "error": "Odoo push is disabled in config"}
    if active_environment(full_cfg) is None:
        return {
            "ok": False,
            "error": "Odoo HTTP target is not configured (missing base_url)",
        }

    payload = json.loads(Path(payload_path).read_text(encoding="utf-8"))
    items = [item for item in payload.get("items", []) if item.get("identifier_status") == "ready"]
    if source_filter:
        items = [item for item in items if item.get("source_name") == source_filter]
    input_total = len(items)
    items, westerman_pool_filtered, westerman_gate = (
        _filter_westerman_items_by_pool(items, full_cfg, config_path)
    )
    westerman_pool_filtered, westerman_gate = _merge_phase_westerman_gate_evidence(
        payload_path=payload_path,
        filtered_count=westerman_pool_filtered,
        gate=westerman_gate,
    )
    eligible_document_count = len(items)
    items, superseded_details = _coalesce_push_items(items)
    selected_target_count = len(items)
    metrics = {
        "input_total": input_total,
        "eligible_document_count": eligible_document_count,
        "selected_target_count": selected_target_count,
        "coalesced_count": len(superseded_details),
        "superseded_count": len(superseded_details),
        "cross_source_conflict_count": sum(
            1 for item in items if _is_cross_source_conflict(item)
        ),
        "exact_url_count": 0,
        "pending_write_count": selected_target_count,
        "selected_for_run_count": 0,
    }
    empty_result = {
        "ok": True,
        "server_version": "cache",
        "total": 0,
        **metrics,
        "westerman_pool_gate_status": westerman_gate.get("status", "unknown"),
        "westerman_pool_filtered": westerman_pool_filtered,
        "ready_to_push_count": 0,
        "already_has_pod_count": 0,
        "not_found_count": 0,
        "invalid_count": 0,
        "manual_review_count": 0,
        "preflight_error_count": 0,
        "ready_to_push": [],
        "already_has_pod": [],
        "not_found": [],
        "invalid": [],
        "manual_review": [],
        "preflight_errors": [],
    }
    if not items:
        return empty_result

    if incremental_pool:
        incremental_result = _incremental_preflight_result(
            config_path=config_path,
            payload_path=payload_path,
            payload=payload,
            items=items,
            full_cfg=full_cfg,
            limit=limit,
            metrics=metrics,
            westerman_pool_filtered=westerman_pool_filtered,
            westerman_gate=westerman_gate,
        )
        if incremental_result is not None:
            return incremental_result

    try:
        from odoo.reconcile_cache import (
            load_cached_push_resolution_state,
            refresh_reconcile_cache,
        )

        refresh_reconcile_cache(config_path=config_path, full_cfg=full_cfg)
        snapshot = load_cached_push_resolution_state(
            config_path=config_path,
            full_cfg=full_cfg,
        )
        if not snapshot.get("available"):
            raise RuntimeError("Odoo reconcile cache is not available")
        maps = _push_resolution_maps(snapshot)
    except Exception as exc:
        return {
            **empty_result,
            "ok": False,
            "error": f"Odoo 对账缓存不可用：{exc}",
        }

    ready_to_push = []
    already_has_pod = []
    not_found = []
    invalid = []
    manual_review = []
    preflight_errors = []

    for item in items:
        if _is_cross_source_conflict(item):
            manual_review.append(_cross_source_conflict_detail(item))
            continue
        key_type, key_value = _payload_lookup_key(item)
        source = item.get("source_name", "unknown")
        source_file_url = item.get("file_url", "")
        local_path = item.get("local_path", "")
        file_url, file_url_error, file_url_source = resolve_push_file_url(
            full_cfg,
            local_path=local_path,
            source_file_url=source_file_url,
        )
        entry = {
            "payload_item_id": item.get("payload_item_id", ""),
            "source": source,
            "key_type": key_type,
            "key_value": key_value,
            "picking_name": item.get("picking_name"),
            "tracking_number": item.get("tracking_number"),
            "file_name": item.get("file_name"),
            "file_url": file_url,
            "file_url_source": file_url_source,
        }
        if key_type not in {"tracking_number", "picking_name"} or not key_value or not file_url:
            if key_type not in {"tracking_number", "picking_name"}:
                entry["error"] = "missing or invalid key type"
            elif not key_value:
                entry["error"] = "missing key"
            else:
                entry["error"] = file_url_error or "missing local file_url"
            invalid.append(entry)
            continue

        provider = _payload_provider_identity(item)
        if provider not in {"cmc", "emtc", "westerman"}:
            entry["status"] = "pending_remote_lookup"
            entry["note"] = (
                "source is outside the reconcile cache scope; "
                "the Odoo API decides matching at push time"
            )
            ready_to_push.append(entry)
            continue

        if key_type == "tracking_number":
            direct = maps["tracking_by_number"].get((provider, key_value), [])
            if len(direct) > 1:
                entry["status"] = "multiple_tracking_matches"
                entry["error"] = (
                    f"tracking_number matched {len(direct)} stock.tracking records"
                )
                entry["target_model"] = "stock.tracking"
                entry["target_id"] = [record.get("id") for record in direct]
                manual_review.append(entry)
                continue
            if len(direct) == 1:
                tracking = direct[0]
                entry["target_model"] = "stock.tracking"
                entry["target_id"] = tracking.get("id")
                if _tracking_has_complete_target_pod(tracking, file_url):
                    entry["status"] = "exact_url_already_present"
                    already_has_pod.append(entry)
                else:
                    entry["status"] = (
                        "ready_repair_tracking"
                        if str(tracking.get("pod_link") or "") == file_url
                        else "ready_update_tracking"
                    )
                    ready_to_push.append(entry)
                continue
            pickings = maps["pickings_by_tracking"].get((provider, key_value), [])
        else:
            pickings = maps["pickings_by_name"].get((provider, key_value), [])

        if not pickings:
            entry["status"] = "not_found"
            not_found.append(entry)
            continue
        if len(pickings) > 1:
            entry["status"] = "multiple_picking_matches"
            entry["error"] = (
                f"match key found {len(pickings)} stock.picking records"
            )
            entry["target_model"] = "stock.picking"
            entry["target_id"] = [record.get("id") for record in pickings]
            manual_review.append(entry)
            continue

        picking = pickings[0]
        picking_id = int(picking["id"])
        entry["target_model"] = "stock.tracking"
        entry["target_name"] = picking.get("name")
        picking_trackings = maps["tracking_by_picking"].get(picking_id, [])
        if len(picking_trackings) > 1:
            entry["status"] = "multiple_tracking_records"
            entry["error"] = (
                f"picking has {len(picking_trackings)} stock.tracking records; "
                "skip automatic POD write"
            )
            entry["target_id"] = [tracking.get("id") for tracking in picking_trackings]
            manual_review.append(entry)
            continue
        if len(picking_trackings) == 1:
            tracking = picking_trackings[0]
            entry["target_id"] = tracking.get("id")
            if _tracking_has_complete_target_pod(tracking, file_url):
                entry["status"] = "exact_url_already_present"
                already_has_pod.append(entry)
            else:
                entry["status"] = (
                    "ready_repair_tracking"
                    if str(tracking.get("pod_link") or "") == file_url
                    else "ready_update_tracking"
                )
                ready_to_push.append(entry)
            continue
        if _is_burger_payload_item(item):
            entry["status"] = "ready_create_tracking"
            entry["target_id"] = picking_id
            ready_to_push.append(entry)
            continue
        entry["status"] = "needs_review"
        entry["error"] = (
            "picking matched but no stock.tracking exists; the platform API "
            "only allows Burger to create a tracking row"
        )
        entry["target_id"] = picking_id
        manual_review.append(entry)

    selected_for_run_count = len(ready_to_push)
    if limit > 0:
        selected_for_run_count = min(selected_for_run_count, limit)
    metrics["exact_url_count"] = len(already_has_pod)
    metrics["pending_write_count"] = len(items) - len(already_has_pod)
    metrics["selected_for_run_count"] = selected_for_run_count

    return {
        "ok": True,
        "server_version": "cache",
        "total": len(items),
        **metrics,
        "westerman_pool_gate_status": westerman_gate.get("status", "unknown"),
        "westerman_pool_filtered": westerman_pool_filtered,
        "ready_to_push_count": len(ready_to_push),
        "already_has_pod_count": len(already_has_pod),
        "not_found_count": len(not_found),
        "invalid_count": len(invalid),
        "manual_review_count": len(manual_review),
        "preflight_error_count": len(preflight_errors),
        "ready_to_push": ready_to_push,
        "already_has_pod": already_has_pod,
        "not_found": not_found,
        "invalid": invalid,
        "manual_review": manual_review,
        "preflight_errors": preflight_errors,
    }


def preflight_payload(
    *,
    config_path: str,
    payload_path: str,
    limit: int = 0,
    source_filter: str | None = None,
    missing_only: bool = False,
    incremental_pool: bool = False,
):
    """Return preflight data with all signed credentials removed."""

    def run_preflight():
        return _preflight_payload_unredacted(
            config_path=config_path,
            payload_path=payload_path,
            limit=limit,
            source_filter=source_filter,
            missing_only=missing_only,
            incremental_pool=incremental_pool,
        )

    if incremental_pool:
        with exclusive_file_lock(ODOO_PUSH_LOCK_PATH):
            result = run_preflight()
    else:
        result = run_preflight()
    return redact_sensitive_data(result)


def main():
    parser = argparse.ArgumentParser(description="Push POD links to Odoo")
    parser.add_argument("--config", default="config.local.json", help="Path to sync config JSON")
    parser.add_argument("--payload", required=True, help="Path to odoo_backfill_payload.json")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing")
    parser.add_argument("--limit", type=int, default=0, help="Max items to process (0=unlimited)")
    parser.add_argument("--missing-only", action="store_true", help="Only push records not already in Odoo")
    parser.add_argument(
        "--incremental-pool",
        action="store_true",
        help=(
            "Use the durable incremental pool (scheduled Pipeline mode); "
            "cannot be combined with --dry-run or --missing-only"
        ),
    )
    parser.add_argument(
        "--incremental-preflight",
        action="store_true",
        help="Use the batch cache/pool preflight",
    )
    parser.add_argument(
        "--source",
        default=None,
        help="Filter by source name (CMC/EMTC/Westerman)",
    )
    parser.add_argument("--no-history", action="store_true", help="Skip writing to push history")
    args = parser.parse_args()

    from odoo.push_history import start_push_run, finish_push_run

    push_id = None
    log_fh = None
    if not args.no_history:
        push_id, log_path = start_push_run(
            config_path=args.config,
            payload_path=args.payload,
            dry_run=args.dry_run,
            limit=args.limit,
            source_filter=args.source,
        )
        log_fh = log_path.open("a", encoding="utf-8")
        sys.stdout = _RedactingTee(sys.stdout, log_fh)
        print(f"[PUSH START] {push_id}")
        print(f"Config: {args.config}")
        print(f"Payload: {args.payload}")
        print(f"Dry run: {args.dry_run}")
        print(f"Limit: {args.limit}")
        print(f"Source filter: {args.source}")
        print("-" * 60)

    if args.incremental_preflight:
        result = preflight_payload(
            config_path=args.config,
            payload_path=args.payload,
            limit=args.limit,
            missing_only=args.missing_only,
            source_filter=args.source,
            incremental_pool=True,
        )
    else:
        result = push_payload(
            config_path=args.config,
            payload_path=args.payload,
            dry_run=args.dry_run,
            limit=args.limit,
            missing_only=args.missing_only,
            source_filter=args.source,
            incremental_pool=args.incremental_pool,
        )
    print(
        json.dumps(
            redact_sensitive_data(result),
            ensure_ascii=False,
            indent=2,
        )
    )

    if push_id:
        result_status = result.get("status") or (
            "ok" if result.get("ok") else "failed"
        )
        history_status = {
            "ok": "success",
            "partial": "partial",
            "failed": "failed",
        }.get(result_status, "failed")
        finish_push_run(push_id, status=history_status, result=result)
        print("-" * 60)
        print(f"[PUSH FINISH] {push_id} -> {history_status}")
        if log_fh:
            log_fh.close()
        # Restore stdout before exit to avoid flush error on closed file
        if hasattr(sys.stdout, "stdout"):
            sys.stdout = sys.stdout.stdout

    sys.exit(
        0
        if result.get("status") == "ok"
        or (not result.get("status") and result.get("ok") is True)
        else 1
    )


if __name__ == "__main__":
    main()
