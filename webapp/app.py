from __future__ import annotations

import os
import threading
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from console import repository
from console.catalog import (
    apply_runtime_settings,
    load_config,
    secret_status,
    set_active_target,
    update_secret,
)
from odoo.platform import active_name, public_targets
from console.identify import identify_status, start_reidentify
from console.importer import import_local_state
from console.reconcile import odoo_match_summary, reconcile
from console.reconcile_export import export_reconcile_xlsx
from console.scheduler import ConsoleScheduler
from console.sync_service import rebind_file, trigger_sync
from core.paths import PROJECT_ROOT, resolve_storage_dir
from webapp.burger_ingest import BurgerIngestError, ingest_burger_pod
from webapp.file_browser import resolve_storage_file
from core.signed_urls import (
    is_valid_file_url_secret,
    select_file_url_secret,
    sign_storage_path,
    verify_storage_path_token,
)

scheduler = ConsoleScheduler()


def _import_quietly() -> None:
    try:
        import_local_state()
    except Exception:
        pass
    try:
        # Warm the Odoo reconcile cache so the first user request is instant.
        reconcile("eu", connector_id=None, date_from=None, date_to=None)
    except Exception:
        pass
FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"
SITES = {"eu", "uk"}


class SecretUpdateBody(BaseModel):
    fields: dict[str, str] = Field(default_factory=dict)
    environments: dict[str, dict[str, str]] = Field(default_factory=dict)


class SettingsBody(BaseModel):
    sync_hour: int = Field(ge=0, le=23)
    sync_minute: int = Field(ge=0, le=59)
    batch_size: int = Field(ge=1, le=5000)
    retry_interval_hours: int = Field(ge=1, le=168)
    odoo_target: str | None = None


class RebindBody(BaseModel):
    picking_name: str = Field(min_length=1, max_length=80)


class SyncBody(BaseModel):
    connector_id: str | None = None


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    disabled = os.environ.get("POD_SYNC_DISABLE_SCHEDULER") == "1"
    if not disabled:
        repository.initialize()
        threading.Thread(target=_import_quietly, name="pod-import", daemon=True).start()
        scheduler.start()
    try:
        yield
    finally:
        if not disabled:
            scheduler.stop()


app = FastAPI(title="POD Sync", lifespan=app_lifespan)


def _site(site: str) -> str:
    code = site.strip().lower()
    if code not in SITES:
        raise HTTPException(status_code=400, detail="站点只能是 eu 或 uk")
    return code


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/sites")
def sites():
    return {"sites": [{"code": "eu", "name": "EU"}, {"code": "uk", "name": "UK"}]}


@app.get("/api/connectors")
def connectors(site: str = Query("eu")):
    return {"connectors": repository.list_connectors(_site(site))}


@app.get("/api/connectors/{connector_id}")
def connector(connector_id: str):
    row = repository.get_connector(connector_id)
    if row is None:
        raise HTTPException(status_code=404, detail="没有这个连接器")
    return row


@app.get("/api/files")
def files(
    site: str = Query("eu"),
    statuses: list[str] | None = Query(None),
    identify_statuses: list[str] | None = Query(None),
    connector_id: str | None = None,
    q: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20),
):
    if statuses is None:
        selected = ["pending", "needs_review", "failed"]
    else:
        selected = [item for item in statuses if item]
    payload = repository.list_files(
        _site(site),
        statuses=selected,
        identify_statuses=[item for item in (identify_statuses or []) if item],
        connector_id=connector_id or None,
        query=q,
        date_from=date_from or None,
        date_to=date_to or None,
        page=page,
        page_size=page_size,
    )
    payload["files"] = [_with_links(row) for row in payload["files"]]
    return payload


@app.post("/api/files/refresh")
def refresh_files():
    return import_local_state()


