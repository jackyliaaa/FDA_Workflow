"""亚马逊 PPC Agent P0/P1 Bug 修复与企业级 PPC 能力升级专项回归测试（覆盖 14 项验收项）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

import agents.ad_neg_keywords.decision_store as ds_mod
import agents.ad_neg_keywords.qa_assistant as qa_mod
import agents.ad_neg_keywords.tools_api as api_mod
from agents.ad_neg_keywords.db import PpcEnterpriseDB
from agents.ad_neg_keywords.decision_store import (
    DecisionStore,
    record_web_decision,
    rollback_decision,
)
from agents.ad_neg_keywords.engine import (
    aggregate_search_terms,
    build_bulk_draft_rows,
    compute_rpc_bid_plan,
    export_bulk_draft_csv,
    prefilter_and_bucket,
)
from agents.ad_neg_keywords.models import (
    AggregatedSearchTerm,
    CandidateBucket,
    DecisionType,
    InspectionThresholds,
    ProductAttributeCard,
    TermDecision,
)
from agents.ad_neg_keywords.ngram_analyzer import analyze_ngram_waste, extract_contiguous_ngrams
from agents.ad_neg_keywords.product_cards import parse_product_cards_markdown
from agents.ad_neg_keywords.semantic_classifier import SearchTermSemanticClassifier
from shared.api_entry import app
from shared.config import WorkspaceSettings
from shared.domain_rules.guards import escape_csv_formula, is_asin_term, matches_token_phrase
from shared.erp_clients.lingxing_client import LingxingAdsClient
from shared.excel_parsers.search_term_parser import (
    SearchTermParseError,
    parse_int_metric,
    parse_report_date,
    parse_search_term_report,
)
from shared.feishu_push.app_bot import FeishuAppBot
from shared.feishu_push.cards import build_ppc_inspection_card

client = TestClient(app)


# =====================================================================
# 1. 真实亚马逊后台列名、Summary 汇总表近 72h 告警与扩展日期格式
# =====================================================================


def test_fix_01_real_amazon_headers_summary_report_and_dates() -> None:
    assert parse_report_date("Dec 06, 2026") == date(2026, 12, 6)
    assert parse_report_date("December 06, 2026") == date(2026, 12, 6)
    assert parse_report_date("06-Dec-2026") == date(2026, 12, 6)
    assert parse_report_date("2026-12-06T09:15:00Z") == date(2026, 12, 6)

    summary_csv = (
        b"Start Date,End Date,Currency,Campaign Name,Ad Group Name,"
        b"Advertised SKU,Advertised ASIN,Match Type,Customer Search Term,"
        b"Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)\n"
        b'"Nov 26, 2026","Dec 10, 2026",USD,SP_Real_Auto,AG-1,SKU-REAL-1,B09REAL123,AUTO,'
        b"wired headphones 3.5mm,500,25,$30.00,$0.00,0\n"
    )
    rep = parse_search_term_report(summary_csv, site="US", filename="summary.csv")
    assert rep.is_summary_report is True
    assert rep.report_start_date == date(2026, 11, 26)
    assert rep.report_end_date == date(2026, 12, 10)
    assert rep.rows[0].asin == "B09REAL123"
    assert rep.rows[0].sku == "SKU-REAL-1"

    insp = api_mod.run_inspection_pipeline(
        report=rep,
        data_source="offline_upload",
        reference_date=date(2026, 12, 10),
        use_llm=False,
        push_feishu=False,
    )
    assert any("汇总周期表且包含近72h未归因数据" in w for w in insp.degraded_warnings)
    assert insp.decisions[0].asin == "B09REAL123"
    assert insp.decisions[0].sku == "SKU-REAL-1"


# =====================================================================
# 2. 德站整数列逗号放大 100 倍 Bug 修复
# =====================================================================


def test_fix_02_eu_int_metric_comma_and_decimal_error() -> None:
    assert parse_int_metric("1.234", eu_number_format=True) == 1234
    assert parse_int_metric("12,00", eu_number_format=True) == 12
    assert parse_int_metric("1.234,00", eu_number_format=True) == 1234
    with pytest.raises(SearchTermParseError, match="非零小数"):
        parse_int_metric("1,5", eu_number_format=True)


# =====================================================================
# 3. 属性卡欧站售价 €19,99、非 CMP- 真实活动名、生命周期与默认否定层级
# =====================================================================


def test_fix_03_product_cards_eu_price_real_campaigns_lifecycle_and_neg_level() -> None:
    md = """
## 1. ASIN `B09EU1999X`（德站测试款）
- **SKU / MSKU**：`SKU-DE-01` / `MSKU-DE-01`
- **所属脱敏品牌**：`AlpenPro`
- **SKU 生命周期**：`launch`
- **默认否定层级**：`ad_group`
- **关联广告活动**：
  - 德国站（EUR）：`SP_DE_Feeder_Auto`、`Brand-Defense-Exact-DE`（售价 `€19,99`，目标 ACOS `25%`）
