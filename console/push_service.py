"""Console orchestration for one incremental Odoo push run.

Builds an ephemeral payload via ``console.push_payload``, records the run in
``runtime/odoo_push/history.json`` through ``odoo.push_history`` and delegates
the batch write to ``odoo.push``. The target Odoo always comes from
``odoo.active`` in config at call time.
"""
from __future__ import annotations

from core.paths import DEFAULT_SYNC_CONFIG_REL, resolve_project_path
from console.push_payload import build_push_payload, cleanup_push_payload


def _environment_ready(full_cfg: dict) -> tuple[bool, str]:
    from odoo.platform import active_environment

    env = active_environment(full_cfg)
    if env is None:
        return False, "当前没有选中的 Odoo 环境"
    missing = []
    if not env["api_token"]:
        missing.append("回写令牌")
    if not env["app_key"] or not env["app_secret"]:
        missing.append("查询密钥")
    if missing:
        return False, f"当前 Odoo（{env['label']}）未配置{'、'.join(missing)}"
    return True, ""


def _report(progress, message: str) -> None:
    if progress is None:
        return
    try:
        progress(message)
    except Exception:
        pass


def run_odoo_push(
    config_path: str = DEFAULT_SYNC_CONFIG_REL,
    *,
    push_limit: int = 0,
    progress=None,
) -> dict:
    """Build a fresh payload and push one incremental batch to the active Odoo.

    The target always comes from ``odoo.active`` in ``config.local.json`` at
    call time, so switching the environment in the settings page changes the
    write target without any code or config edits here. The run is recorded in
    ``runtime/odoo_push/history.json`` (visible on the sync history page).
    """

    from odoo.platform import active_environment
    from odoo.push import load_config, push_payload
    from odoo.push_history import finish_push_run, start_push_run

    resolved_config = resolve_project_path(config_path, DEFAULT_SYNC_CONFIG_REL)
    full_cfg = load_config(str(resolved_config))
    env = active_environment(full_cfg)
    ready, reason = _environment_ready(full_cfg)
    if not ready:
        return {
            "skipped": True,
            "reason": reason,
            "environment": (env or {}).get("name"),
            "payload": None,
            "result": None,
        }

    _report(progress, "正在生成 Odoo 回写清单…")
    payload_info = build_push_payload(sync_config_path=str(resolved_config))
    try:
        push_id, _log_path = start_push_run(
            config_path=str(resolved_config),
            payload_path=payload_info["payload_path"],
            dry_run=False,
            limit=push_limit,
            source_filter=None,
        )
        _report(
            progress,
            f"已生成 {payload_info['payload_item_count']} 条候选，正在评估推送池并刷新当前 Odoo 对账缓存（首次或切换环境可能较久）…",
        )
        try:
            result = push_payload(
                config_path=str(resolved_config),
                payload_path=payload_info["payload_path"],
                dry_run=False,
                limit=push_limit,
                incremental_pool=True,
                progress=progress,
            )
        except Exception as exc:
            error_result = {
                "ok": False,
                "status": "failed",
                "execution_status": "failed",
                "business_status": "unknown",
                "business_pending": 0,
                "technical_failure_count": 1,
                "error": f"{type(exc).__name__}: {exc}",
                "total": 0,
                "completed": 0,
                "incomplete": 1,
                "retryable": 1,
                "manual_review": 0,
                "failed": 1,
                "details": [],
                "by_source": {},
            }
            finish_push_run(push_id, status="failed", result=error_result)
            raise

        execution_status = str(result.get("execution_status") or result.get("status") or ("ok" if result.get("ok") else "failed"))
        history_status = {"ok": "success", "partial": "partial", "failed": "failed"}.get(execution_status, "failed")
        finish_push_run(push_id, status=history_status, result=result)
        _report(progress, "Odoo 回写完成，正在刷新本地文件状态…")

        return {
            "skipped": False,
            "reason": "",
            "environment": env["name"] if env else None,
            "environment_label": env["label"] if env else "",
            "push_id": push_id,
            "payload": payload_info,
            "summary": summarize_push_result(result),
            "result": result,
        }
    finally:
        cleanup_push_payload(payload_info)


def summarize_push_result(result: dict) -> dict:
    """Return the small push summary used in sync messages and the UI."""

    if not isinstance(result, dict):
        return {}
    pool_states = result.get("pool_states") if isinstance(result.get("pool_states"), dict) else {}
    return {
        "status": str(result.get("execution_status") or result.get("status") or ("ok" if result.get("ok") else "failed")),
        "business_status": str(result.get("business_status") or "unknown"),
        "business_pending": int(result.get("business_pending") or 0),
        "technical_failure_count": int(result.get("technical_failure_count") or 0),
        "attempted": int(result.get("attempted") or 0),
        "completed": int(result.get("completed") or 0),
        "run_completed": int(result.get("run_completed") if result.get("run_completed") is not None else result.get("completed") or 0),
        "incomplete": int(result.get("incomplete") or 0),
        "tracking_pushed": int(result.get("tracking_pushed") or 0),
        "tracking_created": int(result.get("tracking_created") or 0),
        "tracking_skipped_same": int(result.get("tracking_skipped_same") or 0),
        "failed": int(result.get("failed") or 0),
        "manual_review": int(result.get("manual_review") or 0),
        "retryable": int(result.get("retryable") or 0),
        "pool_claimed_count": int(result.get("pool_claimed_count") or 0),
        "pool_completed_total": int(result.get("pool_completed_total") or 0),
        "pool_states": {str(key): int(value) for key, value in pool_states.items()},
        "error": str(result.get("error") or ""),
    }
