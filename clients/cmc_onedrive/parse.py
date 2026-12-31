"""CMC OneDrive 的文件名解析。

只处理 CMC：EU 还原成 WCB2B/OUT，HK 还原成 WCB2C/OUT，纯数字文件名也还原成 WCB2B/OUT。
不读取 EMTC、Westerman、Burger、UK CMC 的规则。
"""

import re
from pathlib import Path

from clients.common.identifiers import (
    merge_unique,
    normalize_picking_name,
    normalize_tracking,
    strip_trailing_alpha,
)


PICKING_PATTERNS = [
    re.compile(r"WHOUT\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"WCB2B[-_ /]?OUT[-_ /]?\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"WCB2C[-_ /]?OUT[-_ /]?\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"WBB2B[-_ /]?OUT[-_ /]?\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"WBB2C[-_ /]?OUT[-_ /]?\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"WBB2B[-_ /]?RET[-_ /]?\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"WCB2B[-_ /]?RET[-_ /]?\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"WRB2B[-_ /]?RET[-_ /]?\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"(?i)Other\d{4,}[A-Z]?(?![A-Z0-9])"),
]

PREFIX_GROUP_PATTERNS = {
    "EU": re.compile(r"(?i)\bEU[-_ ]?(\d+[A-Z]?(?:[-_]\d+[A-Z]?){0,12})\b"),
    "HK": re.compile(r"(?i)\bHK[-_ ]?(\d+[A-Z]?(?:[-_]\d+[A-Z]?){0,12})\b"),
}

NUMERIC_STEM_PATTERN = re.compile(r"^(?P<base>\d{4,})(?P<pages>(?:[-_]\d{1,2}){0,12})$")

TRACKING_PATTERNS = [
    re.compile(r"(?<![A-Z0-9])WHOUT\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])WCB2BOUT\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])WCB2COUT\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])WBB2BRET\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"(?i)(?<![A-Z0-9])Other\d{4,}[A-Z]?(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])[A-Z]{2}\d{8,14}[A-Z]{2}(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])[0-9][A-Z]{2,10}\d{6,24}(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])[A-Z]{2,10}\d{6,24}(?![A-Z0-9])"),
    re.compile(r"(?<![A-Z0-9])[0-9]{8,24}(?![A-Z0-9])"),
]


def _expand_prefixed_groups(prefix, group_text):
    parts = [part for part in re.split(r"[-_]", group_text.upper()) if part]
    if not parts:
        return []

    base = parts[0]
    if not re.fullmatch(r"\d+[A-Z]?", base):
        return []

    trailing_parts = parts[1:]
    if trailing_parts and all(re.fullmatch(r"\d{1,2}", part) and int(part) <= 9 for part in trailing_parts):
        return [strip_trailing_alpha(f"{prefix}{base}")]

    resolved = [base]
    previous_digits = re.match(r"^(\d+)", base).group(1)
    previous_number = int(previous_digits)

    for part in parts[1:]:
        if not re.fullmatch(r"\d+[A-Z]?", part):
            continue
        match = re.match(r"^(\d+)([A-Z]?)$", part)
        digits = match.group(1)
        suffix = match.group(2)
        if len(digits) >= len(previous_digits):
            full_digits = digits
        else:
            prefix_number = int(previous_digits[:-len(digits)] or "0")
            candidate_same_prefix = int(f"{prefix_number}{digits}")
            if candidate_same_prefix < previous_number:
                next_prefix_number = prefix_number + 1
                candidate_next_prefix = int(f"{next_prefix_number}{digits}")
                gap_same = abs(previous_number - candidate_same_prefix)
                gap_next = abs(candidate_next_prefix - previous_number)
                if gap_next < gap_same:
                    candidate_same_prefix = candidate_next_prefix
            full_digits = str(candidate_same_prefix)
        resolved.append(f"{full_digits}{suffix}")
        previous_digits = full_digits
        previous_number = int(full_digits)

    return [strip_trailing_alpha(f"{prefix}{part}") for part in resolved]


def extract_picking_candidates(*texts):
    candidates = []
    for text in texts:
        upper_text = (text or "").upper()
        for pattern in PICKING_PATTERNS:
            candidates.extend(pattern.findall(upper_text))
        for prefix, pattern in PREFIX_GROUP_PATTERNS.items():
            for match in pattern.finditer(upper_text):
                candidates.extend(_expand_prefixed_groups(prefix, match.group(1)))
    normalized = []
    for candidate in candidates:
        candidate = strip_trailing_alpha(candidate)
        key = normalize_picking_name(candidate)
        if key and key not in normalized:
            normalized.append(key)
    return normalized


def _numeric_filename_candidates(file_name):
    stem = Path(file_name or "").stem.upper()
    match = NUMERIC_STEM_PATTERN.fullmatch(stem)
    if not match:
        return []

    trailing_parts = [part for part in re.split(r"[-_]", match.group("pages")) if part]
    if trailing_parts and not all(int(part) <= 9 for part in trailing_parts):
        return []

    restored = normalize_picking_name(f"WCB2B/OUT/{match.group('base')}")
    return [restored] if restored else []


def _restore_shorthand_candidates(*texts):
    restored = []
    for candidate in extract_picking_candidates(*texts):
        if candidate.startswith("EU"):
            suffix = candidate[len("EU"):]
            restored_candidate = normalize_picking_name(f"WCB2B/OUT/{suffix}")
            if restored_candidate and restored_candidate not in restored:
                restored.append(restored_candidate)
        elif candidate.startswith("HK"):
            suffix = candidate[len("HK"):]
            restored_candidate = normalize_picking_name(f"WCB2C/OUT/{suffix}")
            if restored_candidate and restored_candidate not in restored:
                restored.append(restored_candidate)
    return restored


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


def parse_cmc(record):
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
        _numeric_filename_candidates(file_name),
        _restore_shorthand_candidates(file_name, source_path, record.get("local_path")),
        [explicit_picking] if explicit_picking else [],
        extract_picking_candidates(*texts),
    )
    explicit_tracking = normalize_tracking(record.get("tracking_number"))
    tracking_numbers = [
        item
        for item in merge_unique(
            [explicit_tracking] if explicit_tracking else [],
            _tracking_candidates(
                file_name,
                source_path,
                record.get("local_path"),
                record.get("tracking_number"),
            ),
        )
        if item not in picking_names
    ]
    return picking_names, tracking_numbers, []