@app.post("/api/files/reidentify")
def reidentify_files(body: SyncBody, site: str = Query("eu")):
    try:
        return start_reidentify(_site(site), body.connector_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.get("/api/files/reidentify")
def reidentify_state():
    return identify_status()


@app.get("/api/files/{file_id}/history")
def file_events(file_id: int):
    payload = repository.file_history(file_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="没有这个文件")
    return payload


@app.get("/api/reconcile")
def reconcile_view(
    site: str = Query("eu"),
    connector_id: str | None = None,
    query: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    supplier_page: int = Query(1, ge=1),
    supplier_page_size: int = Query(20),
    odoo_page: int = Query(1, ge=1),
    odoo_page_size: int = Query(20),
):
    return reconcile(
        _site(site),
        connector_id=connector_id or None,
        query=query,
        date_from=date_from or None,
        date_to=date_to or None,
        supplier_page=supplier_page,
        supplier_page_size=supplier_page_size,
        odoo_page=odoo_page,
        odoo_page_size=odoo_page_size,
    )


@app.get("/api/reconcile/export")
def reconcile_export_view(
    site: str = Query("eu"),
    connector_id: str | None = None,
    query: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
):
    site_code = _site(site)
    filename, content = export_reconcile_xlsx(
        site_code,
        connector_id=connector_id or None,
        query=query,
        date_from=date_from or None,
        date_to=date_to or None,
    )
    encoded = quote(filename, safe="")
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": (
                f'attachment; filename="reconcile-{site_code}.xlsx"; '
                f"filename*=UTF-8''{encoded}"
            )
        },
    )


def _with_links(row: dict) -> dict:
    relative = row.get("relative_path") or ""
    encoded = "/".join(quote(part, safe="") for part in relative.split("/") if part)
    secret = _storage_secret()
    if encoded and is_valid_file_url_secret(secret):
        token = sign_storage_path(relative, secret)
        row["pod_url"] = f"/storage/files/{encoded}?token={token}"
    elif encoded:
        row["pod_url"] = f"/storage/files/{encoded}"
    else:
        row["pod_url"] = ""
    key = row.get("identified_key") or row.get("odoo_picking_name") or ""
    connector_id = row.get("connector_id") or ""
    matched_url, matched_name, match_count = odoo_match_summary(connector_id, key)
    row["odoo_url"] = matched_url
    row["odoo_match_count"] = match_count
    if match_count == 1 and matched_name and not row.get("manual_bind"):
        row["odoo_picking_name"] = matched_name
    if connector_id == "eu:burger":
        row["supplier_status"] = "由 Odoo 推送到收文件接口"
    else:
        row["supplier_status"] = "供应商有 Drive 链接" if row.get("source_url") else "供应商没有 Drive 链接"
    row["local_status"] = "本地已保存" if relative else "未落盘"
    if match_count <= 0:
        row["odoo_status"] = "Odoo 缓存未找到对应单"
    elif match_count == 1:
        row["odoo_status"] = "Odoo 缓存唯一命中 1 条"
    else:
        row["odoo_status"] = f"Odoo 缓存命中 {match_count} 条（不唯一）"
    return row


@app.post("/api/files/{file_id}/rebind")
def rebind(file_id: int, body: RebindBody):
    try:
        return rebind_file(file_id, body.picking_name)
    except KeyError:
        raise HTTPException(status_code=404, detail="没有这个文件") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.post("/api/sync")
def sync_now(body: SyncBody, site: str = Query("eu")):
    try:
        return trigger_sync(_site(site), connector_id=body.connector_id, trigger="manual")
    except KeyError:
        raise HTTPException(status_code=404, detail="没有这个连接器") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.get("/api/sync/active")
def sync_active(site: str = Query("eu")):
    return {"run": repository.active_sync(_site(site))}


@app.get("/api/history")
def history(
    site: str = Query("eu"),
    runs_page: int = Query(1, ge=1),
    runs_page_size: int = Query(20),
    logs_page: int = Query(1, ge=1),
    logs_page_size: int = Query(20),
):
    return repository.list_history(
        _site(site),
        runs_page=runs_page,
        runs_page_size=runs_page_size,
        logs_page=logs_page,
        logs_page_size=logs_page_size,
    )


@app.get("/api/settings")
def settings(site: str = Query("eu")):
    code = _site(site)
    try:
        current = repository.get_settings(code)
    except KeyError:
        raise HTTPException(status_code=404, detail="没有这个站点") from None
    current.update(public_targets(load_config()))
    return {"settings": current, "secrets": secret_status(load_config())}