- **核心品名**：智能喂食器
- **自家品牌词清单**：`alpenpro`
"""
    cards = parse_product_cards_markdown(md)
    assert len(cards) == 1
    c = cards[0]
    assert c.selling_price == Decimal("19.99")
    assert c.site_prices["EUR"] == Decimal("19.99")
    assert "SP_DE_Feeder_Auto" in c.campaigns
    assert "Brand-Defense-Exact-DE" in c.campaigns
    assert c.lifecycle_stage == "launch"
    assert c.default_negative_level == "ad_group"


# =====================================================================
# 4. 日元 JPY 0 位整数精度与最低竞价 2 JPY（BR-001）
# =====================================================================


def test_fix_04_jpy_zero_decimal_precision_and_min_bid(tmp_path: Path) -> None:
    # 1. LingxingAdsClient.adjust_target_bid 对 JP/JPY 保持整数与最低 2 JPY
    cli = LingxingAdsClient(mode="mock")
    res_low = cli.adjust_target_bid(
        target_id="t_jp", new_bid=Decimal("1.4"), site="JP", dry_run=True
    )
    assert res_low["payload"]["new_bid"] == "2"
    res_norm = cli.adjust_target_bid(
        target_id="t_jp", new_bid=Decimal("125.6"), currency="JPY", dry_run=True
    )
    assert res_norm["payload"]["new_bid"] == "126"

    # 2. N-gram total_spend 对 JPY 保留整数
    jp_terms = [
        AggregatedSearchTerm(
            site="JP",
            currency="JPY",
            campaign_name="CMP-JP-1",
            customer_search_term="有線 イヤホン 安い",
            clicks=5,
            spend=Decimal("600"),
            orders_7d=0,
        ),
        AggregatedSearchTerm(
            site="JP",
            currency="JPY",
            campaign_name="CMP-JP-1",
            customer_search_term="有線 ケーブル 3.5mm",
            clicks=5,
            spend=Decimal("650"),
            orders_7d=0,
        ),
    ]
    ngs = analyze_ngram_waste(jp_terms)
    assert any(g.ngram == "有線" and str(g.total_spend) == "1250" for g in ngs)

    # 3. DB ROI by_currency 对 JPY 保留整数字符串
    db = PpcEnterpriseDB(tmp_path / "jp_roi.db")
    db.insert_decision(
        {
            "card_id": "c_jp",
            "item_id": "neg_01",
            "site": "JP",
            "action_category": "negative",
            "action": "approve",
            "operator": "日本运营",
            "search_term": "有線イヤホン",
            "spend_7d": "4253",
            "currency": "JPY",
            "dry_run": True,
        }
    )
    roi = db.compute_roi_metrics()
    assert roi["by_currency"]["JPY"]["total_7d"] == "4253"


# =====================================================================
# 5. 搜索词大小写规范化聚合、多 ASIN 主 ASIN 选取与新品不抹空 ASIN/SKU
# =====================================================================


def test_fix_05_case_normalized_aggregation_multi_asin_and_new_product_preservation() -> None:
    csv_bytes = (
        b"Date,Currency,Campaign Name,SKU,ASIN,Match Type,Customer Search Term,"
        b"Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)\n"
        b"2026-12-01,USD,CMP-NEW,SKU-CHILD-A,B09CHILDA1,AUTO,Wireless Earbuds,100,6,$6.00,$0.00,0\n"
        b"2026-12-02,USD,CMP-NEW,SKU-CHILD-B,B09CHILDB2,AUTO,"
        b"wireless earbuds,200,8,$14.00,$0.00,0\n"
    )
    rep = parse_search_term_report(csv_bytes, site="US")
    agg = aggregate_search_terms(rep, reference_date=date(2026, 12, 10))
    assert len(agg.terms) == 1
    t = agg.terms[0]
    assert t.clicks == 14
    assert t.spend == Decimal("20.00")
    assert t.customer_search_term == "wireless earbuds"  # 选取花费最高的展示形式
    assert t.asin == "B09CHILDB2"
    assert t.sku == "SKU-CHILD-B"
    assert t.asins == ["B09CHILDB2", "B09CHILDA1"]

    # 无属性卡新品不得抹空 term.asin / term.sku
    bucketed = prefilter_and_bucket(agg.terms, {})
    clf = SearchTermSemanticClassifier()
    decs, _, _ = clf.classify_terms(bucketed, {}, use_llm=False)
    assert decs[0].asin == "B09CHILDB2"
    assert decs[0].sku == "SKU-CHILD-B"


# =====================================================================
# 6. 自有品牌词边界匹配/0单禁否 + LLM 后置出单词/归因词硬护栏
# =====================================================================


def test_fix_06_own_brand_boundary_zero_order_and_post_llm_guardrails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert matches_token_phrase("blanket warmer", "ank") is False
    assert matches_token_phrase("ank wireless charger", "ank") is True

    card = ProductAttributeCard(
        asin="B09BRAND01",
        sku="SKU-B",
        brand="Ank",
        campaigns=["CMP-BRAND"],
        target_acos_pct=Decimal("25.00"),
        own_brand_terms=["ank"],
    )
    t_brand_zero = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-BRAND",
        customer_search_term="ank earbuds",
        clicks=25,
        spend=Decimal("35.00"),
        orders_7d=0,
    )
    t_converting = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-BRAND",
        customer_search_term="wireless earbuds",
        clicks=25,
        spend=Decimal("40.00"),
        sales_7d=Decimal("100.00"),
        orders_7d=2,
        acos_pct=Decimal("40.00"),
        cpc=Decimal("1.60"),
        match_types=["AUTO"],
    )
    bucketed = prefilter_and_bucket([t_brand_zero, t_converting], {"CMP-BRAND": card})
    # 自有品牌 0 单词绝不进 ZERO_ORDER_CANDIDATE
    assert bucketed[0].bucket == CandidateBucket.BRAND_PROTECTED
    assert bucketed[1].bucket == CandidateBucket.HIGH_ACOS_CANDIDATE

    # 模拟 LLM 幻觉把出单词判成精准否定 -> 后置硬护栏必须强制纠偏为降价观察
    clf = SearchTermSemanticClassifier(settings=WorkspaceSettings(primary_llm_api_key="sk-valid"))
    monkeypatch.setattr(
        clf,
        "_call_openai_compatible",
        lambda **kw: [
            {
                "campaign_name": "CMP-BRAND",
                "customer_search_term": "wireless earbuds",
                "decision": "精准否定",
                "reason": "幻觉误判",
            }
        ],
    )
    decs, _, _ = clf.classify_terms(bucketed, {"CMP-BRAND": card}, use_llm=True)
    by_t = {d.customer_search_term: d for d in decs}
    assert by_t["ank earbuds"].decision == DecisionType.HOLD
    assert by_t["wireless earbuds"].decision == DecisionType.BID_DOWN_WATCH
    assert "非精准组搜索词" in by_t["wireless earbuds"].suggested_action
    assert any("硬护栏拦截" in w for w in clf.last_warnings)


# =====================================================================
# 7. 严格 10 位 ASIN 校验、ASIN 禁词组否定与商品定投否定实体
# =====================================================================


def test_fix_07_strict_asin_and_negative_product_targeting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert is_asin_term("b09x8899aa") is True
    assert is_asin_term("012345678X") is True
    assert is_asin_term("b08compet01") is False

    t_asin = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-AUTO",
        ad_group_names=["AG-1"],
        customer_search_term="b09comp123",
        is_asin_term=True,
        clicks=20,
        spend=Decimal("25.00"),
        orders_7d=0,
        bucket=CandidateBucket.ZERO_ORDER_CANDIDATE,
    )
    clf = SearchTermSemanticClassifier(settings=WorkspaceSettings(primary_llm_api_key="sk-valid"))
    monkeypatch.setattr(
        clf,
        "_call_openai_compatible",
        lambda **kw: [
            {
                "campaign_name": "CMP-AUTO",
                "customer_search_term": "b09comp123",
                "decision": "词组否定",
                "reason": "竞品ASIN零转化",
            }
        ],
    )
    decs, _, _ = clf.classify_terms([t_asin], {}, use_llm=True)
    assert decs[0].decision == DecisionType.EXACT_NEGATIVE  # 自动纠偏，严禁词组否定
    drafts = build_bulk_draft_rows(decs, {})
    assert drafts[0].entity == "Negative Product Targeting"
    assert drafts[0].keyword_or_asin_text == 'asin="B09COMP123"'
    assert "Keyword" not in drafts[0].entity

    v2_csv = export_bulk_draft_csv(drafts, csv_format="amazon_bulk_v2")
    assert "Product Targeting Expression" in v2_csv
    assert 'asin=""B09COMP123""' in v2_csv


# =====================================================================
# 8. <think> 标签剥离（分类 JSON 提取 + QA 拒答）与多批次 partial_fallback
# =====================================================================


def test_fix_08_think_tag_stripping_and_partial_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. 分类器剥离 <think> 内含花括号
    from agents.ad_neg_keywords.semantic_classifier import _extract_json_object

    raw = (
        "<think>分析 {noise: 123} 结构</think>"
        '{"items": [{"campaign_name": "C1", "customer_search_term": "t1", "decision": "精准否定"}]}'
    )
    parsed = _extract_json_object(raw)
    assert parsed["items"][0]["decision"] == "精准否定"

    # 2. QA 助手剥离 <think> 后正确识别 [OFF_TOPIC]
    class _FakeOpenAI:
        def __init__(self, **kw: object) -> None:
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **k: SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                message=SimpleNamespace(
                                    content="<think>判断偏题</think>[OFF_TOPIC] 仅回答PPC问题"
                                )
                            )
                        ]
                    )
                )
            )

    monkeypatch.setattr(qa_mod, "OpenAI", _FakeOpenAI)
    qa_res = qa_mod.answer_ppc_question(
        question="帮我推荐一本小说",
        settings=WorkspaceSettings(primary_llm_api_key="sk-valid"),
    )
    assert qa_res.refused is True

    # 3. 多批次部分失败标记 partial_fallback
    clf = SearchTermSemanticClassifier(settings=WorkspaceSettings(primary_llm_api_key="sk-valid"))
    call_idx = 0

    def _flaky_call(**kw: object) -> list[dict[str, object]]:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 2:
            raise RuntimeError("batch 2 timeout")
        return [
            {
                "campaign_name": "CMP-1",
                "customer_search_term": "term_0",
                "decision": "精准否定",
                "reason": "零单止损",
            }
        ]

    monkeypatch.setattr(clf, "_call_openai_compatible", _flaky_call)
    batch_terms = [
        AggregatedSearchTerm(
            site="US",
            currency="USD",
            campaign_name="CMP-1",
            customer_search_term=f"term_{i}",
            clicks=15,
            spend=Decimal("20.00"),
            orders_7d=0,
            bucket=CandidateBucket.ZERO_ORDER_CANDIDATE,
        )
        for i in range(4)
    ]
    _, _, llm_mode = clf.classify_terms(
        batch_terms, {}, thresholds=InspectionThresholds(llm_batch_size=2), use_llm=True
    )
    assert llm_mode == "partial_fallback"


# =====================================================================
# 9. N-gram 严格连续词组（杜绝伪连续 2-gram）、规格词保留、日文切分与高 ACOS 词根
# =====================================================================


def test_fix_09_contiguous_ngram_specs_jp_and_high_acos() -> None:
    grams = extract_contiguous_ngrams("wireless earbuds for kids usb c", site="US", max_n=3)
    gram_texts = {g for _, g in grams}
    assert "for kids" in gram_texts
    assert "usb c" in gram_texts
    assert "earbuds kids" not in gram_texts  # 杜绝跨介词伪连续 2-gram

    jp_grams = extract_contiguous_ngrams("骨伝導イヤホン水泳用", site="JP", max_n=2)
    jp_texts = {g for _, g in jp_grams}
    assert "骨伝導" in jp_texts
    assert "イヤホン" in jp_texts
    assert "骨伝導イヤホン" in jp_texts

    # 极高 ACOS 劣质词根识别（有 1 单偶然转化但点击>=20 且 ACOS>=2.5*目标ACOS）
    high_acos_terms = [
        AggregatedSearchTerm(
            site="US",
            currency="USD",
            campaign_name="CMP-1",
            customer_search_term="cheap gaming headset",
            clicks=12,
            spend=Decimal("25.00"),
            sales_7d=Decimal("30.00"),
            orders_7d=1,
        ),
        AggregatedSearchTerm(
            site="US",
            currency="USD",
            campaign_name="CMP-1",
            customer_search_term="cheap studio headset",
            clicks=12,
            spend=Decimal("25.00"),
            sales_7d=Decimal("0.00"),
            orders_7d=0,
        ),
    ]
    findings = analyze_ngram_waste(high_acos_terms, target_acos_pct=Decimal("25.00"))
    by_g = {f.ngram: f for f in findings}
    assert "cheap" in by_g
    assert by_g["cheap"].waste_type == "high_acos"
    assert by_g["cheap"].acos_pct is not None and by_g["cheap"].acos_pct >= Decimal("100.00")


# =====================================================================
# 10. 回滚状态机（Dry-Run 预览不锁死实盘、失败可重试、快照恢复、清白名单、多活动回滚）
# =====================================================================


def test_fix_10_rollback_state_machine_live_preview_retry_and_multi_campaign(
    tmp_path: Path,
) -> None:
    store = DecisionStore(base_dir=tmp_path)
    card_id = "ppc_US_2026-12-10_rb01"
    store.save_card_snapshot(
        card_id,
        {
            "site": "US",
            "store_id": "store_a",
            "currency": "USD",
            "reference_date": "2026-12-10",
            "cutoff_date": "2026-12-07",
            "total_settled_spend": "100.00",
            "negative_items": [
                {"item_id": "neg_01", "term": "bad kw", "orders": "0", "spend": "30.00"},
                {"item_id": "neg_02", "term": "keep kw", "orders": "0", "spend": "20.00"},
            ],
            "bid_down_items": [],
            "harvest_items": [],
            "card_id": card_id,
        },
        store_id="store_a",
    )

    # 1. 实盘记录 dry_run=True 回滚仅预览，绝不置 rolled_back=1
    dec_id = store.db.insert_decision(
        {
            "card_id": card_id,
            "item_id": "neg_01",
            "store_id": "store_a",
            "site": "US",
            "action_category": "negative",
            "action": "approve",
            "operator": "运营A",
            "search_term": "bad kw",
            "campaign_id": "CMP-1,CMP-2",
            "dry_run": False,
            "executed": True,
            "execution_status": "executed",
        }
    )
    store.update_item_state(
        card_id, "neg_01", {"action": "approve", "operator": "运营A", "dry_run": "0"}
    )

    preview = rollback_decision(decision_id=dec_id, operator_name="组长", dry_run=True, store=store)
    assert preview["preview_only"] is True
    assert preview["rolled_back"] is False
    orig_after_preview = store.db.get_decision(dec_id)
    assert orig_after_preview is not None and orig_after_preview["rolled_back"] is False

    # 2. 实盘回滚 ERP 失败时保持 rolled_back=0 以便重试
    class _FailCli:
        def rollback_negative_keyword(self, **kw: object) -> dict[str, object]:
            raise RuntimeError("ERP timeout")

    fail_rb = rollback_decision(
        decision_id=dec_id,
        operator_name="组长",
        dry_run=False,
        store=store,
        erp_client=_FailCli(),  # type: ignore[arg-type]
    )
    assert fail_rb["rolled_back"] is False
    assert fail_rb["execution_status"] == "failed"
    orig_after_fail = store.db.get_decision(dec_id)
    assert orig_after_fail is not None and orig_after_fail["rolled_back"] is False

    # 3. 实盘重试成功：多活动逐个回滚 + 置 rolled_back=1 + 恢复 card_snapshots 可重审状态
    seen_cmps: list[str] = []

    class _OkCli:
        def rollback_negative_keyword(self, *, campaign_id: str, **kw: object) -> dict[str, object]:
            seen_cmps.append(campaign_id)
            return {"executed": True, "campaign_id": campaign_id}

    ok_rb = rollback_decision(
        decision_id=dec_id,
        operator_name="组长",
        dry_run=False,
        store=store,
        erp_client=_OkCli(),  # type: ignore[arg-type]
    )
    assert ok_rb["rolled_back"] is True
    assert ok_rb["executed"] is True
    assert seen_cmps == ["CMP-1", "CMP-2"]
    snap_after = store.get_card_snapshot(card_id)
    assert snap_after is not None and "neg_01" not in snap_after["item_states"]

    # 4. 撤销驳回同步清理对应白名单
    rej = record_web_decision(
        action="reject",
        card_id=card_id,
        item_id="neg_02",
        search_term="keep kw",
        campaign_id="CMP-1",
        site="US",
        store_id="store_a",
        store=store,
        dry_run=True,
    )
    assert len(store.db.list_active_whitelist(site="US")) == 1
    rollback_decision(
        decision_id=int(rej["decision_id"]), operator_name="组长", dry_run=True, store=store
    )
    assert len(store.db.list_active_whitelist(site="US")) == 0


# =====================================================================
# 11. 服务端快照强校验二次熔断器（堵死客户端篡改 0 值绕过）+ /actions/apply 熔断与审计
# =====================================================================


def test_fix_11_server_snapshot_breaker_and_apply_actions_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    store = DecisionStore(base_dir=tmp_path)
    card_id = "ppc_US_2026-12-10_sec01"
    store.save_card_snapshot(
        card_id,
        {
            "site": "US",
            "store_id": "store_a",
            "currency": "USD",
            "reference_date": "2026-12-10",
            "cutoff_date": "2026-12-07",
            "total_settled_spend": "100.00",
            "negative_items": [
                {
                    "item_id": "neg_01",
                    "term": "high order term",
                    "orders": "4",
                    "spend_share_pct": "35.00",
                }
            ],
            "bid_down_items": [],
            "harvest_items": [],
            "card_id": card_id,
        },
        store_id="store_a",
    )

    # 客户端恶意篡改 orders_7d=0, spend_share_pct=0 -> 服务端仍以快照 orders=4 熔断拦截！
    r_tamper = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        headers={"X-Operator-Role": "operator"},
        json={
            "action": "approve",
            "card_id": card_id,
            "item_id": "neg_01",
            "search_term": "high order term",
            "orders_7d": 0,
            "spend_share_pct": "0",
            "site": "US",
            "store_id": "store_a",
        },
    )
    assert r_tamper.status_code == 403
    assert "出单" in r_tamper.json()["detail"]

    # /actions/apply 校验熔断并落库 decisions 审计表
    r_apply_block = client.post(
        "/api/v1/ad-neg-keywords/actions/apply",
        headers={"X-Operator-Role": "operator"},
        json={
            "site": "US",
            "store_id": "store_a",
            "actions": [
                {
                    "campaign": "CMP-1",
                    "term": "converting kw",
                    "orders_7d": 2,
                    "decision": "精准否定",
                }
            ],
        },
    )
    assert r_apply_block.status_code == 403

    r_apply_ok = client.post(
        "/api/v1/ad-neg-keywords/actions/apply",
        headers={"X-Operator-Role": "operator"},
        json={
            "site": "US",
            "store_id": "store_a",
            "actions": [
                {"campaign": "CMP-1", "term": "waste kw", "orders_7d": 0, "decision": "精准否定"}
            ],
        },
    )
    assert r_apply_ok.status_code == 200
    recent = store.list_recent_decisions(limit=5)
    assert any(r["search_term"] == "waste kw" for r in recent)


# =====================================================================
# 12. 多店铺 RBAC 严格隔离 + /inspect/dify 鉴权、precomputed_json 与 Top 50 裁剪
# =====================================================================


def test_fix_12_multi_store_rbac_isolation_and_dify_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
            "spend_7d": "90.00",
        }
    )
    store.db.record_bulk_export_batch(store_id="store_a", site="US", row_count=1)
    store.db.record_bulk_export_batch(store_id="store_b", site="US", row_count=2)
    wl_b = store.db.add_whitelist(
        store_id="store_b", site="US", campaign_id="C2", search_term="wl_b"
    )
    rt_b = store.db.upsert_routing_rule(
        store_id="store_b",
        site="US",
        scope_key="*",
        owner_name="B",
        owner_open_id="",
        feishu_chat_id="oc_b",
    )

    tok_a = store.db.create_auth_session(
        user_name="店A经理", role="manager", open_id="ou_a", allowed_stores=["store_a"]
    )
    hdr_a = {"X-Session-Token": tok_a}

    assert [
        x["store_id"]
        for x in client.get("/api/v1/ad-neg-keywords/decisions/recent", headers=hdr_a).json()[
            "items"
        ]
    ] == ["store_a"]
    assert [
        x["store_id"]
        for x in client.get("/api/v1/ad-neg-keywords/bulk/batches", headers=hdr_a).json()["items"]
    ] == ["store_a"]
    assert (
        client.get("/api/v1/ad-neg-keywords/enterprise/roi", headers=hdr_a).json()[
            "estimated_saved_7d"
        ]
        == "10.00"
    )
    assert (
        client.get("/api/v1/ad-neg-keywords/enterprise/whitelist", headers=hdr_a).json()["count"]
        == 0
    )
    assert (
        client.delete(
            f"/api/v1/ad-neg-keywords/enterprise/whitelist/{wl_b}", headers=hdr_a
        ).status_code
        == 403
    )
    assert (
        client.get("/api/v1/ad-neg-keywords/enterprise/routing", headers=hdr_a).json()["count"] == 0
    )
    assert (
        client.delete(
            f"/api/v1/ad-neg-keywords/enterprise/routing/{rt_b}", headers=hdr_a
        ).status_code
        == 403
    )

    # /inspect/dify 生产鉴权 + 未鉴权禁止 dry_run=False + Top 50 裁剪 + workflow.yml 对齐
    assert (
        client.post(
            "/api/v1/ad-neg-keywords/inspect/dify",
            json={"site": "US", "erp_mode": "mock", "use_llm": False, "dry_run": False},
        ).status_code
        == 403
    )

    monkeypatch.setattr(
        api_mod,
        "get_settings",
        lambda: WorkspaceSettings(app_env="production", dify_app_api_key="app-secret-dify"),
    )
    assert (
        client.post(
            "/api/v1/ad-neg-keywords/inspect/dify",
            json={"site": "US", "erp_mode": "mock", "use_llm": False},
        ).status_code
        == 403
    )

    big_rows = [
        "Date,Currency,Campaign Name,Customer Search Term,"
        "Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)"
    ] + [f"2026-12-01,USD,CMP-BIG,waste_kw_{i},100,15,${10 + i}.00,$0.00,0" for i in range(80)]
    r_dify_ok = client.post(
        "/api/v1/ad-neg-keywords/inspect/dify",
        headers={"X-Dify-Internal-Token": "app-secret-dify"},
        json={"site": "US", "offline_csv_text": "\n".join(big_rows), "use_llm": False},
    )
    assert r_dify_ok.status_code == 200
    assert len(r_dify_ok.json()["decisions"]) == 50  # 严格 Top 50 裁剪

    wf = yaml.safe_load(
        (
            Path(__file__).resolve().parent.parent / "agents" / "ad_neg_keywords" / "workflow.yml"
        ).read_text(encoding="utf-8")
    )
    llm_node = [n for n in wf["workflow"]["graph"]["nodes"] if n["id"] == "llm_summary_node"][0]
    assert llm_node["data"]["model"]["provider"] == "langgenius/deepseek/deepseek"
    assert llm_node["data"]["model"]["name"] == "deepseek-flash"


# =====================================================================
# 13. 动态 CPA 双因子止损 + RPC 阻尼调价 + 跨活动 Exact 查重与流量隔离
# =====================================================================


def test_fix_13_dynamic_cpa_rpc_bid_and_exact_dedup_isolation() -> None:
    # 1. 高客单品 ($200, 目标ACOS 25% -> target_cpa=$50)：12点击但仅花$18 < $50 不得误杀
    high_ticket_card = ProductAttributeCard(
        asin="B09CHAIR01",
        sku="SKU-CHAIR",
        brand="ErgoSeat",
        campaigns=["CMP-CHAIR"],
        selling_price=Decimal("200.00"),
        currency="USD",
        site_prices={"USD": Decimal("200.00")},
        target_acos_pct=Decimal("25.00"),
    )
    t_early = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-CHAIR",
        customer_search_term="ergonomic office chair",
        clicks=12,
        spend=Decimal("18.00"),
        orders_7d=0,
    )
    t_over_cpa = t_early.model_copy(
        update={"customer_search_term": "cheap folding stool", "spend": Decimal("55.00")}
    )
    b_cpa = prefilter_and_bucket([t_early, t_over_cpa], {"CMP-CHAIR": high_ticket_card})
    assert b_cpa[0].bucket == CandidateBucket.INSUFFICIENT_DATA
    assert b_cpa[1].bucket == CandidateBucket.ZERO_ORDER_CANDIDATE

    # 2. RPC 科学阻尼调价 [-30%, -5%]
    rpc, f_bid, pct, prop = compute_rpc_bid_plan(
        site="US",
        clicks=15,
        sales_7d=Decimal("90.00"),
        target_acos_pct=Decimal("25.00"),
        current_bid=Decimal("2.00"),
    )
    assert rpc == Decimal("6.00")
    assert f_bid == Decimal("1.50")
    assert pct == Decimal("-12.50")  # raw=-25%, confidence=15/30=0.5 -> -12.50%
    assert prop == Decimal("1.75")

    # 3. 跨活动 Exact 查重：AUTO 词若同 ASIN 已在 EXACT 投放则不重复进 HARVEST_CANDIDATE
    t_exact = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-EXACT",
        asin="B09CHAIR01",
        match_types=["EXACT"],
        customer_search_term="mesh lumbar chair",
        clicks=20,
        spend=Decimal("20.00"),
        sales_7d=Decimal("200.00"),
        orders_7d=5,
        acos_pct=Decimal("10.00"),
    )
    t_auto_dup = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-AUTO",
        asin="B09CHAIR01",
        match_types=["AUTO"],
        customer_search_term="mesh lumbar chair",
        clicks=15,
        spend=Decimal("15.00"),
        sales_7d=Decimal("200.00"),
        orders_7d=4,
        acos_pct=Decimal("7.50"),
    )
    b_dedup = prefilter_and_bucket([t_exact, t_auto_dup], {})
    assert b_dedup[1].bucket == CandidateBucket.HEALTHY_HOLD
    assert b_dedup[1].existing_exact_campaign == "CMP-EXACT"

    # 4. 拓词开启流量隔离时自动生成配套 Negative Exact 行
    harv_dec = TermDecision(
        site="US",
        currency="USD",
        campaign_name="CMP-AUTO",
        ad_group_name="AG-AUTO-1",
        match_types=["AUTO"],
        customer_search_term="mesh chair tall",
        bucket=CandidateBucket.HARVEST_CANDIDATE,
        decision=DecisionType.HARVEST_KEYWORD,
        reason="高转化长尾词",
        clicks=15,
        spend=Decimal("12.00"),
        sales_7d=Decimal("150.00"),
        orders_7d=4,
    )
    iso_drafts = build_bulk_draft_rows([harv_dec], {}, include_isolation=True)
    assert len(iso_drafts) == 2
    assert iso_drafts[0].match_type == "Exact"
    assert iso_drafts[1].entity == "Negative Keyword"
    assert iso_drafts[1].match_type == "Negative Exact"


# =====================================================================
# 14. CSV 公式注入防护、ROI 降价不虚增与 N-gram 去重、飞书动态徽标与 /feishu/push-card
# =====================================================================


def test_fix_14_csv_formula_roi_accuracy_feishu_push_card_and_frontend_fixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. CSV 公式注入转义
    assert escape_csv_formula("=CMD|' /C calc'!A0").startswith("'")
    assert escape_csv_formula("+SUM(A1:A2)").startswith("'")
    assert escape_csv_formula("@evil").startswith("'")
    assert escape_csv_formula("-15.00") == "-15.00"  # 合法负数保留原值
    assert escape_csv_formula("-SUM(A1)").startswith("'")

    # 2. ROI：降价按幅度核算，且同一卡片内被已批准 N-gram 覆盖的零单词不重复虚增
    db = PpcEnterpriseDB(tmp_path / "roi_acc.db")
    db.insert_decision(
        {
            "card_id": "c_roi",
            "item_id": "ngram_01",
            "site": "US",
            "action_category": "negative",
            "action": "approve",
            "operator": "运营",
            "search_term": "for kids",
            "campaign_id": "CMP-1",
            "spend_7d": "30.00",
            "currency": "USD",
        }
    )
    db.insert_decision(
        {
            "card_id": "c_roi",
            "item_id": "neg_01",
            "site": "US",
            "action_category": "negative",
            "action": "approve",
            "operator": "运营",
            "search_term": "earbuds for kids",
            "campaign_id": "CMP-1",
            "spend_7d": "18.00",
            "currency": "USD",
        }
    )
    db.insert_decision(
        {
            "card_id": "c_roi",
            "item_id": "bid_01",
            "site": "US",
            "action_category": "bid_down",
            "action": "approve_bid_down",
            "operator": "运营",
            "search_term": "wireless earbuds",
            "campaign_id": "CMP-1",
            "spend_7d": "100.00",
            "bid_change_pct": "-20",
            "currency": "USD",
        }
    )
    roi = db.compute_roi_metrics()
    # 30.00 (ngram) + 0.00 (earbuds for kids 被覆盖去重) + 20.00 (100 * 20%) = 50.00
    assert roi["estimated_saved_7d"] == "50.00"

    # 3. 飞书卡片动态徽标：实盘模式不再硬编码 DRY-RUN
    live_card = build_ppc_inspection_card(
        site="US",
        currency="USD",
        reference_date="2026-12-10",
        cutoff_date="2026-12-07",
        total_settled_spend="50.00",
        negative_items=[{"item_id": "neg_01", "term": "bad kw", "spend": "20.00"}],
        bid_down_items=[],
        harvest_items=[],
        dry_run=False,
        card_id="c_live",
        item_states={
            "neg_01": {"action": "approve", "operator": "组长", "dry_run": "0", "executed": "1"}
        },
    )
    card_txt = str(live_card)
    assert "实盘已执行" in card_txt
    assert "已确认否词（组长） · DRY-RUN" not in card_txt

    # 4. POST /feishu/push-card 保留已有审批状态不重跑 LLM
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    sent_cards: list[dict[str, object]] = []
    monkeypatch.setattr(
        FeishuAppBot,
        "send_card",
        lambda self, card, chat_id="", dry_run=True: (
            sent_cards.append(card)
            or {"sent": not dry_run, "dry_run": dry_run, "message_id": "om_push_1"}
        ),
    )
    r_insp = client.post(
        "/api/v1/ad-neg-keywords/inspect/erp",
        json={
            "site": "US",
            "store_id": "store_a",
            "erp_mode": "mock",
            "use_llm": False,
            "push_feishu": False,
        },
    )
    assert r_insp.status_code == 200
    cid = r_insp.json()["summary"]["card_id"]
    first_neg = next(
        d for d in r_insp.json()["decisions"] if d["decision"] in {"精准否定", "词组否定"}
    )
    r_app = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        json={
            "action": "approve",
            "card_id": cid,
            "item_id": "neg_01",
            "search_term": first_neg["customer_search_term"],
            "campaign_id": first_neg["campaign_name"],
            "site": "US",
            "store_id": "store_a",
        },
    )
    assert r_app.status_code == 200
    r_push = client.post(
        "/api/v1/ad-neg-keywords/feishu/push-card",
        json={"card_id": cid, "store_id": "store_a", "dry_run": True},
    )
    assert r_push.status_code == 200
    assert r_push.json()["preserved_state_count"] == 1
    assert len(sent_cards) == 1

    # 5. 前端 index.html 关键修复核对
    html = (
        Path(__file__).resolve().parent.parent / "agents" / "ad_neg_keywords" / "web" / "index.html"
    ).read_text(encoding="utf-8")
    assert '<option value="operator" selected>' in html
    assert 'id="store-input"' in html
    assert '<option value="mock">' in html
    assert 'e.target.closest("#tabs .tab")' in html
    assert 'apiJson("/feishu/push-card"' in html
    assert "${location.origin}${location.pathname}" in html
    assert 'apiJson(`/enterprise/roi?site=${encodeURIComponent(site)}`)' in html


# =====================================================================
# 15. 复盘页 /enterprise/roi 按站点联动过滤与空态本币展示
# =====================================================================


def test_fix_15_roi_endpoint_filters_by_site_and_returns_site_currency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    store = DecisionStore(base_dir=tmp_path)
    store.db.insert_decision(
        {
            "card_id": "c_us_roi",
            "item_id": "neg_01",
            "store_id": "default",
            "site": "US",
            "action_category": "negative",
            "action": "approve",
            "operator": "运营",
            "search_term": "wired headphones",
            "spend_7d": "125.30",
            "currency": "USD",
            "dry_run": True,
        }
    )

    r_de = client.get("/api/v1/ad-neg-keywords/enterprise/roi?site=DE")
    assert r_de.status_code == 200
    de_data = r_de.json()
    assert de_data["approved_count"] == 0
    assert de_data["by_currency"] == {}
    assert de_data["estimated_saved_currency"] == "EUR"
    assert de_data["estimated_saved_7d"] == "0.00"
    assert de_data["estimated_saved_14d"] == "0.00"

    r_jp = client.get("/api/v1/ad-neg-keywords/enterprise/roi?site=JP")
    assert r_jp.status_code == 200
    jp_data = r_jp.json()
    assert jp_data["approved_count"] == 0
    assert jp_data["estimated_saved_currency"] == "JPY"
    assert jp_data["estimated_saved_7d"] == "0"

    r_us = client.get("/api/v1/ad-neg-keywords/enterprise/roi?site=US")
    assert r_us.status_code == 200
    us_data = r_us.json()
    assert us_data["approved_count"] == 1
    assert us_data["estimated_saved_currency"] == "USD"
    assert us_data["estimated_saved_7d"] == "125.30"


# =====================================================================
# 16. Bad Case 管理迁移至设置中心并支持列表查询与浏览器下载
# =====================================================================


def test_fix_16_bad_cases_migrated_to_settings_and_downloadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    store = DecisionStore(base_dir=tmp_path)
    store.db.add_bad_case(
        site="US",
        search_term="bluetooth earbuds",
        ai_decision="bid_down",
        operator_reason="运营驳回",
    )

    r_list = client.get("/api/v1/ad-neg-keywords/enterprise/bad-cases")
    assert r_list.status_code == 200
    assert r_list.json()["count"] == 1
    assert r_list.json()["items"][0]["search_term"] == "bluetooth earbuds"

    import agents.ad_neg_keywords.enterprise_service as es_mod

    monkeypatch.setattr(es_mod, "EVALS_DIR", tmp_path / "evals")
    r_dl = client.get("/api/v1/ad-neg-keywords/enterprise/bad-cases/download")
    assert r_dl.status_code == 200
    assert "bad_cases_feedback.csv" in r_dl.headers.get("content-disposition", "")
    assert "bluetooth earbuds" in r_dl.text

    html = (
        Path(__file__).resolve().parent.parent / "agents" / "ad_neg_keywords" / "web" / "index.html"
    ).read_text(encoding="utf-8")
    assert 'data-st="st-badcases"' in html
    assert 'id="st-bc-tbody"' in html
    assert 'id="rv-bc-tbody"' not in html


# =====================================================================
# 17. 已审批搜索词巡检刷新幂等置灰沉底 + 表格 10 条/页分页
# =====================================================================


def test_fix_17_handled_terms_persist_on_re_inspect_and_clear_on_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)

    r1 = client.post(
        "/api/v1/ad-neg-keywords/inspect/erp",
        json={"site": "US", "store_id": "default", "erp_mode": "mock", "use_llm": False},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    neg_terms = [d for d in d1["decisions"] if d["decision"] in ("精准否定", "词组否定")]
    assert neg_terms, "expected at least one negative keyword decision in mock US report"
    target = neg_terms[0]
    assert target["prior_action"] == ""

    act_resp = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        json={
            "action": "approve",
            "card_id": d1["summary"]["card_id"],
            "item_id": "neg_01",
            "search_term": target["customer_search_term"],
            "match_type": "NEGATIVE_EXACT",
            "campaign_id": target["campaign_name"],
            "site": "US",
            "store_id": "default",
            "spend_7d": str(target["spend"]),
            "currency": target["currency"],
            "dry_run": True,
        },
    )
    assert act_resp.status_code == 200
    dec_id = act_resp.json()["decision_id"]

    # 再次点击「开始巡检」，同一搜索词应带出 prior_action="approve" 供前端置灰沉底
    r2 = client.post(
        "/api/v1/ad-neg-keywords/inspect/erp",
        json={"site": "US", "store_id": "default", "erp_mode": "mock", "use_llm": False},
    )
    assert r2.status_code == 200
    matched = [
        d
        for d in r2.json()["decisions"]
        if d["customer_search_term"] == target["customer_search_term"]
        and d["campaign_name"] == target["campaign_name"]
    ]
    assert matched and matched[0]["prior_action"] == "approve"
    assert matched[0]["prior_handled_at"]
    assert matched[0]["prior_decision_id"] == dec_id

    # 撤销审批后再次巡检，prior_action 自动清空恢复待办状态
    rb = client.post(
        f"/api/v1/ad-neg-keywords/decisions/{dec_id}/rollback?operator_name=test&dry_run=true"
    )
    assert rb.status_code == 200
    r3 = client.post(
        "/api/v1/ad-neg-keywords/inspect/erp",
        json={"site": "US", "store_id": "default", "erp_mode": "mock", "use_llm": False},
    )
    assert r3.status_code == 200
    matched3 = [
        d
        for d in r3.json()["decisions"]
        if d["customer_search_term"] == target["customer_search_term"]
        and d["campaign_name"] == target["campaign_name"]
    ]
    assert matched3 and matched3[0]["prior_action"] == ""

    html = (
        Path(__file__).resolve().parent.parent / "agents" / "ad_neg_keywords" / "web" / "index.html"
    ).read_text(encoding="utf-8")
    assert "ITEMS_PAGE_SIZE = 10" in html
    assert 'id="decision-pagination"' in html
    assert 'id="ngram-pagination"' in html
    assert "row-handled" in html


# =====================================================================
# 18. 巡检周期单框双分组下拉（1-7 天 / 8-14 天）端到端过滤
# =====================================================================


def test_fix_18_lookback_days_dropdown_and_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)

    r_14 = client.post(
        "/api/v1/ad-neg-keywords/inspect/erp",
        json={
            "site": "US",
            "store_id": "default",
            "erp_mode": "mock",
            "lookback_days": 14,
            "use_llm": False,
        },
    )
    assert r_14.status_code == 200

    r_7 = client.post(
        "/api/v1/ad-neg-keywords/inspect/erp",
        json={
            "site": "US",
            "store_id": "default",
            "erp_mode": "mock",
            "lookback_days": 7,
            "use_llm": False,
        },
    )
    assert r_7.status_code == 200
    assert r_7.json()["summary"]["raw_row_count"] < r_14.json()["summary"]["raw_row_count"]

    html = (
        Path(__file__).resolve().parent.parent / "agents" / "ad_neg_keywords" / "web" / "index.html"
    ).read_text(encoding="utf-8")
    assert 'id="lookback-days-select"' in html
    assert '<optgroup label="1-7 天">' in html
    assert '<optgroup label="8-14 天">' in html
    for day in range(1, 15):
        assert f'value="{day}"' in html


# =====================================================================
# 19. 商品属性卡在线 CRUD、CSV/Excel/MD 批量导入与巡检合并
# =====================================================================


def test_fix_19_product_cards_crud_csv_import_and_inspection_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)

    # 1. 下载模板 CSV
    r_tpl = client.get("/api/v1/ad-neg-keywords/enterprise/product-cards/template")
    assert r_tpl.status_code == 200
    assert "ASIN,SKU,品牌,币种,售价" in r_tpl.text

    # 2. 批量导入 CSV（含欧站 €19,99 售价解析与自有品牌词保护）
    csv_body = (
        "ASIN,SKU,品牌,币种,售价,目标ACOS,关联广告活动,自有品牌词,核心卖点,不兼容排除项\n"
        "B09DE99881,DE-SKU-1,EuroBrand,EUR,\"€19,99\",22.00,CMP-US-SP-EARBUD-AUTO,"
        "wireless earbuds,无线蓝牙,有线\n"
    ).encode("utf-8-sig")
    r_imp = client.post(
        "/api/v1/ad-neg-keywords/enterprise/product-cards/import",
        files={"file": ("cards.csv", csv_body, "text/csv")},
    )
    assert r_imp.status_code == 200
    assert r_imp.json()["imported_count"] == 1
    assert r_imp.json()["items"][0]["selling_price"] == "19.99"

    # 3. 列表查询 & 单条新增更新
    r_list = client.get("/api/v1/ad-neg-keywords/enterprise/product-cards")
    assert r_list.status_code == 200
    assert r_list.json()["db_count"] == 1
    assert any(it["asin"] == "B09DE99881" and it["source"] == "db" for it in r_list.json()["items"])

    r_up = client.post(
        "/api/v1/ad-neg-keywords/enterprise/product-cards",
        json={
            "asin": "B09CUSTOM01",
            "sku": "CUST-01",
            "brand": "CustBrand",
            "currency": "USD",
            "selling_price": "49.99",
            "target_acos_pct": "20.00",
            "campaigns": ["CMP-CUSTOM-01"],
            "own_brand_terms": ["custbrand"],
            "core_features": ["降噪"],
            "exclusions": ["有线"],
        },
    )
    assert r_up.status_code == 200
    assert r_up.json()["item"]["asin"] == "B09CUSTOM01"

    # 4. 合并到巡检流水线生效
    from agents.ad_neg_keywords.product_cards import load_product_cards, merge_product_cards

    merged = merge_product_cards(load_product_cards(), DecisionStore().db.list_product_cards())
    assert any(c.asin == "B09DE99881" and str(c.selling_price) == "19.99" for c in merged)

    # 5. 删除自定义在线卡
    r_del = client.delete("/api/v1/ad-neg-keywords/enterprise/product-cards/B09CUSTOM01")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True

    html = (
        Path(__file__).resolve().parent.parent / "agents" / "ad_neg_keywords" / "web" / "index.html"
    ).read_text(encoding="utf-8")
    assert 'data-st="st-cards"' in html
    assert 'id="btn-import-cards"' in html
    assert 'id="st-cards-tbody"' in html


def test_fix_20_product_cards_xlsx_md_and_inspection_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    import openpyxl

    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)

    # 1. .xlsx 导入（含 JPY 售价与多值字段）
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(
        [
            "ASIN",
            "SKU",
            "品牌",
            "币种",
            "售价",
            "目标ACOS",
            "关联广告活动",
            "自有品牌词",
            "核心卖点",
            "不兼容排除项",
        ]
    )
    ws.append(
        [
            "B09JPXLSX1",
            "JP-SKU-1",
            "NipponAudio",
            "JPY",
            "¥2,980",
            "20.00",
            "CMP-JP-01|CMP-JP-02",
            "nipponaudio,ニッポン",
            "ワイヤレス|ノイズキャンセリング",
            "有線",
        ]
    )
    buf = io.BytesIO()
    wb.save(buf)
    r_xlsx = client.post(
        "/api/v1/ad-neg-keywords/enterprise/product-cards/import",
        files={
            "file": (
                "cards.xlsx",
                buf.getvalue(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert r_xlsx.status_code == 200
    xlsx_item = r_xlsx.json()["items"][0]
    assert xlsx_item["asin"] == "B09JPXLSX1"
    assert xlsx_item["selling_price"] == "2980"
    assert xlsx_item["campaigns"] == ["CMP-JP-01", "CMP-JP-02"]
    assert "nipponaudio" in xlsx_item["own_brand_terms"]

    # 2. .md 导入
    md_text = (
        "## 1. ASIN `B09MDCARD1`\n"
        "- **SKU**：`MD-SKU-1`\n"
        "- **品牌**：`MdBrand`\n"
        "- **售价**：`$59.90`\n"
        "- **目标 ACOS**：`18%`\n"
        "- **关联广告活动**：`CMP-MD-1`\n"
        "- **核心卖点**：`无线蓝牙`\n"
    ).encode()
    r_md = client.post(
        "/api/v1/ad-neg-keywords/enterprise/product-cards/import",
        files={"file": ("cards.md", md_text, "text/markdown")},
    )
    assert r_md.status_code == 200
    assert r_md.json()["items"][0]["asin"] == "B09MDCARD1"
    assert r_md.json()["items"][0]["selling_price"] == "59.90"

    # 3. 缺 ASIN 列异常 CSV -> 400
    r_bad = client.post(
        "/api/v1/ad-neg-keywords/enterprise/product-cards/import",
        files={"file": ("bad.csv", b"SKU,Brand\nS1,B1\n", "text/csv")},
    )
    assert r_bad.status_code == 400

    # 4. 端到端验证在线属性卡实时影响巡检结果（防误否保护 -> 删除后恢复）
    def _find_term(term: str) -> dict[str, object]:
        r = client.post(
            "/api/v1/ad-neg-keywords/inspect/erp",
            json={"site": "US", "store_id": "default", "erp_mode": "mock", "use_llm": False},
        )
        assert r.status_code == 200
        return next(d for d in r.json()["decisions"] if d["customer_search_term"] == term)

    before = _find_term("wired headphones 3.5mm jack")
    assert before["decision"] == "精准否定"

    r_up = client.post(
        "/api/v1/ad-neg-keywords/enterprise/product-cards",
        json={
            "asin": "B09X8899AA",
            "sku": "EARBUD-PRO",
            "brand": "SoundWave",
            "currency": "USD",
            "selling_price": "49.99",
            "target_acos_pct": "25.00",
            "campaigns": ["CMP-US-SP-EARBUD-AUTO"],
            "own_brand_terms": ["wired headphones 3.5mm jack"],
            "core_features": ["无线蓝牙"],
            "exclusions": [],
        },
    )
    assert r_up.status_code == 200

    during = _find_term("wired headphones 3.5mm jack")
    assert during["decision"] == "暂不处理"
    assert during["bucket"] == "BRAND_PROTECTED"

    r_del = client.delete("/api/v1/ad-neg-keywords/enterprise/product-cards/B09X8899AA")
    assert r_del.status_code == 200
    after = _find_term("wired headphones 3.5mm jack")
    assert after["decision"] == "精准否定"


# =====================================================================
# 21. 运营权限受限（低库存提词/高花费否词/大幅降价）自动转交主管二级审批
# =====================================================================


def test_fix_21_operator_escalation_auto_routes_to_manager_and_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    store = DecisionStore(base_dir=tmp_path)
    store.db.upsert_user_permission(
        open_id="ou_mgr_lead",
        user_name="张主管",
        role="manager",
        allowed_stores=["store_a"],
    )

    # 1. 运营点击「库存告急」提词拓词 + auto_escalate=True -> 自动转交主管，不直接落库为已批准
    r_esc = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        headers={"X-Operator-Role": "operator"},
        json={
            "action": "approve_harvest",
            "card_id": "ppc_US_2026-12-12_esc01",
            "item_id": "harv_01",
            "search_term": "wireless earbuds anc",
            "campaign_id": "CMP-US-01",
            "asin": "B09X8899AA",
            "site": "US",
            "store_id": "store_a",
            "inventory_warning": "FBA仅剩14件(安全线150件)",
            "spend_7d": "25.00",
            "currency": "USD",
            "dry_run": True,
            "auto_escalate": True,
        },
    )
    assert r_esc.status_code == 200
    d_esc = r_esc.json()
    assert d_esc["escalated"] is True
    assert d_esc["assigned_manager"] == "张主管"
    assert d_esc["execution_status"] == "pending_manager_approval"
    esc_id = d_esc["escalation_id"]
    assert isinstance(esc_id, int)

    # 2. 重复点击同一词条幂等复用同一张 pending 工单
    r_dup = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        headers={"X-Operator-Role": "operator"},
        json={
            "action": "approve_harvest",
            "card_id": "ppc_US_2026-12-12_esc01",
            "item_id": "harv_01",
            "search_term": "wireless earbuds anc",
            "campaign_id": "CMP-US-01",
            "asin": "B09X8899AA",
            "site": "US",
            "store_id": "store_a",
            "inventory_warning": "FBA仅剩14件(安全线150件)",
            "spend_7d": "25.00",
            "currency": "USD",
            "dry_run": True,
            "auto_escalate": True,
        },
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["escalation_id"] == esc_id

    # 3. 已有出单的否定词属于硬熔断，即使 auto_escalate=True 也必须直接 403 禁止转交
    r_hard = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        headers={"X-Operator-Role": "operator"},
        json={
            "action": "approve",
            "item_id": "neg_99",
            "search_term": "converting keyword",
            "orders_7d": 3,
            "site": "US",
            "store_id": "store_a",
            "auto_escalate": True,
        },
    )
    assert r_hard.status_code == 403

    # 4. 普通运营无权自己审批转交单
    r_op_rev = client.post(
        f"/api/v1/ad-neg-keywords/enterprise/escalations/{esc_id}/review",
        headers={"X-Operator-Role": "operator"},
        json={"decision": "approve"},
    )
    assert r_op_rev.status_code == 403

    # 5. 多店铺隔离：无 store_a 权限的会话看不到该工单；且关闭自动推群（feishu_chat_id 为空）
    tok_b = store.db.create_auth_session(
        user_name="B店主管", role="manager", open_id="ou_mgr_b", allowed_stores=["store_b"]
    )
    r_iso = client.get(
        "/api/v1/ad-neg-keywords/enterprise/escalations",
        headers={"X-Session-Token": tok_b},
    )
    assert r_iso.status_code == 200
    assert r_iso.json()["count"] == 0
    esc_row = store.db.get_escalation(esc_id)
    assert esc_row is not None
    assert esc_row["feishu_chat_id"] == ""
    assert esc_row["feishu_notified"] == 0

    # 6. 飞书卡片主管点击批准 -> 返回已回刷的绿色无按钮卡片，并将状态更新为 approved
    from agents.ad_neg_keywords.decision_store import process_card_action

    cb_toast, cb_card = process_card_action(
        action_value={"action": "escalation_approve", "escalation_id": str(esc_id)},
        operator_name="张主管",
        operator_open_id="ou_mgr_lead",
        store=store,
    )
    assert cb_toast["type"] == "success"
    assert cb_card is not None
    assert cb_card["card"]["header"]["template"] == "green"
    esc_after = store.db.get_escalation(esc_id)
    assert esc_after is not None and esc_after["status"] == "approved"
    assert esc_after["decision_id"] is not None

    html = (
        Path(__file__).resolve().parent.parent / "agents" / "ad_neg_keywords" / "web" / "index.html"
    ).read_text(encoding="utf-8")
    assert "auto_escalate: true" in html
    assert 'id="escalations-tbody"' in html
    assert 'id="esc-pending-count"' in html







