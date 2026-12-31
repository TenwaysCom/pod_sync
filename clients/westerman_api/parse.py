"""Westerman 的解析。

出库单号来自接口里的 shipment_reference（如 WDB2B/OUT/01358）。
运单号只采用 Shipment.external_id。没有这个字段时，才从文件名里取数字参考号，
不用 CMC 的 EU/HK 简写，也不把文件名里的数字当成另一张出库单。
"""

import re
from pathlib import Path

from clients.common.identifiers import (
    merge_unique,
    normalize_picking_name,
    normalize_tracking,
    strip_trailing_alpha,
)


PICKING_PATTERN = re.compile(r"WDB2B[-_ /]?OUT[-_ /]?\d{4,}[A-Z]?(?![A-Z0-9])")
FALLBACK_TRACKING_PATTERN = re.compile(r"(?<![A-Z0-9])[0-9]{8,24}(?![A-Z0-9])")


def _picking_candidates(*texts):
    candidates = []
    for text in texts:
        upper_text = (text or "").upper()
        candidates.extend(PICKING_PATTERN.findall(upper_text))
    normalized = []
    for candidate in candidates:
        key = normalize_picking_name(strip_trailing_alpha(candidate))
        if key and key not in normalized:
            normalized.append(key)
    return normalized


def _fallback_tracking_candidates(*texts):
    candidates = []
    for text in texts:
        upper_text = (text or "").upper()
        candidates.extend(FALLBACK_TRACKING_PATTERN.findall(upper_text))
    normalized = []
    for candidate in candidates:
        if re.fullmatch(r"20\d{6,10}", candidate):
            continue
        key = normalize_tracking(candidate)
        if key and key not in normalized:
            normalized.append(key)
    return normalized


def parse_westerman(record):
    source_path = record.get("source_path") or record.get("local_path") or record.get("file_name") or ""
    file_name = record.get("file_name") or Path(source_path).name
    texts = (
        file_name,
        source_path,
        record.get("local_path"),
        record.get("shipment_reference"),
    )
    explicit_picking = normalize_picking_name(record.get("shipment_reference"))
    picking_names = merge_unique(
        [explicit_picking] if explicit_picking else [],
        _picking_candidates(*texts),
    )
    explicit_tracking = normalize_tracking(record.get("tracking_number"))
    if explicit_tracking:
        tracking_numbers = [explicit_tracking]
    else:
        tracking_numbers = [
            item
            for item in _fallback_tracking_candidates(file_name, source_path, record.get("local_path"))
            if item not in picking_names
        ]
    return picking_names, tracking_numbers, []
