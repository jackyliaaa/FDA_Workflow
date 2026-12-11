"""亚马逊 PPC 搜索词巡检 Agent（ad_neg_keywords）确定性逻辑与 FastAPI 接口测试。"""

from __future__ import annotations

import csv
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from fastapi.testclient import TestClient

from agents.ad_neg_keywords.daily_job import run_daily_inspection
from agents.ad_neg_keywords.decision_store import DecisionStore, process_card_action
from agents.ad_neg_keywords.engine import aggregate_search_terms, prefilter_and_bucket
from agents.ad_neg_keywords.models import (
    AggregatedSearchTerm,
    CandidateBucket,
    DecisionType,
    InspectionThresholds,
)
from agents.ad_neg_keywords.product_cards import (
    build_asin_card_map,
    build_campaign_card_map,
    load_product_cards,
)
from agents.ad_neg_keywords.scheduler import (
    next_run_datetime,
    parse_hhmm,
    parse_sites_csv,
    run_scheduled_cycle,
)
from agents.ad_neg_keywords.semantic_classifier import SearchTermSemanticClassifier
from shared.api_entry import app
from shared.config import WorkspaceSettings
from shared.excel_parsers import parse_search_term_report
from shared.feishu_push import build_multi_site_ppc_card, count_card_components

AGENT_DIR = Path(__file__).resolve().parent.parent / "agents" / "ad_neg_keywords"
SAMPLES_DIR = AGENT_DIR / "evals" / "samples"
client = TestClient(app)


def test_product_attribute_cards_loading() -> None:
    """验证 3 个 ASIN 与 4 个关联 Campaign 属性卡加载准确。"""
    cards = load_product_cards(SAMPLES_DIR / "04_Product_Attribute_Cards.md")
    assert len(cards) == 3
    cmap = build_campaign_card_map(cards)
    assert cmap["CMP-US-SP-EARBUD-AUTO"].asin == "B09X8899AA"
    assert cmap["CMP-US-SP-MECHKB-BROAD"].target_acos_pct == Decimal("28")
    assert cmap["CMP-DE-SP-PETFEEDER-MAN"].currency == "EUR"


def test_settled_aggregation_matches_40_eval_rows_100_percent() -> None:
    """AC-001：剔除近 3 天(>2026-12-07)后，40 条标准答案集指标必须 100% 精确一致。"""
    th = InspectionThresholds(attribution_delay_days=3)
    agg_map = {}
    for site, fn in [
        ("US", "01_US_Sponsored_Products_Search_Term_Report.csv"),
        ("DE", "02_DE_Sponsored_Products_Search_Term_Report_EU.csv"),
        ("JP", "03_JP_Sponsored_Products_Search_Term_Report_SJIS.csv"),
    ]:
        report = parse_search_term_report(SAMPLES_DIR / fn, site=site)
        agg = aggregate_search_terms(report, reference_date=date(2026, 12, 10), thresholds=th)
        for term in agg.terms:
            agg_map[(term.site, term.campaign_name, term.customer_search_term)] = term

    with (SAMPLES_DIR / "05_Historical_Manual_Decisions_Eval.csv").open(
        "r", encoding="utf-8-sig", newline=""
    ) as f:
        eval_rows = list(csv.DictReader(f))

    assert len(eval_rows) == 40
    for row in eval_rows:
        key = (row["site"], row["campaign_name"], row["customer_search_term"])
        got = agg_map[key]
        assert got.clicks == int(row["settled_clicks"])
        assert got.spend == Decimal(row["settled_spend"])
        assert got.orders_7d == int(row["settled_orders_7d"])
        got_acos = f"{got.acos_pct}%" if got.acos_pct is not None else "N/A(0转化)"
        assert got_acos == row["settled_acos_pct"]


def test_attribution_trap_and_low_click_protection() -> None:
    """AC-002 & AC-003：近 72h 归因延迟保护词与低点击/零点击词严禁误杀。"""
    th = InspectionThresholds(attribution_delay_days=3)
    cards = load_product_cards(SAMPLES_DIR / "04_Product_Attribute_Cards.md")
    cmap = build_campaign_card_map(cards)

    report = parse_search_term_report(
        SAMPLES_DIR / "01_US_Sponsored_Products_Search_Term_Report.csv", site="US"
    )
    agg = aggregate_search_terms(report, reference_date=date(2026, 12, 10), thresholds=th)
    bucketed = prefilter_and_bucket(agg.terms, cmap, thresholds=th)
    by_term = {(t.campaign_name, t.customer_search_term): t for t in bucketed}

    trap_term = by_term[("CMP-US-SP-EARBUD-EXACT", "noise cancelling earbuds for airplane")]
    assert trap_term.attribution_trap_warning is True
    assert trap_term.bucket == CandidateBucket.HEALTHY_HOLD

    zero_click_term = by_term[("CMP-US-SP-EARBUD-AUTO", "bluetooth headphones over ear")]
    assert zero_click_term.clicks == 0
    assert zero_click_term.cpc is None
    assert zero_click_term.bucket == CandidateBucket.INSUFFICIENT_DATA

    # AUTO 广告跑出的高转化低 ACOS 长尾词（EVAL-027）即使近 3 天未出单也应正常进入提词拓词
    auto_harvest = by_term[("CMP-US-SP-EARBUD-AUTO", "active noise cancelling earbuds small ears")]
    assert auto_harvest.bucket == CandidateBucket.HARVEST_CANDIDATE


