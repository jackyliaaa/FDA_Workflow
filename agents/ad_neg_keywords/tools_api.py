"""亚马逊 PPC 搜索词巡检 Agent FastAPI 路由（含离线表保底入口与 dry_run 写保护）。"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from collections import Counter
from dataclasses import replace as dc_replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import Response

from agents.ad_neg_keywords.decision_store import (
    DecisionStore,
    _find_snapshot_item,
    _rebuild_card_from_snapshot,
    _to_decimal,
    create_escalation_and_notify,
    execute_live_approved_action,
    extract_breaker_metrics,
    get_feishu_app_bot,
    record_web_decision,
    review_escalation,
    rollback_decision,
)
from agents.ad_neg_keywords.engine import (
    aggregate_search_terms,
    build_bulk_draft_rows,
    compute_rpc_bid_plan,
    export_bulk_draft_csv,
    filter_amazon_bulk_v2_rows,
    prefilter_and_bucket,
)
from agents.ad_neg_keywords.enterprise_service import (
    RoutingRuleRequest,
    ScheduleConfigModel,
    StrategyConfigModel,
    build_feishu_sso_url,
    create_session_for_feishu_user,
    exchange_feishu_sso_code,
    export_bad_cases_to_evals,
    get_effective_thresholds,
    get_schedule_config,
    get_strategy_config,
    get_system_diagnostics,
    require_role,
    require_store_access,
    resolve_feishu_route,
    resolve_request_identity,
    save_schedule_config,
)
from agents.ad_neg_keywords.erp_context import ErpBusinessContext, load_erp_business_context
from agents.ad_neg_keywords.execution_guard import evaluate_circuit_breaker, execute_approved_action
from agents.ad_neg_keywords.models import (
    ApplyActionsRequest,
    ApplyActionsResponse,
    BulkDraftRow,
    BulkExportRequest,
    CandidateBucket,
    DecisionType,
    DifyInspectRequest,
    DifyInspectResponse,
    ErpInspectRequest,
    EscalationReviewRequest,
    FeishuPushCardRequest,
    InspectionReport,
    InspectionSummary,
    InspectionThresholds,
    MultiSiteFeishuPushRequest,
    PpcAssistantAskRequest,
    PpcAssistantAskResponse,
    ProductCardUpsertRequest,
    TermDecision,
    WebDecisionActionRequest,
    WebDecisionActionResponse,
)
from agents.ad_neg_keywords.ngram_analyzer import analyze_ngram_waste
from agents.ad_neg_keywords.product_cards import (
    build_asin_card_map,
    build_campaign_card_map,
    build_product_cards_template_csv,
    card_from_db_row,
    card_to_db_dict,
    load_product_cards,
    merge_product_cards,
    parse_product_cards_file,
)
from agents.ad_neg_keywords.qa_assistant import answer_ppc_question
from agents.ad_neg_keywords.semantic_classifier import SearchTermSemanticClassifier
from shared.config import get_settings
from shared.domain_rules.guards import escape_csv_formula, is_asin_term, normalize_term
from shared.domain_rules.marketplace import clamp_site_bid, site_today
from shared.erp_clients.base import ErpClientError
from shared.erp_clients.lingxing_client import LingxingAdsClient
from shared.excel_parsers.search_term_parser import (
    MissingRequiredColumnsError,
    ParsedSearchTermReport,
    SearchTermParseError,
    parse_search_term_report,
)
from shared.feishu_push import (
    build_multi_site_ppc_card,
    build_ppc_inspection_card,
    count_card_components,
)

router = APIRouter(prefix="/api/v1/ad-neg-keywords", tags=["ad-neg-keywords"])


def _erp_client(mode: str = "live") -> LingxingAdsClient:
    s = get_settings()
    return LingxingAdsClient(
        base_url=s.erp_base_url, app_id=s.erp_app_id, app_secret=s.erp_app_secret, mode=mode
    )


def _resolve_id(
    *,
    x_session_token: str = "",
    x_operator_role: str = "operator",
    fallback_name: str = "网页端运营",
    store_id: str | None = None,
    require_mgr: bool = False,
) -> Any:
    try:
        identity = resolve_request_identity(
            DecisionStore().db,
            session_token=x_session_token,
            fallback_role=x_operator_role,
            fallback_name=fallback_name,
            app_env=get_settings().app_env,
        )
        if store_id is not None:
            require_store_access(identity, store_id)
        if require_mgr:
            require_role(identity.role, {"manager", "admin"})
        return identity
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _decision_to_card_item(
    d: TermDecision,
    *,
    prefix: str = "",
    idx: int = 0,
    site_prefix: bool = False,
    ad_group_id: str = "",
) -> dict[str, str]:
    raw_id = f"{prefix}_{idx:02d}" if prefix and idx > 0 else ""
    item_id = f"{d.site.upper()}::{raw_id}" if (site_prefix and raw_id) else raw_id
    return {
        "item_id": item_id,
        "term": d.customer_search_term,
        "zh": d.search_term_zh_translation,
        "decision": d.decision.value,
        "action": d.suggested_action,
        "match_type": (
            "NEGATIVE_PRODUCT_TARGETING"
            if (
                d.is_asin_term
                and d.decision in {DecisionType.EXACT_NEGATIVE, DecisionType.PHRASE_NEGATIVE}
            )
            else (
                "NEGATIVE_PHRASE"
                if d.decision == DecisionType.PHRASE_NEGATIVE
                else "NEGATIVE_EXACT"
            )
        ),
        "campaign_id": d.campaign_name,
        "ad_group_id": ad_group_id,
        "target_id": d.target_id,
        "asin": d.asin,
        "spend": str(d.spend),
        "clicks": str(d.clicks),
        "orders": str(d.orders_7d),
        "acos": f"{d.acos_pct}%" if d.acos_pct is not None else "0单",
        "inventory_warning": d.inventory_warning,
        "spend_share_pct": str(d.spend_share_pct),
        "bid_change_pct": str(d.suggested_bid_change_pct or Decimal("0")),
        "old_bid": str(d.current_bid) if d.current_bid is not None else "",
        "new_bid": str(d.proposed_bid) if d.proposed_bid is not None else "",
        "reason": d.reason,
    }


def _split_card_items(
    decisions: list[TermDecision],
    term_map: dict[Any, Any] | None = None,
    *,
    site_prefix: bool = False,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    def _ag(d: TermDecision) -> str:
        if d.ad_group_name:
            return d.ad_group_name
        if not term_map:
            return ""
        agg = term_map.get(
            (d.store_id, d.site, d.campaign_name, normalize_term(d.customer_search_term))
        ) or term_map.get((d.store_id, d.site, d.campaign_name, d.customer_search_term))
        return agg.ad_group_names[0] if agg and agg.ad_group_names else ""

    negs = [
        d
        for d in decisions
        if d.decision in {DecisionType.EXACT_NEGATIVE, DecisionType.PHRASE_NEGATIVE}
    ]
    bids = [d for d in decisions if d.decision == DecisionType.BID_DOWN_WATCH]
    harvs = [d for d in decisions if d.decision == DecisionType.HARVEST_KEYWORD]
    prots = [d for d in decisions if d.attribution_trap_warning]
    return (
        [
            _decision_to_card_item(
                d, prefix="neg", idx=i, site_prefix=site_prefix, ad_group_id=_ag(d)
            )
            for i, d in enumerate(negs, 1)
        ],
        [
            _decision_to_card_item(
                d, prefix="bid", idx=i, site_prefix=site_prefix, ad_group_id=_ag(d)
            )
            for i, d in enumerate(bids, 1)
        ],
        [
            _decision_to_card_item(
                d, prefix="harv", idx=i, site_prefix=site_prefix, ad_group_id=_ag(d)
            )
            for i, d in enumerate(harvs, 1)
        ],
        [_decision_to_card_item(d, site_prefix=site_prefix, ad_group_id=_ag(d)) for d in prots],
    )


def run_inspection_pipeline(
    *,
    report: ParsedSearchTermReport,
    data_source: str,
    reference_date: date | None = None,
    lookback_days: int | None = None,
    thresholds: InspectionThresholds | None = None,
    use_llm: bool = True,
    push_feishu: bool = False,
    dry_run: bool = True,
    erp_client: LingxingAdsClient | None = None,
) -> InspectionReport:
    """执行完整 PPC 搜索词巡检流水线：白名单过滤 -> 聚合 -> N-gram -> 库存联动 -> 语义分类。"""
    store = DecisionStore()
    eff_th, promo_active, _ = get_effective_thresholds(store.db)
    strat_cfg = get_strategy_config(store.db)
    th = thresholds or eff_th
    cards = merge_product_cards(load_product_cards(), store.db.list_product_cards())

    erp_ctx: ErpBusinessContext | None = None
    if erp_client is not None and erp_client.mode == "live":
        erp_ctx = load_erp_business_context(erp_client, cards)
        cards = erp_ctx.cards
    elif data_source == "erp_live":
        erp_ctx = load_erp_business_context(_erp_client("live"), cards)
        cards = erp_ctx.cards

    card_map, asin_map = build_campaign_card_map(cards), build_asin_card_map(cards)
    wl_entries = store.db.get_active_whitelist_entries(report.site, store_id=report.store_id)
    ref_date = (
        reference_date
        if reference_date is not None
        else (site_today(report.site) if data_source == "erp_live" else None)
    )
    if lookback_days is not None and report.rows and not report.is_summary_report:
        anchor_date = ref_date if ref_date is not None else max(r.report_date for r in report.rows)
        min_allowed = anchor_date - timedelta(days=lookback_days - 1)
        filtered_rows = [r for r in report.rows if r.report_date >= min_allowed]
        if filtered_rows:
            report = dc_replace(
                report,
                rows=filtered_rows,
                total_rows=len(filtered_rows),
                min_date=min(r.report_date for r in filtered_rows),
                max_date=max(r.report_date for r in filtered_rows),
            )
        else:
            report = dc_replace(report, rows=[], total_rows=0)
    agg = aggregate_search_terms(report, reference_date=ref_date, thresholds=th)
    bucketed = prefilter_and_bucket(
        agg.terms,
        card_map,
        thresholds=th,
        asin_card_map=asin_map,
        whitelisted_entries=wl_entries,
        summary_unsettled_overlap=agg.summary_unsettled_overlap,
    )
    wl_skipped = sum(1 for t in bucketed if t.bucket == CandidateBucket.WHITELIST_PROTECTED)
    global_brand_roots = {
        normalize_term(c.brand)
        for c in cards
        if c.brand.strip() and c.brand.strip() != "ERP同步商品"
    } | {
        normalize_term(bt)
        for c in cards
        for bt in c.own_brand_terms
        if normalize_term(bt) and len(normalize_term(bt).split()) == 1
    }
    cmp_protected = {
        cmp_name: {normalize_term(bt) for bt in card.own_brand_terms if normalize_term(bt)}
        for cmp_name, card in card_map.items()
    }
    asin_protected = {
        asin_k: {normalize_term(bt) for bt in card.own_brand_terms if normalize_term(bt)}
        for asin_k, card in asin_map.items()
    }
    ngram_findings = analyze_ngram_waste(
        bucketed,
        min_clicks=max(8, th.min_clicks // 2) if agg.summary_unsettled_overlap else 4,
        target_acos_pct=th.default_target_acos_pct,
        protected_terms=global_brand_roots,
        campaign_protected_terms=cmp_protected,
        asin_protected_terms=asin_protected,
        whitelisted_entries=wl_entries,
    )

    classifier = SearchTermSemanticClassifier()
    decisions, llm_cnt, llm_mode = classifier.classify_terms(
        bucketed, card_map, thresholds=th, use_llm=use_llm, asin_card_map=asin_map
    )
    degraded = (
        (
            ["当前为汇总周期表且包含近72h未归因数据，已自动开启防误杀保护"]
            if agg.summary_unsettled_overlap
            else []
        )
        + (list(erp_ctx.degraded_warnings) if erp_ctx else [])
        + list(classifier.last_warnings)
    )

    if erp_ctx is not None:
        for d in decisions:
            if strat_cfg.low_inventory_guard_enabled:
                inv = erp_ctx.inventory_by_asin.get(d.asin.upper()) if d.asin else None
                if inv and inv.warning_text:
                    d.inventory_warning = inv.warning_text
                    if d.decision == DecisionType.HARVEST_KEYWORD:
                        d.suggested_action = "库存告急暂缓放量"
                        d.reason = f"{inv.warning_text[:12]}，暂缓拓词"
            tgt = erp_ctx.target_by_key.get(
                (d.campaign_name, normalize_term(d.customer_search_term))
            )
            if tgt is not None:
                d.target_id, d.current_bid = tgt.target_id, tgt.current_bid
                if d.decision == DecisionType.BID_DOWN_WATCH:
                    card_for_d = card_map.get(d.campaign_name) or (
                        asin_map.get(d.asin.upper()) if d.asin else None
                    )
                    target_acos = (
                        card_for_d.target_acos_pct
                        if card_for_d is not None
                        else th.default_target_acos_pct
                    )
                    rpc_v, f_bid, rpc_pct, rpc_proposed = compute_rpc_bid_plan(
                        site=d.site,
                        clicks=d.clicks,
                        sales_7d=d.sales_7d,
                        target_acos_pct=target_acos,
                        current_bid=tgt.current_bid,
                        cpc=d.cpc,
                    )
                    if rpc_v is not None:
                        d.rpc = rpc_v
                    if f_bid is not None:
                        d.formula_target_bid = f_bid
                    if rpc_pct is not None and rpc_proposed is not None:
                        d.suggested_bid_change_pct = rpc_pct
                        d.proposed_bid = rpc_proposed
                    else:
                        rp = d.suggested_bid_change_pct
                        pct = (
                            rp
                            if (rp is not None and Decimal("-50") <= rp <= Decimal("-1"))
                            else Decimal("-15")
                        )
                        d.proposed_bid = clamp_site_bid(
                            tgt.current_bid * (Decimal("1") + pct / Decimal("100")), d.site
                        )

    handled_map = store.db.get_recent_handled_decisions(
        report.site, store_id=report.store_id, days=14
    )
    for d in decisions:
        prior = handled_map.get((d.campaign_name, normalize_term(d.customer_search_term)))
        if prior:
            d.prior_action = str(prior["action"])
            d.prior_handled_at = str(prior["handled_at"])
            d.prior_decision_id = int(prior["decision_id"])
    for g in ngram_findings:
        norm_ng = normalize_term(g.ngram)
        prior = handled_map.get((",".join(g.campaigns), norm_ng)) or handled_map.get(("", norm_ng))
        if prior:
            g.prior_action = str(prior["action"])
            g.prior_handled_at = str(prior["handled_at"])
            g.prior_decision_id = int(prior["decision_id"])

    term_map = {
        (t.store_id, t.site, t.campaign_name, normalize_term(t.customer_search_term)): t
        for t in bucketed
    }
    bulk_drafts = build_bulk_draft_rows(
        decisions,
        term_map,
        campaign_card_map=card_map,
        asin_card_map=asin_map,
        include_isolation=th.harvest_isolation_enabled,
    )
    card_id = f"ppc_{report.site}_{agg.reference_date.isoformat()}_{uuid4().hex[:8]}"
    summary = InspectionSummary(
        site=report.site,
        store_id=report.store_id,
        currency=bucketed[0].currency if bucketed else "USD",
        data_source=data_source,
        encoding_used=report.encoding_used,
        reference_date=agg.reference_date,
        attribution_cutoff_date=agg.cutoff_date,
        raw_row_count=agg.raw_row_count,
        settled_row_count=agg.settled_row_count,
        excluded_unsettled_row_count=agg.excluded_unsettled_row_count,
        unique_term_count=len(decisions),
        llm_candidate_count=llm_cnt,
        llm_mode=llm_mode,
        total_settled_spend=agg.total_settled_spend,
        total_settled_sales=agg.total_settled_sales,
        total_settled_orders=agg.total_settled_orders,
        overall_acos_pct=agg.overall_acos_pct,
        decision_counts=dict(Counter(d.decision.value for d in decisions)),
        card_id=card_id,
    )

    neg_i, bid_i, harv_i, prot_i = _split_card_items(decisions, term_map)
    settings = get_settings()
    target_chat, _, owner_oid = resolve_feishu_route(
        site=summary.site,
        asins=list({d.asin for d in decisions if d.asin}),
        db=store.db,
        default_chat_id=settings.feishu_chat_id,
        store_id=summary.store_id,
    )
    inv_alerts = (
        erp_ctx.inventory_alerts if (erp_ctx and strat_cfg.low_inventory_guard_enabled) else []
    )
    card_kwargs: dict[str, Any] = {
        "site": summary.site,
        "store_id": summary.store_id,
        "currency": summary.currency,
        "reference_date": summary.reference_date.isoformat(),
        "cutoff_date": summary.attribution_cutoff_date.isoformat(),
        "total_settled_spend": str(summary.total_settled_spend),
        "negative_items": neg_i,
        "bid_down_items": bid_i,
        "harvest_items": harv_i,
        "dry_run": dry_run,
        "total_settled_orders": summary.total_settled_orders,
        "overall_acos_pct": f"{summary.overall_acos_pct}%"
        if summary.overall_acos_pct is not None
        else "N/A",
        "protected_items": prot_i,
        "bulk_draft_count": len(bulk_drafts),
        "card_id": card_id,
        "owner_open_id": owner_oid,
        "ngram_findings": [
            {
                "item_id": f"ngram_{idx:02d}",
                "ngram": g.ngram,
                "term": g.ngram,
                "n": str(g.n),
                "waste_type": g.waste_type,
                "term_count": str(
                    g.zero_order_term_count if g.waste_type == "zero_order" else g.term_count
                ),
                "clicks": str(g.total_clicks),
                "orders": str(g.total_orders),
                "acos": f"{g.acos_pct}%" if g.acos_pct is not None else "",
                "spend": str(g.total_spend),
                "spend_share_pct": str(g.spend_share_pct),
                "campaign_id": ",".join(g.campaigns),
                "asin": ",".join(g.asins),
            }
            for idx, g in enumerate(ngram_findings, 1)
        ],
        "inventory_alerts": [
            {
                "asin": str(a.get("asin", "")),
                "sku": str(a.get("sku", "")),
                "warning": str(a.get("warning", "")),
            }
            for a in inv_alerts
        ],
        "degraded_warnings": degraded,
        "promo_mode_active": promo_active,
    }
    card_payload = build_ppc_inspection_card(
        **{k: v for k, v in card_kwargs.items() if k != "store_id"}
    )
    # 每次巡检均持久化轻量卡片快照，确保网页端审批强校验服务端熔断指标且支持无重跑推送飞书
    store.save_card_snapshot(card_id, card_kwargs, store_id=summary.store_id)

    feishu_result = None
    if push_feishu:
        bot = get_feishu_app_bot(settings.feishu_app_id, settings.feishu_app_secret)
        feishu_result = bot.send_card(card_payload, chat_id=target_chat, dry_run=dry_run)
        if msg_id := str((feishu_result or {}).get("message_id") or "").strip():
            store.db.set_card_feishu_message(card_id, msg_id, target_chat)

    return InspectionReport(
        summary=summary,
        decisions=decisions,
        bulk_drafts=bulk_drafts,
        ngram_findings=ngram_findings,
        inventory_alerts=inv_alerts,
        promo_mode_active=promo_active,
        whitelisted_skipped_count=wl_skipped,
        degraded_warnings=degraded,
        feishu_preview=card_payload,
        feishu_push_result=feishu_result,
    )


def extract_site_card_section(
    inspection: InspectionReport, *, owner_open_id: str = ""
) -> dict[str, Any]:
    """将单个站点的 InspectionReport 转换为多站点折叠卡片的站点分区字典。"""
    s = inspection.summary
    neg_i, bid_i, harv_i, prot_i = _split_card_items(inspection.decisions, site_prefix=True)
    return {
        "site": s.site.upper(),
        "store_id": s.store_id,
        "currency": s.currency,
        "reference_date": s.reference_date.isoformat(),
        "cutoff_date": s.attribution_cutoff_date.isoformat(),
        "data_source": s.data_source,
        "total_settled_spend": str(s.total_settled_spend),
        "total_settled_orders": s.total_settled_orders,
        "overall_acos_pct": f"{s.overall_acos_pct}%" if s.overall_acos_pct is not None else "N/A",
        "bulk_draft_count": len(inspection.bulk_drafts),
        "negative_items": neg_i,
        "bid_down_items": bid_i,
        "harvest_items": harv_i,
        "protected_items": prot_i,
        "ngram_findings": [
            {
                "ngram": g.ngram,
                "n": str(g.n),
                "waste_type": g.waste_type,
                "term_count": str(
                    g.zero_order_term_count if g.waste_type == "zero_order" else g.term_count
                ),
                "clicks": str(g.total_clicks),
                "orders": str(g.total_orders),
                "acos": f"{g.acos_pct}%" if g.acos_pct is not None else "",
                "spend": str(g.total_spend),
            }
            for g in inspection.ngram_findings
        ],
        "inventory_alerts": [
            {
                "asin": str(a.get("asin", "")),
                "sku": str(a.get("sku", "")),
                "warning": str(a.get("warning", "")),
            }
            for a in inspection.inventory_alerts
        ],
        "owner_open_id": owner_open_id,
        "degraded_warnings": inspection.degraded_warnings,
        "promo_mode_active": inspection.promo_mode_active,
    }


def run_multi_site_feishu_push(
    *,
    sites: list[str],
    store_id: str = "default",
    erp_mode: str = "live",
    reference_date: date | None = None,
    use_llm: bool = True,
    dry_run: bool = True,
    fallback_to_mock: bool = True,
) -> tuple[dict[str, Any], dict[str, InspectionReport]]:
    """执行多站点巡检并将所有站点合并为一张可折叠/展开的飞书汇总卡片推送到群。"""
    settings, store = get_settings(), DecisionStore()
    norm_sites = [s.strip().upper() for s in sites if s.strip()]
    if not norm_sites:
        raise ValueError("sites 不能为空，请至少指定一个站点（如 US, DE, JP）")

    inspections: dict[str, InspectionReport] = {}
    sections, summaries, failed_sites = [], [], []
    for site in norm_sites:
        cli = _erp_client(erp_mode)
        try:
            try:
                report, src = cli.fetch_search_term_report(site=site, store_id=store_id)
            except ErpClientError:
                if erp_mode == "live" and fallback_to_mock:
                    cli = _erp_client("mock")
                    report, src = cli.fetch_search_term_report(site=site, store_id=store_id)
                else:
                    raise
            insp = run_inspection_pipeline(
                report=report,
                data_source=src,
                reference_date=reference_date,
                use_llm=use_llm,
                push_feishu=False,
                dry_run=dry_run,
                erp_client=cli,
            )
            inspections[site] = insp
            _, _, owner_oid = resolve_feishu_route(
                site=site,
                asins=list({d.asin for d in insp.decisions if d.asin}),
                db=store.db,
                default_chat_id=settings.feishu_chat_id,
                store_id=store_id,
            )
            sec = extract_site_card_section(insp, owner_open_id=owner_oid)
            sections.append(sec)
            summaries.append(
                {
                    "site": site,
                    "data_source": insp.summary.data_source,
                    "currency": insp.summary.currency,
                    "total_settled_spend": str(insp.summary.total_settled_spend),
                    "total_settled_orders": insp.summary.total_settled_orders,
                    "negative_count": len(sec["negative_items"]),
                    "bid_down_count": len(sec["bid_down_items"]),
                    "harvest_count": len(sec["harvest_items"]),
                    "inventory_alert_count": len(sec["inventory_alerts"]),
                }
            )
        except Exception as exc:
            failed_sites.append({"site": site, "error": str(exc)})

    if failed_sites:
        from agents.ad_neg_keywords.enterprise_service import send_ops_alert

        send_ops_alert(
            f"多站点汇总巡检部分站点异常 ({','.join(f['site'] for f in failed_sites)})",
            json.dumps(failed_sites, ensure_ascii=False),
            dry_run=dry_run,
        )
    if not sections:
        raise ErpClientError("; ".join(f"{f['site']}: {f['error']}" for f in failed_sites))

    ref_str = (
        reference_date.isoformat() if reference_date is not None else sections[0]["reference_date"]
    )
    card_id = f"ppc_ALL_{ref_str}_{uuid4().hex[:8]}"
    card_kwargs: dict[str, Any] = {
        "card_type": "multi_site",
        "site": "ALL",
        "store_id": store_id,
        "reference_date": ref_str,
        "card_id": card_id,
        "dry_run": dry_run,
        "site_sections": sections,
    }
    card_payload = build_multi_site_ppc_card(
        site_sections=sections, reference_date=ref_str, card_id=card_id, dry_run=dry_run
    )
    store.save_card_snapshot(card_id, card_kwargs, store_id=store_id)
    feishu_res = get_feishu_app_bot(settings.feishu_app_id, settings.feishu_app_secret).send_card(
        card_payload, chat_id=settings.feishu_chat_id, dry_run=dry_run
    )
    if msg_id := str((feishu_res or {}).get("message_id") or "").strip():
        store.db.set_card_feishu_message(card_id, msg_id, settings.feishu_chat_id)
    return (
        {
            "card_id": card_id,
            "sites": norm_sites,
            "failed_sites": failed_sites,
            "reference_date": ref_str,
            "site_summaries": summaries,
            "component_count": count_card_components(card_payload.get("card", card_payload)),
            "payload_bytes": len(json.dumps(card_payload, ensure_ascii=False).encode("utf-8")),
            "feishu_preview": card_payload,
            "feishu_push_result": feishu_res,
        },
        inspections,
    )


@router.post("/feishu/push-card")
def push_existing_feishu_card(
    req: FeishuPushCardRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    """基于已有 card_id 快照与当前审批状态直接推送飞书卡片（不重跑 LLM，不清空已审状态）。"""
    store = DecisionStore()
    snap = store.get_card_snapshot(req.card_id)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"未找到卡片快照 card_id={req.card_id}")
    snap_store_id = str(snap.get("store_id") or req.store_id or "default")
    _resolve_id(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        store_id=snap_store_id,
    )
    settings = get_settings()
    card_kwargs = dict(snap["card_kwargs"])
    card_kwargs["dry_run"] = req.dry_run
    site = str(card_kwargs.get("site") or "US").upper()
    asins: list[str] = []
    for k in ("negative_items", "bid_down_items", "harvest_items"):
        for it in card_kwargs.get(k) or []:
            if isinstance(it, dict) and str(it.get("asin") or "").strip():
                asins.append(str(it["asin"]).strip())
    target_chat, _, _ = resolve_feishu_route(
        site=site,
        asins=list(set(asins)),
        db=store.db,
        default_chat_id=settings.feishu_chat_id,
        store_id=snap_store_id,
    )
    card_payload = _rebuild_card_from_snapshot(card_kwargs, snap.get("item_states", {}))
    bot = get_feishu_app_bot(settings.feishu_app_id, settings.feishu_app_secret)
    feishu_result = bot.send_card(card_payload, chat_id=target_chat, dry_run=req.dry_run)
    if msg_id := str((feishu_result or {}).get("message_id") or "").strip():
        store.db.set_card_feishu_message(req.card_id, msg_id, target_chat)
    return {
        "card_id": req.card_id,
        "site": site,
        "store_id": snap_store_id,
        "dry_run": req.dry_run,
        "preserved_state_count": len(snap.get("item_states") or {}),
        "feishu_push_result": feishu_result,
    }


@router.post("/feishu/push-all-sites")
def push_all_sites_feishu_card(
    req: MultiSiteFeishuPushRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    _resolve_id(
        x_session_token=x_session_token, x_operator_role=x_operator_role, store_id=req.store_id
    )
    try:
        payload, _ = run_multi_site_feishu_push(
            sites=req.sites,
            store_id=req.store_id,
            erp_mode=req.erp_mode,
            reference_date=req.reference_date,
            use_llm=req.use_llm,
            dry_run=req.dry_run,
            fallback_to_mock=req.fallback_to_mock,
        )
        return payload
    except (ErpClientError, SearchTermParseError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _parse_upload_or_400(
    raw: bytes, *, site: str, filename: str, store_id: str, attribution_delay_days: int | None
) -> tuple[ParsedSearchTermReport, InspectionThresholds | None]:
    try:
        report = parse_search_term_report(raw, site=site, filename=filename, store_id=store_id)
    except (MissingRequiredColumnsError, SearchTermParseError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if attribution_delay_days is None:
        return report, None
    eff_th, _, _ = get_effective_thresholds(DecisionStore().db)
    return report, eff_th.model_copy(update={"attribution_delay_days": attribution_delay_days})


@router.post("/inspect/upload", response_model=InspectionReport)
async def inspect_uploaded_report(
    file: Annotated[UploadFile, File(description="亚马逊后台导出的 SP 搜索词报告 (.csv / .xlsx)")],
    site: Annotated[str, Form()] = "US",
    store_id: Annotated[str, Form()] = "default",
    attribution_delay_days: Annotated[int | None, Form(ge=0, le=14)] = None,
    lookback_days: Annotated[int | None, Form(ge=1, le=90)] = None,
    reference_date: Annotated[date | None, Form()] = None,
    use_llm: Annotated[bool, Form()] = True,
    push_feishu: Annotated[bool, Form()] = False,
    dry_run: Annotated[bool, Form()] = True,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> InspectionReport:
    """【离线表保底入口】接收手动上传的 CSV/XLSX 报表并输出巡检诊断报告。"""
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role, store_id=store_id)
    report, override_th = _parse_upload_or_400(
        await file.read(),
        site=site,
        filename=file.filename or "uploaded_report.csv",
        store_id=store_id,
        attribution_delay_days=attribution_delay_days,
    )
    return run_inspection_pipeline(
        report=report,
        data_source="offline_upload",
        reference_date=reference_date,
        lookback_days=lookback_days,
        thresholds=override_th,
        use_llm=use_llm,
        push_feishu=push_feishu,
        dry_run=dry_run,
    )


@router.post("/inspect/erp", response_model=InspectionReport)
def inspect_via_erp(
    req: ErpInspectRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> InspectionReport:
    """【合规 ERP 拉数入口】通过合规 ERP 接口拉取搜索词报表并完成巡检。"""
    _resolve_id(
        x_session_token=x_session_token, x_operator_role=x_operator_role, store_id=req.store_id
    )
    start_d: date | None = None
    end_d: date | None = None
    if req.erp_mode == "live" and req.lookback_days is not None:
        end_d = req.reference_date or site_today(req.site)
        start_d = end_d - timedelta(days=req.lookback_days - 1)
    try:
        report, source_tag = _erp_client(req.erp_mode).fetch_search_term_report(
            site=req.site, start_date=start_d, end_date=end_d, store_id=req.store_id
        )
    except (ErpClientError, SearchTermParseError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return run_inspection_pipeline(
        report=report,
        data_source=source_tag,
        reference_date=req.reference_date,
        lookback_days=req.lookback_days,
        thresholds=req.thresholds,
        use_llm=req.use_llm,
        push_feishu=req.push_feishu,
        dry_run=req.dry_run,
    )


@router.post("/inspect/bulk-csv")
async def export_bulk_csv_from_upload(
    file: Annotated[UploadFile, File()],
    site: Annotated[str, Form()] = "US",
    store_id: Annotated[str, Form()] = "default",
    attribution_delay_days: Annotated[int | None, Form(ge=0, le=14)] = None,
    lookback_days: Annotated[int | None, Form(ge=1, le=90)] = None,
    reference_date: Annotated[date | None, Form()] = None,
    use_llm: Annotated[bool, Form()] = False,
    csv_format: Annotated[str, Form()] = "audit_draft",
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> Response:
    """直接导出可用于亚马逊后台人工复核导入的 Bulk 操作草稿 CSV（UTF-8-SIG）。"""
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role, store_id=store_id)
    report, override_th = _parse_upload_or_400(
        await file.read(),
        site=site,
        filename=file.filename or "report.csv",
        store_id=store_id,
        attribution_delay_days=attribution_delay_days,
    )
    insp = run_inspection_pipeline(
        report=report,
        data_source="offline_upload",
        reference_date=reference_date,
        lookback_days=lookback_days,
        thresholds=override_th,
        use_llm=use_llm,
        push_feishu=False,
        dry_run=True,
    )
    fmt: Literal["audit_draft", "amazon_bulk_v2"] = (
        "amazon_bulk_v2" if csv_format.strip().lower() == "amazon_bulk_v2" else "audit_draft"
    )
    return Response(
        content=export_bulk_draft_csv(insp.bulk_drafts, csv_format=fmt).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="bulk_draft_{report.site}.csv"'},
    )


@router.post("/actions/apply", response_model=ApplyActionsResponse)
def apply_ad_actions(
    req: ApplyActionsRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> ApplyActionsResponse:
    identity = _resolve_id(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        store_id=req.store_id,
        require_mgr=not req.dry_run,
    )
    store = DecisionStore()
    strat_cfg = get_strategy_config(store.db)
    snap = store.get_card_snapshot(req.card_id) if req.card_id else None
    if snap is not None:
        try:
            require_store_access(identity, str(snap.get("store_id") or req.store_id))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    for idx, act in enumerate(req.actions, 1):
        dec_txt = str(act.get("decision") or act.get("action_category") or "negative")
        cat = (
            "bid_down"
            if ("降价" in dec_txt or dec_txt == "bid_down")
            else ("harvest" if ("提词" in dec_txt or dec_txt == "harvest") else "negative")
        )
        item_id = str(act.get("item_id") or "")
        snap_item = _find_snapshot_item(snap["card_kwargs"], item_id) if (snap and item_id) else {}
        orders_val, share_val, bid_pct_val, inv_warn = extract_breaker_metrics(act, snap_item)
        cb = evaluate_circuit_breaker(
            action_category=cat,
            operator_role=identity.role,
            spend_share_pct=share_val,
            orders_7d=orders_val,
            bid_change_pct=bid_pct_val,
            inventory_warning=inv_warn,
            max_spend_share_pct=strat_cfg.breaker_spend_share_pct,
            max_bid_down_pct=strat_cfg.breaker_max_bid_down_pct,
        )
        if not cb.allowed:
            raise HTTPException(
                status_code=403,
                detail=f"第 {idx} 条动作触发二次安全熔断：{'；'.join(cb.blocked_reasons)}",
            )

    try:
        res_dict = _erp_client(req.erp_mode).submit_ad_actions(req.actions, dry_run=req.dry_run)
    except ErpClientError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    executed_flag = bool(res_dict.get("executed"))
    for idx, act in enumerate(req.actions, 1):
        dec_txt = str(act.get("decision") or act.get("action_category") or "negative")
        cat = (
            "bid_down"
            if ("降价" in dec_txt or dec_txt == "bid_down")
            else ("harvest" if ("提词" in dec_txt or dec_txt == "harvest") else "negative")
        )
        act_name = (
            "approve_bid_down"
            if cat == "bid_down"
            else ("approve_harvest" if cat == "harvest" else "approve")
        )
        kw_text = str(act.get("keyword_text") or act.get("term") or "").strip()
        explicit_mt = str(act.get("match_type") or "").strip()
        if cat == "negative":
            if is_asin_term(kw_text):
                resolved_mt = "NEGATIVE_PRODUCT_TARGETING"
            elif explicit_mt:
                resolved_mt = explicit_mt
            elif "词组" in dec_txt or "PHRASE" in dec_txt.upper():
                resolved_mt = "NEGATIVE_PHRASE"
            else:
                resolved_mt = "NEGATIVE_EXACT"
        else:
            resolved_mt = explicit_mt
        row_executed = (
            executed_flag
            and cat != "harvest"
            and (
                cat != "bid_down"
                or bool(str(act.get("target_id") or "").strip() and act.get("new_bid") is not None)
            )
        )
        row_status = (
            "executed" if row_executed else ("simulated" if req.dry_run else "pending_manual")
        )
        store.db.insert_decision(
            {
                "card_id": "",
                "item_id": str(act.get("item_id") or f"apply_{idx:02d}"),
                "store_id": req.store_id or "default",
                "site": req.site.upper(),
                "action_category": cat,
                "action": act_name,
                "operator": identity.user_name,
                "operator_role": identity.role,
                "search_term": kw_text,
                "match_type": resolved_mt,
                "campaign_id": str(act.get("campaign_id") or act.get("campaign") or ""),
                "ad_group_id": str(act.get("ad_group_id") or ""),
                "target_id": str(act.get("target_id") or ""),
                "asin": str(act.get("asin") or ""),
                "spend_7d": str(act.get("spend_7d") or act.get("spend") or "0"),
                "currency": str(
                    act.get("currency")
                    or (
                        "EUR"
                        if req.site.upper() == "DE"
                        else ("JPY" if req.site.upper() == "JP" else "USD")
                    )
                ),
                "dry_run": req.dry_run,
                "executed": row_executed,
                "execution_status": row_status,
                "reason_note": str(act.get("reason") or "批量 /actions/apply 提交"),
                "execution": {"idempotency_key": res_dict.get("idempotency_key", "")},
            }
        )
    return ApplyActionsResponse(**res_dict)


@router.post("/decisions/action", response_model=WebDecisionActionResponse)
def submit_web_decision(
    req: WebDecisionActionRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> WebDecisionActionResponse:
    """【企业前端审批入口】处理网页端确认/驳回/跳过，含服务端快照强校验二次熔断与执行回写。"""
    store = DecisionStore()
    snap = store.get_card_snapshot(req.card_id) if req.card_id else None
    effective_store_id = (
        str(snap.get("store_id") or req.store_id) if snap is not None else req.store_id
    )
    identity = _resolve_id(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role or req.operator_role,
        fallback_name=req.operator_name,
        store_id=effective_store_id,
    )
    cat = (
        "bid_down"
        if req.action == "approve_bid_down"
        else ("harvest" if req.action == "approve_harvest" else "negative")
    )
    snap_item = _find_snapshot_item(snap["card_kwargs"], req.item_id) if snap is not None else {}
    eff_orders, eff_share, eff_bid_pct, eff_inv_warn = extract_breaker_metrics(
        req.model_dump(), snap_item
    )

    if req.action in {"approve", "approve_bid_down", "approve_harvest"}:
        strat_cfg = get_strategy_config(store.db)
        cb = evaluate_circuit_breaker(
            action_category=cat,
            operator_role=identity.role,
            spend_share_pct=eff_share,
            orders_7d=eff_orders,
            bid_change_pct=eff_bid_pct,
            inventory_warning=eff_inv_warn,
            max_spend_share_pct=strat_cfg.breaker_spend_share_pct,
            max_bid_down_pct=strat_cfg.breaker_max_bid_down_pct,
        )
        if not cb.allowed:
            if cb.requires_manager_approval and not cb.hard_blocked and req.auto_escalate:
                esc, is_dup = create_escalation_and_notify(
                    store,
                    payload={
                        "card_id": req.card_id,
                        "item_id": req.item_id,
                        "store_id": effective_store_id,
                        "site": req.site.upper(),
                        "action": req.action,
                        "action_category": cat,
                        "search_term": req.search_term,
                        "match_type": req.match_type,
                        "campaign_id": req.campaign_id,
                        "ad_group_id": req.ad_group_id,
                        "target_id": req.target_id,
                        "asin": req.asin,
                        "spend_7d": req.spend_7d,
                        "currency": req.currency,
                        "orders_7d": eff_orders,
                        "spend_share_pct": str(eff_share),
                        "bid_change_pct": str(eff_bid_pct),
                        "inventory_warning": eff_inv_warn,
                        "old_bid": req.old_bid,
                        "new_bid": req.new_bid,
                        "dry_run": req.dry_run,
                        "requester_name": identity.user_name,
                        "requester_role": identity.role,
                    },
                    blocked_reasons=cb.blocked_reasons,
                )
                mgr_name = str(esc.get("assigned_manager_name") or "广告主管")
                esc_id = int(esc["id"])
                prefix = (
                    "该项已在待批队列中，无需重复转交"
                    if is_dup
                    else "当前权限受限，已自动转交主管"
                )
                return WebDecisionActionResponse(
                    toast_type="warning",
                    toast_content=(
                        f"{prefix}【{mgr_name}】二级审批（工单 #{esc_id}）："
                        f"{'；'.join(cb.blocked_reasons)}"
                    ),
                    item_id=req.item_id,
                    action=req.action,
                    dry_run=req.dry_run,
                    handled_at=str(esc.get("updated_at") or "").replace("T", " ")[:19],
                    decision_id=None,
                    execution_status="pending_manager_approval",
                    escalated=True,
                    escalation_id=esc_id,
                    assigned_manager=mgr_name,
                )
            raise HTTPException(status_code=403, detail="；".join(cb.blocked_reasons))
    if cat == "negative" and is_asin_term(req.search_term):
        eff_match_type = "NEGATIVE_PRODUCT_TARGETING"
    elif (
        snap_item
        and str(snap_item.get("match_type") or "").strip()
        and req.match_type == "NEGATIVE_EXACT"
    ):
        eff_match_type = str(snap_item["match_type"]).strip()
    else:
        eff_match_type = req.match_type
    eff_ad_group_id = req.ad_group_id or str(snap_item.get("ad_group_id") or "")

    try:
        res = record_web_decision(
            action=req.action,
            card_id=req.card_id,
            item_id=req.item_id,
            search_term=req.search_term,
            match_type=eff_match_type,
            campaign_id=req.campaign_id,
            ad_group_id=eff_ad_group_id,
            target_id=req.target_id,
            asin=req.asin,
            site=req.site,
            store_id=effective_store_id,
            spend_7d=req.spend_7d,
            currency=req.currency,
            old_bid=req.old_bid,
            new_bid=req.new_bid,
            bid_change_pct=str(eff_bid_pct) if eff_bid_pct != Decimal("0") else "",
            operator_name=identity.user_name,
            operator_role=identity.role,
            reason_note=req.reason_note,
            dry_run=req.dry_run,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status_code=409, detail="该卡片词条已存在有效审批记录，请勿重复提交"
        ) from exc

    dec_id = res.get("decision_id")
    if (
        not req.dry_run
        and req.action in {"approve", "approve_bid_down", "approve_harvest"}
        and dec_id is not None
    ):
        db = store.db
        try:
            executed_flag, receipt = execute_live_approved_action(
                _erp_client("live"),
                action_category=cat,
                item_id=req.item_id,
                campaign_id=req.campaign_id,
                search_term=req.search_term,
                match_type=eff_match_type,
                ad_group_id=eff_ad_group_id,
                target_id=req.target_id,
                new_bid=Decimal(req.new_bid) if req.new_bid else None,
                reason=req.reason_note or "企业工作台审批确认",
                site=req.site,
                currency=req.currency,
                executor=execute_approved_action,
            )
            exec_status = "executed" if executed_flag else "pending_manual"
            db.update_decision_execution(
                int(dec_id),
                executed=executed_flag,
                execution_status=exec_status,
                erp_receipt=receipt,
            )
            res["execution_status"] = exec_status
        except Exception as exc:
            db.update_decision_execution(
                int(dec_id), executed=False, execution_status="failed", execution_error=str(exc)
            )
            raise HTTPException(
                status_code=502, detail=f"审批已记录(ID={dec_id})，但 ERP 写入失败：{exc}"
            ) from exc
    return WebDecisionActionResponse(**res)


@router.post("/bulk/export")
def export_filtered_bulk_csv(
    req: BulkExportRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> Response:
    """【对齐审批状态】按审批状态与熔断护栏过滤 Bulk 草稿并记账（支持 Bulk v2 与复核表）。"""
    identity = _resolve_id(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        fallback_name=req.operator_name,
        store_id=req.store_id,
    )
    store = DecisionStore()
    strat_cfg = get_strategy_config(store.db)
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for d in store.db.list_decisions_for_card(req.card_id) if req.card_id else []:
        cmp_raw = str(d.get("campaign_id") or "")
        norm_term_val = normalize_term(str(d.get("search_term") or ""))
        latest.setdefault((cmp_raw, norm_term_val), d)
        if str(d.get("item_id") or "").startswith("ngram_") and "," in cmp_raw:
            for c_part in cmp_raw.split(","):
                if c_clean := c_part.strip():
                    latest.setdefault((c_clean, norm_term_val), d)

    filtered: list[BulkDraftRow] = []
    linked_ids: list[int] = []
    for row in req.drafts:
        raw_kw = row.keyword_or_asin_text
        if raw_kw.lower().startswith('asin="') and raw_kw.endswith('"'):
            norm_kw = normalize_term(raw_kw[6:-1])
        else:
            norm_kw = normalize_term(raw_kw)
        m = latest.get((row.campaign_name, norm_kw))
        if m is None and row.campaign_name.endswith("-EXACT-HARVEST"):
            m = latest.get((row.campaign_name.removesuffix("-EXACT-HARVEST"), norm_kw))
        if (
            m is not None
            and str(m.get("item_id") or "").startswith("ngram_")
            and m.get("rolled_back")
        ):
            continue
        act = str(m.get("action")) if m else ""
        is_app = (
            m is not None
            and act in {"approve", "approve_bid_down", "approve_harvest"}
            and not m.get("rolled_back")
        )
        if req.export_mode == "approved_only":
            if is_app and m is not None:
                filtered.append(row)
                linked_ids.append(int(m["id"]))
        elif req.export_mode == "exclude_rejected":
            if m is None or act not in {"reject", "skip"}:
                filtered.append(row)
                if is_app and m is not None:
                    linked_ids.append(int(m["id"]))
        else:
            # 默认 safe_or_approved：排除驳回/跳过，且仅导出已人工批准或通过二次熔断安全校验的行
            if m is not None and act in {"reject", "skip"}:
                continue
            if is_app and m is not None:
                filtered.append(row)
                linked_ids.append(int(m["id"]))
            else:
                ent_low = row.entity.lower()
                row_cat = (
                    "negative"
                    if "negative" in ent_low
                    else ("bid_down" if "bid" in ent_low else "harvest")
                )
                cb = evaluate_circuit_breaker(
                    action_category=row_cat,
                    operator_role=identity.role,
                    spend_share_pct=_to_decimal(row.spend_share_pct),
                    orders_7d=row.orders_7d,
                    bid_change_pct=_to_decimal(row.bid_change_pct),
                    inventory_warning=row.inventory_warning,
                    max_spend_share_pct=strat_cfg.breaker_spend_share_pct,
                    max_bid_down_pct=strat_cfg.breaker_max_bid_down_pct,
                )
                if cb.allowed:
                    filtered.append(row)

    fmt: Literal["audit_draft", "amazon_bulk_v2"] = (
        "amazon_bulk_v2" if req.csv_format == "amazon_bulk_v2" else "audit_draft"
    )
    export_rows = filter_amazon_bulk_v2_rows(filtered) if fmt == "amazon_bulk_v2" else filtered
    filename = f"bulk_draft_{req.site.upper()}_{fmt}_{req.export_mode}.csv"
    batch_id = store.db.record_bulk_export_batch(
        store_id=req.store_id,
        site=req.site,
        card_id=req.card_id,
        operator_name=identity.user_name,
        export_mode=req.export_mode,
        row_count=len(export_rows),
        decision_ids=linked_ids,
        csv_filename=filename,
    )
    return Response(
        content=export_bulk_draft_csv(export_rows, csv_format=fmt).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Batch-Id": batch_id,
            "X-Export-Row-Count": str(len(export_rows)),
            "X-Export-Format": fmt,
        },
    )


@router.get("/bulk/batches")
def list_bulk_batches(
    limit: int = 20,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    identity = _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    items = DecisionStore().db.list_bulk_export_batches(
        limit=max(1, min(limit, 100)),
        allowed_stores=identity.allowed_stores,
    )
    return {"items": items, "count": len(items)}


@router.get("/decisions/recent")
def list_recent_web_decisions(
    limit: int = 20,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    identity = _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    items = DecisionStore().list_recent_decisions(
        limit=max(1, min(limit, 100)),
        allowed_stores=identity.allowed_stores,
    )
    return {"items": items, "count": len(items)}


@router.post("/decisions/{decision_id}/rollback")
def rollback_web_decision(
    decision_id: int,
    operator_name: str = "网页端运营",
    dry_run: bool = True,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    orig = DecisionStore().db.get_decision(decision_id)
    if orig is None:
        raise HTTPException(status_code=400, detail=f"未找到审批记录 ID={decision_id}")
    identity = _resolve_id(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        fallback_name=operator_name,
        store_id=str(orig.get("store_id") or "default"),
        require_mgr=not dry_run,
    )
    try:
        return rollback_decision(
            decision_id=decision_id,
            operator_name=identity.user_name,
            dry_run=dry_run,
            erp_client=None if dry_run else _erp_client("live"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/enterprise/strategy", response_model=StrategyConfigModel)
def get_enterprise_strategy(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> StrategyConfigModel:
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    return get_strategy_config(DecisionStore().db)


@router.put("/enterprise/strategy", response_model=StrategyConfigModel)
def update_enterprise_strategy(
    cfg: StrategyConfigModel,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> StrategyConfigModel:
    identity = _resolve_id(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        fallback_name=cfg.updated_by,
        require_mgr=True,
    )
    DecisionStore().db.save_strategy_config(
        cfg.model_dump(mode="json"), updated_by=identity.user_name, key="global"
    )
    return cfg


@router.get("/enterprise/roi")
def get_enterprise_roi(
    site: str | None = None,
    store_id: str | None = None,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    target_store = store_id.strip() if store_id and store_id.strip() else ""
    if target_store and target_store.upper() != "ALL":
        identity = _resolve_id(
            x_session_token=x_session_token,
            x_operator_role=x_operator_role,
            store_id=target_store,
        )
    else:
        identity = _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    return DecisionStore().db.compute_roi_metrics(
        site=site,
        store_id=store_id,
        allowed_stores=identity.allowed_stores,
    )


def render_review_markdown(data: dict[str, Any]) -> str:
    """将企业级多维复盘数据渲染为结构化中文周报/复盘摘要（纯确定性数值）。"""
    s = data.get("summary") or {}
    lines = [
        f"## 亚马逊 PPC 巡检复盘摘要（近 {data.get('window_days', 14)} 天 · "
        f"站点={data.get('site_filter', 'ALL')} · 店铺={data.get('store_filter', 'ALL')}）",
        f"- **累计审词决策**：`{s.get('total_decisions', 0)}` 条 | "
        f"批准 `{s.get('approved_count', 0)}`（实执行 `{s.get('live_executed_count', 0)}` / "
        f"模拟 `{s.get('simulated_approved_count', 0)}` / "
        f"已导 Bulk `{s.get('exported_approved_count', 0)}`）| "
        f"驳回 `{s.get('rejected_count', 0)}` | 回滚 `{s.get('rolled_back_count', 0)}`",
        f"- **质量与闭环指标**：AI 建议采纳率 `{s.get('ai_adoption_rate_pct', '0.00')}%` | "
        f"执行闭环率 `{s.get('closure_rate_pct', '0.00')}%` | "
        f"待落地数 `{s.get('pending_landing_count', 0)}` | "
        f"执行失败 `{s.get('failed_execution_count', 0)}`",
    ]
    by_cur = data.get("by_currency") or {}
    if by_cur:
        cur_parts = [
            f"{c}: 总计 {v['total_saved']}"
            f"（模拟 {v['simulated_saved']} / 实执行 {v['live_executed_saved']}）"
            for c, v in by_cur.items()
        ]
        lines.append("- **分币种预估拦截无效花费**：" + "；".join(cur_parts))
    top_terms = data.get("top_saved_terms") or []
    if top_terms:
        lines.append("\n### 止损 Top 5 高花费搜索词")
        for idx, t in enumerate(top_terms[:5], 1):
            lines.append(
                f"{idx}. **{t['search_term']}** ({t['site']} · {t['store_id']}) — "
                f"`{t['spend_7d']} {t['currency']}` · 状态 `{t['execution_status']}`"
            )
    return "\n".join(lines)


def export_review_csv(decisions: list[dict[str, Any]]) -> str:
    """将复盘审批明细导出为带 UTF-8-SIG BOM 的 CSV 台账。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(
        [
            "ID",
            "操作时间",
            "店铺ID",
            "站点",
            "广告活动",
            "ASIN",
            "搜索词",
            "动作",
            "操作人",
            "近7天花费",
            "币种",
            "执行状态",
            "Bulk导出批次",
            "是否已回滚",
            "备注",
        ]
    )
    for r in decisions:
        w.writerow(
            [
                r.get("id", ""),
                escape_csv_formula(r.get("timestamp", "")),
                escape_csv_formula(r.get("store_id", "")),
                escape_csv_formula(r.get("site", "")),
                escape_csv_formula(r.get("campaign_id", "")),
                escape_csv_formula(r.get("asin", "")),
                escape_csv_formula(r.get("search_term", "")),
                escape_csv_formula(r.get("action", "")),
                escape_csv_formula(r.get("operator", "")),
                escape_csv_formula(r.get("spend_7d", "0")),
                escape_csv_formula(r.get("currency", "USD")),
                escape_csv_formula(r.get("execution_status", "")),
                escape_csv_formula(r.get("export_batch_id", "")),
                "是" if r.get("rolled_back") else "否",
                escape_csv_formula(r.get("reason_note", "")),
            ]
        )
    return "\ufeff" + buf.getvalue()


