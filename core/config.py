"""Shared project config loading helpers."""
from __future__ import annotations

import json
from pathlib import Path

from core.paths import DEFAULT_SYNC_CONFIG_REL, resolve_project_path


def load_json_file(path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_project_config(config_path: str | None = None):
    """Return ``(resolved_path, config_dict)`` for the sync config."""

    resolved = resolve_project_path(config_path, DEFAULT_SYNC_CONFIG_REL)
    return resolved, load_json_file(resolved)
