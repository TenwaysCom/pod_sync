"""Shared identification rules and payload item shaping.

Moved out of the legacy ``phase1a`` pipeline so that console, odoo, webapp and
the legacy Phase 1A CLI all share one implementation without console importing
``phase1a`` as a runtime library.
"""

from __future__ import annotations

from pathlib import Path

from core.io_utils import read_json, read_jsonl
from core.time import utc_now
from domain.parsing import infer_document_fields
from domain.westerman_gate import (
    DEFAULT_CANDIDATE_REFRESH_MAX_AGE_HOURS,
    evaluate_westerman_pool_gate,
)


SYNC_SOURCE_DEFINITIONS = (
    {"source_type": "onedrive", "config_keys": ("cmc_onedrive", "onedrive"), "default_label": "CMC"},
    {"source_type": "gdrive", "config_keys": ("emtc_gdrive", "gdrive"), "default_label": "EMTC"},
    {"source_type": "westerman_api", "config_keys": ("westerman_api",), "default_label": "Westerman"},
    {"source_type": "burger_api", "config_keys": ("burger_ingest", "burger_api", "burger"), "default_label": "Burger"},
)


def build_sources_from_sync_config(sync_config_path):
    sync_config_path = Path(sync_config_path).resolve()
    sync_config_dir = sync_config_path.parent
    sync_config = read_json(sync_config_path)
    download_cfg = sync_config.get("download", {})
    base_dir = Path(download_cfg.get("base_dir", "downloads"))
    if not base_dir.is_absolute():
        base_dir = (sync_config_dir / base_dir).resolve()
    integrity_root = base_dir / "_integrity"

    sources = []
    for definition in SYNC_SOURCE_DEFINITIONS:
        source_type = definition["source_type"]
        source_cfg = {}
        for key in definition["config_keys"]:
            if key in sync_config:
                source_cfg = sync_config[key]
                break
        if not source_cfg:
            continue
        if source_type == "westerman_api":
            if source_cfg.get("enabled") is not True:
                continue
        elif not source_cfg.get("enabled", True):
            continue
        # Burger PODs are pushed in by Odoo instead of being pulled. During a
        # feature-branch pilot this flag keeps the daily Phase 1A payload from
        # re-pushing Burger documents to the production Odoo database.
        if source_type == "burger_api" and source_cfg.get("phase1a_enabled", True) is not True:
            continue
        source_name = source_cfg.get("warehouse") or definition["default_label"]
        source = {
            "manifest_path": str((integrity_root / source_name / f"{source_type}.jsonl").resolve()),
            "source_name": source_name,
            "source_type": source_type,
        }
        if source_type == "westerman_api":
            raw_pool_path = source_cfg.get("pool_path") or (
                Path("runtime") / "westerman" / "pod_pull_pool.sqlite3"
            )
            try:
                pool_path = Path(raw_pool_path)
                if not pool_path.is_absolute():
                    pool_path = (sync_config_dir / pool_path).resolve()
                source["pool_path"] = str(pool_path)
            except (OSError, TypeError, ValueError):
                source["pool_path"] = raw_pool_path
            source["candidate_refresh_max_age_hours"] = source_cfg.get(
                "candidate_refresh_max_age_hours",
                DEFAULT_CANDIDATE_REFRESH_MAX_AGE_HOURS,
            )
        sources.append(source)
    return sources


# Backward-compatible alias for legacy phase1a tests/imports.
_build_sources_from_sync_config = build_sources_from_sync_config


def _record_identity(record):
    return (
        record.get("source"),
        record.get("warehouse"),
        record.get("source_file_id") or record.get("source_path") or record.get("local_path") or record.get("file_name"),
    )


def _record_recency_key(record):
    return (
        record.get("downloaded_at") or "",
        record.get("source_modified_time") or "",
        record.get("_line_number") or 0,
    )


def _dedupe_manifest_records(records):
    latest_by_identity = {}
    for record in records:
        identity = _record_identity(record)
        current = latest_by_identity.get(identity)
        if current is None or _record_recency_key(record) >= _record_recency_key(current):
            latest_by_identity[identity] = record
    deduped = list(latest_by_identity.values())
    deduped.sort(key=lambda row: (row.get("downloaded_at") or "", row.get("source_modified_time") or "", row.get("_line_number") or 0))
    return deduped


