"""Odoo push evaluation rules: gating, coalescing, pool planning and result summaries.

Evaluation logic split out of ``odoo.push``; ``odoo.push`` re-exports these
names so existing callers and tests keep working unchanged.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.file_url import resolve_push_file_url
from core.paths import resolve_project_path
from domain.westerman_gate import (
    DEFAULT_CANDIDATE_REFRESH_MAX_AGE_HOURS,
    evaluate_westerman_pool_gate,
)
from odoo.push_pool import (
    OdooPushPool,
    build_candidate_fingerprint,
    build_candidate_key,
    resolve_push_pool_settings,
)
from odoo.reconcile_cache import resolve_source_delivery_types


def get_odoo_cfg(full_cfg: dict) -> dict:
    odoo = dict(full_cfg.get("odoo") or {})
    from odoo.platform import active_environment

    env = active_environment(full_cfg)
    if env is not None:
        odoo["url"] = env["base_url"]
        odoo["transport"] = "http"
        odoo["target"] = env["name"]
    return odoo


def _display_picking_name_for_search(value: str | None) -> str | None:
    """Convert canonical picking name back to display format for Odoo search.

    e.g. WCB2BOUT33271 -> WCB2B/OUT/33271
    """
    if not value:
        return value
    normalized = re.sub(r"[^A-Z0-9]", "", str(value).upper())
    if normalized.startswith("WCB2BOUT"):
        return f"WCB2B/OUT/{normalized[len('WCB2BOUT'):]}"
    if normalized.startswith("WCB2COUT"):
        return f"WCB2C/OUT/{normalized[len('WCB2COUT'):]}"
    if normalized.startswith("WDB2BOUT"):
        return f"WDB2B/OUT/{normalized[len('WDB2BOUT'):]}"
    if normalized.startswith("WBB2BOUT"):
        return f"WBB2B/OUT/{normalized[len('WBB2BOUT'):]}"
    if normalized.startswith("WBB2COUT"):
        return f"WBB2C/OUT/{normalized[len('WBB2COUT'):]}"
    if normalized.startswith("WBB2BRET"):
        return f"WBB2B/RET/{normalized[len('WBB2BRET'):]}"
    if normalized.startswith("WCB2BRET"):
        return f"WCB2B/RET/{normalized[len('WCB2BRET'):]}"
    if normalized.startswith("WRB2BRET"):
        return f"WRB2B/RET/{normalized[len('WRB2BRET'):]}"
    if normalized.startswith("OTHER"):
        return f"Other/{normalized[len('OTHER'):]}"
    if normalized.startswith("WHOUT"):
        return f"WH/OUT/{normalized[len('WHOUT'):]}"
    return value


def _westerman_payload_reference(item: dict) -> str | None:
    explicit = str(item.get("shipment_reference") or "").strip()
    if explicit:
        # Other carriers (e.g. Burger) also persist an authoritative
        # shipment_reference. Only Westerman-shaped references may pull a row
        # into the Westerman pool gate, otherwise Burger PODs would be
        # silently dropped as "gate source_not_enabled".
        normalized_explicit = re.sub(r"[^A-Z0-9]", "", explicit.upper())
        if normalized_explicit.startswith("WDB2BOUT"):
            return explicit
    picking_value = (
        item.get("picking_name")
        or item.get("primary_picking_name")
        or (
            item.get("preferred_key")
            if item.get("preferred_key_type") == "picking_name"
            else None
        )
    )
    display = _display_picking_name_for_search(picking_value)
    if display and str(display).startswith("WDB2B/OUT/"):
        return str(display)
    return None


def _looks_like_westerman_single_push(
    *,
    source_name: str | None,
    local_path: str | None,
    match_key_type: str,
    match_key: str,
) -> bool:
    normalized_source = re.sub(r"[^a-z0-9]", "", str(source_name or "").casefold())
    if normalized_source.startswith("westerman"):
        return True
    if local_path and "westerman" in {
        part.casefold() for part in Path(local_path).resolve().parts
    }:
        return True
    if match_key_type == "picking_name":
        normalized_key = re.sub(r"[^A-Z0-9]", "", str(match_key or "").upper())
        return normalized_key.startswith("WDB2BOUT")
    return False


def _is_westerman_payload_item(item: dict) -> bool:
    """Recognize current and legacy Westerman payload rows fail-closed.

    Older Phase payloads did not always persist ``source_type``.  The shipment
    reference, source name, and storage path are still authoritative enough to
    require the Westerman pool gate; missing metadata must never turn that gate
    into ``not_applicable``.
    """

    normalized_type = re.sub(
        r"[^a-z0-9]", "", str(item.get("source_type") or "").casefold()
    )
    if normalized_type.startswith("westerman"):
        return True
    if _westerman_payload_reference(item):
        return True
    return _looks_like_westerman_single_push(
        source_name=item.get("source_name"),
        local_path=item.get("local_path"),
        match_key_type=str(item.get("preferred_key_type") or ""),
        match_key=str(item.get("preferred_key") or ""),
    )


def _is_burger_payload_item(item: dict) -> bool:
    """Recognize Burger PODs pushed in by Odoo.

    Burger writes use an authoritative Odoo picking name and are allowed to
    create stock.tracking records without a tracking number. Detection must
    therefore rely on the persisted source metadata, never on filename guesses.
    """

    source_type = re.sub(
        r"[^a-z0-9]", "", str(item.get("source_type") or "").casefold()
    )
    if source_type.startswith("burger"):
        return True
    source_name = re.sub(
        r"[^a-z0-9]", "", str(item.get("source_name") or "").casefold()
    )
    return source_name.startswith("burger")


def _payload_provider_identity(item: dict) -> str:
    """Return the carrier/provider identity used for safe target coalescing."""

    if _is_westerman_payload_item(item):
        return "westerman"

    if _is_burger_payload_item(item):
        return "burger"

    source_type = re.sub(
        r"[^a-z0-9]", "", str(item.get("source_type") or "").casefold()
    )
    source_name = re.sub(
        r"[^a-z0-9]", "", str(item.get("source_name") or "").casefold()
    )
    if source_name.startswith("cmc") or source_type in {
        "onedrive",
        "cmconedrive",
    }:
        return "cmc"
    if source_name.startswith("emtc") or source_type in {
        "gdrive",
        "googledrive",
        "emtcgdrive",
    }:
        return "emtc"
    if source_type:
        return f"type:{source_type}"
    if source_name:
        return f"name:{source_name}"

    # Two metadata-free rows cannot safely be assumed to come from one carrier.
    return f"unknown:{_payload_document_uid(item) or id(item)}"


def _payload_expected_delivery_type(full_cfg: dict, item: dict) -> str | None:
    """Resolve the Odoo carrier type for a known POD provider.

    Unknown and legacy custom sources deliberately keep the historic unfiltered
    lookup behavior. Known providers use the shared reconcile configuration,
    including its stable EMTC/CMC/Westerman defaults.
    """

    provider = _payload_provider_identity(item)
    if provider not in {"emtc", "cmc", "westerman"}:
        return None
    return resolve_source_delivery_types(full_cfg)[provider]


def _item_matches_excluded_source(item: dict, excluded: set[str]) -> bool:
    source_type = str(item.get("source_type") or "").strip()
    if source_type in excluded:
        return True
    provider = _payload_provider_identity(item)
    return (
        (provider == "westerman" and "westerman_api" in excluded)
        or (provider == "cmc" and "onedrive" in excluded)
        or (provider == "emtc" and "gdrive" in excluded)
    )


def _filter_westerman_items_by_pool(items, full_cfg, config_path):
    """Revalidate pool state immediately before any Odoo mutation."""

    westerman_items = [item for item in items if _is_westerman_payload_item(item)]
    if not westerman_items:
        return items, 0, {"status": "not_applicable"}

    non_westerman_items = [
        item for item in items if not _is_westerman_payload_item(item)
    ]
    source_cfg = full_cfg.get("westerman_api")
    if not isinstance(source_cfg, dict) or source_cfg.get("enabled") is not True:
        return non_westerman_items, len(westerman_items), {
            "status": "source_not_enabled"
        }

    raw_pool_path = source_cfg.get("pool_path") or "runtime/westerman/pod_pull_pool.sqlite3"
    try:
        pool_path = Path(raw_pool_path)
        if not pool_path.is_absolute():
            resolved_config = resolve_project_path(config_path, "config.local.json")
            pool_path = (resolved_config.parent / pool_path).resolve()
    except (OSError, TypeError, ValueError):
        pool_path = raw_pool_path
    gate = evaluate_westerman_pool_gate(
        pool_path,
        max_age_hours=source_cfg.get(
            "candidate_refresh_max_age_hours",
            DEFAULT_CANDIDATE_REFRESH_MAX_AGE_HOURS,
        ),
    )
    if gate["status"] != "ok":
        return non_westerman_items, len(westerman_items), gate

    eligible = gate["eligible_references"]
    filtered_items = []
    filtered_count = 0
    for item in items:
        if not _is_westerman_payload_item(item):
            filtered_items.append(item)
        elif _westerman_payload_reference(item) in eligible:
            filtered_items.append(item)
        else:
            filtered_count += 1
    return filtered_items, filtered_count, gate


def _phase_westerman_gate_evidence(payload_path: str) -> dict | None:
    """Read the sibling Phase summary when Phase removed every Westerman item."""

    try:
        summary_path = Path(payload_path).resolve().parent / "phase1a_summary.json"
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None

    gate = summary.get("westerman_source_gate")
    if isinstance(gate, dict):
        return dict(gate)

    westerman_statuses = [
        status
        for status in summary.get("source_statuses", [])
        if isinstance(status, dict)
        and status.get("source_type") == "westerman_api"
    ]
    if not westerman_statuses:
        return None
    gate_statuses = [
        str(status.get("pool_gate_status") or "not_evaluated")
        for status in westerman_statuses
    ]
    status = next(
        (value for value in gate_statuses if value != "ok"),
        gate_statuses[0],
    )
    try:
        filtered_count = sum(
            int(item.get("pool_filtered_record_count") or 0)
            for item in westerman_statuses
        )
    except (TypeError, ValueError):
        filtered_count = 0
    result = {
        "status": status,
        "filtered_record_count": filtered_count,
    }
    evidence = next(
        (
            item
            for item in westerman_statuses
            if str(item.get("pool_gate_status") or "not_evaluated") == status
        ),
        westerman_statuses[0],
    )
    for key in (
        "candidate_refresh_status",
        "candidate_refresh_updated_at",
        "candidate_refresh_age_seconds",
        "candidate_refresh_max_age_hours",
    ):
        if key in evidence:
            result[key] = evidence[key]
    return result


def _merge_phase_westerman_gate_evidence(
    *,
    payload_path: str,
    filtered_count: int,
    gate: dict,
) -> tuple[int, dict]:
    """Preserve a Phase gate failure after it removed all provider payload rows."""

    if filtered_count or gate.get("status") != "not_applicable":
        return filtered_count, gate
    evidence = _phase_westerman_gate_evidence(payload_path)
    if not evidence:
        return filtered_count, gate
    try:
        phase_filtered_count = int(evidence.get("filtered_record_count") or 0)
    except (TypeError, ValueError):
        phase_filtered_count = 0
    if phase_filtered_count <= 0:
        return filtered_count, gate
    merged_gate = {
        key: value
        for key, value in evidence.items()
        if key
        in {
            "status",
            "candidate_refresh_status",
            "candidate_refresh_updated_at",
            "candidate_refresh_age_seconds",
            "candidate_refresh_max_age_hours",
        }
    }
    merged_gate.setdefault("status", "unknown")
    return phase_filtered_count, merged_gate


def _new_push_results(total, westerman_pool_filtered, westerman_gate):
    results = {
        "status": "ok",
        "ok": True,
        "total": total,
        "westerman_pool_gate_status": westerman_gate.get("status", "unknown"),
        "westerman_pool_filtered": westerman_pool_filtered,
        "source_excluded": 0,
        "skipped_existing": 0,
        "tracking_pushed": 0,
        "tracking_skipped_same": 0,
        "tracking_not_found": 0,
        "picking_pushed": 0,
        "picking_skipped_same": 0,
        "picking_not_found": 0,
        "ambiguous": 0,
        "needs_review": 0,
        "missing_required": 0,
        "failed": 0,
        "completed": 0,
        "incomplete": 0,
        "retryable": 0,
        "manual_review": 0,
        "attempted": 0,
        "by_source": defaultdict(
            lambda: {
                "tracking_pushed": 0,
                "picking_pushed": 0,
                "not_found": 0,
                "ambiguous": 0,
                "needs_review": 0,
                "missing_required": 0,
                "failed": 0,
                "retryable": 0,
            }
        ),
        "details": [],
    }
    for key in (
        "candidate_refresh_status",
        "candidate_refresh_updated_at",
        "candidate_refresh_age_seconds",
        "candidate_refresh_max_age_hours",
    ):
        if key in westerman_gate:
            results[f"westerman_{key}"] = westerman_gate[key]
    return results


def _finalize_push_results(results: dict) -> dict:
    """Derive technical execution and business backlog outcomes separately.

    A successful lookup which finds no unique Odoo target is a business backlog,
    not a program failure.  Existing count fields remain intact so reports can
    still reconcile every selected document.
    """

    not_found = int(results.get("tracking_not_found", 0) or 0) + int(
        results.get("picking_not_found", 0) or 0
    )
    retryable_missing = sum(
        1
        for detail in results.get("details", [])
        if detail.get("status") == "missing_required"
        and detail.get("retryable") is True
    )
    gate_status = str(results.get("westerman_pool_gate_status") or "unknown")
    gate_retryable = (
        int(results.get("westerman_pool_filtered", 0) or 0)
        if gate_status not in {"ok", "not_applicable"}
        else 0
    )
    failed = int(results.get("failed", 0) or 0)
    retryable = (
        failed
        + not_found
        + retryable_missing
        + gate_retryable
    )
    item_incomplete = (
        failed
        + not_found
        + int(results.get("ambiguous", 0) or 0)
        + int(results.get("needs_review", 0) or 0)
        + int(results.get("missing_required", 0) or 0)
    )
    incomplete = item_incomplete + gate_retryable
    completed = sum(
        int(results.get(key, 0) or 0)
        for key in (
            "skipped_existing",
            "tracking_pushed",
            "tracking_skipped_same",
            "picking_pushed",
            "picking_skipped_same",
        )
    )
    manual_review = (
        int(results.get("ambiguous", 0) or 0)
        + int(results.get("needs_review", 0) or 0)
        + int(results.get("missing_required", 0) or 0)
        - retryable_missing
    )
    business_pending = not_found + manual_review
    technical_failure_count = failed + retryable_missing + gate_retryable
    technically_processed = completed + business_pending

    if technical_failure_count == 0:
        status = "ok"
    elif technically_processed > 0:
        status = "partial"
    else:
        status = "failed"

    results.update(
        {
            "status": status,
            "ok": status == "ok",
            "execution_status": status,
            "business_status": (
                "attention" if business_pending > 0 else "complete"
            ),
            "business_pending": business_pending,
            "technical_failure_count": technical_failure_count,
            "completed": completed,
            "incomplete": incomplete,
            "retryable": retryable,
            "manual_review": manual_review,
            "attempted": completed + item_incomplete,
            "by_source": dict(results.get("by_source", {})),
        }
    )
    return results


def _failed_push_result(error: str, *, retryable: int = 0) -> dict:
    """Return the same top-level contract for pre-item and connection failures."""

    return {
        "ok": False,
        "status": "failed",
        "execution_status": "failed",
        "business_status": "unknown",
        "business_pending": 0,
        "technical_failure_count": max(1, retryable),
        "error": error,
        "total": retryable,
        "completed": 0,
        "incomplete": max(1, retryable),
        "retryable": retryable,
        "manual_review": 0,
        "failed": retryable,
        "details": [],
        "by_source": {},
    }


def _payload_lookup_key(item: dict) -> tuple[str, str]:
    key_type = item.get("preferred_key_type", "")
    key_value = item.get("preferred_key", "")
    if key_type == "picking_name":
        display_key = _display_picking_name_for_search(key_value)
        if display_key:
            key_value = display_key
    return key_type, key_value


def _payload_document_uid(item: dict) -> str:
    return str(
        item.get("document_uid")
        or item.get("primary_document_uid")
        or item.get("source_file_id")
        or item.get("payload_item_id")
        or ""
    )


def _payload_document_sort_key(item: dict) -> tuple[str, str, str]:
    """Match Phase 1A's deterministic primary-document ordering."""

    return (
        str(item.get("source_modified_at") or ""),
        str(item.get("file_name") or ""),
        _payload_document_uid(item),
    )


