"""各连接器共用的标识归一化。

去掉分隔符、转大写、去掉拣货单尾部噪声字母，这些步骤每家都一样。
文件名怎么还原成出库单号或运单号，不在这里，各连接器自己的 parse 模块处理。
"""

import hashlib
import re


def canonicalize_key(value):
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def normalize_tracking(value):
    normalized = canonicalize_key(value)
    return normalized or None


def normalize_picking_name(value):
    normalized = canonicalize_key(value)
    return normalized or None


def build_document_uid(source_type, source_name, source_file_id, source_path):
    stable_key = source_file_id or source_path or ""
    digest = hashlib.sha1(stable_key.encode("utf-8")).hexdigest()[:12]
    return f"pod:{source_type}:{canonicalize_key(source_name)}:{digest}"


def parse_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "y"}:
        return True
    if normalized in {"0", "false", "no", "n"}:
        return False
    return default


def strip_trailing_alpha(value):
    """去掉拣货单号末尾的噪声字母，保留邮政运单号自带的国家后缀。"""
    if not value:
        return value
    upper = value.upper()
    if re.fullmatch(r"[A-Z]{2}\d+[A-Z]{2}", upper):
        return upper
    match = re.search(r"^(.+?\d+)[A-Z]+$", upper)
    if match:
        return match.group(1)
    return upper


def merge_unique(*groups):
    merged = []
    for group in groups:
        for item in group:
            if item and item not in merged:
                merged.append(item)
    return merged