def _westerman_allowed_references(source, status):
    """Fail closed to pool rows that completed a full, approved download."""

    if source.get("source_type") != "westerman_api":
        return None
    status["pool_filtered_record_count"] = 0
    gate = evaluate_westerman_pool_gate(
        source.get("pool_path"),
        max_age_hours=source.get("candidate_refresh_max_age_hours"),
    )
    status["pool_gate_status"] = gate["status"]
    for key in (
        "pool_path",
        "candidate_refresh_status",
        "candidate_refresh_updated_at",
        "candidate_refresh_age_seconds",
        "candidate_refresh_max_age_hours",
    ):
        if key in gate:
            status[key] = gate[key]
    if gate["status"] != "ok":
        status["status"] = "pool_gate_blocked"
        return set()
    return gate["eligible_references"]


def load_documents(config):
    documents = []
    source_statuses = []
    for source in config.get("sources", []):
        manifest_path = Path(source["manifest_path"])
        status = {
            "source_name": source.get("source_name"),
            "source_type": source.get("source_type"),
            "manifest_path": str(manifest_path.resolve()),
            "manifest_exists": manifest_path.exists(),
            "record_count": 0,
            "unique_record_count": 0,
            "duplicate_record_count": 0,
            "status": "ok" if manifest_path.exists() else "missing_manifest",
        }
        if not manifest_path.exists():
            source_statuses.append(status)
            continue

        records = read_jsonl(manifest_path)
        status["record_count"] = len(records)
        deduped_records = _dedupe_manifest_records(records)
        status["unique_record_count"] = len(deduped_records)
        status["duplicate_record_count"] = len(records) - len(deduped_records)
        allowed_westerman_references = _westerman_allowed_references(source, status)
        for record in deduped_records:
            if allowed_westerman_references is not None:
                shipment_reference = str(record.get("shipment_reference") or "").strip()
                if shipment_reference not in allowed_westerman_references:
                    status["pool_filtered_record_count"] += 1
                    continue
            documents.append(
                infer_document_fields(
                    record,
                    source_name=source.get("source_name"),
                    source_type=source.get("source_type"),
                )
            )
        source_statuses.append(status)
    return documents, source_statuses


def summarize_westerman_source_gate(source_statuses):
    """Expose the Phase-side Westerman gate even when it filtered all items."""

    westerman_statuses = [
        status
        for status in source_statuses
        if status.get("source_type") == "westerman_api"
    ]
    if not westerman_statuses:
        return {
            "status": "not_applicable",
            "filtered_record_count": 0,
            "source_count": 0,
        }

    gate_statuses = [
        str(status.get("pool_gate_status") or "not_evaluated")
        for status in westerman_statuses
    ]
    gate_status = next(
        (status for status in gate_statuses if status != "ok"),
        gate_statuses[0],
    )
    filtered_record_count = 0
    for status in westerman_statuses:
        try:
            filtered_record_count += int(
                status.get("pool_filtered_record_count") or 0
            )
        except (TypeError, ValueError):
            continue

    result = {
        "status": gate_status,
        "filtered_record_count": filtered_record_count,
        "source_count": len(westerman_statuses),
    }
    evidence = next(
        (
            status
            for status in westerman_statuses
            if str(status.get("pool_gate_status") or "not_evaluated")
            == gate_status
        ),
        westerman_statuses[0],
    )
    for key in (
        "pool_path",
        "candidate_refresh_status",
        "candidate_refresh_updated_at",
        "candidate_refresh_age_seconds",
        "candidate_refresh_max_age_hours",
    ):
        if key in evidence:
            result[key] = evidence[key]
    return result