_reconcile_refresh_lock = threading.Lock()
_reconcile_refresh_state = {"needed": False, "running": False}


def _schedule_reconcile_refresh() -> None:
    """Rebuild the reconcile cache for the newly selected Odoo environment.

    Runs in the background because a full query against the other environment
    can take minutes; cache rows are keyed by Odoo ids and must not be mixed
    across test/production.
    """

    with _reconcile_refresh_lock:
        _reconcile_refresh_state["needed"] = True
        if _reconcile_refresh_state["running"]:
            return
        _reconcile_refresh_state["running"] = True

    def worker() -> None:
        while True:
            with _reconcile_refresh_lock:
                _reconcile_refresh_state["needed"] = False
            try:
                from odoo.reconcile_cache import refresh_reconcile_cache

                # A missing cache for the new environment rebuilds fully; an
                # existing one (e.g. production) refreshes incrementally.
                refresh_reconcile_cache("config.local.json")
            except Exception:
                pass
            with _reconcile_refresh_lock:
                if not _reconcile_refresh_state["needed"]:
                    _reconcile_refresh_state["running"] = False
                    return

    threading.Thread(target=worker, name="pod-reconcile-refresh", daemon=True).start()


@app.put("/api/settings")
def update_settings(body: SettingsBody, site: str = Query("eu")):
    code = _site(site)
    try:
        saved = repository.update_settings(
            code,
            sync_hour=body.sync_hour,
            sync_minute=body.sync_minute,
            batch_size=body.batch_size,
            retry_interval_hours=body.retry_interval_hours,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="没有这个站点") from None
    wrote = apply_runtime_settings(body.batch_size, body.retry_interval_hours)
    if body.odoo_target:
        previous_target = active_name(load_config())
        try:
            target = set_active_target(body.odoo_target)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        saved.update(target)
        wrote = True
        if body.odoo_target != previous_target:
            _schedule_reconcile_refresh()
    else:
        saved.update(public_targets(load_config()))
    return {"settings": saved, "engine_updated": wrote, "secrets": secret_status()}


@app.put("/api/secrets/{secret_id}")
def save_secret(secret_id: str, body: SecretUpdateBody):
    try:
        secrets = update_secret(secret_id, body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"secrets": secrets}


@app.post("/api/burger/pod")
async def api_burger_pod(request: Request):
    try:
        payload = await request.json()
    except Exception:
        return _json_error(400, "INVALID_JSON", "请求体必须是 JSON。")
    try:
        result = ingest_burger_pod(
            payload=payload,
            provided_token=request.headers.get("x-burger-token", ""),
            config_path="config.local.json",
        )
    except BurgerIngestError as exc:
        return _json_error(exc.status_code, exc.error_code, str(exc))
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


def _json_error(status_code: int, error_code: str, message: str):
    return JSONResponse(
        {"ok": False, "error_code": error_code, "error": message},
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _storage_secret() -> str:
    cfg = load_config()
    pod_sync_cfg = cfg.get("pod_sync") or {}
    return select_file_url_secret(
        os.environ.get("POD_SYNC_FILE_URL_SECRET", ""),
        pod_sync_cfg.get("file_url_secret", ""),
    )


@app.get("/storage/files/{relative_path:path}")
def storage_file(relative_path: str, token: str | None = None):
    secret = _storage_secret()
    if is_valid_file_url_secret(secret) and not verify_storage_path_token(relative_path, token, secret):
        raise HTTPException(status_code=403, detail="文件访问未授权。")
    path = resolve_storage_file(resolve_storage_dir(), relative_path)
    if not path:
        raise HTTPException(status_code=404, detail="未找到文件。")
    return FileResponse(path)


@app.get("/")
def index():
    page = FRONTEND_DIST / "index.html"
    if page.is_file():
        return FileResponse(page)
    return HTMLResponse("<p>控制台前端还没有构建。</p>", status_code=503)


@app.get("/assets/{asset_path:path}")
def frontend_asset(asset_path: str):
    root = (FRONTEND_DIST / "assets").resolve()
    path = (root / asset_path).resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="未找到前端资源。")
    return FileResponse(path)
