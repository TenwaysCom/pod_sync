"""Burger 收文件的解析。

出库单号以接口传入的 picking 为准。文件名里的其他单号不能再加进来，
否则同一张 POD 会推两次，或在后续识别里被当成多单。
"""

from clients.common.identifiers import normalize_picking_name, normalize_tracking


def parse_burger(record):
    picking_name = normalize_picking_name(record.get("shipment_reference"))
    tracking_number = normalize_tracking(record.get("tracking_number"))
    picking_names = [picking_name] if picking_name else []
    tracking_numbers = [tracking_number] if tracking_number else []
    return picking_names, tracking_numbers, []