def _preferred_identifier(doc):
    primary_picking_name = _resolve_primary_picking_name(doc["inferred_picking_names"])
    primary_tracking_number = doc["inferred_tracking_numbers"][0] if len(doc["inferred_tracking_numbers"]) == 1 else None

    if primary_picking_name:
        return {
            "primary_picking_name": primary_picking_name,
            "primary_tracking_number": primary_tracking_number,
            "preferred_key_type": "picking_name",
            "preferred_key": primary_picking_name,
        }
    if primary_tracking_number:
        return {
            "primary_picking_name": primary_picking_name,
            "primary_tracking_number": primary_tracking_number,
            "preferred_key_type": "tracking_number",
            "preferred_key": primary_tracking_number,
        }
    if doc["inferred_picking_names"]:
        return {
            "primary_picking_name": None,
            "primary_tracking_number": primary_tracking_number,
            "preferred_key_type": "picking_name",
            "preferred_key": doc["inferred_picking_names"][0],
        }
    if doc["inferred_tracking_numbers"]:
        return {
            "primary_picking_name": primary_picking_name,
            "primary_tracking_number": None,
            "preferred_key_type": "tracking_number",
            "preferred_key": doc["inferred_tracking_numbers"][0],
        }
    return {
        "primary_picking_name": None,
        "primary_tracking_number": None,
        "preferred_key_type": None,
        "preferred_key": None,
    }


def _picking_alias_suffix(value):
    if not value:
        return None
    if value.startswith("WCB2BOUT"):
        return value[len("WCB2BOUT"):]
    if value.startswith("WCB2COUT"):
        return value[len("WCB2COUT"):]
    if value.startswith("WDB2BOUT"):
        return value[len("WDB2BOUT"):]
    if value.startswith("WBB2BOUT"):
        return value[len("WBB2BOUT"):]
    if value.startswith("WBB2COUT"):
        return value[len("WBB2COUT"):]
    if value.startswith("WBB2BRET"):
        return value[len("WBB2BRET"):]
    if value.startswith("OTHER"):
        return value[len("OTHER"):]
    if value.startswith("EU"):
        return value[len("EU"):]
    if value.startswith("HK"):
        return value[len("HK"):]
    return None


def _resolve_primary_picking_name(candidates):
    if len(candidates) == 1:
        return candidates[0]
    suffixes = [_picking_alias_suffix(candidate) for candidate in candidates]
    alias_suffixes = {suffix for suffix in suffixes if suffix is not None}
    alias_suffixes.discard(None)
    if len(alias_suffixes) == 1 and all(suffix is not None for suffix in suffixes):
        for candidate in candidates:
            if (
                candidate.startswith("WCB2BOUT")
                or candidate.startswith("WCB2COUT")
                or candidate.startswith("WDB2BOUT")
                or candidate.startswith("WBB2BOUT")
                or candidate.startswith("WBB2COUT")
            ):
                return candidate
        return candidates[0]
    return None


def _canonical_direct_split_picking(candidate):
    if not candidate:
        return None

    # Parse-only mode can safely fan out CMC multi-order files such as
    # `EU-22246-47.pdf` into multiple payload items. The parser already emits
    # both restored WCB2B keys and shorthand aliases, so we collapse them into
    # a single canonical picking key here.
    if candidate.startswith("WBB2BRET") or candidate.startswith("OTHER"):
        return candidate
    if candidate.startswith("WBB2BOUT") or candidate.startswith("WBB2COUT"):
        return candidate
    if candidate.startswith("WCB2COUT"):
        return candidate
    if candidate.startswith("WDB2BOUT"):
        return candidate
    suffix = _picking_alias_suffix(candidate)
    if suffix is not None:
        if candidate.startswith("HK"):
            return f"WCB2COUT{suffix}"
        return f"WCB2BOUT{suffix}"
    if candidate.startswith("WHOUT"):
        return candidate
    return None


def _resolve_direct_split_pickings(doc):
    if doc["inferred_tracking_numbers"]:
        return []
    if len(doc["inferred_picking_names"]) <= 1:
        return []

    split_pickings = []
    for candidate in doc["inferred_picking_names"]:
        canonical = _canonical_direct_split_picking(candidate)
        if canonical and canonical not in split_pickings:
            split_pickings.append(canonical)
    return split_pickings if len(split_pickings) > 1 else []


