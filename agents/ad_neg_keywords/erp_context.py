"""广告 × FBA库存 × SKU利润跨模块业务上下文加载器。"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from agents.ad_neg_keywords.models import ProductAttributeCard
from shared.domain_rules.guards import normalize_term
from shared.erp_clients.lingxing_client import LingxingAdsClient


@dataclass(frozen=True, slots=True)
class InventoryGuard:
    asin: str
    sku: str
    warehouse_country: str
    available_qty: int
    in_transit_qty: int
    safety_stock: int
    is_below_safety_stock: bool
    warning_text: str = ""


@dataclass(frozen=True, slots=True)
class TargetBidInfo:
    target_id: str
    campaign_name: str
    expression: str
    match_type: str
    current_bid: Decimal
    state: str


@dataclass
class ErpBusinessContext:
    cards: list[ProductAttributeCard] = field(default_factory=list)
    inventory_by_asin: dict[str, InventoryGuard] = field(default_factory=dict)
    target_by_key: dict[tuple[str, str], TargetBidInfo] = field(default_factory=dict)
    inventory_alerts: list[dict[str, Any]] = field(default_factory=list)
    erp_profit_margins_by_site: dict[str, Decimal] = field(default_factory=dict)
    degraded_warnings: list[str] = field(default_factory=list)


def load_erp_business_context(
    client: LingxingAdsClient, base_cards: list[ProductAttributeCard]
) -> ErpBusinessContext:
    """从合规 ERP 拉取商品、FBA 库存、利润与投放目标，动态补强静态属性卡。"""
    cards = [c.model_copy(deep=True) for c in base_cards]
    existing_asins = {c.asin.upper() for c in cards}

    client.clear_aux_errors()
    products, fba_rows = client.fetch_products(), client.fetch_fba_inventory()
    profit_data, target_rows = client.fetch_profit_report(), client.fetch_ad_targets()

    margins = {
        str(st.get("site") or "").upper(): Decimal(str(st["net_margin_pct"]))
        for st in (profit_data.get("by_store") or [])
        if st.get("site") and st.get("net_margin_pct") is not None
    }

    for prod in products:
        asin = str(prod.get("asin") or "").upper()
        if not asin or asin in existing_asins:
            continue
        existing_asins.add(asin)
        title_cn, title_en = str(prod.get("title_cn") or ""), str(prod.get("title_en") or "")
        cards.append(
            ProductAttributeCard(
                asin=asin,
                sku=str(prod.get("sku") or ""),
                msku=str(prod.get("msku") or ""),
                brand="ERP同步商品",
                product_title=title_cn or title_en,
                core_features=[f"类目: {prod.get('category', '')}", title_en],
                summary_context=f"ASIN: {asin} | 品名: {title_cn or title_en}",
            )
        )

    inv_map: dict[str, InventoryGuard] = {}
    alerts: list[dict[str, Any]] = []
    for row in fba_rows:
        asin = str(row.get("asin") or "").upper()
        if not asin:
            continue
        avail, transit, safety = (
            int(row.get("available_qty") or 0),
            int(row.get("in_transit_qty") or 0),
            int(row.get("safety_stock") or 0),
        )
        below = bool(row.get("is_below_safety_stock")) or (safety > 0 and avail < safety)
        warn = (
            f"FBA仅剩{avail}件(安全线{safety}件)，库存告急暂缓放量"
            if (below or avail <= 20)
            else ""
        )
        if warn:
            alerts.append(
                {
                    "asin": asin,
                    "sku": str(row.get("sku") or ""),
                    "warehouse_country": str(row.get("warehouse_country") or ""),
                    "available_qty": avail,
                    "in_transit_qty": transit,
                    "safety_stock": safety,
                    "warning": warn,
                }
            )
        inv_map[asin] = InventoryGuard(
            asin=asin,
            sku=str(row.get("sku") or ""),
            warehouse_country=str(row.get("warehouse_country") or ""),
            available_qty=avail,
            in_transit_qty=transit,
            safety_stock=safety,
            is_below_safety_stock=below,
            warning_text=warn,
        )

    target_map = {
        (
            str(t.get("campaign_name") or "").strip(),
            normalize_term(str(t.get("expression") or "")),
        ): TargetBidInfo(
            target_id=str(t.get("target_id") or "").strip(),
            campaign_name=str(t.get("campaign_name") or "").strip(),
            expression=normalize_term(str(t.get("expression") or "")),
            match_type=str(t.get("match_type") or ""),
            current_bid=Decimal(str(t.get("bid") or "0")),
            state=str(t.get("state") or "ENABLED"),
        )
        for t in target_rows
        if str(t.get("campaign_name") or "").strip()
        and normalize_term(str(t.get("expression") or ""))
        and str(t.get("target_id") or "").strip()
    }
    return ErpBusinessContext(
        cards=cards,
        inventory_by_asin=inv_map,
        target_by_key=target_map,
        inventory_alerts=alerts,
        erp_profit_margins_by_site=margins,
        degraded_warnings=list(client.last_aux_errors),
    )
