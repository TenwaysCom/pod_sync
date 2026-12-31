#!/usr/bin/env python3
"""历史下载完整性。manifest、sha256 和文件锁仍是增量同步的依据，避免重复下载。"""

import fcntl
import hashlib
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


DEFAULT_PROJECT_STORAGE = Path("storage") / "pod"
DEFAULT_MAX_DOWNLOAD_BYTES = int(os.environ.get("POD_SYNC_MAX_DOWNLOAD_BYTES", str(200 * 1024 * 1024)))
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ODOO_MUTATION_LOCK_PATH = PROJECT_ROOT / "runtime" / "odoo_push" / "push.lock"


@contextmanager
def exclusive_file_lock(lock_path):
    """Hold an advisory cross-process lock for the duration of a mutation."""

    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def sanitize_path_component(name, default):
    return (name or default).replace("/", "_")


def normalize_size(value):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compute_sha256(path, chunk_size=1024 * 256):
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            if chunk:
                digest.update(chunk)
    return digest.hexdigest()


def _check_max_download_size(size: int, max_bytes: int | None = None):
    limit = DEFAULT_MAX_DOWNLOAD_BYTES if max_bytes is None else max_bytes
    if limit and limit > 0 and size > limit:
        raise ValueError(f"download size {size} exceeds limit {limit} bytes")


def save_stream_to_file(response, destination, chunk_size=1024 * 256, max_bytes: int | None = None):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    remote_size = normalize_size(getattr(response, "headers", {}).get("Content-Length"))
    if remote_size is not None:
        _check_max_download_size(remote_size, max_bytes=max_bytes)
    digest = hashlib.sha256()
    total = 0
    try:
        with destination.open("wb") as fh:
            for chunk in response.iter_content(chunk_size=chunk_size):
                if chunk:
                    total += len(chunk)
                    _check_max_download_size(total, max_bytes=max_bytes)
                    fh.write(chunk)
                    digest.update(chunk)
    except Exception:
        try:
            destination.unlink()
        except OSError:
            pass
        raise
    return {"local_size": total, "sha256": digest.hexdigest()}


def save_bytes_to_file(content, destination, max_bytes: int | None = None):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    _check_max_download_size(len(content), max_bytes=max_bytes)
    digest = hashlib.sha256()
    digest.update(content)
    destination.write_bytes(content)
    return {"local_size": len(content), "sha256": digest.hexdigest()}


def resolve_config_relative_path(raw_path, config_path):
    config_dir = Path(config_path).resolve().parent
    path = Path(raw_path)
    if path.is_absolute():
        return path
    return (config_dir / path).resolve()


def normalize_runtime_config(full_cfg, config_path):
    normalized = dict(full_cfg)
    download_cfg = dict(normalized.get("download", {}))

    base_dir = download_cfg.get("base_dir")
    if base_dir:
        download_cfg["base_dir"] = str(resolve_config_relative_path(base_dir, config_path))
    else:
        download_cfg["base_dir"] = str(resolve_config_relative_path(DEFAULT_PROJECT_STORAGE, config_path))

    if download_cfg.get("integrity_dir"):
        download_cfg["integrity_dir"] = str(resolve_config_relative_path(download_cfg["integrity_dir"], config_path))

    normalized["download"] = download_cfg
    return normalized


def resolve_integrity_root(download_cfg, explicit_output_dir=None):
    if explicit_output_dir:
        return Path(explicit_output_dir).parent / "_integrity"
    if download_cfg.get("integrity_dir"):
        return Path(download_cfg["integrity_dir"])
    if download_cfg.get("base_dir"):
        return Path(download_cfg["base_dir"]) / "_integrity"
    return Path("downloads/_integrity")


def resolve_report_dir(download_cfg, explicit_output_dir=None):
    return resolve_integrity_root(download_cfg, explicit_output_dir=explicit_output_dir) / "_reports"


def resolve_manifest_path(source_name, source_cfg, download_cfg, explicit_output_dir=None):
    warehouse = sanitize_path_component(source_cfg.get("warehouse"), source_name)
    source_file = sanitize_path_component(source_name, source_name)
    return resolve_integrity_root(download_cfg, explicit_output_dir=explicit_output_dir) / warehouse / f"{source_file}.jsonl"


def safe_relative_path(*parts, default_name="download.bin"):
    cleaned_parts = []
    for part in parts:
        if part in (None, "", ".", "/"):
            continue
        text = str(part).replace("\\", "/").strip("/")
        if not text:
            continue
        for piece in text.split("/"):
            cleaned = sanitize_path_component(piece, "item")
            if cleaned not in ("", ".", ".."):
                cleaned_parts.append(cleaned)
    if not cleaned_parts:
        cleaned_parts = [sanitize_path_component(default_name, "download.bin")]
    return Path(*cleaned_parts)


