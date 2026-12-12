"""商品核心属性卡加载与解析器：将 Markdown 属性卡解析为结构化 ProductAttributeCard。"""

from __future__ import annotations

import csv
import io
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from agents.ad_neg_keywords.models import ProductAttributeCard
from shared.domain_rules.guards import escape_csv_formula
from shared.excel_parsers.search_term_parser import parse_decimal_amount

DEFAULT_CARDS_PATH = (
    Path(__file__).resolve().parent / "evals" / "samples" / "04_Product_Attribute_Cards.md"
)
_ASIN_HEADER_RE = re.compile(r"^##\s+\d+\.\s+ASIN\s+`([A-Z0-9]+)`", re.IGNORECASE)
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_TARGET_ACOS_RE = re.compile(r"目标\s*ACOS[:：\*\s]*`?(\d+(?:\.\d+)?)%`?")
_BREAKEVEN_ACOS_RE = re.compile(r"盈亏平衡\s*ACOS[:：\*\s]*`?(\d+(?:\.\d+)?)%`?")
_PRICE_RE = re.compile(r"售价[:：\*\s]*`?([$€￥¥]?\s*[0-9][0-9,\.]*\s*[$€￥¥]?)`?")
_NON_CAMPAIGN_TOKEN_RE = re.compile(
    r"^(?:USD|EUR|JPY|GBP|CAD|AUD|\d+(?:[.,]\d+)?%?|[$€￥¥£]\s*[0-9][0-9,\.]*|[0-9][0-9,\.]*\s*[$€￥¥£])$",
    re.IGNORECASE,
)


def _detect_line_currency(line: str, default: str = "USD") -> str:
    if "(EUR)" in line or "（EUR）" in line or "€" in line:
        return "EUR"
    if "(JPY)" in line or "（JPY）" in line or "￥" in line or "¥" in line:
        return "JPY"
    if "(USD)" in line or "（USD）" in line or "$" in line:
        return "USD"
    return default


def _parse_lifecycle(text: str) -> Literal["launch", "mature", "clearance"]:
    low = text.lower()
    if "launch" in low or "新品" in text or "推新" in text:
        return "launch"
    if "clearance" in low or "清仓" in text or "尾货" in text:
        return "clearance"
    return "mature"


def _parse_negative_level(text: str) -> Literal["auto", "ad_group", "campaign"]:
    low = text.lower()
    if "ad_group" in low or "ad group" in low or "广告组" in text:
        return "ad_group"
    if "campaign" in low or "广告活动" in text or "活动级" in text:
        return "campaign"
    return "auto"


