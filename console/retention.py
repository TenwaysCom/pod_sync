"""删除 7 天前的识别输出。页面上的对账不读这些文件。"""

from __future__ import annotations

import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from console.repository import HONG_KONG
from core.paths import PROJECT_ROOT

RUN_DIR_PATTERN = re.compile(r"^(\d{8})\d{4}$")
OUTPUT_ROOT = PROJECT_ROOT / "phase1a" / "out"
KEEP_DAYS = 7


def purge_reconciliation_history(keep_days: int = KEEP_DAYS, today=None) -> list[str]:
    root = OUTPUT_ROOT
    if not root.is_dir():
        return []
    current = today or datetime.now(HONG_KONG).date()
    cutoff = current - timedelta(days=keep_days)
    removed = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        match = RUN_DIR_PATTERN.fullmatch(child.name)
        if not match:
            continue
        run_day = datetime.strptime(match.group(1), "%Y%m%d").date()
        if run_day >= cutoff:
            continue
        shutil.rmtree(child)
        removed.append(child.name)
    return sorted(removed)