def build_manifest_entry(
    *,
    source_name,
    source_cfg,
    destination,
    write_result,
    source_file_id=None,
    source_path=None,
    file_name=None,
    mime_type=None,
    source_size=None,
    verify_remote_size=False,
    source_modified_time=None,
    source_created_time=None,
    source_drive_id=None,
    source_url=None,
    downloaded_via=None,
    extra=None,
):
    destination = Path(destination)
    entry = {
        "manifest_version": 1,
        "source": source_name,
        "warehouse": source_cfg.get("warehouse") or source_name,
        "source_file_id": source_file_id,
        "source_path": source_path,
        "file_name": file_name or destination.name,
        "mime_type": mime_type,
        "source_size": normalize_size(source_size),
        "verify_remote_size": bool(verify_remote_size and normalize_size(source_size) is not None),
        "source_modified_time": source_modified_time,
        "source_created_time": source_created_time,
        "source_drive_id": source_drive_id,
        "source_url": source_url,
        "downloaded_via": downloaded_via,
        "downloaded_at": utc_now(),
        "local_path": str(destination.resolve()),
        "local_size": int(write_result["local_size"]),
        "sha256": write_result["sha256"],
    }
    if extra:
        entry.update(extra)
    return entry


def append_manifest_entry(manifest_path, entry):
    manifest_path = Path(manifest_path)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    with manifest_path.open("a", encoding="utf-8") as fh:
        # Multiple source workers share one JSONL manifest.  Keep each record
        # intact across both threads and processes before another worker can
        # append its line.
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            fh.flush()
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_manifest_entries(manifest_path):
    manifest_path = Path(manifest_path)
    entries = []
    with manifest_path.open("r", encoding="utf-8") as fh:
        # Pair the writer's exclusive lock with a shared read lock so a worker
        # cannot observe a partially flushed JSONL record.
        fcntl.flock(fh.fileno(), fcntl.LOCK_SH)
        try:
            for line_number, line in enumerate(fh, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                entry = json.loads(stripped)
                entry["_manifest_line"] = line_number
                entries.append(entry)
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return entries


def load_manifest_skip_index(manifest_path):
    """Return the latest manifest entry for each stable source file id."""

    path = Path(manifest_path)
    if not path.exists():
        return {}
    entries = {}
    try:
        for entry in load_manifest_entries(path):
            file_id = entry.get("source_file_id")
            if file_id:
                entries[str(file_id)] = entry
    except (json.JSONDecodeError, OSError):
        return {}
    return entries


def verify_manifest_entry(entry, verify_hash=True):
    local_path = Path(entry["local_path"])
    checks = []
    actual_size = None
    actual_sha256 = None
    expected_local_size = normalize_size(entry.get("local_size"))
    expected_source_size = normalize_size(entry.get("source_size"))

    if not local_path.exists():
        checks.append("missing_file")
    else:
        actual_size = local_path.stat().st_size
        if expected_local_size is not None and actual_size != expected_local_size:
            checks.append("local_size_mismatch")
        if entry.get("verify_remote_size") and expected_source_size is not None and actual_size != expected_source_size:
            checks.append("remote_size_mismatch")
        if verify_hash and entry.get("sha256"):
            actual_sha256 = compute_sha256(local_path)
            if actual_sha256 != entry["sha256"]:
                checks.append("sha256_mismatch")

    return {
        "source": entry.get("source"),
        "warehouse": entry.get("warehouse"),
        "source_file_id": entry.get("source_file_id"),
        "file_name": entry.get("file_name"),
        "local_path": entry.get("local_path"),
        "manifest_line": entry.get("_manifest_line"),
        "status": "ok" if not checks else "failed",
        "checks": checks,
        "actual_size": actual_size,
        "actual_sha256": actual_sha256,
    }


def manifest_entry_is_current(
    entry,
    *,
    source_modified_time,
    verify_hash=True,
):
    """Validate source version and local bytes before an incremental skip.

    Legacy entries without a recorded local size or SHA-256 are deliberately
    downloaded once more so the new manifest can establish a trustworthy
    idempotency record.
    """

    if not isinstance(entry, dict):
        return False
    if entry.get("source_modified_time") != source_modified_time:
        return False
    if normalize_size(entry.get("local_size")) is None:
        return False
    if verify_hash and not entry.get("sha256"):
        return False
    try:
        return verify_manifest_entry(entry, verify_hash=verify_hash)["status"] == "ok"
    except (KeyError, OSError, TypeError, ValueError):
        return False
