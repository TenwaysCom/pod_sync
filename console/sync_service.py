from __future__ import annotations

import threading

from console.catalog import apply_runtime_settings
from console.identify import reidentify
from console.importer import import_local_state
from console.repository import (
    active_sync,
    finish_sync_run,
    get_connector,
    get_file,
    get_settings,
    note_connector_sync,
    record_sync_run,
    save_rebind,
    update_sync_run_message,
)

_lock = threading.Lock()
_running_sites: set[str] = set()

STEP_LABELS = {
    "westerman_sync": "Westerman 拉取",
    "westerman_pool_gate": "Westerman 拉取池",
    "cmc_sync": "CMC OneDrive 拉取",
    "emtc_sync": "EMTC Google Drive 拉取",
    "phase1a": "Phase1A 解析",
    "odoo_push": "Odoo 回写",
}


def trigger_sync(site_code: str, *, connector_id: str | None, trigger: str) -> dict:
    connector = get_connector(connector_id) if connector_id else None
    if connector_id and connector is None:
        raise KeyError(connector_id)
    if connector and connector["site_code"] != site_code:
        raise ValueError("连接器不属于当前站点")
    if connector and connector["reserved"]:
        run_id = record_sync_run(
            site_code,
            connector_id,
            trigger,
            "skipped",
            "UK CMC 尚未连接，未向 OneDrive 发起同步",
        )
        return {"ok": True, "status": "skipped", "run_id": run_id, "message": "UK CMC 尚未连接"}
    if connector and connector["code"] == "burger":
        imported = import_local_state()
        message = f"Burger 由收文件接口写入，已刷新 {imported['files']} 个本地文件"
        run_id = record_sync_run(site_code, connector_id, trigger, "ok", message)
        return {"ok": True, "status": "ok", "run_id": run_id, "message": message}
    if site_code == "uk":
        run_id = record_sync_run(
            site_code,
            "uk:uk_cmc",
            trigger,
            "skipped",
            "UK CMC 尚未连接，未向 OneDrive 发起同步",
        )
        return {"ok": True, "status": "skipped", "run_id": run_id, "message": "UK CMC 尚未连接"}

    with _lock:
        active = active_sync(site_code)
        if active and active.get("stale"):
            finish_sync_run(
                active["id"],
                "failed",
                "同步超过 12 小时未结束，已自动标记中断",
                active.get("connector_id"),
            )
            active = None
        if site_code in _running_sites or active:
            raise RuntimeError("这个站点已有同步在运行")
        _running_sites.add(site_code)
    try:
        run_id = record_sync_run(site_code, connector_id, trigger, "running", "同步已开始")
    except Exception:
        with _lock:
            _running_sites.discard(site_code)
        raise
    thread = threading.Thread(
        target=_run_pipeline,
        args=(site_code, connector_id, run_id),
        name=f"pod-sync-{site_code}",
        daemon=True,
    )
    thread.start()
    return {"ok": True, "status": "running", "run_id": run_id, "message": "同步已开始"}


def rebind_file(file_id: int, picking_name: str) -> dict:
    """Record a manual picking binding on this page only (never writes Odoo)."""

    row = get_file(file_id)
    if row is None:
        raise KeyError(file_id)
    picking = picking_name.strip()
    if not picking:
        raise ValueError("请填写 Odoo 出库单号")
    if row["reserved"]:
        raise ValueError("UK CMC 尚未连接，不能改绑")
    if row["connector_code"] == "westerman":
        raise ValueError("Westerman 必须走拉取池，不能在这里改绑")
    message = "仅更新本系统绑定，不会写入 Odoo"
    save_rebind(file_id, picking, "pending", message)
    return {
        "ok": True,
        "local_only": True,
        "odoo_picking_name": picking,
        "message": f"已绑定为 {picking}（仅更新本系统，不会写入 Odoo）",
    }


def _note_pull_results(site_code: str, report: dict) -> None:
    mapping = {
        "cmc_sync": f"{site_code}:cmc",
        "emtc_sync": f"{site_code}:emtc",
        "westerman_sync": f"{site_code}:westerman",
    }
    for key, connector_id in mapping.items():
        item = report.get(key)
        if not isinstance(item, dict):
            continue
        failed = int(item.get("failed_count") or item.get("failed_files") or 0)
        downloaded = int(item.get("downloaded_count") or item.get("downloaded_files") or 0)
        # Westerman 的汇总没有 skipped_files，已存在的文件记在
        # already_downloaded_count；其余来源仍用 skipped_files。
        if key == "westerman_sync":
            skipped = int(item.get("already_downloaded_count") or 0)
        else:
            skipped = int(item.get("skipped_files") or 0)
        ok = item.get("exit_code") == 0 or item.get("status") == "ok"
        status = "ok" if ok and failed == 0 else "failed"
        message = f"下载 {downloaded}，跳过 {skipped}，失败 {failed}"
        if item.get("error_code"):
            message = f"{message}，{item['error_code']}"
        if key == "westerman_sync":
            checked = int(item.get("checked_count") or 0)
            waiting = int(item.get("waiting_pod_count") or 0)
            retry = int(item.get("retry_count") or 0)
            if checked:
                message = f"{message}，检查 {checked}"
            if waiting:
                message = f"{message}，等待 POD {waiting}"
            if retry:
                message = f"{message}，重试 {retry}"
        note_connector_sync(connector_id, status, message)


