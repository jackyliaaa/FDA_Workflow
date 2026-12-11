"""Read the five business tables from a daily FBA workbook."""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import PurePosixPath
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agents.fba_stock_alert.reports import parse_quantity

QUANTITIES = {
    "afn-fulfillable-quantity",
    "units_sold",
    "shipped_units",
    "received_units",
    "open_units",
    "supplier_lead_days",
    "safety_stock_units",
    "carton_units",
    "min_order_units",
}

MAX_UPLOAD = 10 * 1024 * 1024
FIELDS = {
    "Metadata": "field value",
    "FBA_Inventory": "store sku product-name afn-fulfillable-quantity",
    "Daily_Sales": "store sales_date sku units_sold",
    "Inbound": (
        "snapshot_date store shipment_id sku shipped_units received_units "
        "open_units status expected_available_date"
    ),
    "SKU_Settings": "store sku supplier_lead_days safety_stock_units carton_units min_order_units",
}


class InputError(ValueError):
    pass


def read_tables(content):
    if not content or len(content) > MAX_UPLOAD:
        raise InputError("请选择不超过 10 MB 的 Excel 文件。")
    try:
        with ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > 1000 or sum(e.file_size for e in entries) > 64 * 1024 * 1024:
                raise InputError("工作簿解压后超出支持大小。")

            def xml(name):
                data = archive.read(name)
                if b"<!DOCTYPE" in data.upper().replace(b"\x00", b""):
                    raise InputError("Excel 包含不受支持的 XML 声明。")
                return ET.fromstring(data)

            book = xml("xl/workbook.xml")
            rels = {r.get("Id"): r.get("Target") for r in xml("xl/_rels/workbook.xml.rels")}
            strings = []
            if "xl/sharedStrings.xml" in archive.namelist():
                strings = [cell_text(item) for item in xml("xl/sharedStrings.xml")]
            properties = book.find("{*}workbookPr")
            epoch = (
                date(1904, 1, 1)
                if properties is not None and properties.get("date1904") in ("1", "true")
                else date(1899, 12, 30)
            )
            tables = {}
            for sheet in book.findall("{*}sheets/{*}sheet"):
                name = sheet.get("name")
                if name not in FIELDS:
                    continue
                relation = next(value for key, value in sheet.attrib.items() if key.endswith("}id"))
                target = rels[relation]
                path = (
                    target.lstrip("/")
                    if target.startswith("/")
                    else str(PurePosixPath("xl", target))
                )
                tables[name] = sheet_rows(xml(path), strings, name)
            missing = FIELDS.keys() - tables.keys()
            if missing:
                raise InputError("缺少工作表 " + "、".join(sorted(missing)))
            return tables, epoch
    except (
        BadZipFile,
        ET.ParseError,
        KeyError,
        IndexError,
        StopIteration,
        TypeError,
        RuntimeError,
        OverflowError,
    ) as exc:
        raise InputError("无法读取工作簿，请上传有效且未加密的 .xlsx 文件。") from exc


def cell_text(element):
    return "".join(t.text or "" for t in element.findall(".//{*}t"))


def sheet_rows(sheet, strings, name):
    required = set(FIELDS[name].split())
    headers = None
    output = []
    for row in sheet.findall("{*}sheetData/{*}row"):
        cells = {}
        for cell in row.findall("{*}c"):
            col = cell.get("r", "").rstrip("0123456789")
            kind = cell.get("t")
            raw = cell.findtext("{*}v", "")
            if kind == "s":
                if not raw.isdecimal():
                    raise InputError(f"{name} 存在无效文本索引。")
                raw = strings[int(raw)]
            elif kind == "inlineStr":
                raw = cell_text(cell)
            header = headers.get(col) if headers is not None else None
            if header in QUANTITIES and kind in (None, "n") and raw:
                try:
                    numeric = Decimal(raw)
                    if (
                        not numeric.is_finite()
                        or not 0 <= numeric <= 1_000_000_000
                        or numeric != int(numeric)
                    ):
                        raise InputError(f"{name} 的 {header} 需要非负整数。")
                    raw = str(int(numeric))
                except InvalidOperation as exc:
                    raise InputError(f"{name} 的 {header} 需要有效数量。") from exc
            if (header in required) and (kind == "e" or cell.find("{*}f") is not None):
                raise InputError(f"{name} 第 {row.get('r', '?')} 行的 {header} 需要固定值。")
            cells[col] = raw.strip()
        if not any(cells.values()):
            continue
        if headers is None:
            labels = [label for label in cells.values() if label]
            if len(set(labels)) != len(labels):
                raise InputError(f"{name} 存在重复列名。")
            missing = required - set(labels)
            if missing:
                raise InputError(f"{name} 缺少列 " + "、".join(sorted(missing)))
            headers = {col: label for col, label in cells.items() if label in required}
        else:
            output.append(
                (row.get("r", "?"), {label: cells.get(col, "") for col, label in headers.items()})
            )
    if headers is None:
        raise InputError(f"{name} 缺少表头。")
    return output


