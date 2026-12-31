"""按连接器分发解析。

CMC、EMTC、Westerman、Burger、UK CMC 的规则各自一份。
本文件只认出连接器、调用对应模块，并拼成识别流程要的文档字段。
标识归一化在 clients/common/identifiers.py，因为每家都是同一套。
"""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from clients.cmc_onedrive.parse import extract_picking_candidates, parse_cmc
from clients.common.identifiers import (
    build_document_uid,
    canonicalize_key,
    normalize_picking_name,
    normalize_tracking,
    parse_bool,
)
from clients.emtc_gdrive.parse import parse_emtc
from clients.uk_cmc_onedrive.parse import parse_uk_cmc
from clients.westerman_api.parse import parse_westerman
from clients.common.burger_parse import parse_burger


def _picking_candidate_suffix(candidate):
    prefixes = (
        "WCB2BOUT",
        "WCB2COUT",
        "WDB2BOUT",
        "WBB2BRET",
        "Other",
        "EU",
        "HK",
    )
    for prefix in prefixes:
        if candidate.startswith(prefix):
            return candidate[len(prefix):]
    return None


def _has_effective_multiple_picking_candidates(candidates):
    """同一张单写成 EU22114 和 WCB2BOUT22114 时，不算两张单。"""
    if len(candidates) <= 1:
        return False
    suffixes = [_picking_candidate_suffix(candidate) for candidate in candidates]
    if all(suffix is not None for suffix in suffixes) and len(set(suffixes)) == 1:
        return False
    return True


def _select_parser(source_name, source_type):
    kind = str(source_type or "").strip().lower()
    name = canonicalize_key(source_name)
    if kind in {"burger_api", "burger"} or name == "BURGER":
        return parse_burger
    if kind == "westerman_api" or name == "WESTERMAN":
        return parse_westerman
    if kind in {"uk_cmc", "uk_cmc_onedrive"} or (name.startswith("UK") and "CMC" in name):
        return parse_uk_cmc
    if kind in {"onedrive", "cmc_onedrive"} or name.startswith("CMC"):
        return parse_cmc
    if kind in {"gdrive", "google_drive", "emtc_gdrive"} or name.startswith("EMTC"):
        return parse_emtc
    return None


def infer_document_fields(record, source_name=None, source_type=None):
    source_name = source_name or record.get("warehouse") or record.get("source") or "UNKNOWN"
    source_type = source_type or record.get("source") or "unknown"
    source_path = record.get("source_path") or record.get("local_path") or record.get("file_name") or ""
    file_name = record.get("file_name") or Path(source_path).name
    file_url = record.get("source_url")
    parser = _select_parser(source_name, source_type)
    if parser is None:
        picking_names, tracking_numbers, parse_notes = [], [], ["unknown_connector"]
    else:
        picking_names, tracking_numbers, parse_notes = parser(record)
        parse_notes = list(parse_notes)

    if not picking_names and not tracking_numbers:
        parse_notes.append("picking_name_not_found")
    if file_url in (None, ""):
        parse_notes.append("source_url_missing")
    if _has_effective_multiple_picking_candidates(picking_names):
        parse_notes.append("multiple_picking_candidates")

    return {
        "document_uid": build_document_uid(
            source_type=source_type,
            source_name=source_name,
            source_file_id=record.get("source_file_id"),
            source_path=source_path,
        ),
        "source_name": source_name,
        "source_type": source_type,
        "source_file_id": record.get("source_file_id"),
        "shipment_reference": record.get("shipment_reference"),
        "source_path": source_path,
        "file_name": file_name,
        "file_url": file_url,
        "mime_type": record.get("mime_type"),
        "file_ext": Path(file_name).suffix.lower(),
        "source_modified_at": record.get("source_modified_time"),
        "first_seen_at": record.get("downloaded_at"),
        "last_seen_at": record.get("downloaded_at") or record.get("source_modified_time"),
        "local_path": record.get("local_path"),
        "inferred_picking_names": picking_names,
        "inferred_tracking_numbers": tracking_numbers,
        "parse_notes": parse_notes,
        "raw_record": record,
    }


__all__ = [
    "build_document_uid",
    "canonicalize_key",
    "extract_picking_candidates",
    "infer_document_fields",
    "normalize_picking_name",
    "normalize_tracking",
    "parse_bool",
]
