"""供应商文件、本系统 POD、Odoo 出库单的只读对照。

Odoo 侧读取按当前环境（测试/正式）分别保存的对账缓存，不直接发起回写。
"""

from __future__ import annotations

import copy
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from console.catalog import CONFIG_PATH, CONNECTORS, load_config
from console.db import connect
from console.identify import document_kind
from console.repository import normalize_page
from core.paths import PROJECT_ROOT

CACHE_PATH = PROJECT_ROOT / "runtime" / "odoo_reconcile" / "odoo_reconcile.sqlite3"
TARGET_SLUGS = ("cmc", "emtc", "westerman")
SLUG_CONNECTOR = {slug: f"eu:{slug}" for slug in TARGET_SLUGS}
CONNECTOR_NAMES = {item["id"]: item["name"] for item in CONNECTORS}

_CACHE = {
    "stamp": None,
    "data": None,
    "names": {},
    "trackings": {},
    "labels": {},
    "name_counts": {},
    "tracking_counts": {},
}
_CACHE_LOCK = threading.Lock()
_BASE_LOCK = threading.Lock()
_BASE_CACHE: dict[tuple, dict] = {}
_BASE_CACHE_LIMIT = 4
_URL_CACHE = {"stamp": None, "base": ""}

ODOO_DEFINITION = (
    "Odoo 单据取对账缓存里 state=done 的出库单，承运商只含 CMC、EMTC、Westerman。"
    "已取消的单不计入。有 legacy POD 链接或 stock.tracking.pod_link 算 Odoo 已有 POD。"
    "双方匹配使用出库单号，以及出库单名下全部 stock.tracking 运单号。"
    "Burger 不在这份缓存里。缓存不是实时查询，也不会回写 Odoo。"
)
KIND_NOTE = "出库单号含 RET 计为退回，以 OTHER 开头计为其他出库，其余计为普通出库。没有 other2ret 这一类。"
DATE_NOTE = (
    "时间筛选只影响两张差异表的展示：本系统文件按香港时间下载日期，"
    "Odoo 出库单按 business_datetime 日期；匹配按完整数据计算，不受筛选影响。"
)
_HONG_KONG_TZ = timezone(timedelta(hours=8))


def reconcile_filtered(
    site_code: str,
    *,
    connector_id: str | None,
    query: str = "",
    date_from: str | None,
    date_to: str | None,
) -> dict:
    """Return platform stats and the full filtered diff lists (no paging).

    Used by both the paginated reconcile API and the Excel export so filters
    behave identically in the UI and the downloaded workbook.
    """

    base = _reconcile_base(site_code)
    return {
        "cache_as_of": base["cache_as_of"],
        "odoo_environment": current_odoo_environment(),
        "odoo_definition": ODOO_DEFINITION,
        "kind_note": KIND_NOTE,
        "date_note": DATE_NOTE,
        "platforms": copy.deepcopy(base["platforms"]),
        "supplier_only": _filter_gap_rows(
            base["supplier_only"],
            query,
            connector_id=connector_id,
            date_from=date_from,
            date_to=date_to,
        ),
        "odoo_only": _filter_order_rows(
            base["odoo_only"],
            query,
            connector_id=connector_id,
            date_from=date_from,
            date_to=date_to,
        ),
    }


