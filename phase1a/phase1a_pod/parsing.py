"""兼容旧导入路径；实际实现已迁移到 ``domain.parsing``。"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from domain.parsing import (  # noqa: E402,F401
    build_document_uid,
    canonicalize_key,
    extract_picking_candidates,
    infer_document_fields,
    normalize_picking_name,
    normalize_tracking,
    parse_bool,
)


__all__ = [
    "build_document_uid",
    "canonicalize_key",
    "extract_picking_candidates",
    "infer_document_fields",
    "normalize_picking_name",
    "normalize_tracking",
    "parse_bool",
]