def as_date(value, epoch):
    try:
        if re.fullmatch(r"[0-9]+(?:\.0+)?", value):
            return epoch + timedelta(days=int(value.split(".")[0]))
        return date.fromisoformat(value)
    except (ValueError, OverflowError) as exc:
        raise InputError("需要有效的日期") from exc


def keyed(rows, name, key, convert):
    output = {}
    for line, row in rows:
        try:
            index = key(row)
            if index in output:
                raise InputError(f"主键重复 {index}")
            output[index] = convert(row)
        except ValueError as exc:
            raise InputError(f"{name} 第 {line} 行：{exc}") from exc
    return output


def load_workbook(content):
    tables, epoch = read_tables(content)
    meta = keyed(tables["Metadata"], "Metadata", lambda r: r["field"], lambda r: r["value"])
    store = meta.get("marketplace", "")
    if not store or not meta.get("timezone"):
        raise InputError("Metadata 缺少 marketplace 或 timezone。")
    try:
        zone = ZoneInfo(meta["timezone"])
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise InputError("Metadata 需要有效的站点时区。") from exc

    def as_int(value, minimum=0, maximum=1_000_000_000):
        answer = parse_quantity(value, "数量", zone.key == "Europe/Berlin")
        if not minimum <= answer <= maximum:
            raise InputError(f"数值须介于 {minimum} 和 {maximum} 之间")
        return answer

    snapshot = as_date(meta.get("snapshot_date", ""), epoch)
    if not date(2000, 1, 1) <= snapshot <= datetime.now(zone).date():
        raise InputError("快照日期必须在 2000 年起至站点当天的范围内。")
    start = as_date(meta.get("sales_window_start", ""), epoch)
    end = as_date(meta.get("sales_window_end", ""), epoch)
    if end != snapshot or (end - start).days != 6:
        raise InputError("Metadata 销量窗口应为截至快照日的七天。")

    def sku(r):
        if r["store"] != store or not r["sku"]:
            raise InputError("站点须与 Metadata 一致，SKU 不能为空")
        return r["sku"]

    def sale_key(r):
        day = as_date(r["sales_date"], epoch)
        if not start <= day <= end:
            raise InputError("销量日期超出已声明窗口")
        return sku(r), day

    def shipment_key(r):
        if as_date(r["snapshot_date"], epoch) != snapshot or not r["shipment_id"]:
            raise InputError("货件快照日必须一致，货件 ID 不能为空")
        return sku(r), r["shipment_id"]

    def shipment(r):
        shipped, received, remaining = [
            as_int(r[field]) for field in ("shipped_units", "received_units", "open_units")
        ]
        if received > shipped or remaining != shipped - received:
            raise InputError("出运、累计接收与剩余数量不一致")
        if not r["status"]:
            raise InputError("货件状态不能为空")
        eta = as_date(r["expected_available_date"], epoch) if r["expected_available_date"] else None
        return {
            "open_units": remaining,
            "received_units": received,
            "eta": eta,
            "status": r["status"],
        }

    def setting(r):
        return {
            "lead_days": as_int(r["supplier_lead_days"], 1, 365),
            "safety_stock": as_int(r["safety_stock_units"]),
            "carton_units": as_int(r["carton_units"], 1),
            "minimum_units": as_int(r["min_order_units"]),
        }

    inventory = keyed(
        tables["FBA_Inventory"],
        "FBA_Inventory",
        sku,
        lambda r: (r["product-name"], as_int(r["afn-fulfillable-quantity"])),
    )
    sales = keyed(tables["Daily_Sales"], "Daily_Sales", sale_key, lambda r: as_int(r["units_sold"]))
    shipments = keyed(tables["Inbound"], "Inbound", shipment_key, shipment)
    settings = keyed(tables["SKU_Settings"], "SKU_Settings", sku, setting)
    if not inventory:
        raise InputError("FBA_Inventory 至少需要一个 SKU。")
    for name, related_skus in (
        ("Daily_Sales", {k[0] for k in sales}),
        ("Inbound", {k[0] for k in shipments}),
    ):
        orphaned = related_skus - inventory.keys()
        if orphaned:
            raise InputError(f"{name} 存在库存表中没有的 SKU " + "、".join(sorted(orphaned)))
    return {
        "store": store,
        "timezone": meta["timezone"],
        "date": snapshot,
        "start": start,
        "inventory": inventory,
        "sales": sales,
        "shipments": shipments,
        "settings": settings,
    }
