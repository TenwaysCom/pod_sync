"""Generate and push one incremental Odoo write batch.

The legacy Phase 1A pipeline wrote ``odoo_backfill_payload.json`` into
``phase1a/out/<run>/`` (~157 MB per run, kept 7 days). The console no longer
uses the old Phase 1A example config or writes persistent artifacts there; it
builds the payload from ``config.local.json`` manifests into a temporary
directory and removes it as soon as the push finishes. Only the payload and
the small summary needed by the Westerman pool gate are written.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from core.paths import DEFAULT_SYNC_CONFIG_REL, resolve_project_path
from core.time import utc_now
from domain.identification import (
    build_direct_payload_item,
    build_direct_push_decision,
    build_sources_from_sync_config,
    infer_document_fields,
    load_documents,
    summarize_westerman_source_gate,
)


def _recognition_config(sync_config_path: str | None = None) -> dict:
    resolved_sync_config = resolve_project_path(sync_config_path, DEFAULT_SYNC_CONFIG_REL)
    return {
        "processing_mode": "parse_only",
        "sync_config_path": str(resolved_sync_config),
        "sources": build_sources_from_sync_config(resolved_sync_config),
    }


def _normalized_document(doc: dict) -> tuple[dict, dict]:
    decision = build_direct_push_decision(doc)
    normalized = {
        **doc,
        "match_status": decision["status"],
        "match_key_type": decision["preferred_key_type"],
        "match_key": decision["preferred_key"],
        "candidate_count": len(doc["inferred_picking_names"]) + len(doc["inferred_tracking_numbers"]),
        "candidate_picking_refs": [],
        "reason_code": decision["reason_code"],
        "reason_message": decision["reason_message"],
        "last_match_attempt_at": decision["last_match_attempt_at"],
        "selected_tracking_number": decision["primary_tracking_number"],
        "selected_odoo_picking_ref": None,
        "selected_odoo_picking_id": None,
        "selected_picking_name": decision["primary_picking_name"],
        "primary_picking_name": decision["primary_picking_name"],
        "primary_tracking_number": decision["primary_tracking_number"],
        "preferred_key_type": decision["preferred_key_type"],
        "preferred_key": decision["preferred_key"],
    }
    return decision, normalized


def build_payload_items_for_document(doc: dict) -> tuple[dict, list[dict]]:
    """Build the same payload items as the daily full payload for one document."""

    decision, normalized = _normalized_document(doc)
    if normalized["match_status"] != "ready":
        return decision, []
    split_pickings = decision["direct_split_pickings"]
    if split_pickings:
        return decision, [
            build_direct_payload_item(
                normalized,
                primary_picking_name=split_picking,
                primary_tracking_number=None,
                preferred_key_type="picking_name",
                preferred_key=split_picking,
            )
            for split_picking in split_pickings
        ]
    return decision, [build_direct_payload_item(normalized)]


def build_payload_items_for_record(
    record: dict,
    *,
    source_name: str,
    source_type: str,
) -> tuple[dict, list[dict]]:
    """Build payload items for one manifest record (used by instant push)."""

    doc = infer_document_fields(
        record,
        source_name=source_name,
        source_type=source_type,
    )
    return build_payload_items_for_document(doc)


def build_push_payload(
    output_dir: str | Path | None = None,
    *,
    sync_config_path: str | None = None,
) -> dict:
    """Build this run's payload + summary.

    When ``output_dir`` is omitted a temporary directory is used and marked
    ``ephemeral=True``; ``console.push_service.run_odoo_push`` removes it after
    the push. No ``phase1a/out`` directory is created.
    """

    ephemeral = output_dir is None
    if output_dir is None:
        output_dir = Path(tempfile.mkdtemp(prefix="pod_push_payload_"))
    else:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
    run_name = output_dir.name

    config = _recognition_config(sync_config_path)
    job_id = f"pod-recognition-{run_name}"

    documents, source_statuses = load_documents(config)
    payload_items: list[dict] = []
    ready_documents = 0
    review_documents = 0

    for doc in documents:
        _decision, items = build_payload_items_for_document(doc)
        if items:
            ready_documents += 1
            payload_items.extend(items)
        else:
            review_documents += 1

    document_count = len(documents)
    # Drop the large intermediate list before serializing to keep peak memory low.
    del documents
    payload_items.sort(key=lambda item: (item["preferred_key"] or "", item["file_name"] or ""))

    payload = {
        "job_id": job_id,
        "generated_at": utc_now(),
        "processing_mode": "parse_only",
        "items": payload_items,
    }
    payload_path = output_dir / "odoo_backfill_payload.json"
    # Compact separators keep the payload roughly 25% smaller and much faster
    # to serialize than the previous indent=2 report format.
    with payload_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))

    summary = {
        "job_id": job_id,
        "run_name": run_name,
        "generated_at": payload["generated_at"],
        "output_dir": str(output_dir.resolve()),
        "document_count": document_count,
        "processing_mode": "parse_only",
        "ready_document_count": len(payload_items),
        "review_document_count": review_documents,
        "payload_item_count": len(payload_items),
        "matched_document_count": len(payload_items),
        "unmatched_document_count": review_documents,
        "matched_picking_count": len(payload_items),
        "source_count": len(config.get("sources", [])),
        "source_statuses": source_statuses,
        "westerman_source_gate": summarize_westerman_source_gate(source_statuses),
        "odoo_scope_path": None,
        "sync_config_path": config.get("sync_config_path"),
        "artifacts": {
            "payload_json": str(payload_path.resolve()),
            "summary_json": str((output_dir / "phase1a_summary.json").resolve()),
        },
    }
    summary_path = output_dir / "phase1a_summary.json"
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return {
        "job_id": job_id,
        "run_name": run_name,
        "generated_at": payload["generated_at"],
        "output_dir": str(output_dir),
        "payload_path": str(payload_path),
        "summary_path": str(summary_path),
        "ephemeral": ephemeral,
        "document_count": document_count,
        "payload_item_count": len(payload_items),
        "review_document_count": review_documents,
        "ready_document_count": ready_documents,
        "westerman_source_gate": summary["westerman_source_gate"],
        "source_statuses": source_statuses,
    }


def cleanup_push_payload(payload_info: dict | None) -> None:
    """Delete the temporary payload directory after a push finishes."""

    if not isinstance(payload_info, dict) or not payload_info.get("ephemeral"):
        return
    output_dir = payload_info.get("output_dir")
    if not output_dir:
        return
    shutil.rmtree(output_dir, ignore_errors=True)
