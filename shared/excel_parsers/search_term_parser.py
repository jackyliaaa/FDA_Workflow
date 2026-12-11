"""亚马逊多站点 SP 搜索词报告解析器：编码自适应、欧站小数清洗、表头映射与缺失报错。"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from itertools import islice
from pathlib import Path

import chardet
import openpyxl

from shared.domain_rules.marketplace import get_marketplace_config


class SearchTermParseError(ValueError):
    """搜索词报表解析基础异常。"""


class MissingRequiredColumnsError(SearchTermParseError):
    """缺失核心计算列时抛出的人类可读异常（严禁静默填 0 继续算账）。"""

    def __init__(self, missing_fields: list[str], detected_headers: list[str]) -> None:
        self.missing_fields = missing_fields
        self.detected_headers = detected_headers
        labels = {
            "date": "日期 (Date/Datum/日付)",
            "campaign_name": "广告活动名称 (Campaign Name/Kampagnenname/キャンペーン名)",
            "customer_search_term": (
                "客户搜索词 (Customer Search Term/Suchbegriff des Kunden/カスタマー検索用語)"
            ),
            "clicks": "点击数 (Clicks/Klicks/クリック数)",
            "spend": "广告花费 (Spend/Ausgaben/広告費)",
            "sales_7d": "7天总销售额 (7 Day Total Sales/7 Tage, Umsatz gesamt/7日間の総売上)",
            "orders_7d": (
                "7天总订单数 (7 Day Total Orders (#)/"
                "7 Tage, Aufträge gesamt (#)/7日間の総注文数(#))"
            ),
        }
        readable = "、".join(labels.get(f, f) for f in missing_fields)
        super().__init__(
            f"缺少核心计算列：{readable}。请检查是否导出了正确的亚马逊 SP 搜索词报告。"
            f"当前识别到的表头：{detected_headers[:10]}"
        )


@dataclass(frozen=True, slots=True)
class SearchTermRawRow:
    """标准化后的单行搜索词明细（精确到自然日）。"""

    report_date: date
    site: str
    portfolio_name: str
    currency: str
    campaign_name: str
    ad_group_name: str
    targeting: str
    match_type: str
    customer_search_term: str
    impressions: int
    clicks: int
    spend: Decimal
    sales_7d: Decimal
    orders_7d: int
    sku: str = ""
    asin: str = ""
    store_id: str = "default"


@dataclass(frozen=True, slots=True)
class ParsedSearchTermReport:
    """解析完成的搜索词报表对象。"""

    site: str
    encoding_used: str
    source_name: str
    total_rows: int
    min_date: date
    max_date: date
    rows: list[SearchTermRawRow]
    store_id: str = "default"


_CANONICAL_ALIASES: dict[str, tuple[str, ...]] = {
    "date": ("date", "datum", "日付", "日期"),
    "store_id": ("store id", "store_id", "profile id", "profile_id", "店铺id", "店铺"),
    "portfolio_name": ("portfolio name", "portfolio-name", "ポートフォリオ名", "广告组合名称"),
    "currency": ("currency", "währung", "通貨", "币种"),
    "campaign_name": ("campaign name", "kampagnenname", "キャンペーン名", "广告活动名称"),
    "ad_group_name": ("ad group name", "anzeigengruppenname", "広告グループ名", "广告组名称"),
    "targeting": ("targeting", "ターゲティング", "投放"),
    "match_type": ("match type", "übereinstimmungstyp", "マッチタイプ", "匹配类型"),
    "customer_search_term": (
        "customer search term",
        "suchbegriff des kunden",
        "カスタマー検索用語",
        "客户搜索词",
    ),
    "impressions": ("impressions", "impressionen", "インプレッション", "曝光量"),
    "clicks": ("clicks", "klicks", "クリック数", "点击量", "点击数"),
    "spend": ("spend", "ausgaben", "広告費", "花费"),
    "sales_7d": ("7 day total sales", "7 tage, umsatz gesamt", "7日間の総売上", "7天总销售额"),
    "orders_7d": (
        "7 day total orders (#)",
        "7 tage, aufträge gesamt (#)",
        "7日間の総注文数(#)",
        "7天总订单数",
    ),
    "sku": ("sku",),
    "asin": ("asin",),
}
HEADER_ALIASES: dict[str, str] = {
    alias: canon for canon, aliases in _CANONICAL_ALIASES.items() for alias in aliases
}
REQUIRED_CORE_FIELDS: tuple[str, ...] = (
    "date",
    "campaign_name",
    "customer_search_term",
    "clicks",
    "spend",
    "sales_7d",
    "orders_7d",
)
_CURRENCY_STRIP_RE = re.compile(r"[$€￥¥£\u00a0\s]")


def _map_headers(headers: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, raw in enumerate(headers):
        canon = HEADER_ALIASES.get(" ".join(raw.replace("\ufeff", "").strip().lower().split()))
        if canon and canon not in mapping:
            mapping[canon] = idx
    return mapping


def parse_decimal_amount(
    raw: str | int | float | Decimal | None,
    eu_number_format: bool,
    *,
    allow_empty: bool = True,
    allow_negative: bool = False,
    field_name: str = "金额",
) -> Decimal:
    """将多站点货币字符串精确清洗为 Decimal（欧站支持 1.199,85 € -> 1199.85）。"""
    if raw is None:
        if allow_empty:
            return Decimal("0")
        raise SearchTermParseError(f"{field_name}不能为空，严禁静默按 0 入账，请核对报表原始数据。")
    if isinstance(raw, (Decimal, int)):
        val = Decimal(raw)
    else:
        text = _CURRENCY_STRIP_RE.sub("", str(raw))
        if not text or text in {"-", "--", "N/A", "n/a"}:
            if allow_empty:
                return Decimal("0")
            raise SearchTermParseError(
                f"{field_name}为空或无效占位符 '{raw}'，严禁静默按 0 入账，请核对报表原始数据。"
            )
        if eu_number_format:
            if "," in text and "." in text:
                text = (
                    text.replace(".", "").replace(",", ".")
                    if text.rfind(",") > text.rfind(".")
                    else text.replace(",", "")
                )
            elif "," in text:
                text = text.replace(",", ".")
        else:
            text = text.replace(",", "")
        try:
            val = Decimal(text)
        except InvalidOperation as exc:
            raise SearchTermParseError(f"无法将{field_name}字段 '{raw}' 解析为 Decimal") from exc
    if not allow_negative and val < Decimal("0"):
        raise SearchTermParseError(
            f"{field_name}不允许负数 '{raw}'（如需将负数作为合法冲销项，请先确认业务口径）。"
        )
    return val


def parse_int_metric(
    raw: str | int | float | None,
    *,
    eu_number_format: bool = False,
    allow_empty: bool = True,
    allow_negative: bool = False,
    field_name: str = "整数指标",
) -> int:
    """解析曝光/点击/订单等整型指标（兼容千位逗号与欧式千位点，拒绝非零小数）。"""
    if isinstance(raw, int):
        if not allow_negative and raw < 0:
            raise SearchTermParseError(f"{field_name}不允许负数 '{raw}'。")
        return raw
    text = "" if raw is None else str(raw).strip().replace("\u00a0", "").replace(" ", "")
    if not text or text in {"-", "--"}:
        if allow_empty:
            return 0
        raise SearchTermParseError(f"{field_name}不能为空，请核对报表原始数据。")
    text = text.replace(",", "")
    if eu_number_format and re.fullmatch(r"\d{1,3}(?:\.\d{3})+", text):
        text = text.replace(".", "")
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise SearchTermParseError(f"无法将{field_name}字段 '{raw}' 解析为整数") from exc
    if dec != dec.to_integral_value():
        raise SearchTermParseError(f"{field_name} '{raw}' 包含非零小数，疑似脏数据，请核对报表。")
    if not allow_negative and dec < Decimal("0"):
        raise SearchTermParseError(f"{field_name}不允许负数 '{raw}'。")
    return int(dec)


def parse_report_date(raw: str | date | datetime) -> date:
    """解析多站点常见日期格式。"""
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d.%m.%Y", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise SearchTermParseError(f"无法识别的日期格式: '{raw}'")


def decode_csv_bytes(
    data: bytes,
    site: str,
    *,
    header_score: Callable[[str], int] | None = None,
    required_matches: int = len(REQUIRED_CORE_FIELDS),
) -> tuple[str, str]:
    """自适应探测 CSV 编码；优先验证表头别名命中数并确保 cp1252 先于 iso-8859-1。"""
    site_upper = site.strip().upper()
    extra = (
        ["cp932", "shift_jis", "gbk", "cp1252"]
        if site_upper == "JP"
        else (
            ["cp1252", "iso-8859-1", "gbk", "cp932"]
            if site_upper == "DE"
            else ["cp1252", "cp932", "gbk", "iso-8859-1"]
        )
    )
    candidates = ["utf-8-sig", "utf-8", *extra]
    detected = chardet.detect(data[:32768]).get("encoding")
    if detected and detected.lower() not in {c.lower() for c in candidates}:
        candidates.append(detected)

    best_score, best_result = -1, None
    for enc in candidates:
        try:
            text = data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        first_line = text.splitlines()[0] if text.splitlines() else ""
        if header_score is None:
            try:
                mapped = _map_headers(next(csv.reader([first_line])))
            except (csv.Error, StopIteration):
                mapped = {}
            score = len(mapped)
            complete = all(req in mapped for req in REQUIRED_CORE_FIELDS)
        else:
            score = header_score(first_line)
            complete = score >= required_matches
        score -= 5 if "\ufffd" in first_line else 0
        if score > best_score:
            best_score, best_result = score, (text, enc)
        if complete and "\ufffd" not in first_line:
            return text, enc
    if best_result is not None:
        return best_result
    raise SearchTermParseError("无法识别 CSV 文件编码，请确认导出文件未损坏。")


def read_xlsx_rows(
    data: bytes, *, max_rows: int | None = None, max_columns: int | None = None
) -> list[list[str]]:
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise SearchTermParseError(
            "上传的 Excel 文件已损坏或格式无效，"
            f"请重新从亚马逊后台导出 .xlsx 或 .csv 后上传（{type(exc).__name__}）。"
        ) from exc
    try:
        sheet = wb.active
        if sheet is None:
            return []
        if max_columns is not None and sheet.max_column and sheet.max_column > max_columns:
            raise SearchTermParseError(f"Excel 表最多支持 {max_columns} 列。")
        rows = sheet.iter_rows(values_only=True, max_col=sheet.max_column or max_columns)
        return (
            [["" if c is None else str(c) for c in row] for row in islice(rows, max_rows)]
        )
    except SearchTermParseError:
        raise
    except Exception as exc:
        raise SearchTermParseError(
            "读取 Excel 工作表失败，文件可能已损坏，"
            f"请重新导出 .xlsx 或 .csv 后上传（{type(exc).__name__}）。"
        ) from exc
    finally:
        wb.close()


def _cell(row: list[str], mapping: dict[str, int], field: str, default: str = "") -> str:
    idx = mapping.get(field)
    return row[idx].strip() if idx is not None and idx < len(row) else default


def parse_search_term_report(
    source: Path | bytes,
    site: str,
    filename: str | None = None,
    store_id: str = "default",
) -> ParsedSearchTermReport:
    """解析亚马逊 SP 搜索词报表（支持 .csv 与 .xlsx，自动处理多编码与欧站小数逗号）。"""
    cfg = get_marketplace_config(site)
    raw_bytes = source.read_bytes() if isinstance(source, Path) else source
    resolved_name = filename or (source.name if isinstance(source, Path) else "uploaded_report.csv")

    ext = Path(resolved_name).suffix.lower()
    if ext == ".xls":
        raise SearchTermParseError(
            "暂不支持旧版 .xls 二进制格式，请在 Excel 中另存为 .xlsx 或 .csv 后重新上传。"
        )
    if ext in {".xlsx", ".xlsm"}:
        encoding_used, raw_rows = "xlsx", read_xlsx_rows(raw_bytes)
    else:
        text, encoding_used = decode_csv_bytes(raw_bytes, cfg.site)
        raw_rows = list(csv.reader(io.StringIO(text)))

    non_empty = [r for r in raw_rows if any(c.strip() for c in r)]
    if not non_empty:
        raise SearchTermParseError("上传的搜索词报表为空，没有任何有效数据行。")

    col_map = _map_headers(non_empty[0])
    missing = [req for req in REQUIRED_CORE_FIELDS if req not in col_map]
    if missing:
        raise MissingRequiredColumnsError(missing, non_empty[0])

    parsed_rows: list[SearchTermRawRow] = []
    for row_idx, raw_row in enumerate(non_empty[1:], start=2):
        date_str = _cell(raw_row, col_map, "date")
        term = _cell(raw_row, col_map, "customer_search_term")
        campaign = _cell(raw_row, col_map, "campaign_name")
        if not date_str or not term or not campaign:
            continue
        row_cur = _cell(raw_row, col_map, "currency", cfg.currency) or cfg.currency
        spend_raw = _cell(raw_row, col_map, "spend")
        eu_fmt = cfg.eu_number_format or (row_cur.upper() == "EUR" and "," in spend_raw)
        parsed_rows.append(
            SearchTermRawRow(
                report_date=parse_report_date(date_str),
                site=cfg.site,
                portfolio_name=_cell(raw_row, col_map, "portfolio_name"),
                currency=row_cur.upper(),
                campaign_name=campaign,
                ad_group_name=_cell(raw_row, col_map, "ad_group_name"),
                targeting=_cell(raw_row, col_map, "targeting"),
                match_type=_cell(raw_row, col_map, "match_type").upper(),
                customer_search_term=term,
                impressions=parse_int_metric(
                    _cell(raw_row, col_map, "impressions", "0"),
                    eu_number_format=eu_fmt,
                    allow_empty=True,
                    field_name=f"第 {row_idx} 行曝光数",
                ),
                clicks=parse_int_metric(
                    _cell(raw_row, col_map, "clicks"),
                    eu_number_format=eu_fmt,
                    allow_empty=False,
                    field_name=f"第 {row_idx} 行点击数",
                ),
                spend=parse_decimal_amount(
                    spend_raw, eu_fmt, allow_empty=False, field_name=f"第 {row_idx} 行广告花费"
                ),
                sales_7d=parse_decimal_amount(
                    _cell(raw_row, col_map, "sales_7d"),
                    eu_fmt,
                    allow_empty=False,
                    field_name=f"第 {row_idx} 行7天销售额",
                ),
                orders_7d=parse_int_metric(
                    _cell(raw_row, col_map, "orders_7d"),
                    eu_number_format=eu_fmt,
                    allow_empty=False,
                    field_name=f"第 {row_idx} 行7天订单数",
                ),
                sku=_cell(raw_row, col_map, "sku"),
                asin=_cell(raw_row, col_map, "asin").upper(),
                store_id=_cell(raw_row, col_map, "store_id", store_id) or store_id,
            )
        )

    if not parsed_rows:
        raise SearchTermParseError("报表表头校验通过，但未解析出有效明细行。")
    dates = [r.report_date for r in parsed_rows]
    return ParsedSearchTermReport(
        site=cfg.site,
        encoding_used=encoding_used,
        source_name=resolved_name,
        total_rows=len(parsed_rows),
        min_date=min(dates),
        max_date=max(dates),
        rows=parsed_rows,
        store_id=store_id or "default",
    )
