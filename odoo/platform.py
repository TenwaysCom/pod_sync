"""HTTP client for the POD platform Odoo API.

This is the only Odoo transport used by pod_sync:

- Reads go through QueryDeluxe ``POST /api/querydeluxe/query`` (App Key/Secret).
- Writes go through ``POST /api/pod/trackings`` (pod.api_token).
- Health checks go through ``GET /api/pod/health`` (pod.api_token).

Reads and writes share one selected base URL. ``odoo.active`` switches
between the test and production environments.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
from typing import Any

import requests

TARGETS = ("test", "production")
QUERY_PATH = "/api/querydeluxe/query"
TRACKING_PATH = "/api/pod/trackings"
HEALTH_PATH = "/api/pod/health"
# The QueryDeluxe query API returns at most 100 rows per page unless the
# optional ``limit`` parameter is passed (1..5000, default 100). Older Odoo
# builds reject ``limit`` with HTTP 400; query_all degrades to 100-row pages
# in that case.
PAGE_LIMIT = 100
MAX_PAGE_LIMIT = 5000
DEFAULT_PAGE_SIZE = 5000
PAGE_RETRY_ATTEMPTS = 6
PAGE_RETRY_BASE_DELAY = 1.0


class OdooPlatformError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None, body: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body or {}


def _environments(full_cfg: dict) -> dict[str, dict]:
    odoo = full_cfg.get("odoo") or {}
    raw = odoo.get("environments") or {}
    if not isinstance(raw, dict):
        return {}
    return {key: value for key, value in raw.items() if isinstance(value, dict)}


def active_name(full_cfg: dict) -> str:
    name = str((full_cfg.get("odoo") or {}).get("active") or "test").strip()
    return name if name in TARGETS else "test"


def active_environment(full_cfg: dict) -> dict | None:
    env = _environments(full_cfg).get(active_name(full_cfg))
    if not env:
        return None
    base_url = str(env.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        return None
    return {
        "name": active_name(full_cfg),
        "label": str(env.get("label") or active_name(full_cfg)),
        "base_url": base_url,
        "api_token": str(env.get("api_token") or "").strip(),
        "app_key": str(env.get("app_key") or "").strip(),
        "app_secret": str(env.get("app_secret") or "").strip(),
        "timeout_seconds": int((full_cfg.get("odoo") or {}).get("timeout_seconds") or 90),
    }


def public_targets(full_cfg: dict) -> dict:
    environments = _environments(full_cfg)
    options = []
    for name in TARGETS:
        env = environments.get(name) or {}
        options.append(
            {
                "id": name,
                "label": str(env.get("label") or ("测试" if name == "test" else "正式")),
                "base_url": str(env.get("base_url") or "").rstrip("/"),
                "write_configured": bool(str(env.get("api_token") or "").strip()),
                "query_configured": bool(str(env.get("app_key") or "").strip() and str(env.get("app_secret") or "").strip()),
            }
        )
    return {"odoo_target": active_name(full_cfg), "odoo_targets": options}


def canonical_params(params: dict) -> str:
    return json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sign(app_secret: str, timestamp: str, app_key: str, query_key: str, params: dict) -> str:
    payload = "%s\n%s\n%s\n%s" % (timestamp, app_key, query_key, canonical_params(params))
    return hmac.new(app_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _environment(full_cfg: dict) -> dict:
    env = active_environment(full_cfg)
    if env is None:
        raise OdooPlatformError("当前没有选中的 Odoo 环境")
    return env


def _post_json(
    env: dict,
    path: str,
    payload: dict,
    headers: dict,
    *,
    session: requests.Session | None = None,
) -> requests.Response:
    client = session or requests
    try:
        return client.post(
            env["base_url"] + path,
            json=payload,
            headers=headers,
            timeout=env["timeout_seconds"],
        )
    except requests.RequestException as exc:
        raise OdooPlatformError(f"Odoo 请求失败：{exc}") from exc


def _get_json(env: dict, path: str, headers: dict) -> requests.Response:
    try:
        return requests.get(
            env["base_url"] + path,
            headers=headers,
            timeout=env["timeout_seconds"],
        )
    except requests.RequestException as exc:
        raise OdooPlatformError(f"Odoo 请求失败：{exc}") from exc


def _query_page(
    env: dict,
    query_key: str,
    params: dict,
    *,
    session: requests.Session | None = None,
) -> dict:
    if not env["app_key"] or not env["app_secret"]:
        raise OdooPlatformError(f"{env['label']}环境还没有配置 QueryDeluxe 的 App Key 和 App Secret")
    import time

    timestamp = str(int(time.time()))
    response = _post_json(
        env,
        QUERY_PATH,
        {"query_key": query_key, "params": params},
        headers={
            "X-App-Key": env["app_key"],
            "X-Timestamp": timestamp,
            "X-Signature": sign(env["app_secret"], timestamp, env["app_key"], query_key, params),
        },
        session=session,
    )
    try:
        body = response.json()
    except ValueError as exc:
        raise OdooPlatformError(
            f"Odoo 查询 {query_key} 返回的不是 JSON",
            status_code=response.status_code,
        ) from exc
    if response.status_code != 200 or body.get("code") != 200:
        message = body.get("message") or body.get("error") or response.reason
        raise OdooPlatformError(
            f"Odoo 查询 {query_key} 失败：{message}",
            status_code=response.status_code,
            body=body if isinstance(body, dict) else {},
        )
    return body if isinstance(body, dict) else {}


def _retryable_query_error(exc: OdooPlatformError) -> bool:
    # No HTTP status means a transport/proxy failure (connection closed,
    # timeout, reset). 429/5xx are transient as well. Business 4xx errors will
    # not change on retry.
    return (
        exc.status_code is None
        or exc.status_code == 429
        or exc.status_code >= 500
    )


def _limit_is_rejected(exc: OdooPlatformError) -> bool:
    if exc.status_code != 400:
        return False
    return "limit" in str(exc).lower()


def query_all(
    full_cfg: dict,
    query_key: str,
    params: dict,
    *,
    progress=None,
    page_size: int | None = None,
) -> list[dict]:
    """Page a QueryDeluxe key until a short page arrives.

    Pages are requested with the optional ``limit`` parameter (up to 5000
    rows) so a full reconcile scan needs dozens of requests instead of
    thousands. Odoo builds that do not accept ``limit`` (HTTP 400) fall back
    to the legacy 100-row pages automatically.

    A full reconcile scan is still a long-lived keep-alive stream and the
    remote proxy occasionally closes the connection mid-scan. Because every
    page is an idempotent read keyed by ``id_gt``, retry the same cursor on a
    fresh session instead of failing the whole scan and discarding every row
    fetched so far.
    """

    env = _environment(full_cfg)
    rows: list[dict] = []
    id_gt = int(params.get("id_gt") or 0)
    try:
        page_limit = int(
            DEFAULT_PAGE_SIZE if page_size is None else page_size
        )
    except (TypeError, ValueError):
        page_limit = DEFAULT_PAGE_SIZE
    page_limit = max(1, min(page_limit, MAX_PAGE_LIMIT))
    use_limit = True
    session = requests.Session()
    try:
        while True:
            page_params = dict(params)
            page_params["id_gt"] = id_gt
            page_params["request_id"] = f"pod-{query_key}-{id_gt}"
            if use_limit:
                page_params["limit"] = page_limit
            body: dict = {}
            attempt = 0
            while True:
                try:
                    body = _query_page(env, query_key, page_params, session=session)
                    break
                except OdooPlatformError as exc:
                    if use_limit and _limit_is_rejected(exc):
                        # Legacy Odoo rejects unknown params ("limit" is not
                        # whitelisted). Drop it and continue with default
                        # 100-row pages.
                        use_limit = False
                        page_limit = PAGE_LIMIT
                        page_params.pop("limit", None)
                        print(
                            f"[odoo] query {query_key} does not accept limit; "
                            f"falling back to {PAGE_LIMIT}-row pages",
                            file=sys.stderr,
                            flush=True,
                        )
                        continue
                    attempt += 1
                    if attempt >= PAGE_RETRY_ATTEMPTS or not _retryable_query_error(exc):
                        raise
                    delay = min(PAGE_RETRY_BASE_DELAY * (2 ** (attempt - 1)), 10.0)
                    print(
                        f"[odoo] query {query_key} id_gt={id_gt} failed "
                        f"({exc}); retry {attempt}/{PAGE_RETRY_ATTEMPTS - 1} in {delay:.0f}s",
                        file=sys.stderr,
                        flush=True,
                    )
                    try:
                        session.close()
                    except Exception:
                        pass
                    session = requests.Session()
                    time.sleep(delay)
            page = body.get("data") or []
            if not isinstance(page, list):
                raise OdooPlatformError(f"Odoo 查询 {query_key} 的 data 不是列表")
            page_rows = [row for row in page if isinstance(row, dict)]
            rows.extend(page_rows)
            if progress is not None:
                try:
                    progress(query_key, len(rows))
                except Exception:
                    pass
            if len(page) < page_limit:
                return rows
            last_id = int(page_rows[-1].get("id") or 0)
            if last_id <= id_gt:
                raise OdooPlatformError(f"Odoo 查询 {query_key} 的分页游标没有前进")
            id_gt = last_id
    finally:
        session.close()


def health(full_cfg: dict) -> dict:
    env = _environment(full_cfg)
    if not env["api_token"]:
        raise OdooPlatformError(f"{env['label']}环境还没有配置 pod.api_token")
    response = _get_json(
        env,
        HEALTH_PATH,
        headers={"X-Pod-Token": env["api_token"], "X-Pod-Client": "pod-platform"},
    )
    try:
        body = response.json()
    except ValueError as exc:
        raise OdooPlatformError("Odoo 连通检查返回的不是 JSON", status_code=response.status_code) from exc
    if response.status_code != 200 or body.get("status") != "ok":
        raise OdooPlatformError(
            f"Odoo 连通检查失败：{body.get('error') or body.get('message') or response.reason}",
            status_code=response.status_code,
            body=body if isinstance(body, dict) else {},
        )
    return body


def push_tracking(full_cfg: dict, payload: dict) -> dict:
    env = _environment(full_cfg)
    if not env["api_token"]:
        raise OdooPlatformError(f"{env['label']}环境还没有配置 pod.api_token")
    response = _post_json(
        env,
        TRACKING_PATH,
        payload,
        headers={
            "X-Pod-Token": env["api_token"],
            "X-Pod-Client": "pod-platform",
            "Content-Type": "application/json",
        },
    )
    try:
        body = response.json()
    except ValueError as exc:
        raise OdooPlatformError("Odoo 回写返回的不是 JSON", status_code=response.status_code) from exc
    if not isinstance(body, dict):
        body = {}
    body["_http_status"] = response.status_code
    return body


def fetch_carriers(full_cfg: dict, *, delivery_type: str = "") -> list[dict]:
    """QueryDeluxe ``pod_carriers`` (includes inactive carriers)."""
    return query_all(
        full_cfg,
        "pod_carriers",
        {"delivery_type": str(delivery_type or ""), "id_gt": 0},
    )


def fetch_outgoing_types(full_cfg: dict) -> list[dict]:
    """QueryDeluxe ``pod_outgoing_types``."""
    return query_all(full_cfg, "pod_outgoing_types", {"id_gt": 0})


def fetch_scope_pickings(
    full_cfg: dict,
    *,
    delivery_type: str = "",
    name: str = "",
    tracking: str = "",
    write_from: str = "",
    write_to: str = "",
    progress=None,
) -> list[dict]:
    """QueryDeluxe ``pod_scope_pickings`` (outgoing + cmc/spare/westman scope)."""
    return query_all(
        full_cfg,
        "pod_scope_pickings",
        {
            "delivery_type": str(delivery_type or ""),
            "name": str(name or ""),
            "tracking": str(tracking or ""),
            "write_from": str(write_from or ""),
            "write_to": str(write_to or ""),
            "id_gt": 0,
        },
        progress=progress,
    )


def fetch_scope_trackings(
    full_cfg: dict,
    *,
    delivery_type: str = "",
    tracking: str = "",
    picking_id: int = 0,
    has_pod: str = "",
    write_from: str = "",
    write_to: str = "",
    progress=None,
) -> list[dict]:
    """QueryDeluxe ``pod_scope_trackings``."""
    return query_all(
        full_cfg,
        "pod_scope_trackings",
        {
            "delivery_type": str(delivery_type or ""),
            "tracking": str(tracking or ""),
            "picking_id": int(picking_id or 0),
            "has_pod": str(has_pod or ""),
            "write_from": str(write_from or ""),
            "write_to": str(write_to or ""),
            "id_gt": 0,
        },
        progress=progress,
    )


def fetch_westerman_candidates(full_cfg: dict, *, has_pod: str = "") -> list[dict]:
    """QueryDeluxe ``pod_westerman_candidates`` (last 180 days, westman scope)."""
    return query_all(
        full_cfg,
        "pod_westerman_candidates",
        {"has_pod": str(has_pod or ""), "id_gt": 0},
    )


def as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (list, tuple)):
        value = value[0] if value else 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