@router.get("/enterprise/review")
def get_enterprise_review(
    days: int = 14,
    site: str | None = None,
    store_id: str | None = None,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    """【企业级多维巡检复盘】按时间、站点与店铺聚合 ROI、采纳率、闭环率、趋势、Top 止损与人效。"""
    target_store = store_id.strip() if store_id and store_id.strip() else ""
    if target_store and target_store.upper() != "ALL":
        identity = _resolve_id(
            x_session_token=x_session_token,
            x_operator_role=x_operator_role,
            store_id=target_store,
        )
    else:
        try:
            identity = resolve_request_identity(
                DecisionStore().db,
                session_token=x_session_token,
                fallback_role=x_operator_role,
                app_env=get_settings().app_env,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
    return DecisionStore().db.compute_review_dashboard(
        days=days,
        site=site,
        store_id=store_id,
        allowed_stores=identity.allowed_stores,
    )


@router.get("/enterprise/review/export")
def export_enterprise_review(
    format: str = "csv",
    days: int = 14,
    site: str | None = None,
    store_id: str | None = None,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> Response:
    """【复盘台账与周报导出】支持导出 UTF-8-SIG CSV 明细或 Markdown 复盘摘要。"""
    target_store = store_id.strip() if store_id and store_id.strip() else ""
    if target_store and target_store.upper() != "ALL":
        identity = _resolve_id(
            x_session_token=x_session_token,
            x_operator_role=x_operator_role,
            store_id=target_store,
        )
    else:
        try:
            identity = resolve_request_identity(
                DecisionStore().db,
                session_token=x_session_token,
                fallback_role=x_operator_role,
                app_env=get_settings().app_env,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
    data = DecisionStore().db.compute_review_dashboard(
        days=days,
        site=site,
        store_id=store_id,
        allowed_stores=identity.allowed_stores,
    )
    fmt = format.strip().lower()
    if fmt == "md":
        md = render_review_markdown(data)
        return Response(
            content=md.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="ppc_review_{days}d.md"'},
        )
    csv_txt = export_review_csv(data.get("recent_decisions") or [])
    return Response(
        content=csv_txt.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="ppc_review_{days}d.csv"'},
    )


@router.get("/enterprise/whitelist")
def list_enterprise_whitelist(
    site: str | None = None,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    identity = _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    items = DecisionStore().db.list_active_whitelist(
        site=site, allowed_stores=identity.allowed_stores
    )
    return {"items": items, "count": len(items)}


@router.delete("/enterprise/whitelist/{item_id}")
def delete_enterprise_whitelist(
    item_id: int,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    identity = _resolve_id(
        x_session_token=x_session_token, x_operator_role=x_operator_role, require_mgr=True
    )
    db = DecisionStore().db
    item = db.get_whitelist_item(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail=f"未找到白名单 ID={item_id}")
    try:
        require_store_access(identity, str(item.get("store_id") or "default"))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    db.delete_whitelist_item(item_id)
    return {"deleted": True, "id": item_id}


@router.get("/enterprise/routing")
def list_enterprise_routing(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    identity = _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    items = DecisionStore().db.list_routing_rules(allowed_stores=identity.allowed_stores)
    return {"items": items, "count": len(items)}


@router.post("/enterprise/routing")
def upsert_enterprise_routing(
    req: RoutingRuleRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    _resolve_id(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        store_id=req.store_id,
        require_mgr=True,
    )
    rid = DecisionStore().db.upsert_routing_rule(
        store_id=req.store_id,
        site=req.site,
        scope_key=req.scope_key,
        owner_name=req.owner_name,
        owner_open_id=req.owner_open_id,
        feishu_chat_id=req.feishu_chat_id,
    )
    return {"saved": True, "id": rid}


@router.delete("/enterprise/routing/{rule_id}")
def delete_enterprise_routing(
    rule_id: int,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    identity = _resolve_id(
        x_session_token=x_session_token, x_operator_role=x_operator_role, require_mgr=True
    )
    db = DecisionStore().db
    rule = db.get_routing_rule(rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail=f"未找到路由规则 ID={rule_id}")
    try:
        require_store_access(identity, str(rule.get("store_id") or "default"))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    db.delete_routing_rule(rule_id)
    return {"deleted": True, "id": rule_id}


@router.get("/enterprise/schedule", response_model=ScheduleConfigModel)
def get_enterprise_schedule(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> ScheduleConfigModel:
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    return get_schedule_config(DecisionStore().db)


@router.put("/enterprise/schedule", response_model=ScheduleConfigModel)
def update_enterprise_schedule(
    cfg: ScheduleConfigModel,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> ScheduleConfigModel:
    identity = _resolve_id(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        fallback_name=cfg.updated_by,
        require_mgr=True,
    )
    return save_schedule_config(DecisionStore().db, cfg, updated_by=identity.user_name)


@router.get("/enterprise/system-status")
def get_enterprise_system_status(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    """返回脱敏后的系统连接与安全护栏自检状态。"""
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    return get_system_diagnostics(DecisionStore().db)


@router.get("/enterprise/bad-cases")
def list_enterprise_bad_cases(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    items = DecisionStore().db.list_bad_cases(only_unexported=False)[:100]
    return {"items": items, "count": len(items)}


@router.get("/enterprise/bad-cases/download")
def download_enterprise_bad_cases(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> Response:
    """落盘 evals/bad_cases_feedback.csv 并返回 UTF-8-SIG CSV 文件流供浏览器下载。"""
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    res = export_bad_cases_to_evals(DecisionStore().db)
    csv_bytes = Path(str(res["file_path"])).read_bytes()
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="bad_cases_feedback.csv"',
            "X-Exported-Count": str(res["exported_count"]),
        },
    )


@router.post("/enterprise/bad-cases/export")
def export_enterprise_bad_cases(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    return export_bad_cases_to_evals(DecisionStore().db)


@router.get("/enterprise/product-cards")
def list_enterprise_product_cards(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    """查询全部生效商品属性卡（SQLite 在线维护卡覆盖默认 Markdown 卡）。"""
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    db_rows = DecisionStore().db.list_product_cards()
    db_asins = {str(r.get("asin") or "").strip().upper() for r in db_rows}
    items = [
        {**card_to_db_dict(card_from_db_row(r)), "source": "db", "updated_at": r.get("updated_at")}
        for r in db_rows
    ] + [
        {**card_to_db_dict(c), "source": "default_md", "updated_at": ""}
        for c in load_product_cards()
        if c.asin.strip().upper() not in db_asins
    ]
    return {"count": len(items), "db_count": len(db_rows), "items": items}


@router.get("/enterprise/product-cards/template")
def download_product_cards_template(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> Response:
    """下载商品属性卡批量导入 CSV 模板（UTF-8-SIG）。"""
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    return Response(
        content=build_product_cards_template_csv().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="product_cards_template.csv"'},
    )


@router.post("/enterprise/product-cards")
def upsert_enterprise_product_card(
    req: ProductCardUpsertRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    """新增或更新单条商品属性卡（持久化至 SQLite，下一次巡检立即生效）。"""
    identity = _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    saved = DecisionStore().db.upsert_product_card(
        req.model_dump(), updated_by=identity.user_name
    )
    return {"ok": True, "item": {**card_to_db_dict(card_from_db_row(saved)), "source": "db"}}


@router.post("/enterprise/product-cards/import")
async def import_enterprise_product_cards(
    file: Annotated[UploadFile, File(description="商品属性卡文件 (.csv / .xlsx / .md)")],
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    """批量导入 CSV / Excel / Markdown 商品属性卡并覆盖更新本地数据库。"""
    identity = _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    try:
        cards = parse_product_cards_file(
            await file.read(), filename=file.filename or "product_cards.csv"
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"属性卡解析失败：{exc}") from exc
    db = DecisionStore().db
    saved_items = [
        {
            **card_to_db_dict(
                card_from_db_row(
                    db.upsert_product_card(card_to_db_dict(c), updated_by=identity.user_name)
                )
            ),
            "source": "db",
        }
        for c in cards
    ]
    return {
        "ok": True,
        "imported_count": len(saved_items),
        "asins": [it["asin"] for it in saved_items],
        "items": saved_items,
    }


@router.delete("/enterprise/product-cards/{asin}")
def delete_enterprise_product_card(
    asin: str,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    """删除在线维护的自定义商品属性卡（若存在同名默认卡则自动回退）。"""
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    if not DecisionStore().db.delete_product_card(asin):
        raise HTTPException(status_code=404, detail=f"未在在线属性卡库中找到 ASIN {asin}")
    return {"deleted": True, "asin": asin.strip().upper()}


@router.get("/enterprise/escalations")
def list_enterprise_escalations(
    status: str | None = None,
    limit: int = 50,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    """查询待主管/管理员二级审批的转交工单列表（按授权店铺隔离）。"""
    identity = _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    items = DecisionStore().db.list_escalations(
        status=status, allowed_stores=identity.allowed_stores, limit=limit
    )
    pending_cnt = sum(1 for it in items if it.get("status") == "pending")
    return {"count": len(items), "pending_count": pending_cnt, "items": items}


@router.post("/enterprise/escalations/{escalation_id}/review")
def review_enterprise_escalation(
    escalation_id: int,
    req: EscalationReviewRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    """主管/管理员审批或驳回运营转交的二级审批工单。"""
    identity = _resolve_id(
        x_session_token=x_session_token, x_operator_role=x_operator_role, require_mgr=True
    )
    store = DecisionStore()
    esc = store.db.get_escalation(escalation_id)
    if esc is None:
        raise HTTPException(status_code=404, detail=f"未找到二级审批转交工单 #{escalation_id}")
    try:
        require_store_access(identity, str(esc.get("store_id") or "default"))
        return review_escalation(
            store,
            escalation_id=escalation_id,
            decision=req.decision,
            reviewer_name=identity.user_name,
            reviewer_role=identity.role,
            review_note=req.review_note,
            dry_run=req.dry_run,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/assistant/ask", response_model=PpcAssistantAskResponse)
def ask_ppc_assistant(
    req: PpcAssistantAskRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> PpcAssistantAskResponse:
    """【PPC 专属 AI 问答助手】结合 Dify 知识库与当前巡检上下文答疑，偏题礼貌拒答。"""
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    return answer_ppc_question(
        question=req.question,
        history=req.history,
        report_context=req.report_context,
    )


@router.get("/auth/feishu/sso-url")
def get_feishu_sso_info(request: Request, redirect_uri: str = "") -> dict[str, Any]:
    resolved_uri = redirect_uri.strip() or str(request.base_url)
    return build_feishu_sso_url(redirect_uri=resolved_uri)


@router.get("/auth/feishu/callback")
def feishu_sso_callback(code: str) -> dict[str, Any]:
    try:
        return create_session_for_feishu_user(DecisionStore().db, exchange_feishu_sso_code(code))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"飞书免登换取会话失败：{exc}") from exc


@router.get("/auth/me")
def get_current_identity(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    identity = _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    return {
        "user_name": identity.user_name,
        "role": identity.role,
        "open_id": identity.open_id,
        "allowed_stores": identity.allowed_stores,
        "authenticated": identity.authenticated,
        "auth_mode": identity.auth_mode,
        "app_env": get_settings().app_env,
    }


@router.post("/auth/permissions")
def upsert_user_store_permission(
    payload: dict[str, Any],
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role, require_mgr=True)
    open_id = str(payload.get("open_id") or "").strip()
    if not open_id:
        raise HTTPException(status_code=400, detail="open_id 不能为空")
    role = str(payload.get("role") or "operator").strip().lower()
    if role not in {"operator", "manager", "admin"}:
        raise HTTPException(status_code=400, detail="role 必须为 operator / manager / admin")
    DecisionStore().db.upsert_user_permission(
        open_id=open_id,
        user_name=str(payload.get("user_name") or open_id),
        role=role,
        allowed_stores=[str(s) for s in (payload.get("allowed_stores") or ["default"])],
    )
    return {"saved": True, "open_id": open_id}


@router.get("/auth/permissions")
def list_user_store_permissions(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role, require_mgr=True)
    items = DecisionStore().db.list_user_permissions()
    return {"items": items, "count": len(items)}


@router.delete("/auth/permissions/{open_id}")
def delete_user_store_permission(
    open_id: str,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role, require_mgr=True)
    if not DecisionStore().db.delete_user_permission(open_id):
        raise HTTPException(status_code=404, detail=f"未找到成员权限 open_id={open_id}")
    return {"deleted": True, "open_id": open_id}


def render_markdown_report(report: InspectionReport, notes: str = "") -> str:
    """将确定性巡检报告渲染为运营即看型中文 Markdown 日报。"""
    s = report.summary
    acos_str = f"{s.overall_acos_pct}%" if s.overall_acos_pct is not None else "N/A"
    lines = [
        f"## 【{s.site}站】亚马逊 PPC 搜索词巡检报告（基准日 {s.reference_date}）",
        f"- **数据源**：`{s.data_source}`（编码 `{s.encoding_used}`） | "
        f"**语义模型**：`{s.llm_mode}`",
        f"- **已归因统计截止日**：`{s.attribution_cutoff_date}`"
        f"（剔除近 72h 未归因行 `{s.excluded_unsettled_row_count}` 条，"
        f"保留已归因行 `{s.settled_row_count}` 条）",
        f"- **已归因汇总**：花费 `{s.total_settled_spend} {s.currency}` | "
        f"销售额 `{s.total_settled_sales} {s.currency}` | "
        f"订单 `{s.total_settled_orders}` | 整体 ACOS `{acos_str}`",
    ]
    if notes.strip():
        lines.append(f"- **运营备注**：{notes.strip()}")
    groups = [
        (
            "🔴 高危建议否词",
            [
                d
                for d in report.decisions
                if d.decision in {DecisionType.EXACT_NEGATIVE, DecisionType.PHRASE_NEGATIVE}
            ],
        ),
        (
            "🟡 核心相关降价观察",
            [d for d in report.decisions if d.decision == DecisionType.BID_DOWN_WATCH],
        ),
        (
            "🟢 高转化潜力提词拓词",
            [d for d in report.decisions if d.decision == DecisionType.HARVEST_KEYWORD],
        ),
    ]
    if traps := [d for d in report.decisions if d.attribution_trap_warning]:
        groups.append(("🛡️ 归因延迟保护词（严禁误杀）", traps))
    for title, items in groups:
        lines.append(f"\n### {title}（{len(items)} 条）")
        if not items:
            lines.append("- 暂无")
        for d in items[:15]:
            zh = f"（直译：{d.search_term_zh_translation}）" if d.search_term_zh_translation else ""
            acos_i = f"{d.acos_pct}%" if d.acos_pct is not None else "N/A(0单)"
            lines.append(
                f"- **{d.customer_search_term}**{zh} | `{d.decision.value}` | "
                f"花费 `{d.spend} {d.currency}` / 点击 `{d.clicks}` / "
                f"订单 `{d.orders_7d}` / ACOS `{acos_i}` — {d.reason}"
            )
    lines.append(
        "\n> **安全护栏**：当前为 `dry_run=True` 草稿模式，"
        "未向亚马逊/ERP 发送任何线上修改；请核对 Bulk 草稿后再人工导入。"
    )
    return "\n".join(lines)


def _parse_bool(raw: Any, default: bool) -> bool:
    if raw is None or isinstance(raw, bool):
        return default if raw is None else raw
    txt = str(raw).strip().lower()
    return (
        True
        if txt in {"1", "true", "yes", "y", "on"}
        else (False if txt in {"0", "false", "no", "n", "off"} else default)
    )


def _select_top_dify_decisions(
    decisions: list[TermDecision], *, max_rows: int = 50
) -> list[TermDecision]:
    """裁剪返回给 Dify LLM 摘要节点的高优先级行动项（总行数严格 <= 50，严守 >200 行禁直塞红线）。"""
    priority = {
        DecisionType.EXACT_NEGATIVE: 0,
        DecisionType.PHRASE_NEGATIVE: 0,
        DecisionType.BID_DOWN_WATCH: 1,
        DecisionType.HARVEST_KEYWORD: 2,
        DecisionType.HOLD: 3,
    }
    ordered = sorted(
        decisions,
        key=lambda d: (
            priority.get(d.decision, 4),
            0 if d.attribution_trap_warning else 1,
            -d.spend,
            -d.clicks,
        ),
    )
    return ordered[:max_rows]


@router.post("/inspect/dify", response_model=DifyInspectResponse)
async def inspect_for_dify(request: Request) -> DifyInspectResponse:
    """【Dify WebApp 入口】支持鉴权护栏、precomputed_json 防递归透传与 Top 50 候选裁剪。"""
    ct = (request.headers.get("content-type") or "").lower()
    try:
        if "application/json" in ct:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("JSON 请求体必须为对象")
            req = DifyInspectRequest(**body)
        else:
            form = await request.form()
            req = DifyInspectRequest(
                site=str(form.get("site") or "US").strip() or "US",
                store_id=str(form.get("store_id") or "default").strip() or "default",
                erp_mode=str(form.get("erp_mode") or "live").strip() or "live",
                offline_csv_text=str(form.get("offline_csv_text") or ""),
                precomputed_json=str(form.get("precomputed_json") or ""),
                notes=str(form.get("notes") or ""),
                use_llm=_parse_bool(form.get("use_llm"), True),
                push_feishu=_parse_bool(form.get("push_feishu"), False),
                dry_run=_parse_bool(form.get("dry_run"), True),
            )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Dify 请求参数解析失败：{exc}") from exc

    # 鉴权校验：支持 X-Session-Token 或内部令牌（X-Dify-Internal-Token / Authorization Bearer）
    settings = get_settings()
    sess_tok = (request.headers.get("x-session-token") or "").strip()
    internal_tok = (request.headers.get("x-dify-internal-token") or "").strip()
    if not internal_tok:
        auth_hdr = (request.headers.get("authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            internal_tok = auth_hdr[7:].strip()
    expected_internal = settings.dify_app_api_key.strip()
    internal_authed = bool(internal_tok and expected_internal and internal_tok == expected_internal)

    authenticated = internal_authed
    if sess_tok:
        _resolve_id(x_session_token=sess_tok, store_id=req.store_id)
        authenticated = True
    elif not internal_authed:
        if settings.app_env.strip().lower() == "production":
            raise HTTPException(
                status_code=403,
                detail="生产环境调用 /inspect/dify 需提供 X-Dify-Internal-Token 或 X-Session-Token",
            )
        if not req.dry_run:
            raise HTTPException(
                status_code=403,
                detail="未鉴权调用 /inspect/dify 禁止关闭 dry_run 写保护",
            )

    if req.precomputed_json.strip():
        try:
            pre = json.loads(req.precomputed_json)
            if not isinstance(pre, dict):
                raise ValueError("precomputed_json 必须为 JSON 对象")
            pre_summary = InspectionSummary(**pre["summary"])
            pre_decs = [
                TermDecision(**d) for d in (pre.get("decisions") or []) if isinstance(d, dict)
            ]
            pre_drafts = [
                BulkDraftRow(**b) for b in (pre.get("bulk_drafts") or []) if isinstance(b, dict)
            ]
            insp = InspectionReport(
                summary=pre_summary,
                decisions=pre_decs,
                bulk_drafts=pre_drafts,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail=f"precomputed_json 解析失败：{exc}"
            ) from exc
    elif req.offline_csv_text.strip():
        try:
            report = parse_search_term_report(
                req.offline_csv_text.encode("utf-8"),
                site=req.site,
                filename=f"dify_offline_{req.site}.csv",
                store_id=req.store_id,
            )
            data_source = "offline_upload"
        except (MissingRequiredColumnsError, SearchTermParseError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        insp = run_inspection_pipeline(
            report=report,
            data_source=data_source,
            thresholds=None,
            use_llm=req.use_llm,
            push_feishu=req.push_feishu,
            dry_run=req.dry_run if authenticated else True,
        )
    else:
        try:
            report, data_source = _erp_client(req.erp_mode).fetch_search_term_report(
                site=req.site, store_id=req.store_id
            )
        except (ErpClientError, SearchTermParseError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        insp = run_inspection_pipeline(
            report=report,
            data_source=data_source,
            thresholds=None,
            use_llm=req.use_llm,
            push_feishu=req.push_feishu,
            dry_run=req.dry_run if authenticated else True,
        )

    capped_decisions = _select_top_dify_decisions(insp.decisions, max_rows=50)
    capped_report = insp.model_copy(update={"decisions": capped_decisions})
    return DifyInspectResponse(
        summary=insp.summary,
        markdown_report=render_markdown_report(capped_report, notes=req.notes),
        bulk_draft_count=len(insp.bulk_drafts),
        bulk_draft_csv_preview="\n".join(export_bulk_draft_csv(insp.bulk_drafts).splitlines()[:20]),
        decisions=capped_decisions,
        feishu_push_result=insp.feishu_push_result,
    )
