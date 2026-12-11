"""企业级 PPC 模块单测：SQLite/白名单/回滚、N-gram、FBA库存护栏、熔断器、RBAC 与 ROI。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import agents.ad_neg_keywords.decision_store as ds_mod
from agents.ad_neg_keywords.db import PpcEnterpriseDB
from agents.ad_neg_keywords.decision_store import (
    DecisionStore,
    record_web_decision,
    rollback_decision,
)
from agents.ad_neg_keywords.engine import aggregate_search_terms, prefilter_and_bucket
from agents.ad_neg_keywords.enterprise_service import (
    StrategyConfigModel,
    export_bad_cases_to_evals,
    get_effective_thresholds,
    resolve_feishu_route,
)
from agents.ad_neg_keywords.erp_context import load_erp_business_context
from agents.ad_neg_keywords.execution_guard import evaluate_circuit_breaker
from agents.ad_neg_keywords.models import AggregatedSearchTerm, CandidateBucket
from agents.ad_neg_keywords.ngram_analyzer import analyze_ngram_waste
from agents.ad_neg_keywords.product_cards import build_campaign_card_map, load_product_cards
from shared.api_entry import app
from shared.erp_clients.lingxing_client import LingxingAdsClient
from shared.excel_parsers import parse_search_term_report

client = TestClient(app)


def test_whitelist_reverse_filtering_and_rollback(tmp_path: Path) -> None:
    """驳回词写入白名单后，次日巡检应自动归入 WHITELIST_PROTECTED；已审批词支持一键回滚。"""
    store = DecisionStore(base_dir=tmp_path)
    res_rej = record_web_decision(
        action="reject",
        card_id="",
        item_id="neg_01",
        search_term="wired headphones 3.5mm jack",
        site="US",
        spend_7d="44.80",
        operator_name="运营A",
        store=store,
        dry_run=True,
    )
    assert res_rej["action"] == "reject"

    active_wl = store.db.list_active_whitelist(site="US")
    assert len(active_wl) == 1
    wl_terms = store.db.get_active_whitelist_terms("US")
    assert "wired headphones 3.5mm jack" in wl_terms

    # 验证 prefilter_and_bucket 自动跳过白名单词
    cards = load_product_cards()
    cmap = build_campaign_card_map(cards)
    term = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-US-SP-EARBUD-AUTO",
        customer_search_term="wired headphones 3.5mm jack",
        clicks=30,
        spend=Decimal("44.80"),
        orders_7d=0,
    )
    bucketed = prefilter_and_bucket([term], cmap, whitelisted_terms=wl_terms)
    assert bucketed[0].bucket == CandidateBucket.WHITELIST_PROTECTED

    # 验证 approve + ROI + 一键回滚
    res_app = record_web_decision(
        action="approve",
        card_id="",
        item_id="neg_02",
        search_term="ipad keyboard case",
        site="US",
        spend_7d="49.30",
        operator_name="运营A",
        store=store,
        dry_run=True,
    )
    roi_before = store.db.compute_roi_metrics()
    assert Decimal(roi_before["estimated_saved_7d"]) == Decimal("49.30")

    rb = rollback_decision(
        decision_id=int(res_app["decision_id"]),
        operator_name="组长",
        dry_run=True,
        store=store,
    )
    assert rb["dry_run"] is True
    roi_after = store.db.compute_roi_metrics()
    assert roi_after["rolled_back_count"] == 1
    assert Decimal(roi_after["estimated_saved_7d"]) == Decimal("0.00")


def test_ngram_analyzer_catches_distributed_zero_order_waste() -> None:
    """多个低点击零单长尾词共享同一垃圾词根时，N-gram 引擎应聚合并预警。"""
    terms = [
        AggregatedSearchTerm(
            site="US",
            currency="USD",
            campaign_name="CMP-1",
            customer_search_term="cheap plastic earbuds",
            clicks=3,
            spend=Decimal("4.50"),
            orders_7d=0,
        ),
        AggregatedSearchTerm(
            site="US",
            currency="USD",
            campaign_name="CMP-1",
            customer_search_term="cheap wired earphones",
            clicks=3,
            spend=Decimal("4.20"),
            orders_7d=0,
        ),
        AggregatedSearchTerm(
            site="US",
            currency="USD",
            campaign_name="CMP-1",
            customer_search_term="anc wireless earbuds",
            clicks=25,
            spend=Decimal("30.00"),
            orders_7d=8,
        ),
    ]
    findings = analyze_ngram_waste(terms)
    grams = {f.ngram: f for f in findings}
    assert "cheap" in grams
    assert grams["cheap"].zero_order_term_count == 2
    assert grams["cheap"].total_clicks == 6
    assert grams["cheap"].total_spend == Decimal("8.70")
    assert "earbuds" not in grams  # earbuds 有 8 单转化，不应被误判为零单词根


def test_erp_inventory_guard_and_circuit_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 FBA 低库存预警联动护栏与二次安全熔断器。"""
    cli = LingxingAdsClient(mode="mock")
    monkeypatch.setattr(
        cli,
        "fetch_products",
        lambda: [{"asin": "B09NEW9999", "sku": "CB-NEW", "title_cn": "新品测试"}],
    )
    monkeypatch.setattr(
        cli,
        "fetch_fba_inventory",
        lambda: [
            {
                "asin": "B09X8899AA",
                "sku": "CB-EARBUD-PRO-BLK",
                "warehouse_country": "US",
                "available_qty": 14,
                "in_transit_qty": 0,
                "safety_stock": 150,
                "is_below_safety_stock": 1,
            }
        ],
    )
    monkeypatch.setattr(
        cli, "fetch_profit_report", lambda: {"by_store": [{"site": "US", "net_margin_pct": 45.68}]}
    )
    monkeypatch.setattr(cli, "fetch_ad_targets", lambda: [])

    ctx = load_erp_business_context(cli, load_product_cards())
    assert "B09X8899AA" in ctx.inventory_by_asin
    assert ctx.inventory_by_asin["B09X8899AA"].is_below_safety_stock is True
    assert len(ctx.inventory_alerts) == 1
    assert any(c.asin == "B09NEW9999" for c in ctx.cards)

    # 二次熔断器验证
    cb_neg_orders = evaluate_circuit_breaker(
        action_category="negative", operator_role="manager", orders_7d=2
    )
    assert cb_neg_orders.allowed is False

    cb_op_high_spend = evaluate_circuit_breaker(
        action_category="negative", operator_role="operator", spend_share_pct=Decimal("30.00")
    )
    assert cb_op_high_spend.allowed is False
    assert cb_op_high_spend.requires_manager_approval is True

    cb_mgr_high_spend = evaluate_circuit_breaker(
        action_category="negative", operator_role="manager", spend_share_pct=Decimal("30.00")
    )
    assert cb_mgr_high_spend.allowed is True

    cb_inv_harvest = evaluate_circuit_breaker(
        action_category="harvest",
        operator_role="operator",
        inventory_warning="FBA仅剩14件",
    )
    assert cb_inv_harvest.allowed is False


