"""历史 Phase 1A 识别流程 CLI 实现。

文件名识别、直接推送决策、payload item 组装与 Westerman 门禁已迁移到
``domain.identification`` / ``domain.parsing`` / ``domain.westerman_gate``。
本模块只保留旧的报告产物导出 CLI（``run_phase1a``）并重导出旧函数名以兼容
已有脚本和 ``phase1a/tests``；新控制台不再调用本模块，也不再向
``phase1a/out`` 写全量 payload。
"""
from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.io_utils import ensure_directory, read_json, read_jsonl, write_csv, write_json
from core.time import utc_now
from domain.identification import (
    SYNC_SOURCE_DEFINITIONS,
    _canonical_direct_split_picking,
    _dedupe_manifest_records,
    _document_sort_key,
    _preferred_identifier,
    _record_identity,
    _record_recency_key,
    _resolve_direct_split_pickings,
    _resolve_primary_picking_name,
    _westerman_allowed_references,
    build_direct_payload_item,
    build_direct_push_decision,
    build_payload_item,
    build_payload_item_for_record,
    build_sources_from_sync_config,
    infer_document_fields,
    load_documents,
    summarize_westerman_source_gate,
)
from domain.westerman_gate import (
    DEFAULT_CANDIDATE_REFRESH_MAX_AGE_HOURS,
    evaluate_westerman_pool_gate,
)
from .matching import build_scope_index, match_document


# Backward-compatible alias used by phase1a tests and old callers.
_build_sources_from_sync_config = build_sources_from_sync_config


MATCHED_REPORT_FIELDS = [
    "job_id",
    "document_uid",
    "source_name",
    "source_type",
    "source_path",
    "file_name",
    "file_url",
    "source_modified_at",
    "inferred_picking_name",
    "inferred_tracking_numbers",
    "match_status",
    "match_key_type",
    "match_key",
    "candidate_count",
    "selected_odoo_picking_ref",
    "selected_odoo_picking_id",
    "document_count_for_picking",
    "is_primary",
    "push_status",
    "push_at",
    "push_error_code",
    "push_error_message",
]

UNMATCHED_REPORT_FIELDS = [
    "job_id",
    "document_uid",
    "source_name",
    "source_type",
    "source_path",
    "file_name",
    "file_url",
    "source_modified_at",
    "inferred_picking_name",
    "inferred_tracking_numbers",
    "match_status",
    "reason_code",
    "reason_message",
    "candidate_count",
    "candidate_picking_refs",
    "last_match_attempt_at",
]

DIRECT_READY_REPORT_FIELDS = [
    "job_id",
    "document_uid",
    "source_name",
    "source_type",
    "source_path",
    "file_name",
    "file_url",
    "local_path",
    "source_modified_at",
    "primary_picking_name",
    "primary_tracking_number",
    "candidate_picking_names",
    "candidate_tracking_numbers",
    "preferred_key_type",
    "preferred_key",
    "status",
    "reason_code",
    "reason_message",
]

DIRECT_REVIEW_REPORT_FIELDS = [
    "job_id",
    "document_uid",
    "source_name",
    "source_type",
    "source_path",
    "file_name",
    "file_url",
    "local_path",
    "source_modified_at",
    "primary_picking_name",
    "primary_tracking_number",
    "candidate_picking_names",
    "candidate_tracking_numbers",
    "preferred_key_type",
    "preferred_key",
    "status",
    "reason_code",
    "reason_message",
]

RUN_NAME_PATTERN = re.compile(r"^(\d{8})(\d{4})$")


def load_config(path):
    config_path = Path(path).resolve()
    config_dir = config_path.parent
    config = read_json(config_path)
    if config.get("output_dir"):
        config["output_dir"] = str(_resolve_config_path(config["output_dir"], config_dir))
    if config.get("odoo_scope_path"):
        config["odoo_scope_path"] = str(_resolve_config_path(config["odoo_scope_path"], config_dir))
    if config.get("sync_config_path"):
        config["sync_config_path"] = str(_resolve_config_path(config["sync_config_path"], config_dir))
    for source in config.get("sources", []):
        if source.get("manifest_path"):
            source["manifest_path"] = str(_resolve_config_path(source["manifest_path"], config_dir))
    if not config.get("sources") and config.get("sync_config_path"):
        config["sources"] = build_sources_from_sync_config(config["sync_config_path"])
    return config