def test_asin_fallback_matching_for_custom_campaign_names() -> None:
    """当 ERP 报表 Campaign 名称不同于属性卡配置时，应通过 ASIN 兜底匹配属性卡。"""
    cards = load_product_cards(SAMPLES_DIR / "04_Product_Attribute_Cards.md")
    cmap = build_campaign_card_map(cards)
    amap = build_asin_card_map(cards)
    csv_bytes = (
        b"Date,Currency,Campaign Name,SKU,ASIN,Match Type,Customer Search Term,"
        b"Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)\n"
        b"2026-12-01,USD,US-SP-EarbudPro-Custom,CB-EARBUD-PRO-BLK,B09X8899AA,AUTO,"
        b"soundwave anc earbuds,500,20,$18.00,$300.00,6\n"
    )
    report = parse_search_term_report(csv_bytes, site="US", filename="erp_custom.csv")
    agg = aggregate_search_terms(report, reference_date=date(2026, 12, 10))
    bucketed = prefilter_and_bucket(agg.terms, cmap, asin_card_map=amap)
    assert bucketed[0].asin == "B09X8899AA"
    assert bucketed[0].bucket == CandidateBucket.BRAND_PROTECTED


def test_fastapi_upload_erp_bulk_and_dry_run_apply() -> None:
    """验证离线上传、Mock ERP、Bulk CSV 下载与写保护默认 dry_run=True。"""
    health = client.get("/health")
    assert health.status_code == 200

    # 1. 离线上传保底入口（德国站 CP1252）
    de_bytes = (SAMPLES_DIR / "02_DE_Sponsored_Products_Search_Term_Report_EU.csv").read_bytes()
    resp_up = client.post(
        "/api/v1/ad-neg-keywords/inspect/upload",
        data={
            "site": "DE",
            "attribution_delay_days": "3",
            "reference_date": "2026-12-10",
            "use_llm": "false",
            "push_feishu": "true",
            "dry_run": "true",
        },
        files={"file": ("de_report.csv", de_bytes, "text/csv")},
    )
    assert resp_up.status_code == 200
    body_up = resp_up.json()
    assert body_up["summary"]["site"] == "DE"
    assert body_up["summary"]["data_source"] == "offline_upload"
    assert body_up["feishu_push_result"]["dry_run"] is True
    assert body_up["feishu_push_result"]["sent"] is False

    # 2. Mock ERP 入口（日本站）
    resp_erp = client.post(
        "/api/v1/ad-neg-keywords/inspect/erp",
        json={"site": "JP", "erp_mode": "mock", "use_llm": False, "dry_run": True},
    )
    assert resp_erp.status_code == 200
    assert resp_erp.json()["summary"]["site"] == "JP"
    assert resp_erp.json()["summary"]["data_source"] == "erp_mock"

    # 3. Bulk CSV 导出
    resp_csv = client.post(
        "/api/v1/ad-neg-keywords/inspect/bulk-csv",
        data={"site": "DE", "reference_date": "2026-12-10", "use_llm": "false"},
        files={"file": ("de_report.csv", de_bytes, "text/csv")},
    )
    assert resp_csv.status_code == 200
    assert "Campaign Negative Keyword" in resp_csv.text

    # 4. 写保护默认 dry_run=True
    resp_apply = client.post(
        "/api/v1/ad-neg-keywords/actions/apply",
        json={
            "site": "US",
            "actions": [
                {
                    "campaign": "CMP-US-SP-EARBUD-AUTO",
                    "term": "wired headphones 3.5mm jack",
                    "decision": DecisionType.EXACT_NEGATIVE.value,
                }
            ],
        },
    )
    assert resp_apply.status_code == 200
    apply_data = resp_apply.json()
    assert apply_data["dry_run"] is True
    assert apply_data["executed"] is False
    assert len(apply_data["idempotency_key"]) == 24


def test_workflow_yaml_valid_dify_schema() -> None:
    """校验 workflow.yml 为合法 YAML 且对齐 Dify 0.7.0 四节点薄壳 Schema。"""
    wf = yaml.safe_load((AGENT_DIR / "workflow.yml").read_text(encoding="utf-8"))
    assert wf["version"] == "0.7.0"
    assert wf["app"]["mode"] == "workflow"
    node_ids = [n["id"] for n in wf["workflow"]["graph"]["nodes"]]
    assert node_ids == ["start_node", "deterministic_tool_node", "llm_summary_node", "end_node"]


