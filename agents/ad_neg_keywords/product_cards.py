"""商品核心属性卡加载与解析器：将 Markdown 属性卡解析为结构化 ProductAttributeCard。"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

from agents.ad_neg_keywords.models import ProductAttributeCard

DEFAULT_CARDS_PATH = (
    Path(__file__).resolve().parent / "evals" / "samples" / "04_Product_Attribute_Cards.md"
)
_ASIN_HEADER_RE = re.compile(r"^##\s+\d+\.\s+ASIN\s+`([A-Z0-9]+)`", re.IGNORECASE)
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_TARGET_ACOS_RE = re.compile(r"目标\s*ACOS\s*`?(\d+(?:\.\d+)?)%`?")
_BREAKEVEN_ACOS_RE = re.compile(r"盈亏平衡\s*ACOS\s*`?(\d+(?:\.\d+)?)%`?")
_PRICE_RE = re.compile(r"售价\s*`?[$€￥¥]?\s*([0-9][0-9,\.]*)`?")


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
        target_acos, breakeven_acos, price, currency = (
            Decimal("25.00"),
            Decimal("38.00"),
            None,
            "USD",
        )

        for raw in lines:
            st = raw.strip()
            if st.startswith("- **SKU / MSKU**："):
                toks = _BACKTICK_RE.findall(st)
                sku, msku = (toks[0] if toks else ""), (toks[1] if len(toks) > 1 else "")
            elif st.startswith("- **所属脱敏品牌**："):
                brand = (_BACKTICK_RE.findall(st) or [""])[0]
            elif st.startswith("- **核心品名**："):
                title = st.split("：", 1)[1].strip()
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
                campaigns.extend(
                    t for t in _BACKTICK_RE.findall(st) if t.upper().startswith("CMP-")
                )
                currency = (
                    "EUR"
                    if ("(EUR)" in st or "（EUR）" in st)
                    else ("JPY" if ("(JPY)" in st or "（JPY）" in st) else currency)
                )
                if tm := _TARGET_ACOS_RE.search(st):
                    target_acos = Decimal(tm.group(1))
                if bm := _BREAKEVEN_ACOS_RE.search(st):
                    breakeven_acos = Decimal(bm.group(1))
                if (pm := _PRICE_RE.search(st)) and price is None:
                    price = Decimal(pm.group(1).replace(",", ""))
            elif mode == "features" and st.startswith("- "):
                features.append(st.lstrip("- ").strip())
            elif mode == "exclusions" and re.match(r"^\d+\.", st):
                exclusions.append(st)

        summary = "\n".join(
            [
                f"ASIN: {asin} | SKU: {sku} | 品牌: {brand} | 品名: {title}",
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
                target_acos_pct=target_acos,
                breakeven_acos_pct=breakeven_acos,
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