def reconcile(
    site_code: str,
    *,
    connector_id: str | None,
    query: str = "",
    date_from: str | None,
    date_to: str | None,
    supplier_page: int = 1,
    supplier_page_size: int = 20,
    odoo_page: int = 1,
    odoo_page_size: int = 20,
) -> dict:
    data = reconcile_filtered(
        site_code,
        connector_id=connector_id,
        query=query,
        date_from=date_from,
        date_to=date_to,
    )
    supplier_only = data["supplier_only"]
    odoo_only = data["odoo_only"]
    supplier_page, supplier_size, supplier_start = normalize_page(supplier_page, supplier_page_size)
    odoo_page, odoo_size, odoo_start = normalize_page(odoo_page, odoo_page_size)
    return {
        "cache_as_of": data["cache_as_of"],
        "odoo_environment": data["odoo_environment"],
        "odoo_definition": data["odoo_definition"],
        "kind_note": data["kind_note"],
        "date_note": data["date_note"],
        "platforms": data["platforms"],
        "supplier_only": supplier_only[supplier_start : supplier_start + supplier_size],
        "supplier_total": len(supplier_only),
        "supplier_page": supplier_page,
        "supplier_page_size": supplier_size,
        "odoo_only": odoo_only[odoo_start : odoo_start + odoo_size],
        "odoo_total": len(odoo_only),
        "odoo_page": odoo_page,
        "odoo_page_size": odoo_size,
    }


def _matches_query(values, tokens: list[str]) -> bool:
    """Match all search tokens against a row, also ignoring separators."""

    if not tokens:
        return True
    raw = " ".join(str(value or "") for value in values).lower()
    compact = _normalize(raw)
    for token in tokens:
        normalized = _normalize(token)
        if token in raw:
            continue
        if normalized and normalized in compact:
            continue
        return False
    return True


def _query_tokens(query: str) -> list[str]:
    return [token.lower() for token in (query or "").split() if token]


def _gap_day(row: dict) -> str:
    raw = row.get("downloaded_at") or ""
    if not raw:
        return ""
    try:
        value = datetime.fromisoformat(str(raw))
    except ValueError:
        return str(raw)[:10]
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_HONG_KONG_TZ).date().isoformat()


