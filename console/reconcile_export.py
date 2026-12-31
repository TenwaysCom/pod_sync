"""对账页当前筛选结果的 Excel 导出（平台汇总 + 两张差异表）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from console.reconcile import CONNECTOR_NAMES, reconcile_filtered
from core.xlsx import Sheet, build_xlsx

_HONG_KONG_TZ = timezone(timedelta(hours=8))
_ENV_LABELS = {"test": "测试", "production": "正式"}
_SITE_LABELS = {"eu": "EU", "uk": "UK"}
_KIND_LABELS = {"out": "普通出库", "ret": "退回", "other": "其他出库", "tracking": "运单号"}

PLATFORM_HEADERS = [
    "平台",
    "供应商 Drive",
    "本系统 POD",
    "已解析单号",
    "单号待确认",
    "Odoo 已完成出库",
    "Odoo 已有 POD",
    "供应商有、Odoo 没有",
    "Odoo 有、供应商没有",
    "本系统出库类型",
    "Odoo 出库类型",
    "状态说明",
]
SUPPLIER_HEADERS = ["平台", "文件", "识别结果", "类型", "下载时间（香港时间）"]
ODOO_HEADERS = ["平台", "出库单", "运单号", "类型", "日期", "Odoo 链接"]


def export_reconcile_xlsx(
    site_code: str,
    *,
    connector_id: str | None,
    query: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
) -> tuple[str, bytes]:
    """Build the reconciliation workbook for the current filters.

    Returns ``(filename, content)``. Platform stats come from the whole site
    scope; the two diff sheets contain every filtered row, not just one page.
    """

    data = reconcile_filtered(
        site_code,
        connector_id=connector_id,
        query=query,
        date_from=date_from,
        date_to=date_to,
    )
    exported_at = datetime.now(_HONG_KONG_TZ)

    platform_rows = [_platform_row(item) for item in data["platforms"]]
    platform_sheet_rows = [PLATFORM_HEADERS, *platform_rows, *_scope_rows(data, site_code, connector_id, query, date_from, date_to, exported_at)]

    supplier_rows = [_supplier_row(row) for row in data["supplier_only"]]
    odoo_rows = [_odoo_row(row) for row in data["odoo_only"]]

    sheets = [
        Sheet(
            name="平台汇总",
            rows=platform_sheet_rows,
            col_widths=[18, 12, 12, 12, 12, 15, 14, 17, 17, 42, 36, 54],
            header_rows=1,
        ),
        Sheet(
            name="供应商有，Odoo 没有",
            rows=[SUPPLIER_HEADERS, *supplier_rows],
            col_widths=[12, 46, 40, 12, 20],
            header_rows=1,
            auto_filter=bool(supplier_rows),
        ),
        Sheet(
            name="Odoo 有，供应商 Drive 没有",
            rows=[ODOO_HEADERS, *odoo_rows],
            col_widths=[12, 24, 34, 12, 12, 64],
            header_rows=1,
            auto_filter=bool(odoo_rows),
        ),
    ]
    content = build_xlsx(sheets)
    filename = f"对账_{site_code}_{exported_at:%Y%m%d_%H%M%S}.xlsx"
    return filename, content


def _platform_row(item: dict) -> list[object]:
    odoo_count = item.get("odoo_count")
    return [
        item.get("name") or item.get("connector_id") or "",
        _count(item.get("drive_count")),
        _count(item.get("pod_count")),
        _count(item.get("identified_count")),
        _count(item.get("review_count")),
        _count(odoo_count) if odoo_count is not None else "—",
        _count(item.get("odoo_with_pod")),
        _count(item.get("supplier_only")),
        _count(item.get("odoo_only")),
        _pod_kinds_text(item.get("pod_kinds") or {}),
        _odoo_kinds_text(item.get("odoo_kinds") or {}),
        _status_text(item),
    ]


def _scope_rows(
    data: dict,
    site_code: str,
    connector_id: str | None,
    query: str,
    date_from: str | None,
    date_to: str | None,
    exported_at: datetime,
) -> list[list[object]]:
    if connector_id:
        connector_label = CONNECTOR_NAMES.get(connector_id) or connector_id
    else:
        connector_label = "全部平台"
    environment = data.get("odoo_environment") or {}
    environment_label = (
        _ENV_LABELS.get(str(environment.get("name") or ""))
        or environment.get("label")
        or environment.get("name")
        or "未选择"
    )
    rows: list[list[object]] = [
        [],
        ["导出范围"],
        ["站点", _SITE_LABELS.get(site_code, site_code.upper())],
        ["平台筛选", connector_label],
        ["关键词", (query or "").strip() or "无"],
        ["日期筛选", _date_filter_text(date_from, date_to)],
        ["缓存时间", data.get("cache_as_of") or "没有"],
        ["当前 Odoo 环境", environment_label],
        ["导出时间", exported_at.strftime("%Y-%m-%d %H:%M:%S") + "（香港时间）"],
        ["规则说明", data.get("odoo_definition") or ""],
        ["类型说明", data.get("kind_note") or ""],
        ["时间说明", data.get("date_note") or ""],
    ]
    if environment and not environment.get("cache_matches"):
        cache_environment = _ENV_LABELS.get(
            str(environment.get("cache_environment") or "")
        ) or environment.get("cache_environment") or "其他"
        rows.append(
            ["缓存环境提示", f"对账缓存来自 {cache_environment} 环境，与当前选中的 Odoo 不一致；同步或切换环境后会自动按当前环境重建。"]
        )
    return rows


def _supplier_row(row: dict) -> list[object]:
    return [
        row.get("connector_name") or "",
        row.get("file_name") or "",
        _identify_result(row),
        _kind_label(row.get("kind")),
        _hong_kong_time(row.get("downloaded_at")),
    ]


def _odoo_row(row: dict) -> list[object]:
    return [
        row.get("connector_name") or "",
        row.get("name") or "",
        row.get("tracking_number") or "",
        _kind_label(row.get("kind")),
        row.get("business_date") or "",
        row.get("odoo_url") or "",
    ]


def _identify_result(row: dict) -> str:
    keys = row.get("identified_keys") or row.get("identified_key") or ""
    if not keys:
        return "尚未解析出单号" if row.get("identify_status") else "待识别"
    key_type = "运单号" if row.get("identified_key_type") == "tracking_number" else "出库单号"
    return f"{key_type} {'、'.join(str(keys).split('|'))}"


def _kind_label(kind: object) -> str:
    value = str(kind or "")
    return _KIND_LABELS.get(value, value)


def _pod_kinds_text(kinds: dict) -> str:
    return (
        f"普通出库 {_count(kinds.get('out'))}，"
        f"退回 {_count(kinds.get('ret'))}，"
        f"其他出库 {_count(kinds.get('other'))}，"
        f"运单号 {_count(kinds.get('tracking'))}"
    )


def _odoo_kinds_text(kinds: dict) -> str:
    return (
        f"普通出库 {_count(kinds.get('out'))}，"
        f"退回 {_count(kinds.get('ret'))}，"
        f"其他出库 {_count(kinds.get('other'))}"
    )


def _status_text(item: dict) -> str:
    parts = [
        item.get("supplier_status") or "",
        item.get("local_status") or "",
        item.get("odoo_status") or "",
    ]
    return "，".join(part for part in parts if part)


def _date_filter_text(date_from: str | None, date_to: str | None) -> str:
    if date_from and date_to:
        return f"{date_from} ~ {date_to}"
    if date_from:
        return f"{date_from} 起"
    if date_to:
        return f"截至 {date_to}"
    return "全部日期"


def _count(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _hong_kong_time(raw: object) -> str:
    if not raw:
        return ""
    value = raw
    if not isinstance(raw, datetime):
        try:
            value = datetime.fromisoformat(str(raw))
        except ValueError:
            return str(raw)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_HONG_KONG_TZ).strftime("%Y-%m-%d %H:%M:%S")