def parse_product_cards_markdown(markdown_text: str) -> list[ProductAttributeCard]:
    """解析标准格式的商品核心属性卡 Markdown 文档。"""
    sections: list[tuple[str, list[str]]] = []
    cur_asin: str | None = None
    cur_lines: list[str] = []
    for line in markdown_text.splitlines():
        if m := _ASIN_HEADER_RE.match(line.strip()):
            if cur_asin is not None:
                sections.append((cur_asin, cur_lines))
            cur_asin, cur_lines = m.group(1).upper(), [line]
        elif cur_asin is not None:
            cur_lines.append(line)
    if cur_asin is not None:
        sections.append((cur_asin, cur_lines))

    cards: list[ProductAttributeCard] = []
    for asin, lines in sections:
        sku = msku = brand = title = mode = ""
        campaigns: list[str] = []
        features: list[str] = []
        exclusions: list[str] = []
        own_terms: list[str] = []
        comp_terms: list[str] = []
        site_prices: dict[str, Decimal] = {}
        lifecycle: Literal["launch", "mature", "clearance"] = "mature"
        default_neg_level: Literal["auto", "ad_group", "campaign"] = "auto"
        target_acos, breakeven_acos, price, currency = (
            Decimal("25.00"),
            Decimal("38.00"),
            None,
            "USD",
        )
        primary_currency_set = False

        for raw in lines:
            st = raw.strip()
            if st.startswith("- **SKU / MSKU**：") or st.startswith("- **SKU**："):
                toks = _BACKTICK_RE.findall(st)
                sku, msku = (toks[0] if toks else ""), (toks[1] if len(toks) > 1 else "")
            elif st.startswith("- **所属脱敏品牌**：") or st.startswith("- **品牌**："):
                brand = (_BACKTICK_RE.findall(st) or [""])[0]
            elif st.startswith("- **核心品名**："):
                title = st.split("：", 1)[1].strip()
            elif (
                st.startswith("- **SKU 生命周期**")
                or st.startswith("- **生命周期**")
                or st.lower().startswith("- **lifecycle**")
            ):
                lifecycle = _parse_lifecycle(st)
            elif (
                st.startswith("- **默认否定层级**")
                or st.startswith("- **否定层级**")
                or st.lower().startswith("- **negative level**")
            ):
                default_neg_level = _parse_negative_level(st)
            elif st.startswith("- **关联广告活动**："):
                mode = "campaigns"
                for tok in _BACKTICK_RE.findall(st):
                    clean_tok = tok.strip()
                    if (
                        clean_tok
                        and not _NON_CAMPAIGN_TOKEN_RE.match(clean_tok)
                        and clean_tok not in campaigns
                    ):
                        campaigns.append(clean_tok)
            elif st.startswith("- **关键物理与功能属性**："):
                mode = "features"
            elif st.startswith("- **明确不兼容 / 必须排除点"):
                mode = "exclusions"
            elif st.startswith("- **自家品牌词清单**："):
                mode, own_terms = "", [t.strip().lower() for t in _BACKTICK_RE.findall(st)]
            elif st.startswith("- **已知竞品品牌词与竞品 ASIN**："):
                mode, comp_terms = "", [t.strip().lower() for t in _BACKTICK_RE.findall(st)]
            elif mode == "campaigns" and st.startswith("- "):
                line_cur = _detect_line_currency(st, default=currency)
                for tok in _BACKTICK_RE.findall(st):
                    clean_tok = tok.strip()
                    if (
                        clean_tok
                        and not _NON_CAMPAIGN_TOKEN_RE.match(clean_tok)
                        and clean_tok not in campaigns
                    ):
                        campaigns.append(clean_tok)
                if not primary_currency_set:
                    currency = line_cur
                    primary_currency_set = True
            elif mode == "features" and st.startswith("- "):
                features.append(st.lstrip("- ").strip())
            elif mode == "exclusions" and re.match(r"^\d+\.", st):
                exclusions.append(st)
            if st.startswith("- "):
                line_cur = _detect_line_currency(st, default=currency)
                if tm := _TARGET_ACOS_RE.search(st):
                    target_acos = Decimal(tm.group(1))
                if bm := _BREAKEVEN_ACOS_RE.search(st):
                    breakeven_acos = Decimal(bm.group(1))
                if pm := _PRICE_RE.search(st):
                    parsed_p = parse_decimal_amount(
                        pm.group(1),
                        eu_number_format=(line_cur == "EUR"),
                        field_name="属性卡售价",
                    )
                    site_prices[line_cur] = parsed_p
                    if price is None:
                        price = parsed_p
                        currency = line_cur

        summary = "\n".join(
            [
                f"ASIN: {asin} | SKU: {sku} | 品牌: {brand} | 品名: {title}",
                f"生命周期: {lifecycle} | 默认否定层级: {default_neg_level}",
                f"目标ACOS: {target_acos}% | 盈亏平衡ACOS: {breakeven_acos}%",
                "核心属性: " + "；".join(features),
                "明确不兼容/排除点: " + "；".join(exclusions),
                "自家品牌词: " + ", ".join(own_terms),
                "已知竞品词/ASIN: " + ", ".join(comp_terms),
            ]
        )
        cards.append(
            ProductAttributeCard(
                asin=asin,
                sku=sku,
                msku=msku,
                brand=brand,
                campaigns=campaigns,
                selling_price=price,
                currency=currency,
                site_prices=site_prices,
                target_acos_pct=target_acos,
                breakeven_acos_pct=breakeven_acos,
                lifecycle_stage=lifecycle,
                default_negative_level=default_neg_level,
                product_title=title,
                core_features=features,
                exclusions=exclusions,
                own_brand_terms=own_terms,
                competitor_terms=comp_terms,
                summary_context=summary,
            )
        )
    return cards


