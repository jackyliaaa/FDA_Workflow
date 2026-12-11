"""读取 FBA 快照与日销量报表，保留库存缺失和零库存的区别。"""

import csv
import io
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from itertools import islice
from pathlib import Path
from unicodedata import normalize
from zipfile import BadZipFile, ZipFile

from shared.excel_parsers.search_term_parser import (
    decode_csv_bytes,
    parse_decimal_amount,
    parse_report_date,
    read_xlsx_rows,
)

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_ROWS = 100_000
MAX_COLUMNS = 64

COMMON_COLUMNS = {
    "msku": ("msku", "seller sku", "seller-sku", "卖家sku"),
    "site": ("site", "marketplace", "站点"),
    "store_id": ("store_id", "店铺id"),
}
INVENTORY_COLUMNS = COMMON_COLUMNS | {
    "fulfillable": ("fulfillable", "fba可售", "fba可售库存", "可售库存"),
    "inbound": ("inbound", "fba在途", "fba在途库存", "在途库存"),
    "asin": ("asin", "child asin", "子asin"),
}
SALES_COLUMNS = COMMON_COLUMNS | {
    "date": ("date", "日期", "销售日期"),
    "units_sold": ("units_sold", "销量", "销售件数"),
    "ending_fulfillable": ("ending_fulfillable", "期末可售", "期末可售库存"),
    "promotion": ("promotion", "是否大促", "大促标记"),
}
INVENTORY_REQUIRED = ("msku", "fulfillable", "inbound")
SALES_REQUIRED = ("msku", "date", "units_sold", "ending_fulfillable", "promotion")


@dataclass(frozen=True, slots=True)
class Inventory:
    fulfillable: int
    inbound: int
    asin: str = ""


@dataclass(frozen=True, slots=True)
class DailySales:
    units: int
    ending_fulfillable: int
    promotion: bool


def _fields(headers: list[str], aliases: dict[str, tuple[str, ...]]) -> list[str]:
    lookup = {alias: field for field, names in aliases.items() for alias in names}
    return [lookup.get(normalize("NFKC", header).strip().lower(), "") for header in headers]


def parse_quantity(value: str, field: str, eu_numbers: bool) -> int:
    value = value.replace("\u00a0", "").replace(" ", "")
    pattern = (
        r"(?:[0-9]{1,3}(?:\.[0-9]{3})+(?:,[0-9]+)?|[0-9]+(?:[,.][0-9]+)?)"
        if eu_numbers
        else r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?"
    )
    if len(value) > 24 or not re.fullmatch(pattern, value):
        raise ValueError(f"{field}必须是非负整数")
    if eu_numbers and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{3})+", value):
        value = value.replace(".", "")
    quantity = parse_decimal_amount(value, eu_numbers, allow_empty=False, field_name=field)
    if quantity != quantity.to_integral_value():
        raise ValueError(f"{field}必须是非负整数")
    return int(quantity)


def _promotion(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "1.0", "true", "yes", "是"}:
        return True
    if normalized in {"0", "0.0", "false", "no", "否"}:
        return False
    raise ValueError("大促标记必须为 0/1、是/否或 true/false")


def _table(
    name: str,
    data: bytes,
    site: str,
    aliases: dict[str, tuple[str, ...]],
    required: tuple[str, ...],
) -> tuple[list[str], list[list[str]]]:
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("文件为空或超过 8 MiB")
    extension = Path(name).suffix.lower()
    if extension == ".xlsx":
        try:
            with ZipFile(io.BytesIO(data)) as archive:
                if sum(entry.file_size for entry in archive.infolist()) > 48 * 1024 * 1024:
                    raise ValueError("Excel 解压后文件过大")
        except BadZipFile as exc:
            raise ValueError("Excel 文件格式无效") from exc
        rows = read_xlsx_rows(data, max_rows=MAX_ROWS + 2, max_columns=MAX_COLUMNS)
    elif extension == ".csv":

        def match_count(line: str, delimiter: str) -> int:
            fields = _fields(next(csv.reader([line], delimiter=delimiter)), aliases)
            return len(set(required).intersection(fields))

        delimiters = (",", ";", "\t")
        text, _ = decode_csv_bytes(
            data,
            site,
            header_score=lambda line: max(match_count(line, d) for d in delimiters),
            required_matches=len(required),
        )
        lines = io.StringIO(text, newline="")
        header = lines.readline().rstrip("\r\n")
        lines.seek(0)
        delimiter = max(delimiters, key=lambda d: match_count(header, d))
        rows = list(islice(csv.reader(lines, delimiter=delimiter, strict=True), MAX_ROWS + 2))
    else:
        raise ValueError("仅支持 .csv 或 .xlsx")
    if not rows or len(rows) > MAX_ROWS + 1:
        raise ValueError("缺少表头或超过 100,000 条数据行")
    fields = _fields(rows[0], aliases)
    missing = set(required).difference(fields)
    if missing:
        raise ValueError(f"缺少必填列：{', '.join(sorted(missing))}")
    recognized = [field for field in fields if field]
    if len(recognized) != len(set(recognized)):
        raise ValueError("存在重复列名，请按模板保留每个字段的一列")
    return fields, rows[1:]


def _records(
    fields: list[str], rows: list[list[str]], site: str, store: str
) -> Iterator[tuple[int, dict[str, str]]]:
    for row_number, row in enumerate(rows, start=2):
        if not any(value.strip() for value in row):
            continue
        record = {
            field: row[index].strip() if index < len(row) else ""
            for index, field in enumerate(fields)
            if field
        }
        if not record["msku"] or len(record["msku"]) > 128:
            raise ValueError(f"第 {row_number} 行：MSKU 为空或过长")
        if record.get("site", site).upper() != site or record.get("store_id", store) != store:
            raise ValueError(f"第 {row_number} 行：站点或店铺与本次巡检范围不一致")
        yield row_number, record


def parse_inventory(
    name: str, data: bytes, site: str, store: str, eu_numbers: bool
) -> dict[str, Inventory]:
    fields, rows = _table(name, data, site, INVENTORY_COLUMNS, INVENTORY_REQUIRED)
    result: dict[str, Inventory] = {}
    for line, row in _records(fields, rows, site, store):
        msku = row["msku"]
        if msku in result:
            raise ValueError(f"第 {line} 行：库存快照有重复 MSKU，请先按店铺和 MSKU 汇总")
        try:
            result[msku] = Inventory(
                parse_quantity(row["fulfillable"], "FBA 可售库存", eu_numbers),
                parse_quantity(row["inbound"], "FBA 在途库存", eu_numbers),
                row.get("asin", ""),
            )
        except ValueError as exc:
            raise ValueError(f"第 {line} 行：{exc}") from exc
    if not result:
        raise ValueError("没有库存数据行")
    return result


def parse_sales(
    name: str, data: bytes, site: str, store: str, eu_numbers: bool
) -> dict[str, dict[date, DailySales]]:
    fields, rows = _table(name, data, site, SALES_COLUMNS, SALES_REQUIRED)
    result: dict[str, dict[date, DailySales]] = {}
    for line, row in _records(fields, rows, site, store):
        try:
            day = parse_report_date(row["date"])
            days = result.setdefault(row["msku"], {})
            if day in days:
                raise ValueError("同一 MSKU 同一天出现多条记录，请先汇总")
            days[day] = DailySales(
                parse_quantity(row["units_sold"], "销量", eu_numbers),
                parse_quantity(row["ending_fulfillable"], "期末可售库存", eu_numbers),
                _promotion(row["promotion"]),
            )
        except ValueError as exc:
            raise ValueError(f"第 {line} 行：{exc}") from exc
    return result