def _pipeline_message(result: dict, status: str, imported: dict, identified: int) -> str:
    steps = result.get("steps") or []
    failed_steps = [
        STEP_LABELS.get(str(item.get("step")), str(item.get("step")))
        for item in steps
        if item.get("ok") is False
    ]
    if status == "failed":
        reason = str(result.get("error") or "").strip()
        failed_step = result.get("failed_step")
        if failed_step and not reason:
            reason = STEP_LABELS.get(str(failed_step), str(failed_step))
        elif failed_step and reason and reason == "partial":
            reason = STEP_LABELS.get(str(failed_step), str(failed_step))
        base = f"同步失败：{reason}" if reason else "同步失败"
    elif status == "partial":
        base = "部分完成" + (f"：{'、'.join(failed_steps)} 失败" if failed_steps else "")
    else:
        base = "同步完成"
    return f"{base}；清单 {imported.get('files', 0)} 个文件，识别更新 {identified} 个"


def _push_message(outcome: dict) -> str:
    if outcome.get("skipped"):
        return f"Odoo 回写跳过：{outcome.get('reason') or '当前环境未就绪'}"
    summary = outcome.get("summary") or {}
    env_label = outcome.get("environment_label") or outcome.get("environment") or ""
    prefix = f"Odoo 回写（{env_label}）" if env_label else "Odoo 回写"
    if summary.get("status") == "failed":
        error = summary.get("error") or "未返回错误详情"
        return f"{prefix}失败：{error}"
    run_completed = int(summary.get("run_completed") or 0)
    claimed = int(summary.get("pool_claimed_count") or 0)
    created = int(summary.get("tracking_created") or 0)
    skipped_same = int(summary.get("tracking_skipped_same") or 0)
    failed = int(summary.get("failed") or 0)
    pending = int(summary.get("business_pending") or 0)
    if claimed <= 0:
        return f"{prefix}：本轮没有需要写入的候选，池内待处理 {pending}"
    detail = (
        f"{prefix}：本轮 {claimed} 条，完成 {run_completed} 条"
        f"（新写 {created}，无需变更 {skipped_same}）"
    )
    if failed:
        detail += f"，失败 {failed} 条"
    if pending:
        detail += f"，池内待处理 {pending}"
    return detail


def _run_odoo_push_step(settings: dict, run_id: int) -> tuple[str, dict]:
    """Build a fresh payload and push one incremental batch to the active env."""

    from console.push_service import run_odoo_push

    def progress(message: str) -> None:
        update_sync_run_message(run_id, message)

    outcome = run_odoo_push(
        "config.local.json",
        push_limit=int(settings.get("batch_size") or 0),
        progress=progress,
    )
    return _push_message(outcome), outcome


def _run_pipeline(site_code: str, connector_id: str | None, run_id: int) -> None:
    try:
        settings = get_settings(site_code)
        apply_runtime_settings(settings["batch_size"], settings["retry_interval_hours"])
        from console.download_pipeline import run_pipeline

        update_sync_run_message(run_id, "正在拉取 CMC、EMTC、Westerman 文件…")
        selected = None
        if connector_id:
            selected = get_connector(connector_id)
        code = (selected or {}).get("code")
        result = run_pipeline(
            config_path="config.local.json",
            skip_cmc=code not in (None, "cmc"),
            skip_emtc=code not in (None, "emtc"),
            skip_westerman=code not in (None, "westerman"),
            westerman_limit=settings["batch_size"],
        )
        imported = {"files": 0}
        identified = 0
        refresh_error = ""
        instant_stats: dict = {}

        def _instant_ready(rows: list[dict]) -> None:
            if site_code != "eu":
                return
            from console.instant_push import instant_push_rows

            stats = instant_push_rows(
                rows,
                site_code=site_code,
                progress=lambda message: update_sync_run_message(run_id, message),
            )
            instant_stats.update(stats)

        try:
            update_sync_run_message(run_id, "文件拉取完成，正在导入本地清单…")
            imported = import_local_state()
            update_sync_run_message(run_id, "正在按文件名识别单号…")
            identified = reidentify(
                site_code,
                connector_id,
                only_missing=True,
                on_ready_rows=_instant_ready,
            )
        except Exception as exc:  # keep the sync result even if the local refresh fails
            refresh_error = f"；本地刷新失败：{exc}"
        instant_note = ""
        if instant_stats:
            from console.instant_push import summarize_instant_push

            instant_note = summarize_instant_push(instant_stats)
        pipeline_status = str(result.get("status") or "failed")
        status = pipeline_status if pipeline_status in {"ok", "partial", "failed"} else "failed"

        push_note = ""
        if status != "failed" and site_code == "eu":
            try:
                update_sync_run_message(run_id, "正在准备 Odoo 回写…")
                push_note, outcome = _run_odoo_push_step(settings, run_id)
                push_note = f"；{push_note}"
                summary = outcome.get("summary") or {}
                if not outcome.get("skipped"):
                    if summary.get("status") in {"failed", "partial"} and status == "ok":
                        status = "partial"
                    # Refresh file states and push logs from the updated pool.
                    try:
                        imported = import_local_state()
                    except Exception as exc:
                        push_note += f"（本地状态刷新失败：{exc}）"
            except Exception as exc:
                push_note = f"；Odoo 回写失败：{exc}"
                if status == "ok":
                    status = "partial"

        message = (
            _pipeline_message(result, status, imported, identified)
            + refresh_error
            + instant_note
            + push_note
        )
        finish_sync_run(run_id, status, message[:1000], connector_id)
        if connector_id is None:
            _note_pull_results(site_code, result.get("data_report") or {})
    except Exception as exc:
        finish_sync_run(run_id, "failed", f"同步失败：{exc}"[:1000], connector_id)
    finally:
        with _lock:
            _running_sites.discard(site_code)
