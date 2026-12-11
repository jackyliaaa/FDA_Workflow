"""亚马逊 PPC 搜索词确定性计算、归因窗口剔除、动态 CPA/RPC 调价与 Bulk 草稿生成内核。"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from agents.ad_neg_keywords.models import (
    AggregatedSearchTerm,
    BulkDraftRow,
    CandidateBucket,
    DecisionType,
    InspectionThresholds,
    ProductAttributeCard,
    TermDecision,
)
from agents.ad_neg_keywords.product_cards import resolve_product_card
from shared.domain_rules.guards import (
    escape_csv_formula,
    is_asin_term,
    matches_token_phrase,
    normalize_term,
    utf8_byte_length,
)
from shared.domain_rules.marketplace import (
    attribution_cutoff_date,
    clamp_site_bid,
    get_marketplace_config,
    quantize_site_amount,
)
from shared.domain_rules.metrics import (
    calc_acos_pct,
    calc_cpc,
    calc_ctr_pct,
    calc_cvr_pct,
    calc_roas,
    calc_spend_share_pct,
)
from shared.excel_parsers.search_term_parser import ParsedSearchTermReport

_BACKTICK_RE = re.compile(r"`([^`]+)`")
_NON_EXACT_MATCH_TYPES = frozenset({"AUTO", "BROAD", "PHRASE", "PT", "-"})


@dataclass
class _TermAcc:
    site: str
    currency: str
    campaign_name: str
    customer_search_term: str
    asin: str = ""
    sku: str = ""
    display_spend: dict[str, Decimal] = field(default_factory=dict)
    display_order: list[str] = field(default_factory=list)
    asin_spend: dict[str, Decimal] = field(default_factory=dict)
    asin_to_sku: dict[str, str] = field(default_factory=dict)
    ad_group_names: set[str] = field(default_factory=set)
    ad_group_spend: dict[str, Decimal] = field(default_factory=dict)
    match_types: set[str] = field(default_factory=set)
    impressions: int = 0
    clicks: int = 0
    spend: Decimal = Decimal("0")
    sales_7d: Decimal = Decimal("0")
    orders_7d: int = 0
    unsettled_clicks: int = 0
    unsettled_spend: Decimal = Decimal("0")
    unsettled_orders_7d: int = 0


@dataclass(frozen=True, slots=True)
class AggregationResult:
    """确定性聚合产物，包含已归因/未归因行数审计与汇总。"""

    reference_date: date
    cutoff_date: date
    raw_row_count: int
    settled_row_count: int
    excluded_unsettled_row_count: int
    total_settled_spend: Decimal
    total_settled_sales: Decimal
    total_settled_orders: int
    overall_acos_pct: Decimal | None
    terms: list[AggregatedSearchTerm]
    is_summary_report: bool = False
    summary_unsettled_overlap: bool = False


def compute_rpc_bid_plan(
    *,
    site: str,
    clicks: int,
    sales_7d: Decimal,
    target_acos_pct: Decimal,
    current_bid: Decimal | None = None,
    cpc: Decimal | None = None,
) -> tuple[Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
    """纯 Decimal 确定性 RPC 竞价测算。

    返回 (rpc, formula_target_bid, suggested_bid_change_pct, proposed_bid)：
    - rpc = sales_7d / clicks
    - formula_target_bid = rpc * (target_acos_pct / 100)
    - 当已知 current_bid（或退而求其次已知 cpc）时，结合点击置信度阻尼系数
      confidence = min(1, clicks / 30) 计算降价幅度并硬限幅在 [-30%, -5%]。
    """
    if clicks <= 0 or sales_7d <= Decimal("0") or target_acos_pct <= Decimal("0"):
        return None, None, None, None
    raw_rpc = sales_7d / Decimal(clicks)
    rpc = quantize_site_amount(raw_rpc, site)
    raw_target_bid = raw_rpc * (target_acos_pct / Decimal("100"))
    formula_target_bid = quantize_site_amount(raw_target_bid, site)

    baseline = (
        current_bid
        if (current_bid is not None and current_bid > Decimal("0"))
        else (cpc if (cpc is not None and cpc > Decimal("0")) else None)
    )
    if baseline is None:
        return rpc, formula_target_bid, None, None

    confidence = min(Decimal("1"), Decimal(clicks) / Decimal("30"))
    raw_pct = ((raw_target_bid - baseline) / baseline) * Decimal("100")
    damped_pct = (raw_pct * confidence).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    clamped_pct = max(Decimal("-30.00"), min(Decimal("-5.00"), damped_pct))

    proposed_bid: Decimal | None = None
    if current_bid is not None and current_bid > Decimal("0"):
        proposed_bid = clamp_site_bid(
            current_bid * (Decimal("1") + clamped_pct / Decimal("100")), site
        )
    return rpc, formula_target_bid, clamped_pct, proposed_bid


def _pick_primary_display(acc: _TermAcc) -> str:
    if not acc.display_order:
        return acc.customer_search_term
    best_term = acc.display_order[0]
    best_spend = acc.display_spend.get(best_term, Decimal("-1"))
    for cand in acc.display_order[1:]:
        sp = acc.display_spend.get(cand, Decimal("0"))
        if sp > best_spend:
            best_term, best_spend = cand, sp
    return best_term


def _resolve_asins(acc: _TermAcc) -> tuple[str, str, list[str]]:
    if not acc.asin_spend:
        return acc.asin, acc.sku, ([acc.asin] if acc.asin else [])
    ordered = sorted(acc.asin_spend.items(), key=lambda kv: (-kv[1], kv[0]))
    primary_asin = ordered[0][0]
    primary_sku = acc.asin_to_sku.get(primary_asin) or acc.sku
    return primary_asin, primary_sku, [a for a, _ in ordered]


def aggregate_search_terms(
    report: ParsedSearchTermReport,
    reference_date: date | None = None,
    thresholds: InspectionThresholds | None = None,
) -> AggregationResult:
    """按站点时区剔除近 N 天未归因数据，并用 Decimal 精确聚合每个规范化搜索词。"""
    cfg = get_marketplace_config(report.site)
    th = thresholds or InspectionThresholds()
    ref_date = reference_date if reference_date is not None else report.max_date
    cutoff = attribution_cutoff_date(
        report.site, reference_date=ref_date, attribution_delay_days=th.attribution_delay_days
    )
    summary_unsettled_overlap = bool(report.is_summary_report and report.max_date > cutoff)

    acc_map: dict[tuple[str, str, str, str], _TermAcc] = {}
    settled_rows = unsettled_rows = 0
    for row in report.rows:
        norm_term = normalize_term(row.customer_search_term)
        row_store = row.store_id or report.store_id or "default"
        key = (row_store, row.site, row.campaign_name, norm_term)
        acc = acc_map.setdefault(
            key,
            _TermAcc(
                site=row.site,
                currency=row.currency or cfg.currency,
                campaign_name=row.campaign_name,
                customer_search_term=row.customer_search_term,
                asin=row.asin,
                sku=row.sku,
            ),
        )
        if row.customer_search_term not in acc.display_spend:
            acc.display_order.append(row.customer_search_term)
            acc.display_spend[row.customer_search_term] = Decimal("0")
        if row.ad_group_name:
            acc.ad_group_names.add(row.ad_group_name)
        if row.match_type:
            acc.match_types.add(row.match_type)

        # Summary 汇总表无法按单日拆分剔除：仅当整条汇总周期完全位于近 72h 内才视为未归因
        if report.is_summary_report:
            is_settled = row.report_start_date is None or row.report_start_date <= cutoff
        else:
            is_settled = row.report_date <= cutoff

        if is_settled:
            settled_rows += 1
            acc.impressions += row.impressions
            acc.clicks += row.clicks
            acc.spend += row.spend
            acc.sales_7d += row.sales_7d
            acc.orders_7d += row.orders_7d
            acc.display_spend[row.customer_search_term] += row.spend
            if row.ad_group_name:
                acc.ad_group_spend[row.ad_group_name] = (
                    acc.ad_group_spend.get(row.ad_group_name, Decimal("0")) + row.spend
                )
            if row.asin:
                acc.asin_spend[row.asin] = acc.asin_spend.get(row.asin, Decimal("0")) + row.spend
                if row.sku and row.asin not in acc.asin_to_sku:
                    acc.asin_to_sku[row.asin] = row.sku
        else:
            unsettled_rows += 1
            acc.unsettled_clicks += row.clicks
            acc.unsettled_spend += row.spend
            acc.unsettled_orders_7d += row.orders_7d
            if row.ad_group_name and row.ad_group_name not in acc.ad_group_spend:
                acc.ad_group_spend[row.ad_group_name] = Decimal("0")
            if row.asin and row.asin not in acc.asin_spend:
                acc.asin_spend[row.asin] = Decimal("0")
                if row.sku:
                    acc.asin_to_sku[row.asin] = row.sku
        acc.asin = acc.asin or row.asin
        acc.sku = acc.sku or row.sku

    total_spend = sum((a.spend for a in acc_map.values()), Decimal("0"))
    total_sales = sum((a.sales_7d for a in acc_map.values()), Decimal("0"))
    total_orders = sum(a.orders_7d for a in acc_map.values())
    terms: list[AggregatedSearchTerm] = []
    for (row_store, _, _, _), acc in acc_map.items():
        display_term = _pick_primary_display(acc)
        primary_asin, primary_sku, all_asins = _resolve_asins(acc)
        rpc_val = (
            quantize_site_amount(acc.sales_7d / Decimal(acc.clicks), acc.site)
            if (acc.clicks > 0 and acc.sales_7d > Decimal("0"))
            else None
        )
        terms.append(
            AggregatedSearchTerm(
                site=acc.site,
                store_id=row_store,
                currency=acc.currency,
                campaign_name=acc.campaign_name,
                asin=primary_asin,
                asins=all_asins,
                sku=primary_sku,
                ad_group_names=sorted(
                    acc.ad_group_names,
                    key=lambda ag: (-acc.ad_group_spend.get(ag, Decimal("0")), ag),
                ),
                match_types=sorted(acc.match_types),
                customer_search_term=display_term,
                is_asin_term=is_asin_term(display_term),
                term_utf8_bytes=utf8_byte_length(display_term),
                impressions=acc.impressions,
                clicks=acc.clicks,
                spend=acc.spend,
                sales_7d=acc.sales_7d,
                orders_7d=acc.orders_7d,
                ctr_pct=calc_ctr_pct(acc.clicks, acc.impressions),
                cpc=calc_cpc(acc.spend, acc.clicks, cfg.decimal_places),
                rpc=rpc_val,
                cvr_pct=calc_cvr_pct(acc.orders_7d, acc.clicks),
                acos_pct=calc_acos_pct(acc.spend, acc.sales_7d),
                roas=calc_roas(acc.sales_7d, acc.spend),
                spend_share_pct=calc_spend_share_pct(acc.spend, total_spend),
                unsettled_clicks=acc.unsettled_clicks,
                unsettled_spend=acc.unsettled_spend,
                unsettled_orders_7d=acc.unsettled_orders_7d,
                attribution_trap_warning=(
                    (
                        acc.orders_7d >= 3
                        and acc.unsettled_clicks > 0
                        and acc.unsettled_orders_7d == 0
                    )
                    or (report.is_summary_report and not acc.clicks and acc.unsettled_clicks > 0)
                ),
            )
        )
    terms.sort(key=lambda t: (t.spend, t.clicks), reverse=True)
    return AggregationResult(
        reference_date=ref_date,
        cutoff_date=cutoff,
        raw_row_count=report.total_rows,
        settled_row_count=settled_rows,
        excluded_unsettled_row_count=unsettled_rows,
        total_settled_spend=total_spend,
        total_settled_sales=total_sales,
        total_settled_orders=total_orders,
        overall_acos_pct=calc_acos_pct(total_spend, total_sales),
        terms=terms,
        is_summary_report=report.is_summary_report,
        summary_unsettled_overlap=summary_unsettled_overlap,
    )


def _matches_own_brand(term: str, card: ProductAttributeCard | None) -> bool:
    if card is None:
        return False
    brand_terms = [bt for bt in card.own_brand_terms if bt.strip()]
    if card.brand.strip() and card.brand.strip() != "ERP同步商品":
        brand_terms.append(card.brand.strip())
    return any(matches_token_phrase(term, bt) for bt in brand_terms)


def _resolve_card_price(card: ProductAttributeCard | None, currency: str) -> Decimal | None:
    if card is None:
        return None
    cur_u = currency.strip().upper()
    if cur_u in card.site_prices:
        return card.site_prices[cur_u]
    if card.selling_price is not None and card.currency.strip().upper() == cur_u:
        return card.selling_price
    return None


def _matches_universal_exclusion(term: str, card: ProductAttributeCard | None) -> bool:
    if card is None or not card.exclusions:
        return False
    for line in card.exclusions:
        for tok in _BACKTICK_RE.findall(line):
            if tok.strip() and matches_token_phrase(term, tok):
                return True
    return False


def prefilter_and_bucket(
    terms: list[AggregatedSearchTerm],
    campaign_card_map: dict[str, ProductAttributeCard],
    thresholds: InspectionThresholds | None = None,
    asin_card_map: dict[str, ProductAttributeCard] | None = None,
    whitelisted_terms: set[str] | None = None,
    whitelisted_entries: set[tuple[str, str]] | None = None,
    *,
    summary_unsettled_overlap: bool = False,
) -> list[AggregatedSearchTerm]:
    """对全量聚合词执行确定性预过滤分桶（大表防爆 Token，绝不整表直塞 LLM）。"""
    th = thresholds or InspectionThresholds()
    eff_min_clicks = max(th.min_clicks, 15) if summary_unsettled_overlap else th.min_clicks
    wl, wl_entries = whitelisted_terms or set(), whitelisted_entries or set()

    # 跨活动精准词查重索引：按 (store_id, site, resolved_asin, norm_term) 记录已有 EXACT 活动
    exact_campaigns: dict[tuple[str, str, str, str], str] = {}
    for t in terms:
        if "EXACT" in {m.upper() for m in t.match_types}:
            c = resolve_product_card(t.campaign_name, t.asin, campaign_card_map, asin_card_map)
            resolved_asin = (c.asin if c and c.asin else t.asin).upper()
            exact_campaigns.setdefault(
                (t.store_id, t.site.upper(), resolved_asin, normalize_term(t.customer_search_term)),
                t.campaign_name,
            )

    bucketed: list[AggregatedSearchTerm] = []
    for term in terms:
        card = resolve_product_card(term.campaign_name, term.asin, campaign_card_map, asin_card_map)
        target_acos = card.target_acos_pct if card is not None else th.default_target_acos_pct
        norm = normalize_term(term.customer_search_term)
        is_own_brand = _matches_own_brand(term.customer_search_term, card)
        resolved_asin = (card.asin if card and card.asin else term.asin).upper()

        rpc_val, formula_bid, _, _ = compute_rpc_bid_plan(
            site=term.site,
            clicks=term.clicks,
            sales_7d=term.sales_7d,
            target_acos_pct=target_acos,
        )
        price = _resolve_card_price(card, term.currency)
        target_cpa = (
            (price * target_acos / Decimal("100"))
            if (price is not None and price > Decimal("0") and target_acos > Decimal("0"))
            else None
        )
        existing_exact = exact_campaigns.get(
            (term.store_id, term.site.upper(), resolved_asin, norm), ""
        )

        if (
            norm in wl
            or ("", norm) in wl_entries
            or ("*", norm) in wl_entries
            or (term.campaign_name, norm) in wl_entries
        ):
            bucket = CandidateBucket.WHITELIST_PROTECTED
        elif is_own_brand:
            # 自有品牌词硬护栏：无论 orders_7d 是否为 0，绝不进入 ZERO_ORDER_CANDIDATE
            if (
                term.clicks >= eff_min_clicks
                and term.orders_7d > 0
                and term.acos_pct is not None
                and term.acos_pct >= (target_acos * th.bid_down_warning_ratio)
            ):
                bucket = CandidateBucket.HIGH_ACOS_CANDIDATE
            else:
                bucket = CandidateBucket.BRAND_PROTECTED
        elif term.orders_7d == 0:
            if target_cpa is not None and th.spend_stop_multiplier > Decimal("0"):
                cpa_floor = target_cpa * th.spend_stop_multiplier
                high_cpc_floor = target_cpa * max(th.spend_stop_multiplier, Decimal("1.5"))
                fast_clicks = max(3, eff_min_clicks // 2)
                if term.clicks >= eff_min_clicks and term.spend >= cpa_floor:
                    bucket = CandidateBucket.ZERO_ORDER_CANDIDATE
                elif term.clicks >= fast_clicks and term.spend >= high_cpc_floor:
                    bucket = CandidateBucket.ZERO_ORDER_CANDIDATE
                else:
                    bucket = CandidateBucket.INSUFFICIENT_DATA
            elif term.clicks < eff_min_clicks:
                bucket = CandidateBucket.INSUFFICIENT_DATA
            else:
                bucket = CandidateBucket.ZERO_ORDER_CANDIDATE
        elif term.clicks < eff_min_clicks:
            bucket = CandidateBucket.INSUFFICIENT_DATA
        elif term.acos_pct is not None and term.acos_pct >= (
            target_acos * th.bid_down_warning_ratio
        ):
            bucket = CandidateBucket.HIGH_ACOS_CANDIDATE
        elif (
            term.orders_7d >= th.min_harvest_orders
            and term.acos_pct is not None
            and term.acos_pct <= th.harvest_max_acos_pct
            and not (
                "EXACT" in {m.upper() for m in term.match_types}
                or (
                    "AUTO" not in {m.upper() for m in term.match_types}
                    and term.attribution_trap_warning
                )
            )
        ):
            if existing_exact and existing_exact != term.campaign_name:
                bucket = CandidateBucket.HEALTHY_HOLD
            else:
                bucket = CandidateBucket.HARVEST_CANDIDATE
        else:
            bucket = CandidateBucket.HEALTHY_HOLD

        bucketed.append(
            term.model_copy(
                update={
                    "bucket": bucket,
                    "is_own_brand": is_own_brand,
                    "rpc": rpc_val if rpc_val is not None else term.rpc,
                    "formula_target_bid": formula_bid,
                    "existing_exact_campaign": existing_exact
                    if (existing_exact and existing_exact != term.campaign_name)
                    else "",
                }
            )
        )
    return bucketed


def build_bulk_draft_rows(
    decisions: list[TermDecision],
    term_map: dict[Any, AggregatedSearchTerm],
    *,
    campaign_card_map: dict[str, ProductAttributeCard] | None = None,
    asin_card_map: dict[str, ProductAttributeCard] | None = None,
    include_isolation: bool = False,
) -> list[BulkDraftRow]:
    """根据最终决策生成亚马逊 Bulk 操作草稿表（支持 ASIN 商品定投否定、双层级否定与流量隔离）。"""
    drafts: list[BulkDraftRow] = []
    c_map = campaign_card_map or {}
    a_map = asin_card_map or {}

    for dec in decisions:
        norm_kw = normalize_term(dec.customer_search_term)
        agg = (
            term_map.get((dec.store_id, dec.site, dec.campaign_name, norm_kw))
            or term_map.get((dec.store_id, dec.site, dec.campaign_name, dec.customer_search_term))
            or term_map.get((dec.site, dec.campaign_name, norm_kw))
            or term_map.get((dec.site, dec.campaign_name, dec.customer_search_term))
        )
        agg_ad_groups = list(agg.ad_group_names) if (agg and agg.ad_group_names) else []
        if dec.ad_group_name and dec.ad_group_name not in agg_ad_groups:
            agg_ad_groups.insert(0, dec.ad_group_name)
        ad_group = dec.ad_group_name or (agg_ad_groups[0] if agg_ad_groups else "")
        match_types = dec.match_types or (agg.match_types if agg else [])
        card = resolve_product_card(dec.campaign_name, dec.asin, c_map, a_map)

        if dec.decision in {DecisionType.EXACT_NEGATIVE, DecisionType.PHRASE_NEGATIVE}:
            # 确定否定层级：同活动跨多个广告组且未强制组级时自动升级为活动级否定，杜绝漏否出血组
            if dec.negative_level in {"ad_group", "campaign"}:
                neg_level = dec.negative_level
            elif not ad_group:
                neg_level = "campaign"
            elif card is not None and card.default_negative_level == "campaign":
                neg_level = "campaign"
            elif card is not None and card.default_negative_level == "ad_group":
                neg_level = "ad_group"
            elif _matches_universal_exclusion(dec.customer_search_term, card):
                neg_level = "campaign"
            elif len(agg_ad_groups) > 1:
                neg_level = "campaign"
            else:
                neg_level = "ad_group"

            target_ags = (
                [""]
                if neg_level == "campaign"
                else (
                    [dec.ad_group_name]
                    if (dec.negative_level == "ad_group" and dec.ad_group_name)
                    else (agg_ad_groups or [ad_group])
                )
            )
            if dec.is_asin_term:
                asin_expr = f'asin="{dec.customer_search_term.strip().upper()}"'
                entity = (
                    "Negative Product Targeting"
                    if neg_level == "ad_group"
                    else "Campaign Negative Product Targeting"
                )
                for ag_name in target_ags:
                    drafts.append(
                        BulkDraftRow(
                            entity=entity,
                            campaign_name=dec.campaign_name,
                            ad_group_name=ag_name,
                            keyword_or_asin_text=asin_expr,
                            product_targeting_expression=asin_expr,
                            match_type="Negative Product Targeting",
                            reason=dec.reason,
                            orders_7d=dec.orders_7d,
                            spend_share_pct=str(dec.spend_share_pct),
                            inventory_warning=dec.inventory_warning,
                        )
                    )
            else:
                mt = (
                    "Negative Exact"
                    if dec.decision == DecisionType.EXACT_NEGATIVE
                    else "Negative Phrase"
                )
                entity = (
                    "Negative Keyword" if neg_level == "ad_group" else "Campaign Negative Keyword"
                )
                for ag_name in target_ags:
                    drafts.append(
                        BulkDraftRow(
                            entity=entity,
                            campaign_name=dec.campaign_name,
                            ad_group_name=ag_name,
                            keyword_or_asin_text=dec.customer_search_term,
                            match_type=mt,
                            reason=dec.reason,
                            orders_7d=dec.orders_7d,
                            spend_share_pct=str(dec.spend_share_pct),
                            inventory_warning=dec.inventory_warning,
                        )
                    )
        elif dec.decision == DecisionType.HARVEST_KEYWORD:
            asin_expr = (
                f'asin="{dec.customer_search_term.strip().upper()}"' if dec.is_asin_term else ""
            )
            bid_str = str(dec.proposed_bid or dec.formula_target_bid or dec.cpc or "")
            drafts.append(
                BulkDraftRow(
                    entity="Product Targeting" if dec.is_asin_term else "Keyword",
                    campaign_name=f"{dec.campaign_name}-EXACT-HARVEST",
                    ad_group_name=ad_group or "AG-HARVEST",
                    keyword_or_asin_text=dec.customer_search_term,
                    product_targeting_expression=asin_expr,
                    match_type="ASIN Exact" if dec.is_asin_term else "Exact",
                    bid=bid_str,
                    reason=dec.reason,
                    orders_7d=dec.orders_7d,
                    spend_share_pct=str(dec.spend_share_pct),
                    inventory_warning=dec.inventory_warning,
                )
            )
            if include_isolation and ({m.upper() for m in match_types} & _NON_EXACT_MATCH_TYPES):
                iso_ags = agg_ad_groups if agg_ad_groups else [""]
                if dec.is_asin_term:
                    for iso_ag in iso_ags:
                        iso_entity = (
                            "Negative Product Targeting"
                            if iso_ag
                            else "Campaign Negative Product Targeting"
                        )
                        drafts.append(
                            BulkDraftRow(
                                entity=iso_entity,
                                campaign_name=dec.campaign_name,
                                ad_group_name=iso_ag,
                                keyword_or_asin_text=asin_expr,
                                product_targeting_expression=asin_expr,
                                match_type="Negative Product Targeting",
                                bid_change_note="拓词后原组精准隔离",
                                reason=f"已拓至独立ASIN定投组，原组隔离防内部抢量（{dec.reason}）",
                                orders_7d=0,
                                spend_share_pct="0.00",
                            )
                        )
                else:
                    for iso_ag in iso_ags:
                        iso_entity = "Negative Keyword" if iso_ag else "Campaign Negative Keyword"
                        drafts.append(
                            BulkDraftRow(
                                entity=iso_entity,
                                campaign_name=dec.campaign_name,
                                ad_group_name=iso_ag,
                                keyword_or_asin_text=dec.customer_search_term,
                                match_type="Negative Exact",
                                bid_change_note="拓词后原组精准隔离",
                                reason=f"已拓至独立精准组，原组精准否定隔离防自相竞争（{dec.reason}）",
                                orders_7d=0,
                                spend_share_pct="0.00",
                            )
                        )
        elif dec.decision == DecisionType.BID_DOWN_WATCH:
            raw_pct = dec.suggested_bid_change_pct
            pct = (
                raw_pct
                if (raw_pct is not None and Decimal("-50") <= raw_pct <= Decimal("-1"))
                else Decimal("-15")
            )
            bid_str = str(dec.proposed_bid or dec.formula_target_bid or "")
            drafts.append(
                BulkDraftRow(
                    entity="Keyword / Targeting Bid Review",
                    operation="Update (Draft)",
                    campaign_name=dec.campaign_name,
                    ad_group_name=ad_group,
                    keyword_or_asin_text=dec.customer_search_term,
                    match_type=",".join(match_types),
                    bid=bid_str,
                    bid_change_note=f"建议降价 {pct}%（CPC={dec.cpc}, ACOS={dec.acos_pct}%）",
                    reason=dec.reason,
                    orders_7d=dec.orders_7d,
                    spend_share_pct=str(dec.spend_share_pct),
                    bid_change_pct=str(pct),
                    inventory_warning=dec.inventory_warning,
                )
            )
    return drafts


def filter_amazon_bulk_v2_rows(drafts: list[BulkDraftRow]) -> list[BulkDraftRow]:
    """过滤掉非亚马逊官方 Bulk v2 可导入实体（如人工降价复核行 Keyword / Targeting Bid Review）。"""
    return [r for r in drafts if r.entity != "Keyword / Targeting Bid Review"]


def export_bulk_draft_csv(
    drafts: list[BulkDraftRow],
    csv_format: Literal["audit_draft", "amazon_bulk_v2"] = "audit_draft",
) -> str:
    """将 Bulk 草稿行序列化为带 UTF-8-SIG BOM 的 CSV 文本（含公式注入防转义）。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    if csv_format == "amazon_bulk_v2":
        v2_rows = filter_amazon_bulk_v2_rows(drafts)
        w.writerow(
            [
                "Product",
                "Entity",
                "Operation",
                "Campaign ID",
                "Ad Group ID",
                "Campaign Name",
                "Ad Group Name",
                "State",
                "Keyword Text",
                "Product Targeting Expression",
                "Match Type",
                "Bid",
            ]
        )
        for r in v2_rows:
            is_pt = "Product Targeting" in r.entity
            pt_expr = r.product_targeting_expression or (
                r.keyword_or_asin_text
                if r.keyword_or_asin_text.lower().startswith("asin=")
                else (f'asin="{r.keyword_or_asin_text.strip().upper()}"' if is_pt else "")
            )
            kw_text = "" if is_pt else r.keyword_or_asin_text
            mt_val = "" if is_pt else r.match_type
            w.writerow(
                [
                    escape_csv_formula(r.product),
                    escape_csv_formula(r.entity),
                    escape_csv_formula(
                        "Update" if r.operation.startswith("Update") else r.operation
                    ),
                    escape_csv_formula(r.campaign_id),
                    escape_csv_formula(r.ad_group_id),
                    escape_csv_formula(r.campaign_name),
                    escape_csv_formula(r.ad_group_name),
                    escape_csv_formula(r.state or "enabled"),
                    escape_csv_formula(kw_text),
                    escape_csv_formula(pt_expr),
                    escape_csv_formula(mt_val),
                    escape_csv_formula(r.bid),
                ]
            )
        return "\ufeff" + buf.getvalue()

    w.writerow(
        [
            "Product",
            "Entity",
            "Operation",
            "Campaign Name",
            "Ad Group Name",
            "Keyword or ASIN",
            "Match Type",
            "Bid Change Note",
            "Reason",
        ]
    )
    for r in drafts:
        w.writerow(
            [
                escape_csv_formula(r.product),
                escape_csv_formula(r.entity),
                escape_csv_formula(r.operation),
                escape_csv_formula(r.campaign_name),
                escape_csv_formula(r.ad_group_name),
                escape_csv_formula(r.keyword_or_asin_text),
                escape_csv_formula(r.match_type),
                escape_csv_formula(r.bid_change_note),
                escape_csv_formula(r.reason),
            ]
        )
    return "\ufeff" + buf.getvalue()
