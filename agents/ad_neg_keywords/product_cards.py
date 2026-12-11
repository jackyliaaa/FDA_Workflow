"""商品核心属性卡加载与解析器：将 Markdown 属性卡解析为结构化 ProductAttributeCard。"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from typing import Literal

from agents.ad_neg_keywords.models import ProductAttributeCard
from shared.excel_parsers.search_term_parser import parse_decimal_amount

DEFAULT_CARDS_PATH = (
    Path(__file__).resolve().parent / "evals" / "samples" / "04_Product_Attribute_Cards.md"
)
_ASIN_HEADER_RE = re.compile(r"^##\s+\d+\.\s+ASIN\s+`([A-Z0-9]+)`", re.IGNORECASE)
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_TARGET_ACOS_RE = re.compile(r"目标\s*ACOS\s*`?(\d+(?:\.\d+)?)%`?")
_BREAKEVEN_ACOS_RE = re.compile(r"盈亏平衡\s*ACOS\s*`?(\d+(?:\.\d+)?)%`?")
_PRICE_RE = re.compile(r"售价\s*`?([$€￥¥]?\s*[0-9][0-9,\.]*\s*[$€￥¥]?)`?")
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
            if st.startswith("- **SKU / MSKU**："):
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
            elif mode == "features" and st.startswith("- "):
                features.append(st.lstrip("- ").strip())
            elif mode == "exclusions" and re.match(r"^\d+\.", st):
                exclusions.append(st)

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
