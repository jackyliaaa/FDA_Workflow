"""亚马逊 PPC 搜索词确定性计算、归因窗口剔除、预过滤分桶与 Bulk 草稿生成内核。"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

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
from shared.domain_rules.guards import is_asin_term, normalize_term, utf8_byte_length
from shared.domain_rules.marketplace import attribution_cutoff_date, get_marketplace_config
from shared.domain_rules.metrics import (
    calc_acos_pct,
    calc_cpc,
    calc_ctr_pct,
    calc_cvr_pct,
    calc_roas,
    calc_spend_share_pct,
)
from shared.excel_parsers.search_term_parser import ParsedSearchTermReport


@dataclass
class _TermAcc:
    site: str
    currency: str
    campaign_name: str
    customer_search_term: str
    asin: str = ""
    sku: str = ""
    ad_group_names: set[str] = field(default_factory=set)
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


def aggregate_search_terms(
    report: ParsedSearchTermReport,
    reference_date: date | None = None,
    thresholds: InspectionThresholds | None = None,
) -> AggregationResult:
    """按站点时区剔除近 N 天未归因数据，并用 Decimal 精确聚合每个搜索词。"""
    cfg = get_marketplace_config(report.site)
    th = thresholds or InspectionThresholds()
    ref_date = reference_date if reference_date is not None else report.max_date
    cutoff = attribution_cutoff_date(
        report.site, reference_date=ref_date, attribution_delay_days=th.attribution_delay_days
    )

    acc_map: dict[tuple[str, str, str, str], _TermAcc] = {}
    settled_rows = unsettled_rows = 0
    for row in report.rows:
        key = (
            row.store_id or report.store_id or "default",
            row.site,
            row.campaign_name,
            row.customer_search_term,
        )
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
        acc.asin = acc.asin or row.asin
        acc.sku = acc.sku or row.sku
        if row.ad_group_name:
            acc.ad_group_names.add(row.ad_group_name)
        if row.match_type:
            acc.match_types.add(row.match_type)
        if row.report_date <= cutoff:
            settled_rows += 1
            acc.impressions += row.impressions
            acc.clicks += row.clicks
            acc.spend += row.spend
            acc.sales_7d += row.sales_7d
            acc.orders_7d += row.orders_7d
        else:
            unsettled_rows += 1
            acc.unsettled_clicks += row.clicks
            acc.unsettled_spend += row.spend
            acc.unsettled_orders_7d += row.orders_7d

    total_spend = sum((a.spend for a in acc_map.values()), Decimal("0"))
    total_sales = sum((a.sales_7d for a in acc_map.values()), Decimal("0"))
    total_orders = sum(a.orders_7d for a in acc_map.values())
    terms = [
        AggregatedSearchTerm(
            site=acc.site,
            store_id=row_store,
            currency=acc.currency,
            campaign_name=acc.campaign_name,
            asin=acc.asin,
            sku=acc.sku,
            ad_group_names=sorted(acc.ad_group_names),
            match_types=sorted(acc.match_types),
            customer_search_term=acc.customer_search_term,
            is_asin_term=is_asin_term(acc.customer_search_term),
            term_utf8_bytes=utf8_byte_length(acc.customer_search_term),
            impressions=acc.impressions,
            clicks=acc.clicks,
            spend=acc.spend,
            sales_7d=acc.sales_7d,
            orders_7d=acc.orders_7d,
            ctr_pct=calc_ctr_pct(acc.clicks, acc.impressions),
            cpc=calc_cpc(acc.spend, acc.clicks, cfg.decimal_places),
            cvr_pct=calc_cvr_pct(acc.orders_7d, acc.clicks),
            acos_pct=calc_acos_pct(acc.spend, acc.sales_7d),
            roas=calc_roas(acc.sales_7d, acc.spend),
            spend_share_pct=calc_spend_share_pct(acc.spend, total_spend),
            unsettled_clicks=acc.unsettled_clicks,
            unsettled_spend=acc.unsettled_spend,
            unsettled_orders_7d=acc.unsettled_orders_7d,
            attribution_trap_warning=(
                acc.orders_7d >= 3 and acc.unsettled_clicks > 0 and acc.unsettled_orders_7d == 0
            ),
        )
        for (row_store, _, _, _), acc in acc_map.items()
    ]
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
    )


def _matches_own_brand(term: str, card: ProductAttributeCard | None) -> bool:
    if card is None:
        return False
    norm = normalize_term(term)
    return any(
        (b := normalize_term(bt)) and (norm == b or b in norm) for bt in card.own_brand_terms
    )


def prefilter_and_bucket(
    terms: list[AggregatedSearchTerm],
    campaign_card_map: dict[str, ProductAttributeCard],
    thresholds: InspectionThresholds | None = None,
    asin_card_map: dict[str, ProductAttributeCard] | None = None,
    whitelisted_terms: set[str] | None = None,
    whitelisted_entries: set[tuple[str, str]] | None = None,
) -> list[AggregatedSearchTerm]:
    """对全量聚合词执行确定性预过滤分桶（大表防爆 Token，绝不整表直塞 LLM）。"""
    th = thresholds or InspectionThresholds()
    wl, wl_entries = whitelisted_terms or set(), whitelisted_entries or set()
    bucketed: list[AggregatedSearchTerm] = []

    for term in terms:
        card = resolve_product_card(term.campaign_name, term.asin, campaign_card_map, asin_card_map)
        target_acos = card.target_acos_pct if card is not None else th.default_target_acos_pct
        norm = normalize_term(term.customer_search_term)
        if (
            norm in wl
            or ("", norm) in wl_entries
            or ("*", norm) in wl_entries
            or (term.campaign_name, norm) in wl_entries
        ):
            bucket = CandidateBucket.WHITELIST_PROTECTED
        elif term.clicks < th.min_clicks:
            bucket = CandidateBucket.INSUFFICIENT_DATA
        elif _matches_own_brand(term.customer_search_term, card) and (
            term.orders_7d > 0 and (term.acos_pct is None or term.acos_pct <= target_acos)
        ):
            bucket = CandidateBucket.BRAND_PROTECTED
        elif term.orders_7d == 0:
            bucket = CandidateBucket.ZERO_ORDER_CANDIDATE
        elif term.acos_pct is not None and term.acos_pct >= (
            target_acos * th.bid_down_warning_ratio
        ):
            bucket = CandidateBucket.HIGH_ACOS_CANDIDATE
        elif (
            term.orders_7d >= th.min_harvest_orders
            and term.acos_pct is not None
            and term.acos_pct <= th.harvest_max_acos_pct
            and not (
                "EXACT" in term.match_types
                or ("AUTO" not in term.match_types and term.attribution_trap_warning)
            )
        ):
            bucket = CandidateBucket.HARVEST_CANDIDATE
        else:
            bucket = CandidateBucket.HEALTHY_HOLD
        bucketed.append(term.model_copy(update={"bucket": bucket}))
    return bucketed


def build_bulk_draft_rows(
    decisions: list[TermDecision], term_map: dict[Any, AggregatedSearchTerm]
) -> list[BulkDraftRow]:
    """根据最终决策生成亚马逊 Bulk 操作草稿表（仅生成草稿，人工审核后导入）。"""
    drafts: list[BulkDraftRow] = []
    for dec in decisions:
        agg = term_map.get(
            (dec.store_id, dec.site, dec.campaign_name, dec.customer_search_term)
        ) or term_map.get((dec.site, dec.campaign_name, dec.customer_search_term))
        ad_group = agg.ad_group_names[0] if agg and agg.ad_group_names else ""
        if dec.decision in {DecisionType.EXACT_NEGATIVE, DecisionType.PHRASE_NEGATIVE}:
            mt = (
                "Negative Exact"
                if dec.decision == DecisionType.EXACT_NEGATIVE
                else "Negative Phrase"
            )
            drafts.append(
                BulkDraftRow(
                    entity="Campaign Negative Keyword",
                    campaign_name=dec.campaign_name,
                    keyword_or_asin_text=dec.customer_search_term,
                    match_type=mt,
                    reason=dec.reason,
                )
            )
        elif dec.decision == DecisionType.HARVEST_KEYWORD:
            drafts.append(
                BulkDraftRow(
                    entity="Product Targeting" if dec.is_asin_term else "Keyword",
                    campaign_name=f"{dec.campaign_name}-EXACT-HARVEST",
                    ad_group_name=ad_group or "AG-HARVEST",
                    keyword_or_asin_text=dec.customer_search_term,
                    match_type="ASIN Exact" if dec.is_asin_term else "Exact",
                    reason=dec.reason,
                )
            )
        elif dec.decision == DecisionType.BID_DOWN_WATCH:
            raw_pct = dec.suggested_bid_change_pct
            pct = (
                raw_pct
                if (raw_pct is not None and Decimal("-50") <= raw_pct <= Decimal("-1"))
                else Decimal("-15")
            )
            drafts.append(
                BulkDraftRow(
                    entity="Keyword / Targeting Bid Review",
                    operation="Update (Draft)",
                    campaign_name=dec.campaign_name,
                    ad_group_name=ad_group,
                    keyword_or_asin_text=dec.customer_search_term,
                    match_type=",".join(agg.match_types) if agg else "",
                    bid_change_note=f"建议降价 {pct}%（CPC={dec.cpc}, ACOS={dec.acos_pct}%）",
                    reason=dec.reason,
                )
            )
    return drafts


def export_bulk_draft_csv(drafts: list[BulkDraftRow]) -> str:
    """将 Bulk 草稿行序列化为带 UTF-8-SIG BOM 的 CSV 文本（防止 Excel 打开中文乱码）。"""
    buf = io.StringIO()
    w = csv.writer(buf)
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
                r.product,
                r.entity,
                r.operation,
                r.campaign_name,
                r.ad_group_name,
                r.keyword_or_asin_text,
                r.match_type,
                r.bid_change_note,
                r.reason,
            ]
        )
    return "\ufeff" + buf.getvalue()
