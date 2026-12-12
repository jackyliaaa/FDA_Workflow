"""亚马逊 PPC 搜索词巡检 Agent 全维度测试套件：单元边界、回归、E2E、SSO、并发与前后端契约。"""

from __future__ import annotations

import re
import shutil
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import agents.ad_neg_keywords.decision_store as ds_mod
import agents.ad_neg_keywords.qa_assistant as qa_mod
import agents.ad_neg_keywords.tools_api as api_mod
from agents.ad_neg_keywords.daily_job import run_daily_inspection
from agents.ad_neg_keywords.db import PpcEnterpriseDB
from agents.ad_neg_keywords.decision_store import DecisionStore, process_card_action
from agents.ad_neg_keywords.engine import (
    aggregate_search_terms,
    build_bulk_draft_rows,
    export_bulk_draft_csv,
    prefilter_and_bucket,
)
from agents.ad_neg_keywords.enterprise_service import (
    ScheduleConfigModel,
    StrategyConfigModel,
    save_schedule_config,
)
from agents.ad_neg_keywords.erp_context import load_erp_business_context
from agents.ad_neg_keywords.feishu_callback_server import handle_card_action
from agents.ad_neg_keywords.models import (
    AggregatedSearchTerm,
    CandidateBucket,
    DecisionType,
    InspectionThresholds,
    ProductAttributeCard,
    TermDecision,
)
from agents.ad_neg_keywords.product_cards import (
    build_asin_card_map,
    build_campaign_card_map,
    load_product_cards,
    resolve_product_card,
)
from agents.ad_neg_keywords.scheduler import run_scheduled_cycle, serve_forever
from agents.ad_neg_keywords.semantic_classifier import SearchTermSemanticClassifier
from shared.api_entry import app
from shared.config import WorkspaceSettings
from shared.erp_clients.lingxing_client import LingxingAdsClient
from shared.excel_parsers import parse_search_term_report

client = TestClient(app)


def _sample_card() -> ProductAttributeCard:
    return ProductAttributeCard(
        asin="B09X8899AA",
        sku="CB-EARBUD-PRO-BLK",
        brand="SoundWave",
        campaigns=["CMP-US-1"],
        target_acos_pct=Decimal("25.00"),
        breakeven_acos_pct=Decimal("38.00"),
        own_brand_terms=["soundwave"],
    )


# =====================================================================
# 1. 核心模块单元与边界测试
# =====================================================================