def _filter_gap_rows(
    rows: list[dict],
    query: str,
    *,
    connector_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[dict]:
    tokens = _query_tokens(query)
    filtered = []
    for row in rows:
        if connector_id and row.get("connector_id") != connector_id:
            continue
        if date_from or date_to:
            if not _in_range(_gap_day(row), date_from, date_to):
                continue
        if tokens and not _matches_query(
            (
                row.get("connector_name"),
                row.get("file_name"),
                row.get("identified_keys"),
                row.get("identify_status"),
            ),
            tokens,
        ):
            continue
        filtered.append(row)
    return filtered


def _filter_order_rows(
    rows: list[dict],
    query: str,
    *,
    connector_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[dict]:
    tokens = _query_tokens(query)
    filtered = []
    for row in rows:
        if connector_id and row.get("connector_id") != connector_id:
            continue
        if date_from or date_to:
            if not _in_range(row.get("business_date") or "", date_from, date_to):
                continue
        if tokens and not _matches_query(
            (
                row.get("connector_name"),
                row.get("name"),
                row.get("tracking_number"),
            ),
            tokens,
        ):
            continue
        filtered.append(row)
    return filtered


def _reconcile_base(site_code: str) -> dict:
    """Compute platform stats and both diff lists once per data version.

    Matching always uses the full site data; connector/query/date filters are
    applied to the two diff tables afterwards, so filtering one side by date
    can never turn an already matched order into a false gap.
    """

    odoo_stamp = _odoo_cache_stamp()
    files_version = _files_version()
    if files_version is None:
        return _compute_reconcile_base(site_code)
    key = (site_code, odoo_stamp, files_version)
    cached = _BASE_CACHE.get(key)
    if cached is not None:
        return cached
    with _BASE_LOCK:
        cached = _BASE_CACHE.get(key)
        if cached is not None:
            return cached
        result = _compute_reconcile_base(site_code)
        if len(_BASE_CACHE) >= _BASE_CACHE_LIMIT:
            _BASE_CACHE.pop(next(iter(_BASE_CACHE)))
        _BASE_CACHE[key] = result
        return result


def _compute_reconcile_base(site_code: str) -> dict:
    files = _files(site_code)
    odoo = _odoo_pickings()
    by_connector: dict[str, dict] = {}
    for row in files:
        bucket = by_connector.get(row["connector_id"])
        if bucket is None:
            bucket = _empty(row["connector_id"], row["connector_name"])
            by_connector[row["connector_id"]] = bucket
        if row["source_url"]:
            bucket["drive_count"] += 1
        bucket["pod_count"] += 1
        if row["identify_status"] == "ready":
            bucket["identified_count"] += 1
        elif row["identify_status"] == "needs_review":
            bucket["review_count"] += 1
        if row["identified_key_type"] == "tracking_number":
            kind = "tracking"
        else:
            kind = document_kind(row["identified_key"] or row["file_name"])
        bucket["pod_kinds"][kind] = bucket["pod_kinds"].get(kind, 0) + 1
        keys = _row_keys(row)
        if row["identified_key_type"] == "tracking_number":
            bucket["tracking_keys"].update(keys)
        else:
            bucket["picking_keys"].update(keys)
        bucket["files"].append(row)

    if site_code == "eu":
        for slug in TARGET_SLUGS:
            target = SLUG_CONNECTOR[slug]
            pickings_for = odoo["by_slug"].get(slug) or ()
            if not pickings_for:
                continue
            bucket = by_connector.get(target)
            if bucket is None:
                bucket = _empty(target, CONNECTOR_NAMES.get(target, target))
                by_connector[target] = bucket
            for picking in pickings_for:
                bucket["odoo_count"] += 1
                if picking["has_pod"]:
                    bucket["odoo_with_pod"] += 1
                kind = picking["kind"]
                bucket["odoo_kinds"][kind] = bucket["odoo_kinds"].get(kind, 0) + 1
                bucket["odoo_names"].add(picking["name_key"])
                for tracking_key in picking.get("tracking_keys") or ():
                    if tracking_key:
                        bucket["odoo_trackings"].add(tracking_key)
                bucket["orders"].append(picking)

    comparable_connectors = set(SLUG_CONNECTOR.values())
    odoo_base = _odoo_base_url()
    supplier_only = []
    odoo_only = []
    platforms = []
    for bucket in by_connector.values():
        comparable = bucket["connector_id"] in comparable_connectors
        for row in bucket["files"]:
            if not comparable or _file_matches(bucket, row):
                continue
            bucket["supplier_only"] += 1
            supplier_only.append(_public_gap(bucket, row))
        for picking in bucket["orders"]:
            if not comparable or _order_matches(bucket, picking):
                continue
            bucket["odoo_only"] += 1
            odoo_only.append(_public_order(bucket, picking, odoo_base))
        platforms.append(_public_platform(bucket))
    platforms.sort(key=lambda item: item["connector_id"])
    return {
        "cache_as_of": odoo["refreshed_at"],
        "platforms": platforms,
        "supplier_only": supplier_only,
        "supplier_total": len(supplier_only),
        "odoo_only": odoo_only,
        "odoo_total": len(odoo_only),
    }


def _odoo_cache_stamp():
    path = _cache_path()
    stamps = [str(path)]
    for candidate in (path, Path(str(path) + "-wal")):
        try:
            stat = candidate.stat()
        except OSError:
            stamps.append((candidate.name, 0, 0))
        else:
            stamps.append((candidate.name, stat.st_mtime_ns, stat.st_size))
    return tuple(stamps)


def _files_version():
    try:
        with connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total, MAX(updated_at) AS latest FROM pod_files"
            ).fetchone()
    except Exception:
        return None
    latest = row["latest"]
    return (int(row["total"] or 0), latest.isoformat() if latest else "")


def odoo_url_for(connector_id: str, key: str) -> str:
    url, _name = odoo_match(connector_id, key)
    return url


def odoo_picking_name_for(connector_id: str, key: str) -> str:
    _url, name = odoo_match(connector_id, key)
    return name


def odoo_match_summary(connector_id: str, key: str) -> tuple[str, str, int]:
    """Return (odoo_url, picking_name, match_count) for one POD key.

    ``match_count`` counts done pickings in the cached Odoo scope that match
    the key (picking name first, then tracking number), so the UI can tell a
    unique hit apart from several ambiguous hits.
    """

    if not key:
        return "", "", 0
    _odoo_pickings()
    normalized = _normalize(key)
    cache_key = (connector_id, normalized)
    name_count = int(_CACHE["name_counts"].get(cache_key) or 0)
    if name_count:
        picking_id = _CACHE["names"].get(cache_key)
        count = name_count
    else:
        picking_id = _CACHE["trackings"].get(cache_key)
        count = int(_CACHE["tracking_counts"].get(cache_key) or 0)
    label = _CACHE["labels"].get(cache_key, "")
    return (_odoo_url(picking_id) if picking_id else ""), label, count


def odoo_match(connector_id: str, key: str) -> tuple[str, str]:
    url, label, _count = odoo_match_summary(connector_id, key)
    return url, label


def _row_keys(row) -> list[str]:
    keys = []
    for part in (row["identified_keys"] or row["identified_key"] or "").split("|"):
        normalized = _normalize(part)
        if normalized:
            keys.append(normalized)
    return keys


def _files(site_code, connector_id=None):
    clauses = ["f.site_code = %s"]
    params: list = [site_code]
    if connector_id:
        clauses.append("f.connector_id = %s")
        params.append(connector_id)
    sql = f"""
        SELECT f.id, f.connector_id, c.name AS connector_name, f.file_name,
               f.relative_path, f.source_url, f.downloaded_at, f.identified_key,
               f.identified_key_type, f.identified_keys, f.identify_status, f.push_status
        FROM pod_files f
        JOIN connectors c ON c.id = f.connector_id
        WHERE {' AND '.join(clauses)}
        ORDER BY f.connector_id, f.file_name, f.id
    """
    with connect() as conn:
        return conn.execute(sql, params).fetchall()


def _cache_path() -> Path:
    try:
        from odoo.reconcile_cache import resolve_cache_path

        return resolve_cache_path(load_config())
    except Exception:
        return Path(CACHE_PATH)


def _odoo_environment_info(cached_signature: str) -> dict:
    try:
        from odoo.platform import active_environment

        env = active_environment(load_config())
    except Exception:
        env = None
    expected = f"{env['name']}|{env['base_url']}" if env else ""
    stored = (cached_signature or "").strip()
    return {
        "name": env["name"] if env else "",
        "label": env["label"] if env else "",
        "base_url": env["base_url"] if env else "",
        "cache_environment": stored.split("|", 1)[0],
        # Legacy production caches have no stored signature; per-environment
        # files keep the rest isolated, so only a conflicting signature warns.
        "cache_matches": bool(not stored or (expected and stored == expected)),
    }


def current_odoo_environment() -> dict:
    cached_signature = (_odoo_pickings() or {}).get("cache_environment_signature") or ""
    return _odoo_environment_info(cached_signature)


def _odoo_pickings() -> dict:
    path = _cache_path()
    stamp = _odoo_cache_stamp()
    data = _CACHE["data"]
    if _CACHE["stamp"] == stamp and data is not None:
        return data
    with _CACHE_LOCK:
        if _CACHE["stamp"] == stamp and _CACHE["data"] is not None:
            return _CACHE["data"]
        if not path.is_file():
            data = {
                "refreshed_at": None,
                "pickings": [],
                "by_slug": {},
                "cache_environment_signature": "",
            }
            _CACHE.update(stamp=stamp, data=data, names={}, trackings={}, labels={}, name_counts={}, tracking_counts={})
            return data
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            refreshed = connection.execute(
                "SELECT value FROM meta WHERE key = 'refreshed_at'"
            ).fetchone()
            environment_row = connection.execute(
                "SELECT value FROM meta WHERE key = 'environment_signature'"
            ).fetchone()
            cached_environment = environment_row[0] if environment_row else ""
            tracking_keys_by_picking: dict[int, set[str]] = {}
            for row in connection.execute(
                """
                SELECT t.picking_id, t.tracking_number
                FROM tracking t
                JOIN pickings p ON p.id = t.picking_id
                WHERE p.state = 'done'
                  AND p.source_slug IN ('cmc', 'emtc', 'westerman')
                """
            ):
                key = _normalize(row["tracking_number"] or "")
                if key:
                    tracking_keys_by_picking.setdefault(row["picking_id"], set()).add(key)
            pickings = []
            for row in connection.execute(
                """
                SELECT p.id, p.name, p.source_slug, p.business_datetime,
                       p.tracking_number, p.legacy_pod_link,
                       EXISTS (
                           SELECT 1 FROM tracking t
                           WHERE t.picking_id = p.id
                             AND t.pod_link IS NOT NULL
                             AND t.pod_link != ''
                       ) AS has_tracking_pod
                FROM pickings p
                WHERE p.state = 'done'
                  AND p.source_slug IN ('cmc', 'emtc', 'westerman')
                ORDER BY p.source_slug, p.name, p.id
                """
            ):
                name = row["name"] or ""
                tracking = row["tracking_number"] or ""
                tracking_key = _normalize(tracking)
                tracking_keys = set(tracking_keys_by_picking.get(row["id"], ()))
                if tracking_key:
                    tracking_keys.add(tracking_key)
                pickings.append(
                    {
                        "id": row["id"],
                        "name": name,
                        "name_key": _normalize(name),
                        "source_slug": row["source_slug"],
                        "kind": document_kind(name),
                        "business_date": (row["business_datetime"] or "")[:10],
                        "tracking_number": tracking,
                        "tracking_key": tracking_key,
                        "tracking_keys": sorted(tracking_keys),
                        "has_pod": bool((row["legacy_pod_link"] or "").strip())
                        or bool(row["has_tracking_pod"]),
                    }
                )
        finally:
            connection.close()
        by_slug: dict[str, list[dict]] = {}
        names = {}
        trackings = {}
        labels = {}
        name_counts = {}
        tracking_counts = {}
        for picking in pickings:
            by_slug.setdefault(picking["source_slug"], []).append(picking)
            connector_id = SLUG_CONNECTOR.get(picking["source_slug"])
            if not connector_id:
                continue
            if picking["name_key"]:
                name_key = (connector_id, picking["name_key"])
                names.setdefault(name_key, picking["id"])
                name_counts[name_key] = name_counts.get(name_key, 0) + 1
                if picking["name"]:
                    labels.setdefault(name_key, picking["name"])
            for raw_tracking_key in picking.get("tracking_keys") or ():
                tracking_key = (connector_id, raw_tracking_key)
                trackings.setdefault(tracking_key, picking["id"])
                tracking_counts[tracking_key] = tracking_counts.get(tracking_key, 0) + 1
                if picking["name"]:
                    labels.setdefault(tracking_key, picking["name"])
        data = {
            "refreshed_at": refreshed[0] if refreshed else None,
            "pickings": pickings,
            "by_slug": by_slug,
            "cache_environment_signature": cached_environment,
        }
        _CACHE.update(
            stamp=stamp,
            data=data,
            names=names,
            trackings=trackings,
            labels=labels,
            name_counts=name_counts,
            tracking_counts=tracking_counts,
        )
        return data


def _empty(connector_id: str, name: str) -> dict:
    return {
        "connector_id": connector_id,
        "name": name,
        "drive_count": 0,
        "pod_count": 0,
        "identified_count": 0,
        "review_count": 0,
        "odoo_count": 0,
        "odoo_with_pod": 0,
        "supplier_only": 0,
        "odoo_only": 0,
        "pod_kinds": {"out": 0, "ret": 0, "other": 0, "tracking": 0},
        "odoo_kinds": {"out": 0, "ret": 0, "other": 0},
        "picking_keys": set(),
        "tracking_keys": set(),
        "odoo_names": set(),
        "odoo_trackings": set(),
        "files": [],
        "orders": [],
    }


def _file_matches(bucket: dict, row) -> bool:
    keys = _row_keys(row)
    if row["identified_key_type"] == "tracking_number":
        return any(key in bucket["odoo_trackings"] for key in keys)
    return any(key in bucket["odoo_names"] for key in keys)


def _order_matches(bucket: dict, picking: dict) -> bool:
    if picking["name_key"] and picking["name_key"] in bucket["picking_keys"]:
        return True
    tracking_keys = picking.get("tracking_keys") or ()
    if not tracking_keys and picking.get("tracking_key"):
        tracking_keys = (picking["tracking_key"],)
    return any(
        tracking in bucket["tracking_keys"] or tracking in bucket["picking_keys"]
        for tracking in tracking_keys
    )


def _public_gap(bucket: dict, row) -> dict:
    return {
        "connector_id": bucket["connector_id"],
        "connector_name": bucket["name"],
        "id": row["id"],
        "file_name": row["file_name"],
        "identified_keys": row["identified_keys"],
        "identify_status": row["identify_status"],
        "kind": document_kind(row["identified_key"] or ""),
        "downloaded_at": row["downloaded_at"].isoformat() if row["downloaded_at"] else "",
    }


def _public_order(bucket: dict, picking: dict, base_url: str = "") -> dict:
    return {
        "connector_id": bucket["connector_id"],
        "connector_name": bucket["name"],
        "name": picking["name"],
        "tracking_number": picking["tracking_number"],
        "kind": picking["kind"],
        "business_date": picking["business_date"],
        "has_pod": picking["has_pod"],
        "odoo_url": _odoo_url(picking["id"], base_url),
        "id": picking["id"],
    }


def _public_platform(bucket: dict) -> dict:
    comparable = bucket["connector_id"] in SLUG_CONNECTOR.values()
    return {
        "connector_id": bucket["connector_id"],
        "name": bucket["name"],
        "drive_count": bucket["drive_count"],
        "pod_count": bucket["pod_count"],
        "identified_count": bucket["identified_count"],
        "review_count": bucket["review_count"],
        "odoo_count": bucket["odoo_count"] if comparable else None,
        "odoo_with_pod": bucket["odoo_with_pod"],
        "supplier_only": bucket["supplier_only"],
        "odoo_only": bucket["odoo_only"],
        "pod_kinds": bucket["pod_kinds"],
        "odoo_kinds": bucket["odoo_kinds"],
        "local_status": "本系统有文件" if bucket["pod_count"] else "本系统没有文件",
        "supplier_status": "供应商清单有文件" if bucket["drive_count"] else "供应商清单没有文件",
        "odoo_status": "Odoo 缓存有已完成出库单" if bucket["odoo_count"] else "Odoo 缓存没有这个平台的已完成出库单",
    }


def _in_range(day: str, date_from: str | None, date_to: str | None) -> bool:
    if date_from and (not day or day < date_from):
        return False
    if date_to and (not day or day > date_to):
        return False
    return True


def _normalize(value: str) -> str:
    return "".join(ch for ch in (value or "").upper() if ch.isalnum())


def _odoo_base_url() -> str:
    """Resolve the active Odoo base URL once per config version."""

    try:
        stat = CONFIG_PATH.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return ""
    if _URL_CACHE["stamp"] == stamp:
        return _URL_CACHE["base"]
    from odoo.platform import active_environment

    try:
        env = active_environment(load_config())
    except Exception:
        env = None
    base = str((env or {}).get("base_url") or "").rstrip("/")
    _URL_CACHE.update(stamp=stamp, base=base)
    return base


def _odoo_url(picking_id: int, base_url: str | None = None) -> str:
    base = _odoo_base_url() if base_url is None else base_url
    if not base or not picking_id:
        return ""
    return f"{base}/web#id={picking_id}&model=stock.picking&view_type=form"