def _coalesce_push_items(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """Select one deterministic POD document per Odoo lookup target.

    ``stock.tracking.pod_link`` is singular. Multiple documents for the same
    target must therefore not be written sequentially, because the last loop
    iteration would silently overwrite the earlier one. Documents from one
    provider can use the deterministic latest-document rule. A key collision
    across providers is instead represented as one manual-review target: a
    filename key is not sufficient evidence that either carrier's POD belongs
    to the Odoo record.
    """

    groups: dict[tuple, list[dict]] = {}
    for index, item in enumerate(items):
        key_type, key_value = _payload_lookup_key(item)
        if key_type in {"tracking_number", "picking_name"} and key_value:
            group_key = (
                "target",
                key_type,
                str(key_value),
            )
        else:
            # Missing keys still need their own review outcome; they are not a
            # real shared destination and must not hide one another.
            group_key = ("unresolved", index)
        groups.setdefault(group_key, []).append(item)

    selected_items: list[dict] = []
    superseded_details: list[dict] = []
    for grouped_items in groups.values():
        ranked = sorted(
            grouped_items,
            key=_payload_document_sort_key,
            reverse=True,
        )
        providers = {_payload_provider_identity(item) for item in ranked}
        if len(providers) > 1:
            key_type, key_value = _payload_lookup_key(ranked[0])
            source_labels = sorted(
                {
                    str(item.get("source_name") or item.get("source_type") or "unknown")
                    for item in ranked
                }
            )
            selected_items.append(
                {
                    "identifier_status": "ready",
                    "preferred_key_type": key_type,
                    "preferred_key": key_value,
                    "payload_item_id": (
                        f"cross-source-conflict::{key_type}::{key_value}"
                    ),
                    "source_name": " / ".join(source_labels),
                    "source_type": "cross_source_conflict",
                    "_cross_source_conflict": True,
                    "conflict_sources": source_labels,
                    "conflict_providers": sorted(providers),
                    "conflict_documents": [
                        {
                            "payload_item_id": item.get("payload_item_id", ""),
                            "document_uid": _payload_document_uid(item),
                            "source_name": item.get("source_name", "unknown"),
                            "source_type": item.get("source_type", ""),
                            "file_name": item.get("file_name", ""),
                            "source_modified_at": item.get(
                                "source_modified_at", ""
                            ),
                        }
                        for item in ranked
                    ],
                }
            )
            continue

        selected = ranked[0]
        selected_items.append(selected)
        if len(ranked) == 1:
            continue

        key_type, key_value = _payload_lookup_key(selected)
        selected_uid = _payload_document_uid(selected)
        for superseded in ranked[1:]:
            superseded_details.append(
                {
                    "payload_item_id": superseded.get("payload_item_id", ""),
                    "document_uid": _payload_document_uid(superseded),
                    "source": superseded.get("source_name", "unknown"),
                    "key_type": key_type,
                    "key_value": key_value,
                    "file_name": superseded.get("file_name", ""),
                    "source_modified_at": superseded.get(
                        "source_modified_at", ""
                    ),
                    "status": "superseded",
                    "reason": "coalesced_duplicate_odoo_target",
                    "retryable": False,
                    "selected_payload_item_id": selected.get(
                        "payload_item_id", ""
                    ),
                    "selected_document_uid": selected_uid,
                    "selected_file_name": selected.get("file_name", ""),
                    "selected_source_modified_at": selected.get(
                        "source_modified_at", ""
                    ),
                }
            )
    return selected_items, superseded_details


def _is_cross_source_conflict(item: dict) -> bool:
    return item.get("_cross_source_conflict") is True


def _cross_source_conflict_detail(item: dict) -> dict:
    key_type, key_value = _payload_lookup_key(item)
    sources = list(item.get("conflict_sources") or [])
    return {
        "payload_item_id": item.get("payload_item_id", ""),
        "source": " / ".join(sources) or "multiple_sources",
        "key_type": key_type,
        "key_value": key_value,
        "status": "cross_source_conflict",
        "reason": "carrier_not_verified_for_shared_odoo_key",
        "error": (
            "same Odoo lookup key was produced by multiple POD providers; "
            "automatic selection is blocked until the Odoo carrier is verified"
        ),
        "retryable": False,
        "conflict_sources": sources,
        "conflict_providers": list(item.get("conflict_providers") or []),
        "conflict_documents": list(item.get("conflict_documents") or []),
    }


def _record_cross_source_conflict(results: dict, item: dict) -> None:
    detail = _cross_source_conflict_detail(item)
    results["ambiguous"] += 1
    results["cross_source_conflict_count"] = int(
        results.get("cross_source_conflict_count", 0) or 0
    ) + 1
    for source in detail["conflict_sources"] or ["multiple_sources"]:
        results["by_source"][source]["ambiguous"] += 1
    results["details"].append(detail)


def _index_has_exact_pod_url(
    existing_index,
    *,
    key_type: str,
    key_value: str,
    target_url: str | None,
) -> bool:
    """Check all known URLs while remaining compatible with older index objects."""
    if existing_index is None or not target_url:
        return False
    tracking_number = key_value if key_type == "tracking_number" else None
    picking_name = key_value if key_type == "picking_name" else None
    has_exact_pod_url = getattr(existing_index, "has_exact_pod_url", None)
    if callable(has_exact_pod_url):
        return bool(
            has_exact_pod_url(
                target_url,
                tracking_number=tracking_number,
                picking_name=picking_name,
            )
        )

    existing_info = existing_index.get_pod_info(
        tracking_number=tracking_number,
        picking_name=picking_name,
    )
    return bool(
        existing_info
        and str(existing_info.get("pod_link") or "") == target_url
    )


def _tracking_has_complete_target_pod(
    tracking: dict | None,
    target_url: str | None,
) -> bool:
    """Return whether a tracking row already contains the full desired POD state.

    Odoo only aggregates POD data back to ``stock.picking`` when every tracking
    row has both ``pod_link`` and ``pod_time``. Treating an exact URL as the
    whole idempotency key would preserve partially written rows and prevent a
    rerun from healing them.
    """

    if not isinstance(tracking, dict) or not target_url:
        return False
    return bool(
        str(tracking.get("pod_link") or "") == str(target_url)
        and tracking.get("pod_time")
        and tracking.get("pod_state") == "pod"
        and tracking.get("api_state") == "completed"
    )


def _push_pool_generation(
    payload: dict,
    payload_path: str,
    *,
    candidate_keys: list[str] | None = None,
) -> str:
    """Return a stable identifier for one complete Phase payload generation."""

    job_id = str(payload.get("job_id") or "").strip()
    generated_at = str(payload.get("generated_at") or "").strip()
    if job_id or generated_at:
        raw = f"{job_id}\x1f{generated_at}"
    else:
        path = Path(payload_path)
        stat = path.stat()
        raw = f"{path.resolve()}\x1f{stat.st_mtime_ns}\x1f{stat.st_size}"
    scope_hash = hashlib.sha256()
    for candidate_key in sorted(candidate_keys or []):
        scope_hash.update(candidate_key.encode("ascii"))
        scope_hash.update(b"\n")
    return hashlib.sha256(
        f"{raw}\x1f{scope_hash.hexdigest()}".encode("utf-8")
    ).hexdigest()


def _prepare_push_pool_candidates(items: list[dict], full_cfg: dict) -> list[dict]:
    candidates = []
    odoo_cfg = get_odoo_cfg(full_cfg)
    for index, item in enumerate(items):
        provider = _payload_provider_identity(item)
        key_type, key_value = _payload_lookup_key(item)
        pool_key_value = str(key_value or "").strip()
        if key_type not in {"tracking_number", "picking_name"} or not pool_key_value:
            # Invalid payload rows must remain individually reviewable rather
            # than collapsing into one empty-key pool record.
            pool_key_value = (
                _payload_document_uid(item)
                or str(item.get("payload_item_id") or "")
                or f"unresolved-{index}"
            )
        target_url, _, _ = resolve_push_file_url(
            full_cfg,
            local_path=item.get("local_path"),
            source_file_url=item.get("file_url"),
        )
        candidate_key = build_candidate_key(
            provider, str(key_type or "invalid"), pool_key_value
        )
        candidates.append(
            {
                "candidate_key": candidate_key,
                "provider_identity": provider,
                "key_type": str(key_type or ""),
                "key_value": str(key_value or ""),
                "fingerprint": build_candidate_fingerprint(
                    provider=provider,
                    key_type=str(key_type or ""),
                    key_value=str(key_value or ""),
                    item=item,
                    target_url=target_url,
                    scope_identity=json.dumps(
                        {
                            "target": str(odoo_cfg.get("target") or ""),
                            "base_url": str(odoo_cfg.get("url") or "").rstrip("/"),
                            "transport": "http",
                            "expected_delivery_type": (
                                _payload_expected_delivery_type(full_cfg, item)
                            ),
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                ),
                "item": item,
                "initial_state": (
                    "review" if _is_cross_source_conflict(item) else "pending"
                ),
            }
        )
    return candidates


def _push_resolution_maps(snapshot: dict) -> dict:
    pickings_by_name = defaultdict(list)
    pickings_by_tracking = defaultdict(list)
    tracking_by_number = defaultdict(list)
    tracking_by_picking = defaultdict(list)
    for picking in snapshot.get("pickings", []):
        provider = str(picking.get("source_slug") or "")
        name = str(picking.get("name") or "")
        tracking_number = str(picking.get("tracking_number") or "")
        if provider and name:
            pickings_by_name[(provider, name)].append(picking)
        if provider and tracking_number:
            pickings_by_tracking[(provider, tracking_number)].append(picking)
    for tracking in snapshot.get("tracking", []):
        provider = str(tracking.get("source_slug") or "")
        tracking_number = str(tracking.get("tracking_number") or "")
        picking_id = tracking.get("picking_id")
        if provider and tracking_number:
            tracking_by_number[(provider, tracking_number)].append(tracking)
        if picking_id:
            tracking_by_picking[int(picking_id)].append(tracking)
    return {
        "pickings_by_name": pickings_by_name,
        "pickings_by_tracking": pickings_by_tracking,
        "tracking_by_number": tracking_by_number,
        "tracking_by_picking": tracking_by_picking,
    }


def _evaluate_push_pool_candidate(
    candidate: dict,
    *,
    full_cfg: dict,
    maps: dict,
    settings: dict,
) -> dict:
    item = candidate["item"]
    provider = str(candidate.get("provider_identity") or "")
    key_type = str(candidate.get("key_type") or "")
    key_value = str(candidate.get("key_value") or "")
    result = {"candidate_key": candidate["candidate_key"]}

    def outcome(state: str, status: str, delay_seconds: int) -> dict:
        return dict(
            result,
            state=state,
            status=status,
            delay_seconds=delay_seconds,
        )

    if _is_cross_source_conflict(item):
        return outcome(
            "review", "cross_source_conflict", settings["review_retry_seconds"]
        )
    if key_type not in {"tracking_number", "picking_name"} or not key_value:
        return outcome(
            "review", "missing_required", settings["review_retry_seconds"]
        )
    target_url, _, _ = resolve_push_file_url(
        full_cfg,
        local_path=item.get("local_path"),
        source_file_url=item.get("file_url"),
    )
    if not target_url:
        return outcome(
            "retry", "missing_local_file", settings["not_found_retry_seconds"]
        )

    # Only the three provider scopes in the reconcile cache are safe to decide
    # locally. Unknown legacy sources are still sent to the Odoo API, which
    # remains the final authority for matching.
    if provider not in {"cmc", "emtc", "westerman"}:
        return outcome("pending", "live_check_required", 0)

    if key_type == "tracking_number":
        direct_tracking = maps["tracking_by_number"].get(
            (provider, key_value), []
        )
        if len(direct_tracking) > 1:
            return outcome(
                "review",
                "multiple_tracking_matches",
                settings["review_retry_seconds"],
            )
        if len(direct_tracking) == 1:
            if _tracking_has_complete_target_pod(direct_tracking[0], target_url):
                return outcome(
                    "completed",
                    "cache_exact_complete",
                    settings["completed_audit_seconds"],
                )
            return outcome("pending", "tracking_write_required", 0)
        pickings = maps["pickings_by_tracking"].get((provider, key_value), [])
    else:
        display_value = _display_picking_name_for_search(key_value) or key_value
        pickings = maps["pickings_by_name"].get((provider, display_value), [])

    if not pickings:
        return outcome(
            "retry", "not_found", settings["not_found_retry_seconds"]
        )
    if len(pickings) > 1:
        return outcome(
            "review",
            "multiple_picking_matches",
            settings["review_retry_seconds"],
        )

    picking_id = int(pickings[0]["id"])
    picking_tracking = maps["tracking_by_picking"].get(picking_id, [])
    if len(picking_tracking) > 1:
        return outcome(
            "review",
            "multiple_tracking_records",
            settings["review_retry_seconds"],
        )
    if len(picking_tracking) == 1:
        if _tracking_has_complete_target_pod(picking_tracking[0], target_url):
            return outcome(
                "completed",
                "cache_exact_complete",
                settings["completed_audit_seconds"],
            )
        return outcome("pending", "tracking_write_required", 0)

    if _is_burger_payload_item(item):
        return outcome("pending", "tracking_create_required", 0)
    # The platform API only allows Burger to create a stock.tracking row when
    # a picking has none. CMC/EMTC/Westerman return create_not_allowed.
    return outcome(
        "review", "tracking_create_not_allowed", settings["review_retry_seconds"]
    )


def _push_progress(progress, message: str) -> None:
    if progress is None:
        return
    try:
        progress(message)
    except Exception:
        pass


def _merge_push_pool_summary(
    results: dict,
    *,
    pool: OdooPushPool,
    generation: str,
    refresh_stats: dict,
    cache_stats: dict,
    evaluated_count: int,
    claimed_count: int,
    recovered_lease_count: int,
) -> dict:
    summary = pool.summary(generation=generation)
    states = summary["states"]
    retryable = sum(
        int(states.get(state, 0) or 0)
        for state in ("pending", "leased", "retry", "failed")
    )
    manual_review = int(states.get("review", 0) or 0)
    business_pending = retryable + manual_review
    run_completed = int(results.get("completed", 0) or 0)
    results.update(
        {
            "incremental_pool_enabled": True,
            "pool_path": summary["pool_path"],
            "pool_generation": generation,
            "pool_candidate_count": summary["total"],
            "pool_inserted_count": refresh_stats.get("inserted_count", 0),
            "pool_changed_count": refresh_stats.get("changed_count", 0),
            "pool_unchanged_count": refresh_stats.get("unchanged_count", 0),
            "pool_evaluated_count": evaluated_count,
            "pool_claimed_count": claimed_count,
            "pool_deferred_count": max(0, summary["total"] - claimed_count),
            "pool_recovered_lease_count": recovered_lease_count,
            "pool_due_count": summary["due_count"],
            "pool_states": states,
            "pool_completed_total": int(states.get("completed", 0) or 0),
            "pool_cache_generation": cache_stats.get("generation", 0),
            "pool_cache_refresh_kind": cache_stats.get("refresh_kind"),
            "run_completed": run_completed,
            "completed": int(states.get("completed", 0) or 0),
            "incomplete": business_pending,
            "retryable": retryable,
            "manual_review": manual_review,
            "business_pending": business_pending,
            "business_status": "attention" if business_pending else "complete",
        }
    )
    return results


def _refresh_incremental_push_plan(
    *,
    config_path: str,
    payload_path: str,
    payload: dict,
    items: list[dict],
    full_cfg: dict,
    limit: int = 0,
    claim: bool = False,
    progress=None,
) -> dict | None:
    """Refresh the local work plan and optionally lease its writable rows."""

    settings = resolve_push_pool_settings(full_cfg, config_path=config_path)
    if not settings["enabled"]:
        return None
    candidates = _prepare_push_pool_candidates(items, full_cfg)
    generation = _push_pool_generation(
        payload,
        payload_path,
        candidate_keys=[candidate["candidate_key"] for candidate in candidates],
    )
    pool = OdooPushPool(settings["pool_path"])
    refresh_stats = pool.refresh_candidates(
        candidates,
        generation=generation,
    )
    recovered_lease_count = pool.recover_expired_leases()
    due_candidates = pool.due_candidates(generation=generation)
    cache_stats = {}
    needs_cache = any(
        candidate.get("provider_identity") in {"cmc", "emtc", "westerman"}
        and not _is_cross_source_conflict(candidate["item"])
        for candidate in due_candidates
    )
    snapshot = {
        "available": True,
        "generation": 0,
        "pickings": [],
        "tracking": [],
    }
    if needs_cache:
        from odoo.reconcile_cache import (
            load_cached_push_resolution_state,
            refresh_reconcile_cache,
        )

        # A due completed audit re-checks old records; it needs a full scan
        # only when the cache is not already freshly rebuilt for this
        # environment (re-scanning 180k+ rows twice in a row is very slow).
        has_due_completed = any(
            candidate.get("state") == "completed"
            for candidate in due_candidates
        )
        recently_full_refreshed = False
        if has_due_completed:
            try:
                from odoo.reconcile_cache import (
                    cache_status,
                    environment_signature,
                )

                info = cache_status(config_path=config_path, full_cfg=full_cfg)
                last_full = str(info.get("last_full_at") or "").strip()
                if (
                    info.get("available")
                    and info.get("environment_signature")
                    == environment_signature(full_cfg)
                    and last_full
                ):
                    parsed_full = datetime.fromisoformat(
                        last_full.replace("Z", "+00:00")
                    )
                    recently_full_refreshed = (
                        datetime.now(timezone.utc) - parsed_full
                    ) <= timedelta(hours=24)
            except Exception:
                recently_full_refreshed = False
        force_full_cache = (
            refresh_stats.get("inserted_count", 0)
            == refresh_stats.get("candidate_count", 0)
            and refresh_stats.get("candidate_count", 0) > 0
        ) or (has_due_completed and not recently_full_refreshed)
        _push_progress(progress, "正在评估推送池并刷新当前 Odoo 对账缓存…")
        cache_stats = refresh_reconcile_cache(
            config_path=config_path,
            full_cfg=full_cfg,
            force_full=force_full_cache,
            progress=progress,
        )
        _push_progress(progress, "正在评估待推送的候选…")
        snapshot = load_cached_push_resolution_state(
            config_path=config_path,
            full_cfg=full_cfg,
        )
        if not snapshot.get("available"):
            raise RuntimeError(
                "Odoo reconcile cache refresh produced no usable generation"
            )
    maps = _push_resolution_maps(snapshot)
    evaluations = [
        _evaluate_push_pool_candidate(
            candidate,
            full_cfg=full_cfg,
            maps=maps,
            settings=settings,
        )
        for candidate in due_candidates
    ]
    pool.set_evaluations(evaluations)

    lease_owner = None
    claimed = []
    if claim:
        claim_limit = settings["batch_limit"]
        if limit > 0:
            claim_limit = min(claim_limit, limit)
        lease_owner, claimed = pool.claim_pending(
            generation=generation,
            limit=claim_limit,
            lease_seconds=settings["lease_seconds"],
        )
    return {
        "pool": pool,
        "settings": settings,
        "generation": generation,
        "refresh_stats": refresh_stats,
        "cache_stats": cache_stats,
        "evaluated_count": len(evaluations),
        "claimed_count": len(claimed),
        "recovered_lease_count": recovered_lease_count,
        "lease_owner": lease_owner,
        "claimed": claimed,
        "summary": pool.summary(generation=generation),
    }


def _cached_unique_target_has_exact_pod_url(
    item: dict,
    *,
    full_cfg: dict,
    maps: dict,
) -> bool:
    """Prove one cached target already has the complete desired POD state.

    The reconcile cache contains every carrier-scoped picking and tracking row.
    Unknown providers are never skipped here because they are outside the
    cache scope and must be decided by the Odoo API at push time.
    """
    if _is_cross_source_conflict(item):
        return False
    provider = _payload_provider_identity(item)
    if provider not in {"cmc", "emtc", "westerman"}:
        return False
    key_type, key_value = _payload_lookup_key(item)
    if key_type not in {"tracking_number", "picking_name"} or not key_value:
        return False
    target_url, _, _ = resolve_push_file_url(
        full_cfg,
        local_path=item.get("local_path"),
        source_file_url=item.get("file_url"),
    )
    if not target_url:
        return False
    if key_type == "tracking_number":
        direct_tracking = maps["tracking_by_number"].get((provider, key_value), [])
        if len(direct_tracking) > 1:
            return False
        if len(direct_tracking) == 1:
            return _tracking_has_complete_target_pod(direct_tracking[0], target_url)
        pickings = maps["pickings_by_tracking"].get((provider, key_value), [])
    else:
        pickings = maps["pickings_by_name"].get((provider, key_value), [])
    if len(pickings) != 1:
        return False
    picking_id = int(pickings[0]["id"])
    picking_tracking = maps["tracking_by_picking"].get(picking_id, [])
    return bool(
        len(picking_tracking) == 1
        and _tracking_has_complete_target_pod(picking_tracking[0], target_url)
    )


def payload_item_has_same_target_pod_url(
    item: dict,
    existing_index,
    full_cfg: dict,
) -> bool:
    """Return true only when Odoo already has this exact resolved target URL."""

    if existing_index is None:
        return False
    key_type, key_value = _payload_lookup_key(item)
    target_url, _, _ = resolve_push_file_url(
        full_cfg,
        local_path=item.get("local_path"),
        source_file_url=item.get("file_url"),
    )
    return _index_has_exact_pod_url(
        existing_index,
        key_type=key_type,
        key_value=key_value,
        target_url=target_url,
    )


def _record_push_payload_detail(results: dict, detail: dict) -> None:
    source = str(detail.get("source") or "unknown")
    by_source = results["by_source"][source]
    status = str(detail.get("status") or "failed")
    if status in {"created_tracking", "pushed_tracking", "dry_run_tracking"}:
        results["tracking_pushed"] += 1
        by_source["tracking_pushed"] += 1
    elif status == "skipped_same":
        results["tracking_skipped_same"] += 1
    elif status == "missing_required":
        results["missing_required"] += 1
        by_source["missing_required"] += 1
        if detail.get("retryable") is True:
            by_source["retryable"] += 1
    elif status in {
        "multiple_tracking_matches",
        "multiple_picking_matches",
        "multiple_tracking_records",
    }:
        results["ambiguous"] += 1
        by_source["ambiguous"] += 1
    elif status == "needs_review":
        results["needs_review"] += 1
        by_source["needs_review"] += 1
    elif status == "tracking_not_found":
        results["tracking_not_found"] += 1
        by_source["not_found"] += 1
        by_source["retryable"] += 1
    elif status == "picking_not_found":
        results["picking_not_found"] += 1
        by_source["not_found"] += 1
        by_source["retryable"] += 1
    elif status == "failed":
        results["failed"] += 1
        by_source["failed"] += 1
        if detail.get("retryable") is True:
            by_source["retryable"] += 1
    results["details"].append(detail)