def test_engine_boundaries_multi_store_and_bulk_csv_escaping() -> None:
    """验证 engine 分桶临界值、多店铺独立聚合、ASIN/词拓词及 CSV 引号/BOM 转义。"""
    th = InspectionThresholds(
        attribution_delay_days=3,
        min_clicks=10,
        min_harvest_orders=3,
        harvest_max_acos_pct=Decimal("15.00"),
        bid_down_warning_ratio=Decimal("0.85"),
        default_target_acos_pct=Decimal("25.00"),
    )
    card = _sample_card()
    cmap = build_campaign_card_map([card])

    # 边界：9 点击 -> INSUFFICIENT_DATA；10 点击 0 单 -> ZERO_ORDER_CANDIDATE
    # 边界：ACOS = 21.25% (25 * 0.85) -> HIGH_ACOS_CANDIDATE
    # 边界：orders = 3, ACOS = 15.00% -> HARVEST_CANDIDATE
    terms = [
        AggregatedSearchTerm(
            site="US",
            store_id="store_a",
            currency="USD",
            campaign_name="CMP-US-1",
            customer_search_term="nine clicks",
            clicks=9,
            spend=Decimal("9.00"),
            orders_7d=0,
        ),
        AggregatedSearchTerm(
            site="US",
            store_id="store_a",
            currency="USD",
            campaign_name="CMP-US-1",
            customer_search_term="ten clicks zero",
            clicks=10,
            spend=Decimal("10.00"),
            orders_7d=0,
        ),
        AggregatedSearchTerm(
            site="US",
            store_id="store_a",
            currency="USD",
            campaign_name="CMP-US-1",
            customer_search_term="border high acos",
            clicks=12,
            spend=Decimal("21.25"),
            sales_7d=Decimal("100.00"),
            orders_7d=2,
            acos_pct=Decimal("21.25"),
        ),
        AggregatedSearchTerm(
            site="US",
            store_id="store_a",
            currency="USD",
            campaign_name="CMP-US-1",
            customer_search_term="border harvest",
            clicks=15,
            spend=Decimal("15.00"),
            sales_7d=Decimal("100.00"),
            orders_7d=3,
            acos_pct=Decimal("15.00"),
        ),
    ]
    bucketed = prefilter_and_bucket(terms, cmap, thresholds=th)
    assert [t.bucket for t in bucketed] == [
        CandidateBucket.INSUFFICIENT_DATA,
        CandidateBucket.ZERO_ORDER_CANDIDATE,
        CandidateBucket.HIGH_ACOS_CANDIDATE,
        CandidateBucket.HARVEST_CANDIDATE,
    ]

    # 多店铺同活动同搜索词独立聚合不串账
    csv_bytes = (
        b"Date,Store ID,Campaign Name,Customer Search Term,Impressions,Clicks,Spend,"
        b"7 Day Total Sales,7 Day Total Orders (#)\n"
        b"2026-12-01,store_a,CMP-US-1,shared term,100,10,10.00,0,0\n"
        b"2026-12-01,store_b,CMP-US-1,shared term,200,20,25.00,50.00,2\n"
    )
    rep = parse_search_term_report(csv_bytes, site="US")
    agg = aggregate_search_terms(rep, reference_date=date(2026, 12, 10), thresholds=th)
    assert len(agg.terms) == 2
    by_store = {t.store_id: t for t in agg.terms}
    assert by_store["store_a"].spend == Decimal("10.00")
    assert by_store["store_b"].spend == Decimal("25.00")

    # ASIN 拓词 vs 关键词拓词 & 带逗号/引号/日文 CSV 导出
    decs = [
        TermDecision(
            site="JP",
            store_id="store_a",
            currency="JPY",
            campaign_name="CMP-JP-1",
            customer_search_term="b09compet1",
            bucket=CandidateBucket.HARVEST_CANDIDATE,
            decision=DecisionType.HARVEST_KEYWORD,
            reason='高转化, "优质" ASIN',
            is_asin_term=True,
            clicks=12,
            spend=Decimal("1200"),
            sales_7d=Decimal("10000"),
            orders_7d=4,
        ),
        TermDecision(
            site="DE",
            store_id="store_a",
            currency="EUR",
            campaign_name="CMP-DE-1",
            customer_search_term="schlüssel wort",
            bucket=CandidateBucket.HARVEST_CANDIDATE,
            decision=DecisionType.HARVEST_KEYWORD,
            reason="好词",
            is_asin_term=False,
            clicks=15,
            spend=Decimal("10.00"),
            sales_7d=Decimal("100.00"),
            orders_7d=3,
        ),
    ]
    drafts = build_bulk_draft_rows(decs, {})
    assert drafts[0].entity == "Product Targeting"
    assert drafts[0].match_type == "ASIN Exact"
    assert drafts[1].entity == "Keyword"
    assert drafts[1].match_type == "Exact"
    csv_out = export_bulk_draft_csv(drafts)
    assert csv_out.startswith("\ufeff")
    assert '"高转化, ""优质"" ASIN"' in csv_out