def test_dify_unified_endpoint_erp_and_offline_csv() -> None:
    """验证 /inspect/dify 的 Mock ERP 分支与离线 CSV 文本保底分支。"""
    resp_mock = client.post(
        "/api/v1/ad-neg-keywords/inspect/dify",
        json={
            "site": "US",
            "erp_mode": "mock",
            "notes": "早会巡检测试",
            "use_llm": False,
            "push_feishu": False,
            "dry_run": True,
        },
    )
    assert resp_mock.status_code == 200
    body_mock = resp_mock.json()
    assert body_mock["summary"]["data_source"] == "erp_mock"
    assert "亚马逊 PPC 搜索词巡检报告" in body_mock["markdown_report"]
    assert body_mock["bulk_draft_count"] > 0

    csv_text = (
        "Date,Currency,Campaign Name,SKU,ASIN,Match Type,Customer Search Term,"
        "Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)\n"
        "2026-12-01,USD,CMP-US-SP-EARBUD-AUTO,CB-EARBUD-PRO-BLK,B09X8899AA,AUTO,"
        "wired headphones 3.5mm jack,1000,30,$45.00,$0.00,0\n"
        "2026-12-05,USD,CMP-US-SP-EARBUD-AUTO,CB-EARBUD-PRO-BLK,B09X8899AA,AUTO,"
        "soundwave anc earbuds,200,5,$4.50,$54.99,1\n"
    )
    resp_offline = client.post(
        "/api/v1/ad-neg-keywords/inspect/dify",
        json={
            "site": "US",
            "offline_csv_text": csv_text,
            "use_llm": False,
            "dry_run": True,
        },
    )
    assert resp_offline.status_code == 200
    body_off = resp_offline.json()
    assert body_off["summary"]["data_source"] == "offline_upload"
    assert body_off["decisions"][0]["decision"] == DecisionType.EXACT_NEGATIVE.value


def test_daily_job_dry_run_outputs_files(tmp_path: Path) -> None:
    """验证交付 A daily_job.py 在 dry_run=True 下正确落盘 Bulk CSV 与 JSON 报告。"""
    results = run_daily_inspection(
        sites=["US"],
        erp_mode="mock",
        reference_date=date(2026, 12, 10),
        use_llm=False,
        push_feishu=True,
        live_push=False,
        output_dir=tmp_path,
    )
    assert len(results) == 1
    item = results[0]
    assert item["status"] == "ok"
    assert item["feishu_push_result"]["dry_run"] is True
    assert item["feishu_push_result"]["sent"] is False
    assert (tmp_path / "bulk_draft_US.csv").exists()
    assert (tmp_path / "inspection_report_US.json").exists()


def test_scheduler_next_run_and_timezone() -> None:
    """验证 Asia/Shanghai 时区下的下次推送时刻计算（未到点/已过点/今日已跑）。"""
    tz = ZoneInfo("Asia/Shanghai")
    hour, minute = parse_hhmm("08:30")
    assert parse_sites_csv("us, de") == ["US", "DE"]

    before = datetime(2026, 12, 10, 8, 0, tzinfo=tz)
    assert next_run_datetime(before, hour, minute, already_ran_today=False) == datetime(
        2026, 12, 10, 8, 30, tzinfo=tz
    )
    assert next_run_datetime(before, hour, minute, already_ran_today=True) == datetime(
        2026, 12, 11, 8, 30, tzinfo=tz
    )

    after = datetime(2026, 12, 10, 21, 25, tzinfo=tz)
    assert next_run_datetime(after, hour, minute, already_ran_today=False) == datetime(
        2026, 12, 11, 8, 30, tzinfo=tz
    )


def test_scheduler_idempotency_prevents_duplicate_same_day(tmp_path: Path) -> None:
    """同一天重复触发调度周期时，当日幂等锁应拦截第二次推送。"""
    calls = 0

    def _mock_runner(**kwargs: object) -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        return [{"site": "US", "status": "ok"}]

    settings = WorkspaceSettings(
        ppc_daily_sites="US,DE",
        ppc_daily_timezone="Asia/Shanghai",
        ppc_daily_live_push=False,
    )
    lock_file = tmp_path / ".scheduler_last_run.json"
    now_dt = datetime(2026, 12, 11, 8, 30, tzinfo=ZoneInfo("Asia/Shanghai"))

    first = run_scheduled_cycle(
        settings=settings, now=now_dt, lock_path=lock_file, runner=_mock_runner
    )
    second = run_scheduled_cycle(
        settings=settings, now=now_dt, lock_path=lock_file, runner=_mock_runner
    )
    assert first["skipped"] is False
    assert second["skipped"] is True
    assert second["reason"] == "already_ran_today"
    assert calls == 1


def test_compose_yaml_includes_scheduler_service() -> None:
    """验证根目录 compose.yaml 同时编排 API 服务与独立调度服务。"""
    compose_path = Path(__file__).resolve().parent.parent / "compose.yaml"
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = data.get("services", {})
    assert "fde-tools-api" in services
    assert "fde-ppc-scheduler" in services
    assert "scheduler.py" in services["fde-ppc-scheduler"]["command"]