def load_product_cards(path: Path | None = None) -> list[ProductAttributeCard]:
    target = path or DEFAULT_CARDS_PATH
    return (
        parse_product_cards_markdown(target.read_text(encoding="utf-8")) if target.exists() else []
    )


def build_campaign_card_map(cards: list[ProductAttributeCard]) -> dict[str, ProductAttributeCard]:
    return {cmp_name: card for card in cards for cmp_name in card.campaigns}


def build_asin_card_map(cards: list[ProductAttributeCard]) -> dict[str, ProductAttributeCard]:
    return {card.asin.upper(): card for card in cards if card.asin}


def resolve_product_card(
    campaign_name: str,
    asin: str,
    campaign_map: dict[str, ProductAttributeCard],
    asin_map: dict[str, ProductAttributeCard] | None = None,
) -> ProductAttributeCard | None:
    return campaign_map.get(campaign_name) or (
        asin_map.get(asin.upper()) if asin_map and asin else None
    )


def _split_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    raw = str(val or "").strip()
    if not raw:
        return []
    return [p.strip() for p in re.split(r"[,，;；|\n]+", raw) if p.strip()]


def _safe_dec(val: Any, default: str) -> Decimal:
    txt = str(val or "").strip().rstrip("%").strip()
    if not txt:
        return Decimal(default)
    try:
        return Decimal(txt)
    except InvalidOperation:
        return Decimal(default)


def card_from_db_row(row: dict[str, Any]) -> ProductAttributeCard:
    """将 SQLite `product_cards` 行转换为 `ProductAttributeCard` 模型。"""
    campaigns = json.loads(str(row.get("campaigns_json") or "[]"))
    features = json.loads(str(row.get("core_features_json") or "[]"))
    exclusions = json.loads(str(row.get("exclusions_json") or "[]"))
    own_terms = json.loads(str(row.get("own_brand_terms_json") or "[]"))
    comp_terms = json.loads(str(row.get("competitor_terms_json") or "[]"))
    cur = str(row.get("currency") or "USD").strip().upper() or "USD"
    raw_price = str(row.get("selling_price") or "").strip()
    price = (
        parse_decimal_amount(raw_price, eu_number_format=(cur == "EUR")) if raw_price else None
    )
    asin = str(row.get("asin") or "").strip().upper()
    sku = str(row.get("sku") or "").strip()
    brand = str(row.get("brand") or "").strip()
    title = str(row.get("product_title") or "").strip()
    summary = (
        f"ASIN={asin} SKU={sku} 品牌={brand or '未配置'} 标题={title or sku} "
        f"核心卖点={','.join(features)} 不兼容排除={','.join(exclusions)} "
        f"目标ACOS={row.get('target_acos_pct') or '25.00'}%"
    )
    return ProductAttributeCard(
        asin=asin,
        sku=sku,
        msku=str(row.get("msku") or "").strip(),
        brand=brand,
        campaigns=[str(x).strip() for x in campaigns if str(x).strip()],
        selling_price=price,
        currency=cur,
        target_acos_pct=_safe_dec(row.get("target_acos_pct"), "25.00"),
        breakeven_acos_pct=_safe_dec(row.get("breakeven_acos_pct"), "38.00"),
        lifecycle_stage=_parse_lifecycle(str(row.get("lifecycle_stage") or "mature")),
        default_negative_level=_parse_negative_level(
            str(row.get("default_negative_level") or "auto")
        ),
        product_title=title,
        core_features=[str(x).strip() for x in features if str(x).strip()],
        exclusions=[str(x).strip() for x in exclusions if str(x).strip()],
        own_brand_terms=[str(x).strip() for x in own_terms if str(x).strip()],
        competitor_terms=[str(x).strip() for x in comp_terms if str(x).strip()],
        summary_context=summary,
    )