def _resolve_config_path(raw_path, config_dir):
    path = Path(raw_path)
    if path.is_absolute():
        return path
    return (config_dir / path).resolve()


def _next_run_name(output_root):
    local_date = datetime.now().astimezone().strftime("%Y%m%d")
    next_sequence = 1
    output_root = Path(output_root)
    if output_root.exists():
        for child in output_root.iterdir():
            if not child.is_dir():
                continue
            match = RUN_NAME_PATTERN.fullmatch(child.name)
            if not match or match.group(1) != local_date:
                continue
            next_sequence = max(next_sequence, int(match.group(2)) + 1)
    return f"{local_date}{next_sequence:04d}"


def resolve_run_context(config):
    base_output_dir = Path(config["output_dir"])
    if config.get("auto_run_dir"):
        output_root = ensure_directory(base_output_dir)
        # Reserve the run directory atomically.  Two jobs can calculate the
        # same next sequence before either starts writing; mkdir(exist_ok=False)
        # turns that race into a retry instead of letting both jobs share one
        # output directory.
        while True:
            run_name = _next_run_name(output_root)
            output_dir = output_root / run_name
            try:
                output_dir.mkdir(exist_ok=False)
            except FileExistsError:
                continue
            return run_name, output_dir

    output_dir = ensure_directory(base_output_dir)
    return output_dir.resolve().name, output_dir


def resolve_processing_mode(config):
    mode = config.get("processing_mode")
    if mode:
        if mode not in {"parse_only", "scope_match"}:
            raise SystemExit(f"Unsupported processing_mode: {mode}")
        return mode
    if config.get("odoo_scope_path"):
        return "scope_match"
    return "parse_only"


def build_report_row(job_id, doc, decision):
    base = {
        "job_id": job_id,
        "document_uid": doc["document_uid"],
        "source_name": doc["source_name"],
        "source_type": doc["source_type"],
        "source_path": doc["source_path"],
        "file_name": doc["file_name"],
        "file_url": doc["file_url"],
        "source_modified_at": doc["source_modified_at"],
        "inferred_picking_name": ",".join(doc["inferred_picking_names"]),
        "inferred_tracking_numbers": ",".join(doc["inferred_tracking_numbers"]),
        "match_status": decision["match_status"],
    }
    return base