def build_direct_push_decision(doc):
    identifier_info = _preferred_identifier(doc)
    direct_split_pickings = _resolve_direct_split_pickings(doc)
    inferred_picking_names = doc["inferred_picking_names"]
    inferred_tracking_numbers = doc["inferred_tracking_numbers"]
    has_any_identifier = bool(inferred_picking_names or inferred_tracking_numbers)
    has_primary_picking = identifier_info["primary_picking_name"] is not None or bool(direct_split_pickings)
    has_primary_tracking = identifier_info["primary_tracking_number"] is not None

    reason_code = None
    reason_message = None
    if not has_any_identifier:
        reason_code = "NO_IDENTIFIER_FOUND"
        reason_message = "The POD file name/path did not yield a usable picking_name or tracking_number."
    elif len(inferred_picking_names) > 1 and not direct_split_pickings and not has_primary_picking and not has_primary_tracking:
        reason_code = "MULTIPLE_PICKING_CANDIDATES"
        reason_message = "The POD file yielded multiple picking_name candidates and no single tracking_number fallback."
    elif len(inferred_tracking_numbers) > 1 and not has_primary_tracking and not has_primary_picking:
        reason_code = "MULTIPLE_TRACKING_CANDIDATES"
        reason_message = "The POD file yielded multiple tracking_number candidates and no single picking_name fallback."

    status = "ready" if reason_code is None else "needs_review"
    return {
        "status": status,
        "reason_code": reason_code,
        "reason_message": reason_message,
        "preferred_key_type": identifier_info["preferred_key_type"],
        "preferred_key": identifier_info["preferred_key"],
        "primary_picking_name": identifier_info["primary_picking_name"],
        "primary_tracking_number": identifier_info["primary_tracking_number"],
        "direct_split_pickings": direct_split_pickings,
        "last_match_attempt_at": utc_now(),
    }


def _document_sort_key(doc):
    return (
        doc.get("source_modified_at") or "",
        doc.get("file_name") or "",
        doc.get("document_uid") or "",
    )


def build_payload_item(picking, documents):
    documents = sorted(documents, key=_document_sort_key, reverse=True)
    primary_document = documents[0]
    payload_documents = []
    for index, document in enumerate(documents):
        tracking_number = document["selected_tracking_number"]
        if not tracking_number and len(document["inferred_tracking_numbers"]) == 1:
            tracking_number = document["inferred_tracking_numbers"][0]
        payload_documents.append(
            {
                "document_uid": document["document_uid"],
                "document_state": "current",
                "is_current": True,
                "is_primary": index == 0,
                "source_name": document["source_name"],
                "source_type": document["source_type"],
                "source_file_id": document["source_file_id"],
                "shipment_reference": document.get("shipment_reference"),
                "source_path": document["source_path"],
                "match_level": "document",
                "match_key_type": document["match_key_type"],
                "match_key": document["match_key"],
                "tracking_number": tracking_number,
                "file_name": document["file_name"],
                "file_url": document["file_url"],
                "local_path": document["local_path"],
                "mime_type": document["mime_type"],
                "file_ext": document["file_ext"],
                "source_modified_at": document["source_modified_at"],
                "first_seen_at": document["first_seen_at"],
                "last_seen_at": document["last_seen_at"],
            }
        )

    primary_payload_document = payload_documents[0]
    preferred_key_type = primary_document["match_key_type"]
    preferred_key = primary_document["match_key"]
    return {
        "payload_item_id": f"{primary_document['document_uid']}::{preferred_key or picking.picking_name}",
        "identifier_status": "ready",
        "preferred_key_type": preferred_key_type,
        "preferred_key": preferred_key,
        "primary_picking_name": picking.picking_name,
        "primary_tracking_number": primary_payload_document["tracking_number"],
        "candidate_picking_names": primary_document["inferred_picking_names"],
        "candidate_tracking_numbers": primary_document["inferred_tracking_numbers"],
        "display_label": picking.picking_name,
        "odoo_picking_id": picking.odoo_picking_id,
        "picking_name": picking.picking_name,
        "tracking_number": primary_payload_document["tracking_number"],
        "shipment_reference": primary_document.get("shipment_reference"),
        "source_name": primary_payload_document["source_name"],
        "source_type": primary_payload_document["source_type"],
        "source_file_id": primary_payload_document["source_file_id"],
        "source_path": primary_payload_document["source_path"],
        "file_name": primary_payload_document["file_name"],
        "file_url": primary_payload_document["file_url"],
        "local_path": primary_payload_document["local_path"],
        "mime_type": primary_payload_document["mime_type"],
        "file_ext": primary_payload_document["file_ext"],
        "source_modified_at": primary_payload_document["source_modified_at"],
        "first_seen_at": primary_payload_document["first_seen_at"],
        "last_seen_at": primary_payload_document["last_seen_at"],
        "pod_state": "found",
        "pod_sync_status": "ok",
        "document_count": len(payload_documents),
        "primary_document_uid": primary_document["document_uid"],
        "documents": payload_documents,
    }


