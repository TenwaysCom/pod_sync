"""Shared path helpers.

These helpers used to live in ``webapp.actions``.  They are kept in ``core``
so that console, clients, phase1a and odoo layers never import ``webapp``.
"""
from __future__ import annotations

import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SYNC_CONFIG_REL = "config.local.json"


def resolve_project_path(raw_path: str | None, default_relative: str) -> Path:
    text = (raw_path or default_relative).strip()
    path = Path(text)
    if path.is_absolute():
        return path.resolve()
    return (PROJECT_ROOT / path).resolve()


def resolve_storage_dir(config_path: str | None = None) -> Path:
    resolved_config = resolve_project_path(config_path, DEFAULT_SYNC_CONFIG_REL)
    if not resolved_config.exists():
        return (PROJECT_ROOT / "storage" / "pod").resolve()

    payload = json.loads(resolved_config.read_text(encoding="utf-8"))
    base_dir = payload.get("download", {}).get("base_dir")
    if not base_dir:
        return (PROJECT_ROOT / "storage" / "pod").resolve()

    base_path = Path(base_dir)
    if base_path.is_absolute():
        return base_path.resolve()
    return (resolved_config.parent / base_path).resolve()