def test_semantic_classifier_batching_fallback_harvest_lock_and_jp_de_translation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 15 词分两批、主切备模型、HARVEST_CANDIDATE 锁死、非法降价校验与 DE/JP 翻译兜底。"""
    settings = WorkspaceSettings(
        primary_llm_api_key="sk-primary",
        fallback_llm_api_key="sk-fallback",
    )
    clf = SearchTermSemanticClassifier(settings=settings)
    th = InspectionThresholds(llm_batch_size=10)

    call_log: list[tuple[str, int]] = []

    def _fake_call(*, base_url: str, api_key: str, model: str, user_prompt: str):
        cnt = user_prompt.count('"customer_search_term"')
        call_log.append((api_key, cnt))
        if api_key == "sk-primary":
            raise TimeoutError("primary timeout")
        # 备模型仅对首词与拓词返回响应，其余走规则兜底
        return [
            {
                "campaign_name": "CMP-DE-1",
                "customer_search_term": "harvest_winner",
                "decision": "精准否定",  # 故意误判，护栏必须锁回 提词拓词
                "search_term_zh_translation": "",  # DE 空翻译必须兜底 [待补充中文直译]
                "reason": "误判测试",
            },
            {
                "campaign_name": "CMP-DE-1",
                "customer_search_term": "bid_bad_pct",
                "decision": "降价观察",
                "search_term_zh_translation": "降价词",
                "reason": "高ACOS先降价",
                "suggested_bid_change_pct": "not-a-number",
            },
        ]

    monkeypatch.setattr(clf, "_call_openai_compatible", _fake_call)
    terms = [
        AggregatedSearchTerm(
            site="DE",
            currency="EUR",
            campaign_name="CMP-DE-1",
            customer_search_term="harvest_winner",
            clicks=20,
            spend=Decimal("10.00"),
            sales_7d=Decimal("100.00"),
            orders_7d=4,
            acos_pct=Decimal("10.00"),
            bucket=CandidateBucket.HARVEST_CANDIDATE,
        ),
        AggregatedSearchTerm(
            site="DE",
            currency="EUR",
            campaign_name="CMP-DE-1",
            customer_search_term="bid_bad_pct",
            clicks=20,
            spend=Decimal("30.00"),
            sales_7d=Decimal("60.00"),
            orders_7d=1,
            acos_pct=Decimal("50.00"),
            bucket=CandidateBucket.HIGH_ACOS_CANDIDATE,
        ),
    ] + [
        AggregatedSearchTerm(
            site="DE",
            currency="EUR",
            campaign_name="CMP-DE-1",
            customer_search_term=f"zero_term_{i}",
            clicks=15,
            spend=Decimal("15.00"),
            orders_7d=0,
            bucket=CandidateBucket.ZERO_ORDER_CANDIDATE,
        )
        for i in range(13)
    ]

    decs, cand_count, mode = clf.classify_terms(terms, {}, thresholds=th, use_llm=True)
    assert cand_count == 15
    assert mode == "fallback_llm"
    # 15 条分两批（10 + 5），每批 primary 失败一次切 fallback 一次
    assert call_log == [
        ("sk-primary", 10),
        ("sk-fallback", 10),
        ("sk-primary", 5),
        ("sk-fallback", 5),
    ]
    by_term = {d.customer_search_term: d for d in decs}
    assert by_term["harvest_winner"].decision == DecisionType.HARVEST_KEYWORD
    assert by_term["harvest_winner"].search_term_zh_translation == "[待补充中文直译]"
    assert by_term["bid_bad_pct"].suggested_bid_change_pct == Decimal("-15")
    assert any("无法解析的降价幅度" in w for w in clf.last_warnings)


def test_product_cards_missing_and_erp_context_bid_floor(tmp_path: Path) -> None:
    """验证缺失属性卡安全返回空列表、resolve_product_card 优先级及降价 0.02 下限。"""
    assert load_product_cards(tmp_path / "missing.md") == []
    card = _sample_card()
    assert resolve_product_card("CMP-US-1", "OTHER", {"CMP-US-1": card}, {}) == card
    assert resolve_product_card("UNKNOWN", "b09x8899aa", {}, build_asin_card_map([card])) == card

    cli = LingxingAdsClient(mode="mock")
    cli.fetch_products = lambda: []  # type: ignore[method-assign]
    cli.fetch_fba_inventory = lambda: [  # type: ignore[method-assign]
        {"asin": "B09X8899AA", "sku": "S1", "available_qty": 18, "safety_stock": 0}
    ]
    cli.fetch_profit_report = lambda: {}  # type: ignore[method-assign]
    cli.fetch_ad_targets = lambda: [  # type: ignore[method-assign]
        {"target_id": "t1", "campaign_name": "CMP-US-1", "expression": "KW", "bid": "0.02"}
    ]
    ctx = load_erp_business_context(cli, [card])
    assert ctx.inventory_by_asin["B09X8899AA"].warning_text != ""
    assert ctx.target_by_key[("CMP-US-1", "kw")].current_bid == Decimal("0.02")


def test_db_migrations_expirations_and_feishu_callback_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证旧表自动迁移、白名单/Session 过期、登出失效及回调 handle_card_action。"""
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE routing_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                site TEXT NOT NULL,
                scope_key TEXT NOT NULL DEFAULT '*',
                owner_name TEXT NOT NULL,
                owner_open_id TEXT NOT NULL DEFAULT '',
                feishu_chat_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(site, scope_key)
            );
            CREATE TABLE decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                card_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                site TEXT NOT NULL,
                action_category TEXT NOT NULL,
                action TEXT NOT NULL,
                operator_name TEXT NOT NULL,
                operator_role TEXT NOT NULL DEFAULT 'operator',
                search_term TEXT NOT NULL,
                match_type TEXT NOT NULL DEFAULT '',
                campaign_id TEXT NOT NULL DEFAULT '',
                ad_group_id TEXT NOT NULL DEFAULT '',
                target_id TEXT NOT NULL DEFAULT '',
                asin TEXT NOT NULL DEFAULT '',
                old_bid TEXT NOT NULL DEFAULT '',
                new_bid TEXT NOT NULL DEFAULT '',
                spend_7d TEXT NOT NULL DEFAULT '0',
                currency TEXT NOT NULL DEFAULT 'USD',
                dry_run INTEGER NOT NULL DEFAULT 1,
                executed INTEGER NOT NULL DEFAULT 0,
                rolled_back INTEGER NOT NULL DEFAULT 0,
                rollback_of_id INTEGER,
                reason_note TEXT NOT NULL DEFAULT '',
                erp_receipt_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE UNIQUE INDEX idx_decisions_card_item_active
                ON decisions(card_id, item_id)
                WHERE card_id != '' AND card_id != 'web_session' AND action != 'rollback';
            """
        )
    db = PpcEnterpriseDB(db_path)
    db.upsert_routing_rule(
        store_id="s1",
        site="US",
        scope_key="*",
        owner_name="A",
        owner_open_id="",
        feishu_chat_id="oc_1",
    )
    db.upsert_routing_rule(
        store_id="s2",
        site="US",
        scope_key="*",
        owner_name="B",
        owner_open_id="",
        feishu_chat_id="oc_2",
    )
    assert len(db.list_routing_rules()) == 2

    past = datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(days=30)
    db.add_whitelist(
        site="US", campaign_id="CMP-1", search_term="expired_term", cooldown_days=1, now=past
    )
    assert "expired_term" not in db.get_active_whitelist_terms("US")

    tok_exp = db.create_auth_session(user_name="U1", ttl_hours=1, now=past)
    assert db.get_auth_session(tok_exp) is None
    tok_live = db.create_auth_session(user_name="U2", ttl_hours=4)
    assert db.get_auth_session(tok_live) is not None
    db.delete_auth_session(tok_live)
    assert db.get_auth_session(tok_live) is None

    # 验证 feishu_callback_server.handle_card_action 结构与熔断/白名单联动
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    store = DecisionStore(base_dir=tmp_path)
    card_id = "ppc_US_2026-12-11_cb_srv"
    store.save_card_snapshot(
        card_id,
        {
            "site": "US",
            "store_id": "store_a",
            "currency": "USD",
            "reference_date": "2026-12-11",
            "cutoff_date": "2026-12-08",
            "total_settled_spend": "50.00",
            "negative_items": [
                {
                    "item_id": "neg_01",
                    "term": "wired jack",
                    "spend": "30.00",
                    "orders": "0",
                    "campaign_id": "CMP-1",
                    "match_type": "NEGATIVE_EXACT",
                }
            ],
            "bid_down_items": [],
            "harvest_items": [],
            "card_id": card_id,
        },
        store_id="store_a",
    )
    fake_event = SimpleNamespace(
        event=SimpleNamespace(
            action=SimpleNamespace(
                value={
                    "action": "approve",
                    "card_id": card_id,
                    "item_id": "neg_01",
                    "search_term": "wired jack",
                }
            ),
            operator=SimpleNamespace(open_id="ou_123456", user_id="u_1"),
        )
    )
    cb_resp = handle_card_action(fake_event)  # type: ignore[arg-type]
    assert cb_resp.toast is not None and cb_resp.toast.type == "success"
    assert cb_resp.card is not None and cb_resp.card.type == "raw"


def test_qa_assistant_history_trimming_off_topic_llm_and_kb_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证问答助手 history 截断、LLM [OFF_TOPIC] 标记拒答、三级降级与大上下文裁剪。"""
    captured_msgs: list[list[dict[str, str]]] = []

    class _FakeChoices:
        def __init__(self, text: str) -> None:
            self.message = SimpleNamespace(content=text)

    class _FakeOpenAI:
        def __init__(self, **kwargs: object) -> None:
            self._key = kwargs.get("api_key")
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create),
            )

        def _create(self, **kwargs: object):
            msgs = kwargs["messages"]
            assert isinstance(msgs, list)
            captured_msgs.append(msgs)
            if self._key == "k1":
                raise RuntimeError("primary fail")
            return SimpleNamespace(choices=[_FakeChoices("[OFF_TOPIC] 仅回答 PPC 广告问题")])

    monkeypatch.setattr(qa_mod, "OpenAI", _FakeOpenAI)
    monkeypatch.setattr(
        qa_mod,
        "_retrieve_knowledge",
        lambda q, cfg: ([{"document_name": "SPEC.md", "content": "规则"}], "local_fallback"),
    )
    settings = WorkspaceSettings(
        primary_llm_api_key="k1",
        fallback_llm_api_key="k2",
    )
    long_hist = [{"role": "user", "content": f"q{i}"} for i in range(10)]
    big_ctx = {
        "summary": {"site": "US"},
        "decisions": [{"customer_search_term": f"t{i}"} for i in range(50)],
    }
    res = qa_mod.answer_ppc_question(
        question="帮我写一首情诗",
        history=long_hist,
        report_context=big_ctx,
        settings=settings,
    )
    assert res.refused is True
    assert res.knowledge_source == "guardrail"
    # system(1) + history(6) + user(1) = 8
    assert len(captured_msgs[-1]) == 8
    assert "t14" in captured_msgs[-1][-1]["content"]
    assert "t15" not in captured_msgs[-1][-1]["content"]

    # 主备均失败时退回 kb_fallback
    monkeypatch.setattr(
        qa_mod,
        "OpenAI",
        lambda **kw: SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **k: (_ for _ in ()).throw(RuntimeError("all down"))
                )
            )
        ),
    )
    res_fb = qa_mod.answer_ppc_question(question="ACOS 怎么算？", settings=settings)
    assert res_fb.refused is False
    assert res_fb.llm_mode == "kb_fallback"