def test_promo_mode_routing_and_enterprise_apis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证大促模式、RBAC 权限拦截、分群路由、Bad Case 导出及企业前端页面。"""
    db = PpcEnterpriseDB(tmp_path / "ent.db")
    db.save_strategy_config(StrategyConfigModel(promo_mode_enabled=True).model_dump(mode="json"))
    th, promo_active, _ = get_effective_thresholds(db)
    assert promo_active is True
    assert th.attribution_delay_days >= 5
    assert th.min_clicks >= 20

    db.upsert_routing_rule(
        site="DE",
        scope_key="*",
        owner_name="德国组长",
        owner_open_id="ou_de_01",
        feishu_chat_id="oc_de_group",
    )
    chat_id, owner, oid = resolve_feishu_route(
        site="DE", asins=["B09P4433CC"], db=db, default_chat_id="oc_default"
    )
    assert chat_id == "oc_de_group"
    assert owner == "德国组长"
    assert oid == "ou_de_01"

    db.add_bad_case(
        site="US", search_term="test term", ai_decision="negative", operator_reason="误判"
    )
    exp = export_bad_cases_to_evals(db, out_path=tmp_path / "bad_cases.csv")
    assert exp["exported_count"] == 1
    assert (tmp_path / "bad_cases.csv").exists()

    # REST API RBAC 校验与前端页面校验
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    r_forbidden = client.put(
        "/api/v1/ad-neg-keywords/enterprise/strategy",
        headers={"X-Operator-Role": "operator"},
        json={"promo_mode_enabled": True},
    )
    assert r_forbidden.status_code == 403

    r_ok = client.put(
        "/api/v1/ad-neg-keywords/enterprise/strategy",
        headers={"X-Operator-Role": "manager"},
        json={"promo_mode_enabled": True, "updated_by": "组长"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["promo_mode_enabled"] is True

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "Listing 合规优化" in r_home.text
    assert "FBA 断货预警" in r_home.text
    assert "买家售后助手" in r_home.text

    # 验证 40 条样本在普通模式下仍可正常聚合
    rep = parse_search_term_report(
        Path(__file__).resolve().parent.parent
        / "agents"
        / "ad_neg_keywords"
        / "evals"
        / "samples"
        / "01_US_Sponsored_Products_Search_Term_Report.csv",
        site="US",
    )
    agg = aggregate_search_terms(rep, reference_date=date(2026, 12, 10))
    assert len(agg.terms) > 0


def test_scheduler_triggers_on_time_and_retries_only_failed_sites(tmp_path: Path) -> None:
    """修复后调度循环在 08:30 到点必触发，且部分站点失败时仅同日重跑失败站点。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from agents.ad_neg_keywords.scheduler import run_scheduled_cycle, serve_forever, should_run_now
    from shared.config import WorkspaceSettings

    tz = ZoneInfo("Asia/Shanghai")
    at_0830 = datetime(2026, 12, 11, 8, 30, 0, tzinfo=tz)
    assert should_run_now(at_0830, 8, 30, completed_sites=set(), target_sites=["US", "DE"])

    runs: list[list[str]] = []

    def _partial_runner(*, sites: list[str], **kwargs: object) -> list[dict[str, object]]:
        runs.append(list(sites))
        if len(runs) == 1:
            return [
                {"site": "US", "status": "ok"},
                {"site": "DE", "status": "error", "error": "timeout"},
            ]
        return [{"site": s, "status": "ok"} for s in sites]

    cfg = WorkspaceSettings(
        ppc_daily_schedule_enabled=True,
        ppc_daily_run_time="08:30",
        ppc_daily_timezone="Asia/Shanghai",
        ppc_daily_sites="US,DE",
        ppc_daily_live_push=False,
    )
    lock_file = tmp_path / ".sched_lock.json"
    serve_forever(
        settings=cfg,
        lock_path=lock_file,
        poll_interval_seconds=0.01,
        now_fn=lambda: at_0830,
        runner=_partial_runner,
        max_loops=1,
    )
    assert runs == [["US", "DE"]]

    # 同日再次触发，应仅重跑失败的 DE 站点
    retry_res = run_scheduled_cycle(
        settings=cfg,
        now=datetime(2026, 12, 11, 8, 35, tzinfo=tz),
        lock_path=lock_file,
        runner=_partial_runner,
    )
    assert retry_res["skipped"] is False
    assert retry_res["sites"] == ["DE"]
    assert retry_res["completed_sites"] == ["DE", "US"]