def test_attribution_trap_term_keeps_hold_decision_with_zh_translation(
    monkeypatch: object,
) -> None:
    """归因保护词送 LLM 仅补中文直译，即使模型误判为否定词也必须被 Python 护栏锁死为暂不处理。"""
    import pytest

    mp = pytest.MonkeyPatch()
    cards = load_product_cards(SAMPLES_DIR / "04_Product_Attribute_Cards.md")
    cmap = build_campaign_card_map(cards)
    amap = build_asin_card_map(cards)
    report = parse_search_term_report(
        SAMPLES_DIR / "01_US_Sponsored_Products_Search_Term_Report.csv", site="US"
    )
    agg = aggregate_search_terms(report, reference_date=date(2026, 12, 10))
    bucketed = prefilter_and_bucket(agg.terms, cmap, asin_card_map=amap)
    trap_only = [
        t for t in bucketed if t.customer_search_term == "noise cancelling earbuds for airplane"
    ]
    assert len(trap_only) == 1

    classifier = SearchTermSemanticClassifier(
        settings=WorkspaceSettings(primary_llm_api_key="sk-test-valid-key")
    )

    def _fake_call(**kwargs: object) -> list[dict[str, object]]:
        return [
            {
                "campaign_name": "CMP-US-SP-EARBUD-EXACT",
                "customer_search_term": "noise cancelling earbuds for airplane",
                "decision": "精准否定",
                "search_term_zh_translation": "飞机 主动降噪 耳机",
                "reason": "模拟模型误判",
            }
        ]

    mp.setattr(classifier, "_call_openai_compatible", _fake_call)
    try:
        decisions, cand_count, llm_mode = classifier.classify_terms(
            trap_only, cmap, use_llm=True, asin_card_map=amap
        )
    finally:
        mp.undo()

    assert cand_count == 1
    assert llm_mode == "primary_llm"
    assert decisions[0].decision == DecisionType.HOLD
    assert decisions[0].search_term_zh_translation == "飞机 主动降噪 耳机"


def test_decision_store_approve_reject_skip_and_dedup(tmp_path: Path) -> None:
    """验证 Card 2.0 按钮回调的确认/驳回/跳过、DRY-RUN 保护、防重复点击与局部回刷。"""
    store = DecisionStore(base_dir=tmp_path)
    card_id = "ppc_US_2026-12-10_demo01"
    card_kwargs = {
        "site": "US",
        "currency": "USD",
        "reference_date": "2026-12-10",
        "cutoff_date": "2026-12-07",
        "total_settled_spend": "94.10",
        "negative_items": [
            {
                "item_id": "neg_01",
                "term": "wired headphones 3.5mm jack",
                "decision": "精准否定",
                "match_type": "NEGATIVE_EXACT",
                "campaign_id": "CMP-1",
                "ad_group_id": "AG-1",
                "asin": "B09X8899AA",
                "spend": "44.80",
                "clicks": "32",
                "orders": "0",
            },
            {
                "item_id": "neg_02",
                "term": "ipad keyboard case",
                "decision": "精准否定",
                "match_type": "NEGATIVE_EXACT",
                "campaign_id": "CMP-2",
                "ad_group_id": "AG-2",
                "asin": "B09K7755BB",
                "spend": "49.30",
                "clicks": "29",
                "orders": "0",
            },
        ],
        "bid_down_items": [],
        "harvest_items": [],
        "dry_run": True,
        "card_id": card_id,
    }
    store.save_card_snapshot(card_id, card_kwargs)

    # 1. approve (dry_run=True)
    toast1, upd1 = process_card_action(
        action_value={
            "action": "approve",
            "card_id": card_id,
            "item_id": "neg_01",
            "search_term": "wired headphones 3.5mm jack",
            "match_type": "NEGATIVE_EXACT",
            "campaign_id": "CMP-1",
        },
        operator_name="运营A",
        store=store,
        dry_run=True,
    )
    assert toast1["type"] == "success"
    assert "DRY-RUN" in toast1["content"]
    assert upd1 is not None

    # 2. 重复点击 neg_01 被防重拦截
    toast_dup, _ = process_card_action(
        action_value={
            "action": "approve",
            "card_id": card_id,
            "item_id": "neg_01",
            "search_term": "wired headphones 3.5mm jack",
        },
        operator_name="运营A",
        store=store,
        dry_run=True,
    )
    assert toast_dup["type"] == "warning"

    # 3. reject neg_02 写入白名单
    toast2, upd2 = process_card_action(
        action_value={
            "action": "reject",
            "card_id": card_id,
            "item_id": "neg_02",
            "search_term": "ipad keyboard case",
        },
        operator_name="运营B",
        store=store,
        dry_run=True,
    )
    assert toast2["type"] == "info"
    assert upd2 is not None
    assert store.decisions_log_path.exists()
    assert store.whitelist_path.exists()
    assert len(store.decisions_log_path.read_text(encoding="utf-8").splitlines()) == 2
    assert "ipad keyboard case" in store.whitelist_path.read_text(encoding="utf-8")


def test_enterprise_frontend_homepage_serves_chinese_ui() -> None:
    """验证 GET /、/ppc、/ad-neg-keywords 均返回 PPC 工作台，且已移除其余 Agent 与总览。"""
    for ppc_path in ("/", "/ppc", "/ad-neg-keywords"):
        resp = client.get(ppc_path)
        assert resp.status_code == 200
        assert "text/html" in resp.headers.get("content-type", "")
        html = resp.text
        assert "跨境 AI 工具箱" in html
        assert '<h1 class="page-title">PPC 搜索词巡检</h1>' in html
        assert 'href="/fba-stock-alert"' in html
        assert "确认否词" in html
        assert "导出 Bulk 草稿表" in html
        for removed in (
            "工具箱总览",
            "/buyer-support",
            "/listing-optimizer",
            "/sku-profit-audit",
        ):
            assert removed not in html

    for removed_route in (
        "/toolbox",
        "/buyer-support",
        "/listing-optimizer",
        "/sku-profit-audit",
    ):
        assert client.get(removed_route).status_code == 404