def run_phase1a(config_path):
    config = load_config(config_path)
    run_name, output_dir = resolve_run_context(config)
    job_id = config.get("job_id") or f"pod-recognition-{run_name}"
    processing_mode = resolve_processing_mode(config)
    scope_index = build_scope_index(config["odoo_scope_path"]) if processing_mode == "scope_match" else None
    parsed_documents, source_statuses = load_documents(config)

    matched_rows = []
    unmatched_rows = []
    matched_groups = {}
    parsed_output = []
    payload_items = []

    for doc in parsed_documents:
        if processing_mode == "scope_match":
            decision = match_document(doc, scope_index)
            selected = decision["selected"]
            selected_tracking_number = None
            if decision["match_key_type"] == "tracking_number":
                selected_tracking_number = decision["match_key"]
            normalized = {
                **doc,
                "match_status": decision["match_status"],
                "match_key_type": decision["match_key_type"],
                "match_key": decision["match_key"],
                "candidate_count": decision["candidate_count"],
                "candidate_picking_refs": decision["candidate_picking_refs"],
                "reason_code": decision["reason_code"],
                "reason_message": decision["reason_message"],
                "last_match_attempt_at": decision["last_match_attempt_at"],
                "selected_tracking_number": selected_tracking_number,
                "selected_odoo_picking_ref": selected.ref if selected else None,
                "selected_odoo_picking_id": selected.odoo_picking_id if selected else None,
                "selected_picking_name": selected.picking_name if selected else None,
                "primary_picking_name": selected.picking_name if selected else None,
                "primary_tracking_number": selected_tracking_number,
                "preferred_key_type": decision["match_key_type"],
                "preferred_key": decision["match_key"],
            }
            parsed_output.append(normalized)
            if selected:
                group_key = (selected.picking_name, selected.odoo_picking_id)
                if group_key not in matched_groups:
                    matched_groups[group_key] = {
                        "picking": selected,
                        "documents": [],
                    }
                matched_groups[group_key]["documents"].append(normalized)
            else:
                row = {
                    **build_report_row(job_id, doc, decision),
                    "reason_code": decision["reason_code"],
                    "reason_message": decision["reason_message"],
                    "candidate_count": decision["candidate_count"],
                    "candidate_picking_refs": ",".join(decision["candidate_picking_refs"]),
                    "last_match_attempt_at": decision["last_match_attempt_at"],
                }
                unmatched_rows.append(row)
        else:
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
            parsed_output.append(normalized)

            direct_split_pickings = decision["direct_split_pickings"]
            if normalized["match_status"] == "ready" and direct_split_pickings:
                for split_picking in direct_split_pickings:
                    row = {
                        "job_id": job_id,
                        "document_uid": normalized["document_uid"],
                        "source_name": normalized["source_name"],
                        "source_type": normalized["source_type"],
                        "source_path": normalized["source_path"],
                        "file_name": normalized["file_name"],
                        "file_url": normalized["file_url"],
                        "local_path": normalized["local_path"],
                        "source_modified_at": normalized["source_modified_at"],
                        "primary_picking_name": split_picking,
                        "primary_tracking_number": None,
                        "candidate_picking_names": ",".join(normalized["inferred_picking_names"]),
                        "candidate_tracking_numbers": ",".join(normalized["inferred_tracking_numbers"]),
                        "preferred_key_type": "picking_name",
                        "preferred_key": split_picking,
                        "status": normalized["match_status"],
                        "reason_code": None,
                        "reason_message": None,
                    }
                    matched_rows.append(row)
                    payload_items.append(
                        build_direct_payload_item(
                            normalized,
                            primary_picking_name=split_picking,
                            primary_tracking_number=None,
                            preferred_key_type="picking_name",
                            preferred_key=split_picking,
                        )
                    )
            else:
                row = {
                    "job_id": job_id,
                    "document_uid": normalized["document_uid"],
                    "source_name": normalized["source_name"],
                    "source_type": normalized["source_type"],
                    "source_path": normalized["source_path"],
                    "file_name": normalized["file_name"],
                    "file_url": normalized["file_url"],
                    "local_path": normalized["local_path"],
                    "source_modified_at": normalized["source_modified_at"],
                    "primary_picking_name": normalized["primary_picking_name"],
                    "primary_tracking_number": normalized["primary_tracking_number"],
                    "candidate_picking_names": ",".join(normalized["inferred_picking_names"]),
                    "candidate_tracking_numbers": ",".join(normalized["inferred_tracking_numbers"]),
                    "preferred_key_type": normalized["preferred_key_type"],
                    "preferred_key": normalized["preferred_key"],
                    "status": normalized["match_status"],
                    "reason_code": normalized["reason_code"],
                    "reason_message": normalized["reason_message"],
                }
                if normalized["match_status"] == "ready":
                    matched_rows.append(row)
                    payload_items.append(build_direct_payload_item(normalized))
                else:
                    unmatched_rows.append(row)

    if processing_mode == "scope_match":
        for group in matched_groups.values():
            picking = group["picking"]
            documents = group["documents"]
            documents = sorted(documents, key=_document_sort_key, reverse=True)
            payload_items.append(build_payload_item(picking, documents))
            for index, document in enumerate(documents):
                doc = document
                row = {
                    **build_report_row(job_id, doc, doc),
                    "match_key_type": doc["match_key_type"],
                    "match_key": doc["match_key"],
                    "candidate_count": doc["candidate_count"],
                    "selected_odoo_picking_ref": doc["selected_odoo_picking_ref"],
                    "selected_odoo_picking_id": doc["selected_odoo_picking_id"],
                    "document_count_for_picking": len(documents),
                    "is_primary": index == 0,
                    "push_status": "pending",
                    "push_at": None,
                    "push_error_code": None,
                    "push_error_message": None,
                }
                matched_rows.append(row)
        matched_rows.sort(key=lambda row: (row["selected_odoo_picking_ref"] or "", row["file_name"] or ""))
        unmatched_rows.sort(key=lambda row: (row["reason_code"] or "", row["file_name"] or ""))
        payload_items.sort(key=lambda item: item["picking_name"])
    else:
        payload_items.sort(key=lambda item: (item["preferred_key"] or "", item["file_name"] or ""))
        matched_rows.sort(key=lambda row: (row["preferred_key"] or "", row["file_name"] or ""))
        unmatched_rows.sort(key=lambda row: (row["reason_code"] or "", row["file_name"] or ""))

    payload = {
        "job_id": job_id,
        "generated_at": utc_now(),
        "processing_mode": processing_mode,
        "items": payload_items,
    }

    summary = {
        "job_id": job_id,
        "run_name": run_name,
        "generated_at": payload["generated_at"],
        "output_dir": str(Path(output_dir).resolve()),
        "document_count": len(parsed_documents),
        "processing_mode": processing_mode,
        "ready_document_count": len(matched_rows),
        "review_document_count": len(unmatched_rows),
        "payload_item_count": len(payload_items),
        "matched_document_count": len(matched_rows),
        "unmatched_document_count": len(unmatched_rows),
        "matched_picking_count": len(payload_items),
        "source_count": len(config.get("sources", [])),
        "source_statuses": source_statuses,
        "westerman_source_gate": summarize_westerman_source_gate(
            source_statuses
        ),
        "odoo_scope_path": str(Path(config["odoo_scope_path"]).resolve()) if config.get("odoo_scope_path") else None,
        "sync_config_path": str(Path(config["sync_config_path"]).resolve()) if config.get("sync_config_path") else None,
        "artifacts": {
            "parsed_documents_json": str((Path(output_dir) / "parsed_documents.json").resolve()),
            "matched_report_csv": str((Path(output_dir) / "pod_backfill_matched_report.csv").resolve()),
            "matched_report_json": str((Path(output_dir) / "pod_backfill_matched_report.json").resolve()),
            "unmatched_report_csv": str((Path(output_dir) / "pod_backfill_unmatched_report.csv").resolve()),
            "unmatched_report_json": str((Path(output_dir) / "pod_backfill_unmatched_report.json").resolve()),
            "payload_json": str((Path(output_dir) / "odoo_backfill_payload.json").resolve()),
            "summary_json": str((Path(output_dir) / "phase1a_summary.json").resolve()),
        },
    }

    write_json(Path(output_dir) / "parsed_documents.json", parsed_output)
    write_json(Path(output_dir) / "pod_backfill_matched_report.json", matched_rows)
    write_json(Path(output_dir) / "pod_backfill_unmatched_report.json", unmatched_rows)
    write_json(Path(output_dir) / "odoo_backfill_payload.json", payload)
    if processing_mode == "scope_match":
        matched_field_order = MATCHED_REPORT_FIELDS
        unmatched_field_order = UNMATCHED_REPORT_FIELDS
    else:
        matched_field_order = DIRECT_READY_REPORT_FIELDS
        unmatched_field_order = DIRECT_REVIEW_REPORT_FIELDS
    write_csv(Path(output_dir) / "pod_backfill_matched_report.csv", _ordered_rows(matched_rows, matched_field_order))
    write_csv(Path(output_dir) / "pod_backfill_unmatched_report.csv", _ordered_rows(unmatched_rows, unmatched_field_order))
    write_json(Path(output_dir) / "phase1a_summary.json", summary)

    return summary


def _ordered_rows(rows, field_order):
    ordered = []
    for row in rows:
        new_row = {}
        for field in field_order:
            new_row[field] = row.get(field)
        ordered.append(new_row)
    return ordered