def test_erp_and_llm_degradation_warnings_surface_in_report_and_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ERP 辅助接口失败与大模型异常不得静默吞掉，必须透出告警到报告与飞书卡片。"""
    import httpx

    from agents.ad_neg_keywords.semantic_classifier import SearchTermSemanticClassifier
    from shared.config import WorkspaceSettings
    from shared.feishu_push.cards import build_ppc_inspection_card

    cli = LingxingAdsClient(mode="live")
    monkeypatch.setattr(cli, "_fetch_access_token", lambda: ("X-Access-Token", "tok"))

    def _boom(*args: object, **kwargs: object) -> object:
        raise httpx.ConnectError("ERP 503")

    monkeypatch.setattr(httpx, "get", _boom)
    ctx = load_erp_business_context(cli, load_product_cards())
    assert len(ctx.degraded_warnings) == 4
    assert any("FBA库存" in w for w in ctx.degraded_warnings)

    settings = WorkspaceSettings(
        primary_llm_api_key="sk-test-valid-key",
        fallback_llm_api_key="",
    )
    clf = SearchTermSemanticClassifier(settings=settings)
    monkeypatch.setattr(
        clf,
        "_call_openai_compatible",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("LLM timeout")),
    )
    _, _, llm_mode = clf.classify_terms(
        [
            AggregatedSearchTerm(
                site="US",
                currency="USD",
                campaign_name="CMP-US-SP-EARBUD-AUTO",
                customer_search_term="wired headphones",
                clicks=20,
                spend=Decimal("25.00"),
                orders_7d=0,
                bucket=CandidateBucket.ZERO_ORDER_CANDIDATE,
            )
        ],
        campaign_card_map={},
        use_llm=True,
    )
    assert llm_mode == "rule_fallback"
    assert any("降级" in w for w in clf.last_warnings)

    card = build_ppc_inspection_card(
        site="US",
        currency="USD",
        reference_date="2026-12-10",
        cutoff_date="2026-12-07",
        total_settled_spend="25.00",
        negative_items=[],
        bid_down_items=[],
        harvest_items=[],
        degraded_warnings=ctx.degraded_warnings[:2] + clf.last_warnings,
    )
    card_md = "\n".join(
        el.get("content", "")
        for el in card["card"]["body"]["elements"]
        if el.get("tag") == "markdown"
    )
    assert "系统降级告警" in card_md
    assert "FBA库存" in card_md


def test_store_and_campaign_isolation_and_live_erp_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证店铺+活动级白名单隔离，以及实时 ERP 模式按站点当天算归因截止日。"""
    from agents.ad_neg_keywords.tools_api import run_inspection_pipeline
    from shared.domain_rules.marketplace import site_today
    from shared.excel_parsers import parse_search_term_report

    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    store = DecisionStore(base_dir=tmp_path)

    # 仅在 store_a / CMP-1 驳回该词，不得污染 store_a / CMP-2 或 store_b / CMP-1
    store.db.add_whitelist(
        site="US",
        store_id="store_a",
        campaign_id="CMP-1",
        search_term="noise earbuds",
        operator_name="运营A",
    )
    entries_a = store.db.get_active_whitelist_entries("US", store_id="store_a")
    entries_b = store.db.get_active_whitelist_entries("US", store_id="store_b")

    t_a1 = AggregatedSearchTerm(
        site="US",
        store_id="store_a",
        currency="USD",
        campaign_name="CMP-1",
        customer_search_term="noise earbuds",
        clicks=15,
        spend=Decimal("20.00"),
        orders_7d=0,
    )
    t_a2 = t_a1.model_copy(update={"campaign_name": "CMP-2"})
    t_b1 = t_a1.model_copy(update={"store_id": "store_b"})

    b_a = prefilter_and_bucket([t_a1, t_a2], {}, whitelisted_entries=entries_a)
    b_b = prefilter_and_bucket([t_b1], {}, whitelisted_entries=entries_b)
    assert b_a[0].bucket == CandidateBucket.WHITELIST_PROTECTED
    assert b_a[1].bucket == CandidateBucket.ZERO_ORDER_CANDIDATE
    assert b_b[0].bucket == CandidateBucket.ZERO_ORDER_CANDIDATE

    # 验证 erp_live 默认使用 site_today(site) 作为基准日，不再误用报表 max_date
    de_csv = (
        "Date,Currency,Campaign Name,Customer Search Term,"
        "Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)\n"
        '2026-12-06,EUR,CMP-DE-1,hundefutter trockenfutter 15kg,100,24,"33,60 €","0,00 €",0\n'
        '2026-12-08,EUR,CMP-DE-1,katze spielzeug,50,5,"6,00 €","0,00 €",0\n'
    ).encode()
    rep = parse_search_term_report(de_csv, site="DE", filename="de_live.csv")
    insp = run_inspection_pipeline(
        report=rep,
        data_source="erp_live",
        use_llm=False,
        push_feishu=False,
        dry_run=True,
    )
    assert insp.summary.reference_date == site_today("DE")


