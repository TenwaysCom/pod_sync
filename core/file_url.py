"""Build local POD file URLs written to Odoo.

URL format is frozen for historical links:
``{pod_sync.base_url}/storage/files/{encoded_relative_path}`` with an optional
path-only HMAC ``token`` query parameter.
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

from core.signed_urls import (
    build_signed_storage_url,
    is_valid_file_url_secret,
    select_file_url_secret,
)


def get_local_file_url(full_cfg: dict, local_path: str) -> str | None:
    """Build pod_sync local file URL from local_path.

    e.g. local_path=/home/rick/pod_sync/storage/pod/CMC/2025 POD/file.pdf
         base_dir=/home/rick/pod_sync/storage/pod
         base_url=http://host:port
    result: http://host:port/storage/files/CMC/2025%20POD/file.pdf
    """
    pod_sync_cfg = full_cfg.get("pod_sync", {})
    base_url = pod_sync_cfg.get("base_url", "").rstrip("/")
    if not base_url:
        return None

    download_cfg = full_cfg.get("download", {})
    base_dir = download_cfg.get("base_dir", "")
    if not base_dir:
        return None

    try:
        local = Path(local_path).resolve()
        base = Path(base_dir).resolve()
        rel = local.relative_to(base)
    except (ValueError, TypeError):
        return None
    if not local.is_file():
        return None

    file_url_secret = select_file_url_secret(
        os.environ.get("POD_SYNC_FILE_URL_SECRET", ""),
        pod_sync_cfg.get("file_url_secret", ""),
    )
    if is_valid_file_url_secret(file_url_secret):
        return build_signed_storage_url(base_url, rel.as_posix(), file_url_secret)

    encoded = "/".join(quote(part, safe="") for part in rel.as_posix().split("/"))
    return f"{base_url}/storage/files/{encoded}"


def explain_local_file_url_failure(full_cfg: dict, local_path: str | None) -> str:
    """Return a concise, non-secret reason local POD URL generation would fail."""
    if not local_path:
        return "missing local_path; refusing to push source POD link"

    pod_sync_cfg = full_cfg.get("pod_sync", {})
    base_url = pod_sync_cfg.get("base_url", "").strip()
    if not base_url:
        return "missing pod_sync.base_url; refusing to push source POD link"

    download_cfg = full_cfg.get("download", {})
    base_dir = download_cfg.get("base_dir", "")
    if not base_dir:
        return "missing download.base_dir; refusing to push source POD link"

    try:
        local = Path(local_path).resolve()
        base = Path(base_dir).resolve()
        local.relative_to(base)
    except (ValueError, TypeError):
        return f"local_path is outside download.base_dir ({base_dir}); refusing to push source POD link"
    if not local.is_file():
        return "local_path does not exist; refusing to push source POD link"

    return "unable to build local POD URL; refusing to push source POD link"


def resolve_push_file_url(
    full_cfg: dict,
    *,
    local_path: str | None,
    source_file_url: str | None,
) -> tuple[str, str | None, str]:
    """Resolve the POD URL to write to Odoo.

    Local pod_sync URLs are the only supported push target. Source URLs from
    OneDrive/GDrive are useful for comparison pages, but must not be written back
    to Odoo.
    """
    local_file_url = get_local_file_url(full_cfg, local_path or "")
    if local_file_url:
        return local_file_url, None, "local"

    return "", explain_local_file_url_failure(full_cfg, local_path), "missing_local"