def test_web_decision_action_and_recent_logs(tmp_path: Path, monkeypatch: object) -> None:
    """验证网页端审批接口与最近审批留痕接口。"""
    import pytest

    import agents.ad_neg_keywords.decision_store as ds_mod

    mp = pytest.MonkeyPatch()
    mp.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    try:
        r1 = client.post(
            "/api/v1/ad-neg-keywords/decisions/action",
            json={
                "action": "approve",
                "item_id": "neg_01",
                "search_term": "wired headphones 3.5mm jack",
                "match_type": "NEGATIVE_EXACT",
                "campaign_id": "CMP-US-1",
                "operator_name": "测试运营",
                "dry_run": True,
            },
        )
        assert r1.status_code == 200
        assert r1.json()["dry_run"] is True

        r2 = client.post(
            "/api/v1/ad-neg-keywords/decisions/action",
            json={
                "action": "reject",
                "item_id": "neg_02",
                "search_term": "bluetooth earbuds",
                "operator_name": "测试运营",
                "dry_run": True,
            },
        )
        assert r2.status_code == 200

        r_recent = client.get("/api/v1/ad-neg-keywords/decisions/recent?limit=10")
        assert r_recent.status_code == 200
        data = r_recent.json()
        assert data["count"] == 2
        assert data["items"][0]["search_term"] == "bluetooth earbuds"
        assert data["items"][1]["search_term"] == "wired headphones 3.5mm jack"
    finally:
        mp.undo()


def _iter_card_nodes(node: object):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _iter_card_nodes(v)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_card_nodes(item)


def test_multi_site_collapsible_card_structure_and_limits() -> None:
    """验证多站点折叠卡片符合 Feishu Card 2.0 规范（默认收起、<=190 组件、<28KB）。"""
    import json

    sections = []
    for site, currency in [("US", "USD"), ("DE", "EUR"), ("JP", "JPY")]:
        sections.append(
            {
                "site": site,
                "currency": currency,
                "reference_date": "2026-12-10",
                "cutoff_date": "2026-12-07",
                "data_source": "erp_live",
                "total_settled_spend": "320.50",
                "total_settled_orders": 12,
                "overall_acos_pct": "24.5%",
                "bulk_draft_count": 8,
                "negative_items": [
                    {
                        "item_id": f"{site}::neg_{i:02d}",
                        "term": f"{site.lower()} bad term {i}",
                        "zh": f"{site} 测试词 {i}",
                        "decision": "精准否定",
                        "spend": "35.00",
                        "clicks": "25",
                        "orders": "0",
                        "reason": "不兼容，直接否",
                    }
                    for i in range(1, 7)
                ],
                "bid_down_items": [
                    {
                        "item_id": f"{site}::bid_01",
                        "term": f"{site.lower()} high acos",
                        "decision": "降价观察",
                        "spend": "42.00",
                        "clicks": "18",
                        "orders": "1",
                        "acos": "65.0%",
                        "reason": "高ACOS先降价",
                    }
                ],
                "harvest_items": [
                    {
                        "item_id": f"{site}::harv_01",
                        "term": f"{site.lower()} winner",
                        "decision": "提词拓词",
                        "spend": "15.00",
                        "clicks": "12",
                        "orders": "5",
                        "acos": "11.0%",
                        "reason": "高转化建议提词",
                    }
                ],
                "protected_items": [{"term": f"{site.lower()} protected"}],
                "ngram_findings": [{"ngram": "bad", "n": "1", "term_count": "2", "spend": "20.00"}],
                "inventory_alerts": [
                    {"asin": "B09X8899AA", "sku": "CB-1", "warning": "FBA仅剩14件"}
                ],
            }
        )

    payload = build_multi_site_ppc_card(
        site_sections=sections,
        reference_date="2026-12-10",
        card_id="ppc_ALL_2026-12-10_test01",
        dry_run=True,
    )
    card = payload["card"]
    assert card["schema"] == "2.0"

    panels = [n for n in card["body"]["elements"] if n.get("tag") == "collapsible_panel"]
    assert [p["element_id"] for p in panels] == ["panel_us", "panel_de", "panel_jp"]
    assert all(p["expanded"] is False for p in panels)

    comp_count = count_card_components(card)
    assert comp_count <= 190
    byte_len = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    assert byte_len < 28000

    for node in _iter_card_nodes(card):
        if node.get("tag") in {"column_set", "column"}:
            assert "padding" not in node
        if node.get("tag") == "collapsible_panel":
            assert "background_color" not in node
        if node.get("tag") == "markdown":
            assert "`" not in node.get("content", "")


