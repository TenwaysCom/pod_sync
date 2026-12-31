"""EMTC Google Drive 的文件名解析。

EMTC 文件名里是运单号，例如 2026-03-19_3SYZXG8293874.png、LA857793468NL。
不把 EU/HK 简写或 Westerman 的出库单号套到 EMTC 上。
"""

import re
from pathlib import Path

from clients.common.identifiers import merge_unique, normalize_tracking, strip_trailing_alpha


TRACKING_PATTERNS = [
    re.compile(r"(?<![A-Z0-9])3SHOHR\d{6,}(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])[A-Z]{2}\d{8,14}[A-Z]{2}(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])[0-9][A-Z]{2,10}\d{6,24}(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])[A-Z]{2,10}\d{6,24}(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])[0-9]{8,24}(?![A-Z0-9])"),
]


def _looks_like_date_token(token):
    return bool(re.fullmatch(r"20\d{6,10}", token))


def _tracking_candidates(*texts):
    candidates = []
    for text in texts:
        upper_text = (text or "").upper()
        for pattern in TRACKING_PATTERNS:
            candidates.extend(pattern.findall(upper_text))
    normalized = []
    for candidate in candidates:
        candidate = strip_trailing_alpha(candidate)
        key = normalize_tracking(candidate)
        if not key or _looks_like_date_token(key):
            continue
        if key not in normalized:
            normalized.append(key)
    return normalized


def parse_emtc(record):
    source_path = record.get("source_path") or record.get("local_path") or record.get("file_name") or ""
    file_name = record.get("file_name") or Path(source_path).name
    explicit_tracking = normalize_tracking(record.get("tracking_number"))
    tracking_numbers = merge_unique(
        [explicit_tracking] if explicit_tracking else [],
        _tracking_candidates(
            file_name,
            source_path,
            record.get("local_path"),
            record.get("tracking_number"),
        ),
    )
    return [], tracking_numbers, []
