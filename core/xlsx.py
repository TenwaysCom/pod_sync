"""Minimal zero-dependency XLSX writer for console exports.

Builds a valid SpreadsheetML workbook with inline strings, basic header
styling, column widths, frozen header rows and optional auto filter. It only
supports the features needed by POD Sync reports so the deployment does not
need openpyxl/xlsxwriter.
"""

from __future__ import annotations

import io
import math
import re
import zipfile
from dataclasses import dataclass, field
from xml.sax.saxutils import escape

_INVALID_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_INVALID_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_XML_HEADER = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'


@dataclass
class Sheet:
    """One worksheet definition.

    ``rows`` is a list of rows; cells may be ``str``, ``int``, ``float`` or
    ``None``. The first ``header_rows`` rows use the header style and are
    frozen. ``auto_filter`` adds a filter over the used table range.
    """

    name: str
    rows: list[list[object]] = field(default_factory=list)
    col_widths: list[float] | None = None
    header_rows: int = 1
    auto_filter: bool = False


def build_xlsx(sheets: list[Sheet]) -> bytes:
    """Return the bytes of an ``.xlsx`` workbook containing ``sheets``."""

    if not sheets:
        raise ValueError("workbook requires at least one sheet")
    normalized = [
        _SafeSheet(
            name=_safe_sheet_name(sheet.name, index),
            rows=sheet.rows,
            col_widths=sheet.col_widths,
            header_rows=max(0, int(sheet.header_rows)),
            auto_filter=bool(sheet.auto_filter),
        )
        for index, sheet in enumerate(sheets, 1)
    ]

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _content_types_xml(len(normalized)))
        archive.writestr("_rels/.rels", _root_rels_xml())
        archive.writestr("xl/workbook.xml", _workbook_xml(normalized))
        archive.writestr("xl/_rels/workbook.xml.rels", _workbook_rels_xml(len(normalized)))
        archive.writestr("xl/styles.xml", _styles_xml())
        for index, sheet in enumerate(normalized, 1):
            archive.writestr(
                f"xl/worksheets/sheet{index}.xml",
                _sheet_xml(sheet, first=(index == 1)),
            )
    return buffer.getvalue()


@dataclass
class _SafeSheet:
    name: str
    rows: list[list[object]]
    col_widths: list[float] | None
    header_rows: int
    auto_filter: bool


def _safe_sheet_name(name: str, index: int) -> str:
    clean = _INVALID_SHEET_CHARS.sub("", _clean_text(name)).strip().strip("'")
    clean = clean[:31]
    return clean or f"Sheet{index}"


def _clean_text(value: object) -> str:
    text = str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _INVALID_XML_CHARS.sub("", text)


def _column_letter(index: int) -> str:
    """Convert a 1-based column index to its Excel letters."""

    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _escape_text(value: object) -> str:
    return escape(_clean_text(value), {'"': "&quot;"})


def _display_width(value: object) -> int:
    text = _clean_text(value)
    return sum(2 if ord(char) > 127 else 1 for char in text)


def _resolved_widths(sheet: _SafeSheet, column_count: int) -> list[float]:
    if sheet.col_widths is not None:
        widths = [float(width) for width in sheet.col_widths]
        return (widths + [12.0] * column_count)[:column_count]
    widths = []
    for column in range(column_count):
        widest = 0
        for row in sheet.rows:
            if column < len(row):
                widest = max(widest, _display_width(row[column]))
        widths.append(float(min(48, max(8, widest * 1.1 + 2))))
    return widths


def _cell_xml(reference: str, value: object, style: int | None = None) -> str:
    style_attr = f' s="{style}"' if style else ""
    if isinstance(value, bool):
        return f'<c r="{reference}"{style_attr} t="b"><v>{1 if value else 0}</v></c>'
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return f'<c r="{reference}"{style_attr}/>'
        return f'<c r="{reference}"{style_attr}><v>{value}</v></c>'
    if value is None:
        return f'<c r="{reference}"{style_attr}/>' if style else ""
    text = _clean_text(value)
    if text == "":
        return f'<c r="{reference}"{style_attr}/>' if style else ""
    return (
        f'<c r="{reference}"{style_attr} t="inlineStr">'
        f'<is><t xml:space="preserve">{escape(text)}</t></is></c>'
    )


