#!/usr/bin/env python3
"""下载编排：Westerman API、CMC OneDrive、EMTC Google Drive。

新控制台由 ``console.sync_service`` 调用 ``run_pipeline`` 拉取新文件；识别、
Odoo 回写与报表由 ``console/`` 下的模块负责。本入口只执行三家来源的下载子进程
并汇总报告：

  1. Westerman API candidate refresh / POD download
  2. CMC OneDrive sync (incremental or full)
  3. EMTC Google Drive sync (incremental or full)

Usage:
    python -m console.download_pipeline --config config.local.json
    python -m console.download_pipeline --config config.local.json --full-sync

The legacy CLI path ``webapp/pipeline_runner.py`` is kept as a thin wrapper for
existing scripts.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.paths import DEFAULT_SYNC_CONFIG_REL, resolve_project_path


def _run_step(label: str, command: list[str]) -> tuple[int, str]:
    print(f"\n{'=' * 60}")
    print(f"STEP: {label}")
    print(f"{'=' * 60}")
    print(f"$ {' '.join(command)}\n")
    start = time.time()
    process = subprocess.Popen(
        command,
        cwd=str(PROJECT_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    output_lines = []
    for line in process.stdout:
        output_lines.append(line)
        sys.stdout.write(line)
        sys.stdout.flush()
    rc = process.wait()
    elapsed = time.time() - start
    output = "".join(output_lines)
    print(f"\n[STEP DONE] {label} -> exit_code={rc}, elapsed={elapsed:.1f}s")
    return rc, output


def _parse_sync_summary(output: str) -> dict | None:
    """Parse sync_summary JSON from probe.py output."""
    for line in reversed(output.strip().splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
            if data.get("event") == "sync_summary":
                return data
        except json.JSONDecodeError:
            continue
    return None


def _parse_onedrive_cursor_stats(output: str) -> dict[str, int]:
    event_to_key = {
        "collection_cursor_restart": "cursor_restart_count",
        "collection_cursor_recovered": "cursor_recovered_count",
        "collection_cursor_failed": "cursor_failure_count",
    }
    stats = {key: 0 for key in event_to_key.values()}
    for line in output.splitlines():
        try:
            data = json.loads(line.strip())
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, dict) or data.get("source") != "onedrive":
            continue
        key = event_to_key.get(data.get("event"))
        if key:
            stats[key] += 1
    return stats


def _parse_last_json_object(output: str) -> dict | None:
    """Return the final top-level JSON object printed by a command.

    Westerman's batch sync prints a human-readable, possibly multi-line JSON
    summary after any progress output. Only accept an object when everything
    after it is whitespace, so nested objects are not mistaken for the final
    summary.
    """
    decoder = json.JSONDecoder()
    result = None
    for index, char in enumerate(output):
        if char != "{":
            continue
        try:
            value, end = decoder.raw_decode(output, index)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and not output[end:].strip():
            result = value
    return result


def _westerman_is_opted_in(config_path: Path) -> bool:
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    westerman_cfg = config.get("westerman_api") if isinstance(config, dict) else None
    return isinstance(westerman_cfg, dict) and westerman_cfg.get("enabled") is True


def run_pipeline(
    *,
    config_path: str,
    cmc_incremental: bool = True,
    emtc_incremental: bool = True,
    cmc_limit: int = 0,
    emtc_limit: int = 0,
    cmc_workers: int = 3,
    emtc_workers: int = 3,
    westerman_limit: int = 0,
    westerman_workers: int = 3,
    skip_cmc: bool = False,
    skip_emtc: bool = False,
    skip_westerman: bool = False,
) -> dict:
    resolved_sync_config = resolve_project_path(config_path, DEFAULT_SYNC_CONFIG_REL)
    skip_westerman = skip_westerman or not _westerman_is_opted_in(resolved_sync_config)

    steps: list[dict] = []
    data_report: dict[str, dict] = {}
    soft_failed_steps: list[str] = []
    warnings: list[dict] = []
    overall_start = time.time()

    def record(step: str, ok: bool, detail: str = ""):
        steps.append({"step": step, "ok": ok, "detail": detail})

    # Step 1: Westerman runs first so a CMC/EMTC outage cannot starve its
    # independent POD polling schedule. A provider failure is soft: other
    # sources continue, while Westerman writes are decided by the fresh,
    # per-shipment pool gate.
    if not skip_westerman:
        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "clients" / "westerman_api" / "sync.py"),
            "--config", str(resolved_sync_config),
            "--limit", str(westerman_limit),
            "--workers", str(westerman_workers),
        ]
        rc, output = _run_step("Westerman API 同步", cmd)
        summary = _parse_last_json_object(output) or {}
        summary_keys = (
            "candidate_count",
            "expired_count",
            "due_count",
            "checked_count",
            "waiting_pod_count",
            "downloaded_count",
            "already_downloaded_count",
            "partial_document_failure_count",
            "retry_count",
            "failed_count",
        )
        westerman_report = {key: summary.get(key, 0) for key in summary_keys}
        westerman_report.update({
            "status": "ok" if rc == 0 else "failed",
            "exit_code": rc,
            "scan_truncated": bool(summary.get("scan_truncated")),
            "candidate_refresh_status": summary.get(
                "candidate_refresh_status", "unknown"
            ),
            "error_code": summary.get("error_code"),
        })
        data_report["westerman_sync"] = westerman_report
        detail = (
            f"exit_code={rc}, candidates={westerman_report['candidate_count']}, "
            f"checked={westerman_report['checked_count']}, "
            f"waiting={westerman_report['waiting_pod_count']}, "
            f"downloaded={westerman_report['downloaded_count']}, "
            f"retry={westerman_report['retry_count']}, "
            f"failed={westerman_report['failed_count']}"
        )
        record("westerman_sync", rc == 0, detail)
        if rc != 0:
            soft_failed_steps.append("westerman_sync")

    # Step 2: CMC OneDrive sync
    if not skip_cmc:
        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "clients" / "cmc_onedrive" / "probe.py"),
            "--config", str(resolved_sync_config),
            "--download-all-files",
            "--recursive",
        ]
        if cmc_incremental:
            cmd.append("--incremental")
        cmd.extend(["--limit", str(cmc_limit)])
        if cmc_workers != 1:
            cmd.extend(["--workers", str(cmc_workers)])
        rc, output = _run_step("CMC OneDrive 同步", cmd)
        summary = _parse_sync_summary(output)
        cursor_stats = _parse_onedrive_cursor_stats(output)
        cmc_report = {
            "status": "ok" if rc == 0 else "failed",
            "exit_code": rc,
            **cursor_stats,
        }
        if summary:
            cmc_report.update({
                "downloaded_files": summary.get("downloaded_files", 0),
                "skipped_files": summary.get("skipped_files", 0),
                "failed_files": summary.get("failed_files", 0),
                "downloaded_bytes": summary.get("downloaded_bytes", 0),
                "cursor_restart_count": summary.get(
                    "cursor_restart_count", cursor_stats["cursor_restart_count"]
                ),
                "cursor_recovered_count": summary.get(
                    "cursor_recovered_count", cursor_stats["cursor_recovered_count"]
                ),
                "cursor_failure_count": summary.get(
                    "cursor_failure_count", cursor_stats["cursor_failure_count"]
                ),
            })
        data_report["cmc_sync"] = cmc_report
        detail = f"exit_code={rc}"
        if summary or any(cursor_stats.values()):
            detail += (
                f", cursor_restarts={cmc_report['cursor_restart_count']}, "
                f"cursor_recovered={cmc_report['cursor_recovered_count']}, "
                f"cursor_failures={cmc_report['cursor_failure_count']}"
            )
        record("cmc_sync", rc == 0, detail)
        if rc != 0:
            soft_failed_steps.append("cmc_sync")

    # Step 3: EMTC Google Drive sync
    if not skip_emtc:
        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "clients" / "emtc_gdrive" / "probe.py"),
            "--config", str(resolved_sync_config),
            "--download-all-files",
            "--recursive",
        ]
        if emtc_incremental:
            cmd.append("--incremental")
        cmd.extend(["--limit", str(emtc_limit)])
        if emtc_workers != 1:
            cmd.extend(["--workers", str(emtc_workers)])
        rc, output = _run_step("EMTC Google Drive 同步", cmd)
        summary = _parse_sync_summary(output)
        emtc_report = {
            "status": "ok" if rc == 0 else "failed",
            "exit_code": rc,
        }
        if summary:
            emtc_report.update({
                "downloaded_files": summary.get("downloaded_files", 0),
                "skipped_files": summary.get("skipped_files", 0),
                "failed_files": summary.get("failed_files", 0),
                "downloaded_bytes": summary.get("downloaded_bytes", 0),
            })
        data_report["emtc_sync"] = emtc_report
        record("emtc_sync", rc == 0, f"exit_code={rc}")
        if rc != 0:
            soft_failed_steps.append("emtc_sync")

    elapsed = round(time.time() - overall_start, 1)
    print(f"\n{'=' * 60}")
    print(f"PIPELINE FINISHED: {len(steps)} steps, {elapsed}s")
    print(f"{'=' * 60}")
    if soft_failed_steps:
        return {
            "ok": False,
            "status": "partial",
            "business_status": "complete",
            "business_attention_steps": [],
            "degraded": True,
            "failed_step": soft_failed_steps[0],
            "soft_failed_steps": soft_failed_steps,
            "warnings": warnings,
            "steps": steps,
            "data_report": data_report,
            "elapsed_seconds": elapsed,
        }
    return {
        "ok": True,
        "status": "ok",
        "business_status": "complete",
        "business_attention_steps": [],
        "degraded": bool(warnings),
        "soft_failed_steps": [],
        "warnings": warnings,
        "steps": steps,
        "data_report": data_report,
        "elapsed_seconds": elapsed,
    }


def main():
    parser = argparse.ArgumentParser(description="Run POD download pipeline.")
    parser.add_argument("--config", default="config.local.json", help="Path to sync config JSON")
    parser.add_argument("--full-sync", action="store_true", help="Disable incremental mode (full sync)")
    parser.add_argument(
        "--cmc-full-sync",
        action="store_true",
        help="Disable incremental mode for CMC only",
    )
    parser.add_argument(
        "--emtc-full-sync",
        action="store_true",
        help="Disable incremental mode for EMTC only",
    )
    parser.add_argument("--cmc-limit", type=int, default=0, help="CMC download limit (0=unlimited)")
    parser.add_argument("--emtc-limit", type=int, default=0, help="EMTC download limit (0=unlimited)")
    parser.add_argument("--cmc-workers", type=int, default=3, help="CMC concurrent workers")
    parser.add_argument("--emtc-workers", type=int, default=3, help="EMTC concurrent workers")
    parser.add_argument(
        "--westerman-limit",
        type=int,
        default=0,
        help="Westerman due-item limit (0=westerman_api.pool_batch_limit, default 100)",
    )
    parser.add_argument("--westerman-workers", type=int, default=3, help="Westerman concurrent workers")
    parser.add_argument("--skip-cmc", action="store_true")
    parser.add_argument("--skip-emtc", action="store_true")
    parser.add_argument("--skip-westerman", action="store_true")
    args = parser.parse_args()

    result = run_pipeline(
        config_path=args.config,
        cmc_incremental=not (args.full_sync or args.cmc_full_sync),
        emtc_incremental=not (args.full_sync or args.emtc_full_sync),
        cmc_limit=args.cmc_limit,
        emtc_limit=args.emtc_limit,
        cmc_workers=args.cmc_workers,
        emtc_workers=args.emtc_workers,
        westerman_limit=args.westerman_limit,
        westerman_workers=args.westerman_workers,
        skip_cmc=args.skip_cmc,
        skip_emtc=args.skip_emtc,
        skip_westerman=args.skip_westerman,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
