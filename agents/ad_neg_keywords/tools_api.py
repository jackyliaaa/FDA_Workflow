"""亚马逊 PPC 搜索词巡检 Agent FastAPI 路由（含离线表保底入口与 dry_run 写保护）。"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import date
from decimal import Decimal
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import Response

from agents.ad_neg_keywords.decision_store import (
    DecisionStore,
    get_feishu_app_bot,
    record_web_decision,
    rollback_decision,
)
from agents.ad_neg_keywords.engine import (
    aggregate_search_terms,
    build_bulk_draft_rows,
    export_bulk_draft_csv,
    prefilter_and_bucket,
)
from agents.ad_neg_keywords.enterprise_service import (
    RoutingRuleRequest,
    StrategyConfigModel,
    build_feishu_sso_url,
    create_session_for_feishu_user,
    exchange_feishu_sso_code,
    export_bad_cases_to_evals,
    get_effective_thresholds,
    get_strategy_config,
    require_role,
    require_store_access,
    resolve_feishu_route,
    resolve_request_identity,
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
    InspectionReport,
    InspectionSummary,
    InspectionThresholds,
    MultiSiteFeishuPushRequest,
    TermDecision,
    WebDecisionActionRequest,
    WebDecisionActionResponse,
)
from agents.ad_neg_keywords.ngram_analyzer import analyze_ngram_waste
from agents.ad_neg_keywords.product_cards import (
    build_asin_card_map,
    build_campaign_card_map,
    load_product_cards,
)
from agents.ad_neg_keywords.semantic_classifier import SearchTermSemanticClassifier
from shared.config import get_settings
from shared.domain_rules.guards import normalize_term
from shared.domain_rules.marketplace import site_today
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
    store_id: str = "default",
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
        "match_type": "NEGATIVE_PHRASE"
        if d.decision == DecisionType.PHRASE_NEGATIVE
        else "NEGATIVE_EXACT",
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
        if not term_map:
            return ""
        agg = term_map.get((d.store_id, d.site, d.campaign_name, d.customer_search_term))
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
    cards = load_product_cards()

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
    agg = aggregate_search_terms(report, reference_date=ref_date, thresholds=th)
    bucketed = prefilter_and_bucket(
        agg.terms, card_map, thresholds=th, asin_card_map=asin_map, whitelisted_entries=wl_entries
    )
    wl_skipped = sum(1 for t in bucketed if t.bucket == CandidateBucket.WHITELIST_PROTECTED)
    ngram_findings = analyze_ngram_waste(agg.terms)

    classifier = SearchTermSemanticClassifier()
    decisions, llm_cnt, llm_mode = classifier.classify_terms(
        bucketed, card_map, thresholds=th, use_llm=use_llm, asin_card_map=asin_map
    )
    degraded = (list(erp_ctx.degraded_warnings) if erp_ctx else []) + list(classifier.last_warnings)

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
                    rp = d.suggested_bid_change_pct
                    pct = (
                        rp
                        if (rp is not None and Decimal("-50") <= rp <= Decimal("-1"))
                        else Decimal("-15")
                    )
                    d.proposed_bid = max(
                        (tgt.current_bid * (Decimal("1") + pct / Decimal("100"))).quantize(
                            Decimal("0.01")
                        ),
                        Decimal("0.02"),
                    )

    term_map = {(t.store_id, t.site, t.campaign_name, t.customer_search_term): t for t in bucketed}
    bulk_drafts = build_bulk_draft_rows(decisions, term_map)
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
                "ngram": g.ngram,
                "n": str(g.n),
                "term_count": str(g.zero_order_term_count),
                "clicks": str(g.total_clicks),
                "spend": str(g.total_spend),
            }
            for g in ngram_findings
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

    feishu_result = None
    if push_feishu:
        store.save_card_snapshot(card_id, card_kwargs, store_id=summary.store_id)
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
                "term_count": str(g.zero_order_term_count),
                "clicks": str(g.total_clicks),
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


@router.post("/inspect/upload", response_model=InspectionReport)
async def inspect_uploaded_report(
    file: Annotated[UploadFile, File(description="亚马逊后台导出的 SP 搜索词报告 (.csv / .xlsx)")],
    site: Annotated[str, Form()] = "US",
    store_id: Annotated[str, Form()] = "default",
    attribution_delay_days: Annotated[int | None, Form(ge=0, le=14)] = None,
    reference_date: Annotated[date | None, Form()] = None,
    use_llm: Annotated[bool, Form()] = True,
    push_feishu: Annotated[bool, Form()] = False,
    dry_run: Annotated[bool, Form()] = True,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> InspectionReport:
    """【离线表保底入口】接收手动上传的 CSV/XLSX 报表并输出巡检诊断报告。"""
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role, store_id=store_id)
    try:
        report = parse_search_term_report(
            await file.read(),
            site=site,
            filename=file.filename or "uploaded_report.csv",
            store_id=store_id,
        )
    except (MissingRequiredColumnsError, SearchTermParseError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    eff_th, _, _ = get_effective_thresholds(DecisionStore().db)
    override_th = (
        eff_th.model_copy(update={"attribution_delay_days": attribution_delay_days})
        if attribution_delay_days is not None
        else None
    )
    return run_inspection_pipeline(
        report=report,
        data_source="offline_upload",
        reference_date=reference_date,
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
    try:
        report, source_tag = _erp_client(req.erp_mode).fetch_search_term_report(
            site=req.site, store_id=req.store_id
        )
    except (ErpClientError, SearchTermParseError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return run_inspection_pipeline(
        report=report,
        data_source=source_tag,
        reference_date=req.reference_date,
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
    reference_date: Annotated[date | None, Form()] = None,
    use_llm: Annotated[bool, Form()] = False,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> Response:
    """直接导出可用于亚马逊后台人工复核导入的 Bulk 操作草稿 CSV（UTF-8-SIG）。"""
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role, store_id=store_id)
    try:
        report = parse_search_term_report(
            await file.read(),
            site=site,
            filename=file.filename or "report.csv",
            store_id=store_id,
        )
    except (MissingRequiredColumnsError, SearchTermParseError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    eff_th, _, _ = get_effective_thresholds(DecisionStore().db)
    override_th = (
        eff_th.model_copy(update={"attribution_delay_days": attribution_delay_days})
        if attribution_delay_days is not None
        else None
    )
    insp = run_inspection_pipeline(
        report=report,
        data_source="offline_upload",
        reference_date=reference_date,
        thresholds=override_th,
        use_llm=use_llm,
        push_feishu=False,
        dry_run=True,
    )
    return Response(
        content=export_bulk_draft_csv(insp.bulk_drafts).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="bulk_draft_{report.site}.csv"'},
    )


@router.post("/actions/apply", response_model=ApplyActionsResponse)
def apply_ad_actions(
    req: ApplyActionsRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> ApplyActionsResponse:
    _resolve_id(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        require_mgr=not req.dry_run,
    )
    try:
        return ApplyActionsResponse(
            **_erp_client(req.erp_mode).submit_ad_actions(req.actions, dry_run=req.dry_run)
        )
    except ErpClientError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/decisions/action", response_model=WebDecisionActionResponse)
def submit_web_decision(
    req: WebDecisionActionRequest,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> WebDecisionActionResponse:
    """【企业前端审批入口】处理网页端确认/驳回/跳过，含服务端鉴权、二次熔断与执行回写。"""
    identity = _resolve_id(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role or req.operator_role,
        fallback_name=req.operator_name,
        store_id=req.store_id,
    )
    cat = (
        "bid_down"
        if req.action == "approve_bid_down"
        else ("harvest" if req.action == "approve_harvest" else "negative")
    )
    if req.action in {"approve", "approve_bid_down", "approve_harvest"}:
        cb = evaluate_circuit_breaker(
            action_category=cat,
            operator_role=identity.role,
            spend_share_pct=req.spend_share_pct,
            orders_7d=req.orders_7d,
            bid_change_pct=req.bid_change_pct,
            inventory_warning=req.inventory_warning,
        )
        if not cb.allowed:
            raise HTTPException(status_code=403, detail="；".join(cb.blocked_reasons))
    try:
        res = record_web_decision(
            action=req.action,
            card_id=req.card_id,
            item_id=req.item_id,
            search_term=req.search_term,
            match_type=req.match_type,
            campaign_id=req.campaign_id,
            ad_group_id=req.ad_group_id,
            target_id=req.target_id,
            asin=req.asin,
            site=req.site,
            store_id=req.store_id,
            spend_7d=req.spend_7d,
            currency=req.currency,
            old_bid=req.old_bid,
            new_bid=req.new_bid,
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
        db = DecisionStore().db
        try:
            receipt = execute_approved_action(
                client=_erp_client("live"),
                action_category=cat,
                campaign_id=req.campaign_id,
                search_term=req.search_term,
                match_type=req.match_type,
                ad_group_id=req.ad_group_id,
                target_id=req.target_id,
                new_bid=Decimal(req.new_bid) if req.new_bid else None,
                reason=req.reason_note or "企业工作台审批确认",
                dry_run=False,
            )
            executed_flag = bool(receipt.get("executed"))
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
    """【对齐审批状态】按审批状态过滤 Bulk 草稿并记录可追溯导出批次（默认排除已驳回/跳过）。"""
    identity = _resolve_id(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        fallback_name=req.operator_name,
        store_id=req.store_id,
    )
    store = DecisionStore()
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for d in store.db.list_decisions_for_card(req.card_id) if req.card_id else []:
        latest.setdefault(
            (str(d.get("campaign_id") or ""), normalize_term(str(d.get("search_term") or ""))), d
        )

    filtered: list[BulkDraftRow] = []
    linked_ids: list[int] = []
    for row in req.drafts:
        m = latest.get((row.campaign_name, normalize_term(row.keyword_or_asin_text)))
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
        elif m is None or act not in {"reject", "skip"}:
            filtered.append(row)
            if is_app and m is not None:
                linked_ids.append(int(m["id"]))

    filename = f"bulk_draft_{req.site.upper()}_{req.export_mode}.csv"
    batch_id = store.db.record_bulk_export_batch(
        store_id=req.store_id,
        site=req.site,
        card_id=req.card_id,
        operator_name=identity.user_name,
        export_mode=req.export_mode,
        row_count=len(filtered),
        decision_ids=linked_ids,
        csv_filename=filename,
    )
    return Response(
        content=export_bulk_draft_csv(filtered).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Batch-Id": batch_id,
            "X-Export-Row-Count": str(len(filtered)),
        },
    )


@router.get("/bulk/batches")
def list_bulk_batches(
    limit: int = 20,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    items = DecisionStore().db.list_bulk_export_batches(limit=max(1, min(limit, 100)))
    return {"items": items, "count": len(items)}


@router.get("/decisions/recent")
def list_recent_web_decisions(
    limit: int = 20,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    items = DecisionStore().list_recent_decisions(limit=max(1, min(limit, 100)))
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
def get_enterprise_strategy() -> StrategyConfigModel:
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
def get_enterprise_roi() -> dict[str, Any]:
    return DecisionStore().db.compute_roi_metrics()


@router.get("/enterprise/whitelist")
def list_enterprise_whitelist(site: str | None = None) -> dict[str, Any]:
    items = DecisionStore().db.list_active_whitelist(site=site)
    return {"items": items, "count": len(items)}


@router.delete("/enterprise/whitelist/{item_id}")
def delete_enterprise_whitelist(
    item_id: int,
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role, require_mgr=True)
    if not DecisionStore().db.delete_whitelist_item(item_id):
        raise HTTPException(status_code=404, detail=f"未找到白名单 ID={item_id}")
    return {"deleted": True, "id": item_id}


@router.get("/enterprise/routing")
def list_enterprise_routing() -> dict[str, Any]:
    items = DecisionStore().db.list_routing_rules()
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


@router.post("/enterprise/bad-cases/export")
def export_enterprise_bad_cases(
    x_session_token: Annotated[str, Header()] = "",
    x_operator_role: Annotated[str, Header()] = "operator",
) -> dict[str, Any]:
    _resolve_id(x_session_token=x_session_token, x_operator_role=x_operator_role)
    return export_bad_cases_to_evals(DecisionStore().db)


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
    DecisionStore().db.upsert_user_permission(
        open_id=open_id,
        user_name=str(payload.get("user_name") or open_id),
        role=str(payload.get("role") or "operator"),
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


@router.post("/inspect/dify", response_model=DifyInspectResponse)
async def inspect_for_dify(request: Request) -> DifyInspectResponse:
    """【Dify WebApp 入口】支持 JSON 与 Form-UrlEncoded（防止带引号 CSV 被截断）。"""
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
                notes=str(form.get("notes") or ""),
                use_llm=_parse_bool(form.get("use_llm"), True),
                push_feishu=_parse_bool(form.get("push_feishu"), False),
                dry_run=_parse_bool(form.get("dry_run"), True),
            )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Dify 请求参数解析失败：{exc}") from exc

    if req.offline_csv_text.strip():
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
    else:
        try:
            report, data_source = _erp_client(req.erp_mode).fetch_search_term_report(site=req.site)
        except (ErpClientError, SearchTermParseError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    insp = run_inspection_pipeline(
        report=report,
        data_source=data_source,
        thresholds=None,
        use_llm=req.use_llm,
        push_feishu=req.push_feishu,
        dry_run=req.dry_run,
    )
    return DifyInspectResponse(
        summary=insp.summary,
        markdown_report=render_markdown_report(insp, notes=req.notes),
        bulk_draft_count=len(insp.bulk_drafts),
        bulk_draft_csv_preview="\n".join(export_bulk_draft_csv(insp.bulk_drafts).splitlines()[:20]),
        decisions=insp.decisions,
        feishu_push_result=insp.feishu_push_result,
    )