def _row_xml(row_number: int, values: list[object], *, header: bool) -> str:
    cells = []
    for column, value in enumerate(values, 1):
        reference = f"{_column_letter(column)}{row_number}"
        cells.append(_cell_xml(reference, value, style=1 if header else None))
    if header:
        return f'<row r="{row_number}" ht="20" customHeight="1">{"".join(cells)}</row>'
    return f'<row r="{row_number}">{"".join(cells)}</row>'


def _sheet_xml(sheet: _SafeSheet, *, first: bool) -> str:
    column_count = max((len(row) for row in sheet.rows), default=1)
    column_count = max(column_count, 1)
    widths = _resolved_widths(sheet, column_count)
    cols_xml = "".join(
        f'<col min="{index}" max="{index}" width="{width:.1f}" customWidth="1"/>'
        for index, width in enumerate(widths, 1)
    )

    rows_xml = []
    for row_number, values in enumerate(sheet.rows, 1):
        rows_xml.append(
            _row_xml(
                row_number,
                list(values),
                header=row_number <= sheet.header_rows,
            )
        )

    freeze_rows = min(sheet.header_rows, max(0, len(sheet.rows)))
    if freeze_rows:
        top_left = f"A{freeze_rows + 1}"
        pane = (
            '<pane ySplit="'
            + str(freeze_rows)
            + f'" topLeftCell="{top_left}" activePane="bottomLeft" state="frozen"/>'
            f'<selection pane="bottomLeft" activeCell="{top_left}" sqref="{top_left}"/>'
        )
    else:
        pane = '<selection activeCell="A1" sqref="A1"/>'
    tab_selected = ' tabSelected="1"' if first else ""

    auto_filter_xml = ""
    if sheet.auto_filter and sheet.rows:
        end_column = _column_letter(column_count)
        auto_filter_xml = (
            f'<autoFilter ref="A1:{end_column}{len(sheet.rows)}"/>'
        )

    return (
        f'{_XML_HEADER}'
        f'<worksheet xmlns="{_NS_MAIN}">'
        '<sheetViews>'
        f'<sheetView workbookViewId="0"{tab_selected}>{pane}</sheetView>'
        '</sheetViews>'
        '<sheetFormatPr defaultRowHeight="15"/>'
        f'<cols>{cols_xml}</cols>'
        f'<sheetData>{"".join(rows_xml)}</sheetData>'
        f'{auto_filter_xml}'
        '</worksheet>'
    )


def _content_types_xml(sheet_count: int) -> str:
    overrides = [
        (
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        ),
        (
            '<Override PartName="/xl/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        ),
    ]
    for index in range(1, sheet_count + 1):
        overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{index}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    return (
        f'{_XML_HEADER}'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'{"".join(overrides)}'
        '</Types>'
    )


def _root_rels_xml() -> str:
    return (
        f'{_XML_HEADER}'
        f'<Relationships xmlns="{_NS_PKG_REL}">'
        f'<Relationship Id="rId1" Type="{_NS_REL}/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )


def _workbook_xml(sheets: list[_SafeSheet]) -> str:
    sheet_entries = "".join(
        f'<sheet name="{_escape_text(sheet.name)}" sheetId="{index}" r:id="rId{index}"/>'
        for index, sheet in enumerate(sheets, 1)
    )
    return (
        f'{_XML_HEADER}'
        f'<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">'
        '<bookViews><workbookView activeTab="0"/></bookViews>'
        f'<sheets>{sheet_entries}</sheets>'
        '</workbook>'
    )


def _workbook_rels_xml(sheet_count: int) -> str:
    relationships = [
        f'<Relationship Id="rId{index}" Type="{_NS_REL}/worksheet" Target="worksheets/sheet{index}.xml"/>'
        for index in range(1, sheet_count + 1)
    ]
    relationships.append(
        f'<Relationship Id="rId{sheet_count + 1}" Type="{_NS_REL}/styles" Target="styles.xml"/>'
    )
    return (
        f'{_XML_HEADER}'
        f'<Relationships xmlns="{_NS_PKG_REL}">{"".join(relationships)}</Relationships>'
    )


def _styles_xml() -> str:
    return (
        f'{_XML_HEADER}'
        f'<styleSheet xmlns="{_NS_MAIN}">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="Calibri"/><family val="2"/></font>'
        '<font><b/><sz val="11"/><name val="Calibri"/><family val="2"/></font>'
        '</fonts>'
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid">'
        '<fgColor rgb="FFEAF1FB"/><bgColor indexed="64"/>'
        '</patternFill></fill>'
        '</fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
        '<alignment vertical="center"/></xf>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1">'
        '<alignment vertical="center"/></xf>'
        '</cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        '</styleSheet>'
    )