def build_direct_payload_item(
    document,
    *,
    primary_picking_name=None,
    primary_tracking_number=None,
    preferred_key_type=None,
    preferred_key=None,
):
    primary_picking_name = primary_picking_name if primary_picking_name is not None else document.get("primary_picking_name")
    primary_tracking_number = (
        primary_tracking_number if primary_tracking_number is not None else document.get("primary_tracking_number")
    )
    preferred_key_type = preferred_key_type if preferred_key_type is not None else document["preferred_key_type"]
    preferred_key = preferred_key if preferred_key is not None else document["preferred_key"]
    primary_label = primary_picking_name or primary_tracking_number or document["document_uid"]
    payload_document = {
        "document_uid": document["document_uid"],
        "document_state": "current",
        "is_current": True,
        "is_primary": True,
        "source_name": document["source_name"],
        "source_type": document["source_type"],
        "source_file_id": document["source_file_id"],
        "shipment_reference": document.get("shipment_reference"),
        "source_path": document["source_path"],
        "preferred_key_type": preferred_key_type,
        "preferred_key": preferred_key,
        "primary_picking_name": primary_picking_name,
        "primary_tracking_number": primary_tracking_number,
        "candidate_picking_names": document["inferred_picking_names"],
        "candidate_tracking_numbers": document["inferred_tracking_numbers"],
        "file_name": document["file_name"],
        "file_url": document["file_url"],
        "local_path": document["local_path"],
        "mime_type": document["mime_type"],
        "file_ext": document["file_ext"],
        "source_modified_at": document["source_modified_at"],
        "first_seen_at": document["first_seen_at"],
        "last_seen_at": document["last_seen_at"],
    }
    payload_item_id = document["document_uid"] if not preferred_key else f"{document['document_uid']}::{preferred_key}"
    return {
        "payload_item_id": payload_item_id,
        "identifier_status": "ready",
        "preferred_key_type": preferred_key_type,
        "preferred_key": preferred_key,
        "primary_picking_name": primary_picking_name,
        "primary_tracking_number": primary_tracking_number,
        "candidate_picking_names": document["inferred_picking_names"],
        "candidate_tracking_numbers": document["inferred_tracking_numbers"],
        "display_label": primary_label,
        "picking_name": primary_picking_name,
        "tracking_number": primary_tracking_number,
        "shipment_reference": document.get("shipment_reference"),
        "source_name": document["source_name"],
        "source_type": document["source_type"],
        "source_file_id": document["source_file_id"],
        "source_path": document["source_path"],
        "file_name": document["file_name"],
        "file_url": document["file_url"],
        "local_path": document["local_path"],
        "mime_type": document["mime_type"],
        "file_ext": document["file_ext"],
        "source_modified_at": document["source_modified_at"],
        "first_seen_at": document["first_seen_at"],
        "last_seen_at": document["last_seen_at"],
        "document_count": 1,
        "primary_document_uid": document["document_uid"],
        "documents": [payload_document],
    }


def build_payload_item_for_record(record, *, source_name, source_type):
    """Build one push payload item with the same rules as ``run_phase1a``.

    Used by the Odoo -> pod_sync ingest interface so an immediately pushed
    document is parsed, keyed, and shaped exactly like the daily Phase 1A
    payload. Callers must only push when ``decision['status'] == 'ready'``.
    """

    document = infer_document_fields(
        record,
        source_name=source_name,
        source_type=source_type,
    )
    decision = build_direct_push_decision(document)
    normalized = {
        **document,
        "match_key_type": decision["preferred_key_type"],
        "match_key": decision["preferred_key"],
        "preferred_key_type": decision["preferred_key_type"],
        "preferred_key": decision["preferred_key"],
        "primary_picking_name": decision["primary_picking_name"],
        "primary_tracking_number": decision["primary_tracking_number"],
    }
    return decision, build_direct_payload_item(normalized)