def card_to_db_dict(card: ProductAttributeCard) -> dict[str, Any]:
    """将 `ProductAttributeCard` 转为适合 SQLite 存储或接口返回的字典。"""
    return {
        "asin": card.asin.strip().upper(),
        "sku": card.sku,
        "msku": card.msku,
        "brand": card.brand,
        "campaigns": list(card.campaigns),
        "selling_price": str(card.selling_price) if card.selling_price is not None else "",
        "currency": card.currency,
        "target_acos_pct": str(card.target_acos_pct),
        "breakeven_acos_pct": str(card.breakeven_acos_pct),
        "lifecycle_stage": card.lifecycle_stage,
        "default_negative_level": card.default_negative_level,
        "product_title": card.product_title,
        "core_features": list(card.core_features),
        "exclusions": list(card.exclusions),
        "own_brand_terms": list(card.own_brand_terms),
        "competitor_terms": list(card.competitor_terms),
    }


def merge_product_cards(
    base_cards: list[ProductAttributeCard], db_rows: list[dict[str, Any]]
) -> list[ProductAttributeCard]:
    """合并默认属性卡与数据库在线维护属性卡（同 ASIN 以数据库为准）。"""
    merged: dict[str, ProductAttributeCard] = {
        c.asin.strip().upper(): c for c in base_cards if c.asin.strip()
    }
    for row in db_rows:
        card = card_from_db_row(row)
        if card.asin:
            merged[card.asin] = card
    return list(merged.values())


_COL_ALIASES: dict[str, str] = {
    "asin": "asin",
    "sku": "sku",
    "msku": "msku",
    "brand": "brand",
    "品牌": "brand",
    "campaigns": "campaigns",
    "关联广告活动": "campaigns",
    "广告活动": "campaigns",
    "selling_price": "selling_price",
    "price": "selling_price",
    "售价": "selling_price",
    "currency": "currency",
    "币种": "currency",
    "target_acos_pct": "target_acos_pct",
    "target_acos": "target_acos_pct",
    "目标acos": "target_acos_pct",
    "目标acos(%)": "target_acos_pct",
    "breakeven_acos_pct": "breakeven_acos_pct",
    "breakeven_acos": "breakeven_acos_pct",
    "盈亏平衡acos": "breakeven_acos_pct",
    "lifecycle_stage": "lifecycle_stage",
    "生命周期": "lifecycle_stage",
    "default_negative_level": "default_negative_level",
    "否定层级": "default_negative_level",
    "product_title": "product_title",
    "title": "product_title",
    "商品标题": "product_title",
    "core_features": "core_features",
    "核心卖点": "core_features",
    "exclusions": "exclusions",
    "不兼容排除项": "exclusions",
    "排除项": "exclusions",
    "own_brand_terms": "own_brand_terms",
    "自有品牌词": "own_brand_terms",
    "品牌词": "own_brand_terms",
    "competitor_terms": "competitor_terms",
    "竞品词": "competitor_terms",
}