def test_multi_site_card_callback_keeps_clicked_site_expanded(tmp_path: Path) -> None:
    """点击某站点按钮后，回调应按站点记账且仅保持被点击站点面板展开。"""
    store = DecisionStore(base_dir=tmp_path)
    card_id = "ppc_ALL_2026-12-10_cb01"
    card_kwargs = {
        "card_type": "multi_site",
        "site": "ALL",
        "reference_date": "2026-12-10",
        "card_id": card_id,
        "dry_run": True,
        "site_sections": [
            {
                "site": "US",
                "currency": "USD",
                "reference_date": "2026-12-10",
                "cutoff_date": "2026-12-07",
                "total_settled_spend": "100.00",
                "total_settled_orders": 5,
                "overall_acos_pct": "20%",
                "bulk_draft_count": 1,
                "negative_items": [
                    {
                        "item_id": "US::neg_01",
                        "term": "wired headphones 3.5mm jack",
                        "decision": "精准否定",
                        "spend": "44.80",
                        "clicks": "32",
                        "orders": "0",
                        "reason": "无线不兼容",
                    }
                ],
                "bid_down_items": [],
                "harvest_items": [],
            },
            {
                "site": "DE",
                "currency": "EUR",
                "reference_date": "2026-12-10",
                "cutoff_date": "2026-12-07",
                "total_settled_spend": "80.00",
                "total_settled_orders": 2,
                "overall_acos_pct": "35%",
                "bulk_draft_count": 1,
                "negative_items": [],
                "bid_down_items": [
                    {
                        "item_id": "DE::bid_01",
                        "term": "futterautomat hund",
                        "decision": "降价观察",
                        "spend": "26.40",
                        "clicks": "22",
                        "orders": "1",
                        "acos": "58%",
                        "reason": "高ACOS先降价",
                    }
                ],
                "harvest_items": [],
            },
            {
                "site": "JP",
                "currency": "JPY",
                "reference_date": "2026-12-10",
                "cutoff_date": "2026-12-07",
                "total_settled_spend": "1200",
                "total_settled_orders": 3,
                "overall_acos_pct": "18%",
                "bulk_draft_count": 0,
                "negative_items": [],
                "bid_down_items": [],
                "harvest_items": [],
            },
        ],
    }
    store.save_card_snapshot(card_id, card_kwargs)

    # 1. 点击 US 否词确认
    toast_us, card_us = process_card_action(
        action_value={
            "action": "approve",
            "site": "US",
            "card_id": card_id,
            "item_id": "US::neg_01",
            "search_term": "wired headphones 3.5mm jack",
            "spend": "44.80",
        },
        operator_name="运营A",
        store=store,
        dry_run=True,
    )
    assert toast_us["type"] == "success"
    assert card_us is not None
    panels_us = {
        p["element_id"]: p["expanded"]
        for p in card_us["card"]["body"]["elements"]
        if p.get("tag") == "collapsible_panel"
    }
    assert panels_us == {"panel_us": True, "panel_de": False, "panel_jp": False}

    # 2. 重复点击 US::neg_01 被拦截
    toast_dup, _ = process_card_action(
        action_value={
            "action": "approve",
            "site": "US",
            "card_id": card_id,
            "item_id": "US::neg_01",
            "search_term": "wired headphones 3.5mm jack",
        },
        operator_name="运营A",
        store=store,
        dry_run=True,
    )
    assert toast_dup["type"] == "warning"

    # 3. 点击 DE 降价驳回，且 DE 面板保持展开
    toast_de, card_de = process_card_action(
        action_value={
            "action": "reject",
            "site": "DE",
            "card_id": card_id,
            "item_id": "DE::bid_01",
            "search_term": "futterautomat hund",
            "spend": "26.40",
        },
        operator_name="运营B",
        store=store,
        dry_run=True,
    )
    assert toast_de["type"] == "info"
    assert card_de is not None
    panels_de = {
        p["element_id"]: p["expanded"]
        for p in card_de["card"]["body"]["elements"]
        if p.get("tag") == "collapsible_panel"
    }
    assert panels_de == {"panel_us": False, "panel_de": True, "panel_jp": False}

    recent = store.list_recent_decisions(limit=5)
    assert recent[0]["site"] == "DE"
    assert recent[0]["currency"] == "EUR"
    assert recent[0]["action_category"] == "bid_down"
    assert recent[1]["site"] == "US"
    assert recent[1]["currency"] == "USD"