def test_server_auth_bulk_export_live_execution_and_multicurrency_roi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证服务端会话鉴权、Bulk 过滤导出留痕、Live 执行状态回写与多币种 ROI 隔离。"""
    import agents.ad_neg_keywords.tools_api as api_mod
    from agents.ad_neg_keywords.models import BulkDraftRow
    from shared.config import WorkspaceSettings
    from shared.feishu_push.app_bot import FeishuAppBot

    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    store = DecisionStore(base_dir=tmp_path)

    # 1. 服务端会话覆盖客户端伪造的 X-Operator-Role，并校验店铺权限
    sess_tok = store.db.create_auth_session(
        user_name="普通员工",
        role="operator",
        open_id="ou_op_1",
        allowed_stores=["store_a"],
    )
    r_spoof = client.put(
        "/api/v1/ad-neg-keywords/enterprise/strategy",
        headers={"X-Session-Token": sess_tok, "X-Operator-Role": "admin"},
        json={"promo_mode_enabled": True},
    )
    assert r_spoof.status_code == 403

    r_store_denied = client.post(
        "/api/v1/ad-neg-keywords/inspect/erp",
        headers={"X-Session-Token": sess_tok},
        json={"site": "US", "store_id": "store_b", "erp_mode": "mock", "use_llm": False},
    )
    assert r_store_denied.status_code == 403

    # 生产环境无有效 session 时拒绝访问
    monkeypatch.setattr(
        api_mod,
        "get_settings",
        lambda: WorkspaceSettings(app_env="production"),
    )
    r_prod_unauth = client.put(
        "/api/v1/ad-neg-keywords/enterprise/strategy",
        headers={"X-Operator-Role": "admin"},
        json={"promo_mode_enabled": True},
    )
    assert r_prod_unauth.status_code == 403
    monkeypatch.setattr(api_mod, "get_settings", lambda: WorkspaceSettings(app_env="development"))

    # 2. 卡片快照 + 网页端审批同步回刷飞书卡片 + Bulk 导出过滤驳回词
    card_id = "ppc_US_2026-12-10_sync01"
    store.save_card_snapshot(
        card_id,
        {
            "site": "US",
            "store_id": "store_a",
            "currency": "USD",
            "reference_date": "2026-12-10",
            "cutoff_date": "2026-12-07",
            "total_settled_spend": "80.00",
            "negative_items": [
                {"item_id": "neg_01", "term": "bad term", "spend": "30.00"},
                {"item_id": "neg_02", "term": "good term", "spend": "50.00"},
            ],
            "bid_down_items": [],
            "harvest_items": [],
            "card_id": card_id,
        },
        store_id="store_a",
    )
    store.db.set_card_feishu_message(card_id, "om_sync_msg_01", "oc_chat_01")

    patched_msgs: list[str] = []
    monkeypatch.setattr(
        FeishuAppBot,
        "patch_card",
        lambda self, message_id, card_payload, dry_run=True: (
            patched_msgs.append(message_id) or {"patched": True, "message_id": message_id}
        ),
    )

    r_app = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        json={
            "action": "approve",
            "card_id": card_id,
            "item_id": "neg_01",
            "search_term": "bad term",
            "campaign_id": "CMP-1",
            "site": "US",
            "store_id": "store_a",
            "spend_7d": "30.00",
            "currency": "USD",
            "dry_run": True,
        },
    )
    assert r_app.status_code == 200
    assert r_app.json()["feishu_synced"] is True
    assert patched_msgs == ["om_sync_msg_01"]

    r_rej = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        json={
            "action": "reject",
            "card_id": card_id,
            "item_id": "neg_02",
            "search_term": "good term",
            "campaign_id": "CMP-1",
            "site": "US",
            "store_id": "store_a",
            "spend_7d": "50.00",
            "currency": "USD",
            "dry_run": True,
        },
    )
    assert r_rej.status_code == 200

    drafts = [
        BulkDraftRow(
            entity="Campaign Negative Keyword",
            campaign_name="CMP-1",
            keyword_or_asin_text="bad term",
            match_type="Negative Exact",
        ).model_dump(),
        BulkDraftRow(
            entity="Campaign Negative Keyword",
            campaign_name="CMP-1",
            keyword_or_asin_text="good term",
            match_type="Negative Exact",
        ).model_dump(),
    ]
    r_bulk = client.post(
        "/api/v1/ad-neg-keywords/bulk/export",
        json={
            "card_id": card_id,
            "site": "US",
            "store_id": "store_a",
            "export_mode": "exclude_rejected",
            "drafts": drafts,
        },
    )
    assert r_bulk.status_code == 200
    assert "bad term" in r_bulk.text
    assert "good term" not in r_bulk.text
    assert r_bulk.headers.get("X-Export-Batch-Id", "").startswith("bulk_US_")

    # 3. Live 执行状态回写与失败留痕 + 多币种 ROI 不混加
    monkeypatch.setattr(
        api_mod,
        "execute_approved_action",
        lambda **kwargs: {"executed": True, "dry_run": False},
    )
    r_live = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        json={
            "action": "approve",
            "card_id": "",
            "item_id": "neg_live_01",
            "search_term": "live term",
            "campaign_id": "CMP-DE-1",
            "site": "DE",
            "store_id": "store_a",
            "spend_7d": "20.00",
            "currency": "EUR",
            "dry_run": False,
        },
    )
    assert r_live.status_code == 200
    assert r_live.json()["execution_status"] == "executed"

    roi = store.db.compute_roi_metrics()
    assert roi["multi_currency"] is True
    assert roi["estimated_saved_7d"] is None
    assert roi["by_currency"]["USD"]["simulated_approved_7d"] == "30.00"
    assert roi["by_currency"]["USD"]["live_executed_7d"] == "0.00"
    assert roi["by_currency"]["EUR"]["live_executed_7d"] == "20.00"


def test_frontend_api_paths_match_backend_routes_and_no_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 回归门禁：index.html 中所有 apiJson/fetch 路径拼接后必须全部命中后端路由，严禁 404。"""
    import re

    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    html_path = (
        Path(__file__).resolve().parent.parent / "agents" / "ad_neg_keywords" / "web" / "index.html"
    )
    html = html_path.read_text(encoding="utf-8")
    # 必须修复 apiJson 前缀逻辑，不得再用 path.startsWith("/") 直接跳过 API 前缀
    assert 'path.startsWith("/") ? path : `${API}${path}`' not in html

    api_prefix = "/api/v1/ad-neg-keywords"
    calls = re.findall(r'apiJson\(\s*["\']([^"\']+)["\']', html)
    assert len(calls) >= 6
    for raw_path in calls:
        full_path = raw_path if raw_path == "/health" else f"{api_prefix}{raw_path}"
        if "?" in full_path:
            full_path = full_path.split("?", 1)[0]
        # 用 GET 探测 GET 路由、OPTIONS/POST 空体探测非 GET 路由，确认均不为 404
        r_get = client.get(full_path)
        if r_get.status_code == 405:
            r_post = client.post(full_path, json={})
            assert r_post.status_code != 404, f"{full_path} 返回 404"
        else:
            assert r_get.status_code != 404, f"{full_path} 返回 404"