def _decode_csv_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _rows_to_cards(dict_rows: list[dict[str, str]]) -> list[ProductAttributeCard]:
    cards: list[ProductAttributeCard] = []
    for raw_row in dict_rows:
        norm: dict[str, str] = {}
        for k, v in raw_row.items():
            canon = _COL_ALIASES.get(re.sub(r"\s+", "", str(k or "").strip().lower()))
            if not canon:
                canon = _COL_ALIASES.get(str(k or "").strip().lower(), "")
            if canon:
                norm[canon] = str(v or "").strip()
        asin = norm.get("asin", "").upper()
        if not asin:
            continue
        cur = (norm.get("currency") or "").upper() or _detect_line_currency(
            norm.get("selling_price", ""), "USD"
        )
        raw_p = norm.get("selling_price", "")
        price = parse_decimal_amount(raw_p, eu_number_format=(cur == "EUR")) if raw_p else None
        features = _split_list(norm.get("core_features"))
        exclusions = _split_list(norm.get("exclusions"))
        sku = norm.get("sku", "")
        brand = norm.get("brand", "")
        title = norm.get("product_title", "")
        target_acos = _safe_dec(norm.get("target_acos_pct"), "25.00")
        summary = (
            f"ASIN={asin} SKU={sku} 品牌={brand or '未配置'} 标题={title or sku} "
            f"核心卖点={','.join(features)} 不兼容排除={','.join(exclusions)} "
            f"目标ACOS={target_acos}%"
        )
        cards.append(
            ProductAttributeCard(
                asin=asin,
                sku=sku,
                msku=norm.get("msku", ""),
                brand=brand,
                campaigns=_split_list(norm.get("campaigns")),
                selling_price=price,
                currency=cur,
                target_acos_pct=target_acos,
                breakeven_acos_pct=_safe_dec(norm.get("breakeven_acos_pct"), "38.00"),
                lifecycle_stage=_parse_lifecycle(norm.get("lifecycle_stage", "mature")),
                default_negative_level=_parse_negative_level(
                    norm.get("default_negative_level", "auto")
                ),
                product_title=title,
                core_features=features,
                exclusions=exclusions,
                own_brand_terms=_split_list(norm.get("own_brand_terms")),
                competitor_terms=_split_list(norm.get("competitor_terms")),
                summary_context=summary,
            )
        )
    return cards


def parse_product_cards_file(
    content: bytes, filename: str = "product_cards.csv"
) -> list[ProductAttributeCard]:
    """解析上传的商品属性卡文件（支持 .csv / .xlsx / .md）。"""
    ext = Path(filename or "product_cards.csv").suffix.lower()
    if ext == ".md":
        cards = parse_product_cards_markdown(_decode_csv_text(content))
    elif ext == ".xlsx":
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active
        all_rows = list(ws.iter_rows(values_only=True)) if ws is not None else []
        wb.close()
        if len(all_rows) < 2:
            raise ValueError("Excel 文件缺少表头或数据行")
        headers = [str(c or "").strip() for c in all_rows[0]]
        dict_rows = [
            {
                headers[i]: str(row[i] if i < len(row) and row[i] is not None else "")
                for i in range(len(headers))
            }
            for row in all_rows[1:]
        ]
        cards = _rows_to_cards(dict_rows)
    else:
        reader = csv.DictReader(io.StringIO(_decode_csv_text(content)))
        cards = _rows_to_cards([dict(r) for r in reader])
    if not cards:
        raise ValueError("未解析到有效的 ASIN 商品属性卡，请检查表头是否包含 ASIN 列")
    return cards


def build_product_cards_template_csv() -> str:
    """生成商品属性卡批量导入标准 CSV 模板（UTF-8-SIG）。"""
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    headers = [
        "ASIN",
        "SKU",
        "品牌",
        "币种",
        "售价",
        "目标ACOS",
        "盈亏平衡ACOS",
        "生命周期",
        "否定层级",
        "关联广告活动",
        "自有品牌词",
        "核心卖点",
        "不兼容排除项",
        "商品标题",
    ]
    sample = [
        "B09DEMO123",
        "DEMO-SKU-01",
        "DemoBrand",
        "USD",
        "39.99",
        "25.00",
        "38.00",
        "mature",
        "auto",
        "CMP-US-SP-DEMO-AUTO|CMP-US-SP-DEMO-BROAD",
        "demobrand|demo brand",
        "无线蓝牙|降噪|Type-C快充",
        "3.5mm有线|iPad键盘",
        "DemoBrand Wireless ANC Earbuds",
    ]
    writer.writerow(headers)
    writer.writerow([escape_csv_formula(x) for x in sample])
    return buf.getvalue()
