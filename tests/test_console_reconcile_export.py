import io
import re
import sys
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from console import reconcile
from console import reconcile_export
from core.xlsx import Sheet, build_xlsx

_NS = {
    "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}


def read_xlsx_sheets(data: bytes) -> dict[str, list[list[object]]]:
    """Parse the generated workbook with the standard library.

    Returns ``{sheet_name: rows}`` where each row is padded to the header
    width. Empty cells are ``None``; numbers are ``int``/``float``; inline
    strings stay strings.
    """

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
        required = {
            "[Content_Types].xml",
            "_rels/.rels",
            "xl/workbook.xml",
            "xl/_rels/workbook.xml.rels",
            "xl/styles.xml",
        }
        if not required.issubset(names):
            raise AssertionError(f"missing workbook parts: {sorted(required - names)}")
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        rel_targets = {rel.get("Id"): rel.get("Target") for rel in rels}
        result: dict[str, list[list[object]]] = {}
        for sheet in workbook.findall("m:sheets/m:sheet", _NS):
            name = sheet.get("name")
            target = rel_targets[sheet.get(f"{{{_NS['r']}}}id")]
            root = ET.fromstring(archive.read("xl/" + target))
            rows = []
            for row in root.findall("m:sheetData/m:row", _NS):
                cells: dict[int, object] = {}
                for cell in row.findall("m:c", _NS):
                    column = 0
                    for char in re.match(r"([A-Z]+)", cell.get("r")).group(1):
                        column = column * 26 + (ord(char) - 64)
                    cell_type = cell.get("t")
                    if cell_type == "inlineStr":
                        value: object = "".join(
                            node.text or "" for node in cell.findall("m:is/m:t", _NS)
                        )
                    else:
                        raw = cell.find("m:v", _NS)
                        if raw is None or raw.text is None:
                            value = None
                        elif cell_type == "b":
                            value = raw.text == "1"
                        else:
                            try:
                                value = int(raw.text)
                            except ValueError:
                                value = float(raw.text)
                    cells[column] = value
                width = max(cells) if cells else 0
                rows.append([cells.get(index) for index in range(1, width + 1)])
            header_width = len(rows[0]) if rows else 0
            for row in rows:
                row.extend([None] * (header_width - len(row)))
            result[name] = rows
        return result


def _platform(connector_id: str, name: str, **overrides) -> dict:
    item = {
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
        "local_status": "本系统没有文件",
        "supplier_status": "供应商清单没有文件",
        "odoo_status": "Odoo 缓存没有这个平台的已完成出库单",
    }
    item.update(overrides)
    return item


class XlsxWriterTests(unittest.TestCase):
    def test_build_xlsx_writes_sheets_cell_types_and_structure(self):
        data = build_xlsx(
            [
                Sheet(
                    name="汇总/测试",
                    rows=[
                        ["名称", "数量"],
                        ["A&B <x>", 0],
                        ["C", 12],
                    ],
                    col_widths=[20, 10],
                    header_rows=1,
                    auto_filter=True,
                ),
                Sheet(name="第二页", rows=[["备注"], ["值"]]),
            ]
        )

        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            sheet1 = archive.read("xl/worksheets/sheet1.xml").decode("utf-8")
            self.assertIn('state="frozen"', sheet1)
            self.assertIn('autoFilter ref="A1:B3"', sheet1)
            self.assertIn("A&amp;B &lt;x&gt;", sheet1)

        sheets = read_xlsx_sheets(data)
        self.assertEqual(list(sheets), ["汇总测试", "第二页"])
        self.assertEqual(
            sheets["汇总测试"],
            [
                ["名称", "数量"],
                ["A&B <x>", 0],
                ["C", 12],
            ],
        )
        self.assertEqual(sheets["第二页"], [["备注"], ["值"]])


class ReconcileExportTests(unittest.TestCase):
    def _export_data(self) -> dict:
        return {
            "cache_as_of": "2026-12-22T05:00:00Z",
            "odoo_environment": {
                "name": "test",
                "label": "测试",
                "base_url": "http://odoo.test",
                "cache_environment": "test",
                "cache_matches": True,
            },
            "odoo_definition": "规则说明",
            "kind_note": "类型说明",
            "date_note": "时间说明",
            "platforms": [
                _platform(
                    "eu:burger",
                    "Burger",
                    pod_count=939,
                    identified_count=939,
                    odoo_count=None,
                    pod_kinds={"out": 939, "ret": 0, "other": 0, "tracking": 0},
                    local_status="本系统有文件",
                ),
                _platform(
                    "eu:cmc",
                    "CMC",
                    drive_count=34141,
                    pod_count=34141,
                    identified_count=33777,
                    review_count=364,
                    odoo_count=30289,
                    odoo_with_pod=26139,
                    supplier_only=1458,
                    odoo_only=3562,
                    pod_kinds={"out": 33550, "ret": 262, "other": 272, "tracking": 57},
                    odoo_kinds={"out": 29837, "ret": 0, "other": 452},
                    local_status="本系统有文件",
                    supplier_status="供应商清单有文件",
                    odoo_status="Odoo 缓存有已完成出库单",
                ),
            ],
            "supplier_only": [
                {
                    "connector_id": "eu:cmc",
                    "connector_name": "CMC",
                    "id": 1,
                    "file_name": "EU39652.pdf",
                    "identified_keys": "WCB2BOUT39652",
                    "identify_status": "ready",
                    "kind": "out",
                    "downloaded_at": "2026-12-01T19:05:32+00:00",
                },
                {
                    "connector_id": "eu:cmc",
                    "connector_name": "CMC",
                    "id": 2,
                    "file_name": "multi.pdf",
                    "identified_keys": "WCB2BOUT1|WCB2BOUT2",
                    "identify_status": "ready",
                    "kind": "out",
                    "downloaded_at": "2026-12-02T16:00:00+00:00",
                },
                {
                    "connector_id": "eu:cmc",
                    "connector_name": "CMC",
                    "id": 3,
                    "file_name": "blank.pdf",
                    "identified_keys": "",
                    "identify_status": "needs_review",
                    "kind": "ret",
                    "downloaded_at": "",
                },
            ],
            "odoo_only": [
                {
                    "connector_id": "eu:cmc",
                    "connector_name": "CMC",
                    "name": "WCB2B/OUT/39653",
                    "tracking_number": "JVGL123",
                    "kind": "out",
                    "business_date": "2026-11-18",
                    "has_pod": False,
                    "odoo_url": "http://odoo.test/web#id=1",
                    "id": 1,
                },
                {
                    "connector_id": "eu:cmc",
                    "connector_name": "CMC",
                    "name": "Other/00036",
                    "tracking_number": "",
                    "kind": "other",
                    "business_date": "2025-02-10",
                    "has_pod": False,
                    "odoo_url": "",
                    "id": 2,
                },
            ],
        }

    def test_export_builds_three_sheets_with_stats_and_filtered_rows(self):
        data = self._export_data()
        with mock.patch.object(
            reconcile_export, "reconcile_filtered", return_value=data
        ) as filtered:
            filename, content = reconcile_export.export_reconcile_xlsx(
                "eu",
                connector_id="eu:cmc",
                query="EU39652",
                date_from="2026-12-01",
                date_to="2026-12-24",
            )

        filtered.assert_called_once_with(
            "eu",
            connector_id="eu:cmc",
            query="EU39652",
            date_from="2026-12-01",
            date_to="2026-12-24",
        )
        self.assertRegex(filename, r"^对账_eu_\d{8}_\d{6}\.xlsx$")
        sheets = read_xlsx_sheets(content)
        self.assertEqual(
            list(sheets),
            ["平台汇总", "供应商有，Odoo 没有", "Odoo 有，供应商 Drive 没有"],
        )

        platform_rows = sheets["平台汇总"]
        self.assertEqual(platform_rows[0], reconcile_export.PLATFORM_HEADERS)
        self.assertEqual(
            platform_rows[1],
            [
                "Burger",
                0,
                939,
                939,
                0,
                "—",
                0,
                0,
                0,
                "普通出库 939，退回 0，其他出库 0，运单号 0",
                "普通出库 0，退回 0，其他出库 0",
                "供应商清单没有文件，本系统有文件，Odoo 缓存没有这个平台的已完成出库单",
            ],
        )
        self.assertEqual(
            platform_rows[2][:11],
            [
                "CMC",
                34141,
                34141,
                33777,
                364,
                30289,
                26139,
                1458,
                3562,
                "普通出库 33550，退回 262，其他出库 272，运单号 57",
                "普通出库 29837，退回 0，其他出库 452",
            ],
        )
        notes = {row[0]: row[1] if len(row) > 1 else "" for row in platform_rows[3:] if row and row[0]}
        self.assertEqual(notes["站点"], "EU")
        self.assertEqual(notes["平台筛选"], "CMC")
        self.assertEqual(notes["关键词"], "EU39652")
        self.assertEqual(notes["日期筛选"], "2026-12-01 ~ 2026-12-24")
        self.assertEqual(notes["缓存时间"], "2026-12-22T05:00:00Z")
        self.assertEqual(notes["当前 Odoo 环境"], "测试")
        self.assertEqual(notes["规则说明"], "规则说明")
        self.assertEqual(notes["类型说明"], "类型说明")
        self.assertEqual(notes["时间说明"], "时间说明")
        self.assertNotIn("缓存环境提示", notes)

        self.assertEqual(
            sheets["供应商有，Odoo 没有"],
            [
                ["平台", "文件", "识别结果", "类型", "下载时间（香港时间）"],
                ["CMC", "EU39652.pdf", "出库单号 WCB2BOUT39652", "普通出库", "2026-12-02 03:05:32"],
                ["CMC", "multi.pdf", "出库单号 WCB2BOUT1、WCB2BOUT2", "普通出库", "2026-12-03 00:00:00"],
                ["CMC", "blank.pdf", "尚未解析出单号", "退回", None],
            ],
        )
        self.assertEqual(
            sheets["Odoo 有，供应商 Drive 没有"],
            [
                ["平台", "出库单", "运单号", "类型", "日期", "Odoo 链接"],
                ["CMC", "WCB2B/OUT/39653", "JVGL123", "普通出库", "2026-11-18", "http://odoo.test/web#id=1"],
                ["CMC", "Other/00036", None, "其他出库", "2025-02-10", None],
            ],
        )

    def test_export_marks_environment_mismatch_and_uses_unfiltered_labels(self):
        data = self._export_data()
        data["odoo_environment"] = {
            "name": "production",
            "label": "正式",
            "cache_environment": "test",
            "cache_matches": False,
        }
        data["supplier_only"] = []
        data["odoo_only"] = []
        with mock.patch.object(reconcile_export, "reconcile_filtered", return_value=data):
            _filename, content = reconcile_export.export_reconcile_xlsx(
                "eu", connector_id=None
            )
        sheets = read_xlsx_sheets(content)
        notes = {row[0]: row[1] if len(row) > 1 else "" for row in sheets["平台汇总"][3:] if row and row[0]}
        self.assertEqual(notes["平台筛选"], "全部平台")
        self.assertEqual(notes["关键词"], "无")
        self.assertEqual(notes["日期筛选"], "全部日期")
        self.assertEqual(notes["当前 Odoo 环境"], "正式")
        self.assertIn("缓存环境提示", notes)
        self.assertIn("测试", notes["缓存环境提示"])
        self.assertEqual(len(sheets["供应商有，Odoo 没有"]), 1)
        self.assertEqual(len(sheets["Odoo 有，供应商 Drive 没有"]), 1)

    def test_export_uses_full_filtered_rows_from_reconcile(self):
        base = {
            "cache_as_of": "2026-12-22T05:00:00Z",
            "platforms": [_platform("eu:cmc", "CMC")],
            "supplier_only": [
                {
                    "connector_id": "eu:cmc",
                    "connector_name": "CMC",
                    "id": 1,
                    "file_name": "EU39652.pdf",
                    "identified_keys": "WCB2BOUT39652",
                    "identify_status": "ready",
                    "kind": "out",
                    "downloaded_at": "2026-12-01T19:05:32+00:00",
                },
                {
                    "connector_id": "eu:cmc",
                    "connector_name": "CMC",
                    "id": 2,
                    "file_name": "old.pdf",
                    "identified_keys": "WCB2BOUT10000",
                    "identify_status": "ready",
                    "kind": "out",
                    "downloaded_at": "2026-11-30T15:59:59+00:00",
                },
                {
                    "connector_id": "eu:emtc",
                    "connector_name": "EMTC",
                    "id": 3,
                    "file_name": "other.png",
                    "identified_keys": "3SYZXG2780077",
                    "identify_status": "ready",
                    "kind": "out",
                    "downloaded_at": "2026-12-01T19:05:32+00:00",
                },
            ],
            "odoo_only": [
                {
                    "connector_id": "eu:cmc",
                    "connector_name": "CMC",
                    "name": "WCB2B/OUT/39652",
                    "tracking_number": "JVGL06317671",
                    "kind": "out",
                    "business_date": "2026-11-18",
                    "has_pod": True,
                    "odoo_url": "http://odoo.test/web#id=1",
                    "id": 1,
                },
                {
                    "connector_id": "eu:cmc",
                    "connector_name": "CMC",
                    "name": "WCB2B/OUT/40000",
                    "tracking_number": "JVGL06317672",
                    "kind": "out",
                    "business_date": "2026-12-02",
                    "has_pod": False,
                    "odoo_url": "http://odoo.test/web#id=2",
                    "id": 2,
                },
                {
                    "connector_id": "eu:emtc",
                    "connector_name": "EMTC",
                    "name": "WRB2B/OUT/76308",
                    "tracking_number": "3SYZXG2939387",
                    "kind": "out",
                    "business_date": "2026-12-02",
                    "has_pod": False,
                    "odoo_url": "http://odoo.test/web#id=3",
                    "id": 3,
                },
            ],
        }
        with mock.patch.object(reconcile, "_reconcile_base", return_value=base), \
                mock.patch.object(
                    reconcile,
                    "current_odoo_environment",
                    return_value={"name": "test", "label": "测试", "cache_matches": True},
                ):
            _filename, content = reconcile_export.export_reconcile_xlsx(
                "eu",
                connector_id="eu:cmc",
                query="CMC",
                date_from="2026-12-02",
                date_to="2026-12-02",
            )

        sheets = read_xlsx_sheets(content)
        self.assertEqual(
            sheets["供应商有，Odoo 没有"][1:],
            [
                ["CMC", "EU39652.pdf", "出库单号 WCB2BOUT39652", "普通出库", "2026-12-02 03:05:32"],
            ],
        )
        self.assertEqual(
            sheets["Odoo 有，供应商 Drive 没有"][1:],
            [
                ["CMC", "WCB2B/OUT/40000", "JVGL06317672", "普通出库", "2026-12-02", "http://odoo.test/web#id=2"],
            ],
        )


if __name__ == "__main__":
    unittest.main()