def test_circuit_breaker_live_params_rollback_reapprove_and_promo_across_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证熔断器真实指标拦截、卡片回调熔断、回滚重审不报 500、大促策略全入口生效与多店铺路由。"""
    import agents.ad_neg_keywords.tools_api as api_mod
    from agents.ad_neg_keywords.decision_store import process_card_action
    from shared.config import WorkspaceSettings

    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    store = DecisionStore(base_dir=tmp_path)

    # 1. /decisions/action 必须将真实指标传给熔断器：有订单禁止否词，高花费/大降幅需组长权限
    r_orders = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        headers={"X-Operator-Role": "manager"},
        json={
            "action": "approve",
            "item_id": "neg_01",
            "search_term": "converting keyword",
            "orders_7d": 2,
            "site": "US",
        },
    )
    assert r_orders.status_code == 403
    assert "出单" in r_orders.json()["detail"]

    r_high_share = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        headers={"X-Operator-Role": "operator"},
        json={
            "action": "approve",
            "item_id": "neg_02",
            "search_term": "big spend term",
            "spend_share_pct": "32.00",
            "site": "US",
        },
    )
    assert r_high_share.status_code == 403

    # 2. 飞书卡片回调也必须执行熔断器拦截与店铺权限校验
    card_id = "ppc_US_2026-12-11_cb01"
    store.save_card_snapshot(
        card_id,
        {
            "site": "US",
            "store_id": "store_a",
            "currency": "USD",
            "reference_date": "2026-12-11",
            "cutoff_date": "2026-12-08",
            "total_settled_spend": "100.00",
            "negative_items": [
                {
                    "item_id": "neg_01",
                    "term": "has order term",
                    "orders": "3",
                    "spend_share_pct": "10.00",
                },
                {
                    "item_id": "neg_02",
                    "term": "bad term",
                    "orders": "0",
                    "spend_share_pct": "5.00",
                },
            ],
            "bid_down_items": [],
            "harvest_items": [],
            "card_id": card_id,
        },
        store_id="store_a",
    )
    toast_cb, _ = process_card_action(
        action_value={
            "action": "approve",
            "card_id": card_id,
            "item_id": "neg_01",
            "search_term": "has order term",
        },
        operator_name="飞书运营",
        store=store,
    )
    assert toast_cb["type"] == "error"

    # 3. 同一卡片词条审批 -> 重复提交返回 409 -> 回滚后允许重新审批（不再报 500）
    r_ok = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        json={
            "action": "approve",
            "card_id": card_id,
            "item_id": "neg_02",
            "search_term": "bad term",
            "site": "US",
            "store_id": "store_a",
        },
    )
    assert r_ok.status_code == 200
    dec_id = r_ok.json()["decision_id"]

    # 直接绕过 snapshot 缓存尝试重复插同 card_id+item_id 必须返回 409 而非 500
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(DecisionStore, "get_card_snapshot", lambda self, cid: None)
        r_dup = client.post(
            "/api/v1/ad-neg-keywords/decisions/action",
            json={
                "action": "approve",
                "card_id": card_id,
                "item_id": "neg_02",
                "search_term": "bad term",
                "site": "US",
                "store_id": "store_a",
            },
        )
        assert r_dup.status_code == 409

    r_rb = client.post(
        f"/api/v1/ad-neg-keywords/decisions/{dec_id}/rollback?dry_run=true",
        headers={"X-Operator-Role": "operator"},
    )
    assert r_rb.status_code == 200

    # 回滚后允许对同一 (card_id, item_id) 重新审批落库
    new_dec_id = store.db.insert_decision(
        {
            "card_id": card_id,
            "item_id": "neg_02",
            "store_id": "store_a",
            "site": "US",
            "action_category": "negative",
            "action": "approve",
            "operator": "组长",
            "search_term": "bad term",
        }
    )
    assert new_dec_id > dec_id

    # 4. 大促策略在 /inspect/erp 与 /inspect/dify 必须生效（不再被 InspectionThresholds() 覆盖）
    store.db.save_strategy_config(
        StrategyConfigModel(promo_mode_enabled=True, whitelist_cooldown_days=21).model_dump(
            mode="json"
        )
    )
    r_erp = client.post(
        "/api/v1/ad-neg-keywords/inspect/erp",
        json={"site": "US", "store_id": "store_a", "erp_mode": "mock", "use_llm": False},
    )
    assert r_erp.status_code == 200
    assert r_erp.json()["promo_mode_active"] is True
    assert r_erp.json()["summary"]["store_id"] == "store_a"

    csv_txt = (
        "Date,Campaign Name,Customer Search Term,Impressions,Clicks,Spend,"
        "7 Day Total Sales,7 Day Total Orders (#)\n"
        "2026-12-01,CMP-1,test term,100,15,20.00,0,0\n"
    )
    r_dify = client.post(
        "/api/v1/ad-neg-keywords/inspect/dify",
        data={"site": "US", "offline_csv_text": csv_txt, "use_llm": "false"},
    )
    assert r_dify.status_code == 200
    # 大促模式 min_clicks=20，15 点击应归入暂不处理，且归因延迟 5 天
    assert r_dify.json()["decisions"][0]["decision"] == "暂不处理"

    # 5. 多店铺 routing_rules 互不覆盖
    store.db.upsert_routing_rule(
        store_id="store_a",
        site="US",
        scope_key="*",
        owner_name="A店长",
        owner_open_id="ou_a",
        feishu_chat_id="oc_a",
    )
    store.db.upsert_routing_rule(
        store_id="store_b",
        site="US",
        scope_key="*",
        owner_name="B店长",
        owner_open_id="ou_b",
        feishu_chat_id="oc_b",
    )
    c_a, o_a, _ = resolve_feishu_route(
        site="US", asins=[], db=store.db, default_chat_id="oc_def", store_id="store_a"
    )
    c_b, o_b, _ = resolve_feishu_route(
        site="US", asins=[], db=store.db, default_chat_id="oc_def", store_id="store_b"
    )
    assert (c_a, o_a) == ("oc_a", "A店长")
    assert (c_b, o_b) == ("oc_b", "B店长")

    # 6. 出价回滚必须透传 old_bid 且全程无 float()
    monkeypatch.setattr(api_mod, "get_settings", lambda: WorkspaceSettings(app_env="development"))
    r_bid = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        json={
            "action": "approve_bid_down",
            "item_id": "bid_01",
            "search_term": "expensive term",
            "campaign_id": "CMP-1",
            "target_id": "tgt_1",
            "old_bid": "1.50",
            "new_bid": "1.20",
            "site": "US",
        },
    )
    assert r_bid.status_code == 200
    bid_dec = store.db.get_decision(int(r_bid.json()["decision_id"]))
    assert bid_dec is not None and bid_dec["old_bid"] == "1.50"

    seen_old_bids: list[object] = []

    class _FakeCli:
        def adjust_target_bid(
            self, *, target_id: str, new_bid: Decimal, reason: str, dry_run: bool
        ) -> dict[str, object]:
            seen_old_bids.append(new_bid)
            return {"executed": True}

    store.db.update_decision_execution(
        int(bid_dec["id"]), executed=True, execution_status="executed"
    )
    rb_bid = rollback_decision(
        decision_id=int(bid_dec["id"]),
        operator_name="组长",
        dry_run=False,
        store=store,
        erp_client=_FakeCli(),  # type: ignore[arg-type]
    )
    assert rb_bid["executed"] is True
    assert seen_old_bids == [Decimal("1.50")]