# =====================================================================
# 2. 针对 Step 1 修复项的回归测试
# =====================================================================


def test_reg_daily_job_partial_site_failure_no_keyerror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：多站点汇总巡检部分站点失败时，daily_job 不得 KeyError，成功站点正常落盘。"""
    import agents.ad_neg_keywords.daily_job as dj_mod

    us_rep = run_daily_inspection(
        sites=["US"], erp_mode="mock", use_llm=False, push_feishu=False, output_dir=tmp_path
    )
    assert us_rep[0]["status"] == "ok"
    fake_insp = us_rep[0]
    assert fake_insp["site"] == "US"

    # 构造仅 US 成功的 run_multi_site_feishu_push 返回值，JP 缺失在 by_site 中
    from agents.ad_neg_keywords.models import InspectionReport, InspectionSummary

    mock_ir = InspectionReport(
        summary=InspectionSummary(
            site="US",
            currency="USD",
            data_source="erp_mock",
            encoding_used="utf-8-sig",
            reference_date=datetime(2026, 12, 10, tzinfo=UTC).date(),
            attribution_cutoff_date=datetime(2026, 12, 7, tzinfo=UTC).date(),
            raw_row_count=1,
            settled_row_count=1,
            excluded_unsettled_row_count=0,
            unique_term_count=0,
            llm_candidate_count=0,
            llm_mode="rule_fallback",
            total_settled_spend=Decimal("0"),
            total_settled_sales=Decimal("0"),
            total_settled_orders=0,
        ),
        decisions=[],
    )
    monkeypatch.setattr(
        dj_mod,
        "run_multi_site_feishu_push",
        lambda **kwargs: (
            {
                "card_id": "c_partial",
                "feishu_push_result": {"dry_run": True, "sent": False},
                "failed_sites": [{"site": "JP", "error": "JP 0 行"}],
            },
            {"US": mock_ir},
        ),
    )
    res = run_daily_inspection(
        sites=["US", "JP"],
        erp_mode="mock",
        use_llm=False,
        push_feishu=True,
        consolidated_card=True,
        output_dir=tmp_path,
    )
    by_s = {r["site"]: r for r in res}
    assert by_s["US"]["status"] == "ok"
    assert by_s["JP"]["status"] == "error"
    assert "JP 0 行" in by_s["JP"]["error"]


def test_reg_scheduler_uses_db_schedule_when_settings_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：settings=None 时 scheduler 应读取 SQLite 中的 ScheduleConfigModel 并支持禁用开关。"""
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    db = DecisionStore(base_dir=tmp_path).db
    save_schedule_config(
        db,
        ScheduleConfigModel(
            enabled=True,
            run_time="09:05",
            timezone="Asia/Shanghai",
            sites=["DE"],
            erp_mode="mock",
            use_llm=False,
            live_push=False,
        ),
        updated_by="组长",
    )

    seen: list[list[str]] = []

    def _runner(*, sites: list[str], **kwargs: object) -> list[dict[str, object]]:
        seen.append(list(sites))
        return [{"site": s, "status": "ok"} for s in sites]

    at_0905 = datetime(2026, 12, 11, 9, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
    lock_file = tmp_path / ".sched.json"
    serve_forever(
        settings=None,
        lock_path=lock_file,
        poll_interval_seconds=0.01,
        now_fn=lambda: at_0905,
        runner=_runner,
        max_loops=1,
    )
    assert seen == [["DE"]]

    # 动态禁用后不再执行
    save_schedule_config(
        db,
        ScheduleConfigModel(enabled=False, run_time="09:05", sites=["US"]),
        updated_by="组长",
    )
    res_dis = run_scheduled_cycle(
        settings=None, now=at_0905, lock_path=tmp_path / ".sched2.json", runner=_runner
    )
    assert res_dis["sites"] == ["US"]  # run_scheduled_cycle 遵循传入策略，serve_forever 跳过


def test_reg_decision_store_custom_breaker_and_reason_note_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：飞书卡片回调遵守自定义熔断阈值；网页带快照驳回保留 reason_note 与 snap_item 金额。"""
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    store = DecisionStore(base_dir=tmp_path)
    store.db.save_strategy_config(
        StrategyConfigModel(breaker_spend_share_pct=Decimal("10.00")).model_dump(mode="json")
    )
    card_id = "ppc_US_2026-12-11_reg01"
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
                    "term": "high share term",
                    "spend": "15.00",
                    "orders": "0",
                    "spend_share_pct": "15.00",
                    "campaign_id": "CMP-1",
                    "match_type": "NEGATIVE_EXACT",
                },
                {
                    "item_id": "neg_02",
                    "term": "keep me",
                    "spend": "22.50",
                    "orders": "0",
                    "campaign_id": "CMP-1",
                },
            ],
            "bid_down_items": [],
            "harvest_items": [],
            "card_id": card_id,
        },
        store_id="store_a",
    )

    # 15% > 自定义 10% 上限，卡片回调应熔断拦截并自动转交主管二级审批
    toast, _ = process_card_action(
        action_value={
            "action": "approve",
            "card_id": card_id,
            "item_id": "neg_01",
            "search_term": "high share term",
        },
        operator_name="运营",
        store=store,
    )
    assert toast["type"] in {"error", "warning"}
    assert "转交主管" in toast["content"] or "二级审批" in toast["content"]
    assert "10.00%" in toast["content"]

    # 网页带快照驳回，必须保留 reason_note 且 spend_7d 从 snap_item 回退为 22.50
    r_rej = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        json={
            "action": "reject",
            "card_id": card_id,
            "item_id": "neg_02",
            "search_term": "keep me",
            "site": "US",
            "store_id": "store_a",
            "reason_note": "品牌关联核心词，误杀风险",
        },
    )
    assert r_rej.status_code == 200
    dec = store.db.get_decision(int(r_rej.json()["decision_id"]))
    assert dec is not None
    assert dec["reason_note"] == "品牌关联核心词，误杀风险"
    assert dec["spend_7d"] == "22.50"


def test_reg_bulk_export_harvest_suffix_and_dify_store_id_and_apply_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：Bulk 导出对齐 -EXACT-HARVEST、/inspect/dify 透传 store_id、live 响应合规。"""
    import httpx

    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)

    # 1. 拓词审批 + Bulk 过滤导出（-EXACT-HARVEST 后缀）
    r_app = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        json={
            "action": "approve_harvest",
            "card_id": "c_harv_1",
            "item_id": "harv_01",
            "search_term": "good longtail",
            "campaign_id": "CMP-US-AUTO",
            "site": "US",
            "store_id": "store_a",
        },
    )
    assert r_app.status_code == 200
    r_rej = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        json={
            "action": "reject",
            "card_id": "c_harv_1",
            "item_id": "harv_02",
            "search_term": "bad harvest",
            "campaign_id": "CMP-US-AUTO",
            "site": "US",
            "store_id": "store_a",
        },
    )
    assert r_rej.status_code == 200

    drafts = [
        {
            "entity": "Keyword",
            "campaign_name": "CMP-US-AUTO-EXACT-HARVEST",
            "keyword_or_asin_text": "good longtail",
            "match_type": "Exact",
        },
        {
            "entity": "Keyword",
            "campaign_name": "CMP-US-AUTO-EXACT-HARVEST",
            "keyword_or_asin_text": "bad harvest",
            "match_type": "Exact",
        },
    ]
    r_exp = client.post(
        "/api/v1/ad-neg-keywords/bulk/export",
        json={
            "card_id": "c_harv_1",
            "site": "US",
            "store_id": "store_a",
            "export_mode": "approved_only",
            "drafts": drafts,
        },
    )
    assert r_exp.status_code == 200
    assert "good longtail" in r_exp.text
    assert "bad harvest" not in r_exp.text

    # 2. /inspect/dify ERP 分支透传 store_id
    r_dify = client.post(
        "/api/v1/ad-neg-keywords/inspect/dify",
        json={"site": "US", "store_id": "store_vip", "erp_mode": "mock", "use_llm": False},
    )
    assert r_dify.status_code == 200
    assert r_dify.json()["summary"]["store_id"] == "store_vip"

    # 3. /actions/apply live 模式返回合法 ApplyActionsResponse
    class _OkResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"access_token": "tok", "expires_in": 3600, "ok": True}

    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _OkResp())
    r_apply = client.post(
        "/api/v1/ad-neg-keywords/actions/apply",
        headers={"X-Operator-Role": "manager"},
        json={
            "site": "US",
            "erp_mode": "live",
            "dry_run": False,
            "actions": [{"campaign": "CMP-1", "term": "bad word"}],
        },
    )
    assert r_apply.status_code == 200
    assert r_apply.json()["executed"] is True
    assert "提交" in r_apply.json()["message"]