def test_fastapi_push_all_sites_dry_run() -> None:
    """验证 POST /feishu/push-all-sites 在 Mock + dry_run 下生成 3 站点折叠卡片。"""
    resp = client.post(
        "/api/v1/ad-neg-keywords/feishu/push-all-sites",
        json={
            "sites": ["US", "DE", "JP"],
            "erp_mode": "mock",
            "use_llm": False,
            "dry_run": True,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["sites"] == ["US", "DE", "JP"]
    assert body["component_count"] <= 190
    assert body["feishu_push_result"]["dry_run"] is True
    panels = [
        e
        for e in body["feishu_preview"]["card"]["body"]["elements"]
        if e.get("tag") == "collapsible_panel"
    ]
    assert [p["element_id"] for p in panels] == ["panel_us", "panel_de", "panel_jp"]
    assert all(p["expanded"] is False for p in panels)


def test_semantic_classifier_normalizes_traditional_chinese_to_simplified(
    monkeypatch: object,
) -> None:
    """LLM 返回繁体中文翻译或理由时，分类器应自动规范化为简体且保持原搜索词不变。"""
    settings = WorkspaceSettings(
        primary_llm_api_key="sk-test-valid-key",
        fallback_llm_api_key="",
    )
    classifier = SearchTermSemanticClassifier(settings=settings)

    def _fake_call(**kwargs: object) -> list[dict[str, object]]:
        return [
            {
                "campaign_name": "CMP-JP-SP-EARBUD-AUTO",
                "customer_search_term": "補聴器 高齢者",
                "decision": "精准否定",
                "search_term_zh_translation": "助聽器 老人用 無線耳機",
                "reason": "買家找醫療助聽器，與本品無關",
                "suggested_bid_change_pct": None,
            },
            {
                "campaign_name": "CMP-JP-SP-EARBUD-AUTO",
                "customer_search_term": "ワイヤレスイヤホン 保護ケース",
                "decision": "精准否定",
                "search_term_zh_translation": "無線藍牙耳機 保護殼",
                "reason": "不應改變歸因保護決策",
                "suggested_bid_change_pct": None,
            },
        ]

    monkeypatch.setattr(classifier, "_call_openai_compatible", _fake_call)  # type: ignore[attr-defined]

    terms = [
        AggregatedSearchTerm(
            site="JP",
            currency="JPY",
            campaign_name="CMP-JP-SP-EARBUD-AUTO",
            customer_search_term="補聴器 高齢者",
            clicks=20,
            spend=Decimal("3000"),
            orders_7d=0,
            bucket=CandidateBucket.ZERO_ORDER_CANDIDATE,
        ),
        AggregatedSearchTerm(
            site="JP",
            currency="JPY",
            campaign_name="CMP-JP-SP-EARBUD-AUTO",
            customer_search_term="ワイヤレスイヤホン 保護ケース",
            clicks=12,
            spend=Decimal("1200"),
            orders_7d=2,
            attribution_trap_warning=True,
            bucket=CandidateBucket.HEALTHY_HOLD,
        ),
    ]

    decisions, llm_count, llm_mode = classifier.classify_terms(
        terms, campaign_card_map={}, use_llm=True
    )
    assert llm_count == 2
    assert llm_mode == "primary_llm"

    neg_dec, hold_dec = decisions
    assert neg_dec.customer_search_term == "補聴器 高齢者"
    assert neg_dec.search_term_zh_translation == "助听器 老人用 无线耳机"
    assert neg_dec.reason == "买家找医疗助听器，与本品无关"

    assert hold_dec.customer_search_term == "ワイヤレスイヤホン 保護ケース"
    assert hold_dec.decision == DecisionType.HOLD
    assert hold_dec.search_term_zh_translation == "无线蓝牙耳机 保护壳"


def test_to_simplified_chinese_normalizes_traditional_and_jp_kanji() -> None:
    """验证繁体中文与常见日文新字体汉字均可稳定转为规范简体中文。"""
    from shared.domain_rules.guards import to_simplified_chinese

    assert (
        to_simplified_chinese("無線藍牙耳機 保護殼 鍵盤 替換耳塞 寵物餵食器")
        == "无线蓝牙耳机 保护壳 键盘 替换耳塞 宠物喂食器"
    )
    assert (
        to_simplified_chinese("補聴器 高齢者 骨伝導 有線 交換 電車")
        == "补听器 高龄者 骨传导 有线 交换 电车"
    )


def test_card_enforces_simplified_chinese_and_no_black_bg() -> None:
    """验证飞书多站点折叠卡片输出严格简体中文、无黑色背景且无行内反引号。"""
    import json

    payload = build_multi_site_ppc_card(
        site_sections=[
            {
                "site": "JP",
                "currency": "JPY",
                "reference_date": "2026-12-10",
                "cutoff_date": "2026-12-07",
                "data_source": "erp_mock",
                "total_settled_spend": "3000",
                "total_settled_orders": 0,
                "overall_acos_pct": "N/A",
                "bulk_draft_count": 1,
                "negative_items": [
                    {
                        "item_id": "JP::neg_01",
                        "term": "有線イヤホン 3.5mm",
                        "zh": "有線耳機 3.5mm 保護殼",
                        "decision": "精准否定",
                        "spend": "3000",
                        "clicks": "20",
                        "orders": "0",
                        "reason": "買家要3.5mm有線耳機，本品純無線不兼容",
                    }
                ],
                "bid_down_items": [],
                "harvest_items": [],
                "protected_items": [{"term": "ワイヤレスイヤホン", "zh": "無線藍牙耳機"}],
                "inventory_alerts": [
                    {"asin": "B09X8899AA", "sku": "CB-1", "warning": "FBA僅剩14件，暫緩放量"}
                ],
            }
        ],
        reference_date="2026-12-10",
        card_id="ppc_ALL_2026-12-10_zh01",
        dry_run=True,
    )
    card = payload["card"]
    panels = [e for e in card["body"]["elements"] if e.get("tag") == "collapsible_panel"]
    assert len(panels) == 1
    assert "background_color" not in panels[0]

    serialized = json.dumps(card, ensure_ascii=False)
    assert "有线耳机 3.5mm 保护壳" in serialized
    assert "买家要3.5mm有线耳机，本品纯无线不兼容" in serialized
    assert "无线蓝牙耳机" in serialized
    assert "FBA仅剩14件，暂缓放量" in serialized
    assert "`" not in serialized


def test_workflow_uses_form_urlencoded_and_dify_upload_parity() -> None:
    """P0：Dify 必须用 form-urlencoded 传 CSV，带引号金额经 Dify 与 /upload 解析必须 100% 一致。"""
    wf = yaml.safe_load((AGENT_DIR / "workflow.yml").read_text(encoding="utf-8"))
    http_node = next(
        n for n in wf["workflow"]["graph"]["nodes"] if n["id"] == "deterministic_tool_node"
    )
    assert http_node["data"]["body"]["type"] == "x-www-form-urlencoded"

    quoted_cases = [
        (
            "US",
            (
                "Date,Currency,Campaign Name,Match Type,Customer Search Term,"
                "Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)\n"
                '2026-12-01,USD,CMP-US-1,AUTO,wired headphones,1000,30,"$1,099.80","$0.00",0\n'
                '2026-12-08,USD,CMP-US-1,AUTO,anc earbuds,200,5,"$12.50","$54.99",1\n'
            ),
            "1099.80",
        ),
        (
            "DE",
            (
                "Date,Currency,Campaign Name,Match Type,Customer Search Term,"
                "Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)\n"
                '2026-12-01,EUR,CMP-DE-1,AUTO,hundefutter 15kg,1000,20,"19,99 €","0,00 €",0\n'
                '2026-12-08,EUR,CMP-DE-1,AUTO,futterautomat,200,4,"4,50 €","29,99 €",1\n'
            ),
            "19.99",
        ),
        (
            "JP",
            (
                "Date,Currency,Campaign Name,Match Type,Customer Search Term,"
                "Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)\n"
                '2026-12-01,JPY,CMP-JP-1,AUTO,補聴器,1000,20,"￥1,999","￥0",0\n'
                '2026-12-08,JPY,CMP-JP-1,AUTO,ワイヤレスイヤホン,200,5,"￥450","￥5,980",1\n'
            ),
            "1999",
        ),
    ]

    for site, csv_text, expected_spend in quoted_cases:
        r_upload = client.post(
            "/api/v1/ad-neg-keywords/inspect/upload",
            files={"file": (f"{site}.csv", csv_text.encode(), "text/csv")},
            data={"site": site, "use_llm": "false", "push_feishu": "false"},
        )
        assert r_upload.status_code == 200
        up_sum = r_upload.json()["summary"]

        r_dify_form = client.post(
            "/api/v1/ad-neg-keywords/inspect/dify",
            data={
                "site": site,
                "erp_mode": "live",
                "offline_csv_text": csv_text,
                "use_llm": "false",
                "push_feishu": "false",
                "dry_run": "true",
            },
        )
        assert r_dify_form.status_code == 200
        dify_sum = r_dify_form.json()["summary"]

        assert dify_sum["raw_row_count"] == up_sum["raw_row_count"] == 2
        assert dify_sum["settled_row_count"] == up_sum["settled_row_count"] == 1
        assert dify_sum["total_settled_spend"] == up_sum["total_settled_spend"] == expected_spend
        assert dify_sum["reference_date"] == up_sum["reference_date"]
        assert dify_sum["attribution_cutoff_date"] == up_sum["attribution_cutoff_date"]


def test_upload_corrupted_xlsx_returns_400_not_500() -> None:
    """P2：上传损坏的 .xlsx 文件必须返回 HTTP 400 可读提示，不得返回 500。"""
    resp = client.post(
        "/api/v1/ad-neg-keywords/inspect/upload",
        files={"file": ("corrupted.xlsx", b"PK\x03\x04corrupted", "application/vnd.ms-excel")},
        data={"site": "US", "use_llm": "false"},
    )
    assert resp.status_code == 400
    assert "损坏或格式无效" in resp.json()["detail"]


def test_bid_down_guardrail_rejects_positive_or_extreme_llm_pct(monkeypatch: object) -> None:
    """P1：大模型对降价观察词返回 +150% 或 -80% 等非法幅度时，护栏必须重置为默认 -15%。"""
    from agents.ad_neg_keywords.engine import build_bulk_draft_rows

    settings = WorkspaceSettings(primary_llm_api_key="sk-test-valid-key", fallback_llm_api_key="")
    clf = SearchTermSemanticClassifier(settings=settings)

    monkeypatch.setattr(  # type: ignore[attr-defined]
        clf,
        "_call_openai_compatible",
        lambda **kwargs: [
            {
                "campaign_name": "CMP-US-1",
                "customer_search_term": "bluetooth earbuds",
                "decision": "降价观察",
                "search_term_zh_translation": "蓝牙耳机",
                "reason": "核心大词ACOS偏高，先降价",
                "suggested_bid_change_pct": 150,
            }
        ],
    )

    term = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-US-1",
        customer_search_term="bluetooth earbuds",
        clicks=25,
        spend=Decimal("40.00"),
        sales_7d=Decimal("100.00"),
        orders_7d=2,
        acos_pct=Decimal("40.00"),
        bucket=CandidateBucket.HIGH_ACOS_CANDIDATE,
    )
    decisions, _, _ = clf.classify_terms([term], campaign_card_map={}, use_llm=True)
    assert len(decisions) == 1
    assert decisions[0].suggested_bid_change_pct == Decimal("-15")
    assert any("非法降价幅度" in w for w in clf.last_warnings)

    drafts = build_bulk_draft_rows(decisions, {})
    assert len(drafts) == 1
    assert "-15%" in drafts[0].bid_change_note
    assert "+150" not in drafts[0].bid_change_note
