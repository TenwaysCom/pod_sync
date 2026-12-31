"""Shared UTC timestamp helpers."""
from __future__ import annotations

from datetime import datetime, timezone


def utc_now() -> str:
    """Return second-precision UTC timestamp as ``YYYY-MM-DDTHH:MM:SSZ``."""

    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