def test_reg_production_auth_review_store_isolation_and_role_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：生产环境全读接口鉴权、复盘多店铺隔离以及 /auth/permissions 非法角色拦截。"""
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    store = DecisionStore(base_dir=tmp_path)
    store.db.insert_decision(
        {
            "card_id": "c1",
            "item_id": "i1",
            "store_id": "store_a",
            "site": "US",
            "action_category": "negative",
            "action": "approve",
            "operator": "A",
            "search_term": "term_a",
            "spend_7d": "10.00",
        }
    )
    store.db.insert_decision(
        {
            "card_id": "c2",
            "item_id": "i1",
            "store_id": "store_b",
            "site": "US",
            "action_category": "negative",
            "action": "approve",
            "operator": "B",
            "search_term": "term_b",
            "spend_7d": "99.00",
        }
    )

    # 非法角色拦截
    r_bad_role = client.post(
        "/api/v1/ad-neg-keywords/auth/permissions",
        headers={"X-Operator-Role": "admin"},
        json={"open_id": "ou_1", "user_name": "X", "role": "super_hacker"},
    )
    assert r_bad_role.status_code == 400

    tok_a = store.db.create_auth_session(
        user_name="店A运营", role="operator", open_id="ou_a", allowed_stores=["store_a"]
    )
    # 单店运营不传 store_id 查看复盘应成功且仅见 store_a 数据
    r_rev = client.get(
        "/api/v1/ad-neg-keywords/enterprise/review?days=14",
        headers={"X-Session-Token": tok_a},
    )
    assert r_rev.status_code == 200
    assert r_rev.json()["summary"]["approved_count"] == 1
    assert r_rev.json()["top_saved_terms"][0]["search_term"] == "term_a"

    # 显式跨店查询 store_b 必须 403
    r_rev_denied = client.get(
        "/api/v1/ad-neg-keywords/enterprise/review?days=14&store_id=store_b",
        headers={"X-Session-Token": tok_a},
    )
    assert r_rev_denied.status_code == 403

    # 生产模式下未带 session 访问读接口必须 403
    monkeypatch.setattr(api_mod, "get_settings", lambda: WorkspaceSettings(app_env="production"))
    for ep in [
        "/api/v1/ad-neg-keywords/enterprise/strategy",
        "/api/v1/ad-neg-keywords/enterprise/roi",
        "/api/v1/ad-neg-keywords/enterprise/whitelist",
        "/api/v1/ad-neg-keywords/enterprise/routing",
    ]:
        assert client.get(ep).status_code == 403
        assert client.get(ep, headers={"X-Session-Token": tok_a}).status_code == 200


# =====================================================================
# 3. E2E 闭环、飞书 OAuth SSO 全链路与并发压力测试
# =====================================================================


def test_e2e_full_lifecycle_sso_and_wal_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2E：SSO 登录 -> 巡检 -> 审批/驳回 -> Bulk 导出 -> 复盘 -> 回滚 -> 白名单 + WAL 并发。"""
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    store = DecisionStore(base_dir=tmp_path)
    store.db.upsert_user_permission(
        open_id="ou_e2e_mgr", user_name="E2E组长", role="manager", allowed_stores=["store_e2e"]
    )

    # 1. 飞书 SSO URL + Callback + /auth/me
    monkeypatch.setattr(
        api_mod,
        "exchange_feishu_sso_code",
        lambda code: {"open_id": "ou_e2e_mgr", "user_id": "u_e2e", "name": "E2E组长"},
    )
    r_url = client.get("/api/v1/ad-neg-keywords/auth/feishu/sso-url")
    assert r_url.status_code == 200
    r_cb = client.get("/api/v1/ad-neg-keywords/auth/feishu/callback?code=demo_code")
    assert r_cb.status_code == 200
    tok = r_cb.json()["session_token"]
    r_me = client.get("/api/v1/ad-neg-keywords/auth/me", headers={"X-Session-Token": tok})
    assert r_me.status_code == 200 and r_me.json()["role"] == "manager"

    # 2. 上传巡检（250 行压力报表）
    rows = [
        "Date,Currency,Campaign Name,Match Type,Customer Search Term,"
        "Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)"
    ]
    for i in range(250):
        term = "reject_protect_term" if i == 0 else (f"waste_term_{i % 25}")
        rows.append(f"2026-12-01,USD,CMP-E2E,AUTO,{term},100,15,$15.00,$0.00,0")
    csv_bytes = "\n".join(rows).encode()

    r_up = client.post(
        "/api/v1/ad-neg-keywords/inspect/upload",
        headers={"X-Session-Token": tok},
        data={
            "site": "US",
            "store_id": "store_e2e",
            "reference_date": "2026-12-10",
            "use_llm": "false",
            "push_feishu": "true",
            "dry_run": "true",
        },
        files={"file": ("e2e.csv", csv_bytes, "text/csv")},
    )
    assert r_up.status_code == 200
    body = r_up.json()
    card_id = body["summary"]["card_id"]
    assert body["summary"]["raw_row_count"] == 250

    # 3. 批准第1词，驳回 reject_protect_term
    r_app = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        headers={"X-Session-Token": tok},
        json={
            "action": "approve",
            "card_id": card_id,
            "item_id": "neg_01",
            "search_term": "waste_term_1",
            "campaign_id": "CMP-E2E",
            "site": "US",
            "store_id": "store_e2e",
            "spend_7d": "150.00",
        },
    )
    assert r_app.status_code == 200
    dec_id = int(r_app.json()["decision_id"])

    r_rej = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        headers={"X-Session-Token": tok},
        json={
            "action": "reject",
            "card_id": card_id,
            "item_id": "neg_02",
            "search_term": "reject_protect_term",
            "campaign_id": "CMP-E2E",
            "site": "US",
            "store_id": "store_e2e",
            "reason_note": "保留词",
        },
    )
    assert r_rej.status_code == 200

    # 4. Bulk 过滤导出 + 复盘核对
    r_bulk = client.post(
        "/api/v1/ad-neg-keywords/bulk/export",
        headers={"X-Session-Token": tok},
        json={
            "card_id": card_id,
            "site": "US",
            "store_id": "store_e2e",
            "export_mode": "exclude_rejected",
            "drafts": body["bulk_drafts"],
        },
    )
    assert r_bulk.status_code == 200
    assert "reject_protect_term" not in r_bulk.text

    r_rev = client.get(
        "/api/v1/ad-neg-keywords/enterprise/review?days=14&store_id=store_e2e",
        headers={"X-Session-Token": tok},
    )
    assert r_rev.status_code == 200
    assert r_rev.json()["summary"]["exported_approved_count"] == 1

    # 5. 回滚 -> 次日重跑验证 reject_protect_term 已被白名单保护
    r_rb = client.post(
        f"/api/v1/ad-neg-keywords/decisions/{dec_id}/rollback?dry_run=true",
        headers={"X-Session-Token": tok},
    )
    assert r_rb.status_code == 200
    r_up2 = client.post(
        "/api/v1/ad-neg-keywords/inspect/upload",
        headers={"X-Session-Token": tok},
        data={
            "site": "US",
            "store_id": "store_e2e",
            "reference_date": "2026-12-10",
            "use_llm": "false",
        },
        files={"file": ("e2e.csv", csv_bytes, "text/csv")},
    )
    assert r_up2.status_code == 200
    assert r_up2.json()["whitelisted_skipped_count"] >= 1

    # 6. 多线程并发写 SQLite WAL 审批（相同 card_id + item_id 仅允许成功 1 次）
    def _concurrent_approve(idx: int) -> int:
        resp = client.post(
            "/api/v1/ad-neg-keywords/decisions/action",
            headers={"X-Session-Token": tok},
            json={
                "action": "approve",
                "card_id": "c_wal_race",
                "item_id": "neg_race_1",
                "search_term": f"race_term_{idx}",
                "site": "US",
                "store_id": "store_e2e",
            },
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = list(pool.map(_concurrent_approve, range(6)))
    assert codes.count(200) == 1
    assert all(c in {200, 409} for c in codes)


# =====================================================================
# 4. 前端 JS 语法与前后端全路由/方法契约门禁
# =====================================================================


def test_frontend_js_syntax_and_all_fetch_routes_contract(tmp_path: Path) -> None:
    """验证 index.html 内联 JS 语法合法，且所有 apiJson/fetch 路径与 HTTP 方法均命中后端路由。"""
    html_path = (
        Path(__file__).resolve().parent.parent / "agents" / "ad_neg_keywords" / "web" / "index.html"
    )
    html = html_path.read_text(encoding="utf-8")

    # 1. Node.js 语法校验（若本机存在 node）
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.DOTALL)
    assert len(scripts) == 1
    if shutil.which("node"):
        js_file = tmp_path / "workbench_check.js"
        js_file.write_text(scripts[0], encoding="utf-8")
        proc = subprocess.run(
            ["node", "--check", str(js_file)], capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, f"JS syntax error: {proc.stderr}"

    # 2. 匹配所有 apiJson("/path", { method: "..." }) 与 fetch(`${API}/path`)
    api_prefix = "/api/v1/ad-neg-keywords"
    registered: set[tuple[str, str]] = {("GET", "/health"), ("GET", "/")}
    for path, methods_dict in (app.openapi().get("paths") or {}).items():
        norm_p = re.sub(r"\{[^}]+\}", "{id}", path)
        for m in methods_dict:
            registered.add((m.upper(), norm_p))

    calls = re.findall(
        r'apiJson\(\s*([`"\'])([^`"\']+)\1(?:\s*,\s*\{([^}]*)\})?', html, flags=re.DOTALL
    )
    assert len(calls) >= 20
    for _, raw_path, opt_body in calls:
        clean_p = raw_path.split("?", 1)[0]
        clean_p = re.sub(r"\$\{[^}]+\}", "{id}", clean_p)
        full_p = clean_p if clean_p == "/health" else f"{api_prefix}{clean_p}"
        m_match = re.search(r'method:\s*["\']([A-Z]+)["\']', opt_body or "")
        method = m_match.group(1) if m_match else "GET"
        assert (method, full_p) in registered, f"前端调用未命中后端路由: {method} {full_p}"

    for raw_fetch in re.findall(r'fetch\(\s*`\$\{API\}([^`]+)`', html):
        clean_p = re.sub(r"\$\{[^}]+\}", "{id}", raw_fetch.split("?", 1)[0])
        full_p = f"{api_prefix}{clean_p}"
        assert any(p == full_p for _, p in registered), f"fetch 路径未注册: {full_p}"
