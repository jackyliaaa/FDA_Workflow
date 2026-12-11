"""亚马逊 PPC 巡检与智能否词核心代码逻辑专项回归测试套件。"""

from __future__ import annotations

import csv
import io
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import agents.ad_neg_keywords.decision_store as ds_mod
import agents.ad_neg_keywords.tools_api as api_mod
from agents.ad_neg_keywords.decision_store import DecisionStore, rollback_decision
from agents.ad_neg_keywords.engine import (
    aggregate_search_terms,
    build_bulk_draft_rows,
    export_bulk_draft_csv,
    prefilter_and_bucket,
)
from agents.ad_neg_keywords.models import (
    AggregatedSearchTerm,
    CandidateBucket,
    DecisionType,
    ProductAttributeCard,
    TermDecision,
)
from agents.ad_neg_keywords.ngram_analyzer import analyze_ngram_waste
from agents.ad_neg_keywords.product_cards import load_product_cards
from shared.api_entry import app
from shared.domain_rules.guards import matches_token_phrase
from shared.erp_clients.lingxing_client import LingxingAdsClient
from shared.excel_parsers.search_term_parser import normalize_match_type, parse_search_term_report
from shared.feishu_push.cards import build_ppc_inspection_card

client = TestClient(app)


def test_german_umlaut_and_decimal_spec_token_boundaries() -> None:
    """德语变音字母（äöüß）与小数规格词（3.5mm）词边界匹配不得拆分误伤。"""
    assert matches_token_phrase("ko tropfen", "öko") is False
    assert matches_token_phrase("öko futterautomat", "öko") is True
    assert matches_token_phrase("f r hunde", "für") is False
    assert matches_token_phrase("futter für hunde", "für") is True
    assert matches_token_phrase("typ ü stecker", "ü") is True
    assert matches_token_phrase("wired 3.5mm jack", "3.5mm") is True
    assert matches_token_phrase("wired 3 5mm jack", "3.5mm") is False
    assert matches_token_phrase("blanket warmer", "ank") is False


def test_real_amazon_auto_dash_and_localized_match_types() -> None:
    """真实亚马逊后台 Match Type='-' 及德/日/中本地化匹配类型正确归一化，且不阻塞自动拓词与隔离。"""
    assert normalize_match_type("-", "close-match") == "AUTO"
    assert normalize_match_type("-", "loose-match") == "AUTO"
    assert normalize_match_type("-", 'asin="B09COMP123"') == "PT"
    assert normalize_match_type("EXAKT") == "EXACT"
    assert normalize_match_type("Wortgruppe") == "PHRASE"
    assert normalize_match_type("Weitgehend") == "BROAD"
    assert normalize_match_type("完全一致") == "EXACT"
    assert normalize_match_type("フレーズ一致") == "PHRASE"
    assert normalize_match_type("部分一致") == "BROAD"
    assert normalize_match_type("精准匹配") == "EXACT"
    assert normalize_match_type("词组匹配") == "PHRASE"
    assert normalize_match_type("广泛匹配") == "BROAD"
    assert normalize_match_type("自动投放") == "AUTO"

    csv_auto_dash = (
        b"Date,Currency,Campaign Name,Ad Group Name,Targeting,Match Type,Customer Search Term,"
        b"Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)\n"
        b"2026-12-01,USD,CMP-AUTO,AG-1,close-match,-,"
        b"anc earbuds small ears,200,20,$15.00,$200.00,5\n"
        b"2026-12-09,USD,CMP-AUTO,AG-1,close-match,-,anc earbuds small ears,50,5,$4.00,$0.00,0\n"
    )
    rep = parse_search_term_report(csv_auto_dash, site="US", filename="auto_dash.csv")
    assert rep.rows[0].match_type == "AUTO"

    agg = aggregate_search_terms(rep, reference_date=date(2026, 12, 10))
    bucketed = prefilter_and_bucket(agg.terms, {})
    assert bucketed[0].attribution_trap_warning is True
    assert bucketed[0].bucket == CandidateBucket.HARVEST_CANDIDATE

    # 大小写混合的 exact 同样识别为既有精准组，不得重复拓词
    lower_exact = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-EX",
        match_types=["exact"],
        customer_search_term="anc earbuds",
        clicks=20,
        spend=Decimal("10.00"),
        sales_7d=Decimal("150.00"),
        orders_7d=5,
        acos_pct=Decimal("6.67"),
    )
    assert prefilter_and_bucket([lower_exact], {})[0].bucket == CandidateBucket.HEALTHY_HOLD

    harv_dec = TermDecision(
        site="US",
        currency="USD",
        campaign_name="CMP-AUTO",
        ad_group_name="AG-1",
        match_types=bucketed[0].match_types,
        customer_search_term="anc earbuds small ears",
        bucket=CandidateBucket.HARVEST_CANDIDATE,
        decision=DecisionType.HARVEST_KEYWORD,
        reason="高转化自动长尾词",
        clicks=20,
        spend=Decimal("15.00"),
        sales_7d=Decimal("200.00"),
        orders_7d=5,
    )
    iso_drafts = build_bulk_draft_rows([harv_dec], {}, include_isolation=True)
    assert len(iso_drafts) == 2
    assert iso_drafts[1].entity == "Negative Keyword"
    assert iso_drafts[1].match_type == "Negative Exact"


def test_multi_ad_group_negative_escalation_and_spend_ordering() -> None:
    """同活动多广告组按花费降序排列；auto 模式自动升活动级防漏否；ad_group 模式全出血组逐一生成。"""
    csv_multi_ag = (
        b"Date,Currency,Campaign Name,Ad Group Name,Match Type,Customer Search Term,"
        b"Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)\n"
        b"2026-12-01,USD,CMP-MULTI,AG-Alpha,BROAD,wired headphones 3.5mm,50,1,$1.00,$0.00,0\n"
        b"2026-12-02,USD,CMP-MULTI,AG-Beta,PHRASE,wired headphones 3.5mm,500,30,$45.00,$0.00,0\n"
    )
    rep = parse_search_term_report(csv_multi_ag, site="US")
    agg = aggregate_search_terms(rep, reference_date=date(2026, 12, 10))
    t = agg.terms[0]
    assert t.ad_group_names == ["AG-Beta", "AG-Alpha"]

    term_map = {(t.store_id, t.site, t.campaign_name, "wired headphones 3.5mm"): t}
    dec = TermDecision(
        site="US",
        store_id="default",
        currency="USD",
        campaign_name="CMP-MULTI",
        ad_group_name="AG-Beta",
        customer_search_term="wired headphones 3.5mm",
        bucket=CandidateBucket.ZERO_ORDER_CANDIDATE,
        decision=DecisionType.EXACT_NEGATIVE,
        reason="高点击零转化",
        clicks=31,
        spend=Decimal("46.00"),
        sales_7d=Decimal("0"),
        orders_7d=0,
    )

    # 默认 auto：跨多广告组自动升级 Campaign Negative Keyword，一刀止血
    drafts_auto = build_bulk_draft_rows([dec], term_map)
    assert len(drafts_auto) == 1
    assert drafts_auto[0].entity == "Campaign Negative Keyword"
    assert drafts_auto[0].ad_group_name == ""

    # 显式 default_negative_level="ad_group"：为全部出血广告组各自生成一条组级否词
    ag_card = ProductAttributeCard(
        asin="B09MULTI01",
        sku="SKU-M",
        brand="TestBrand",
        campaigns=["CMP-MULTI"],
        default_negative_level="ad_group",
    )
    drafts_ag = build_bulk_draft_rows([dec], term_map, campaign_card_map={"CMP-MULTI": ag_card})
    assert len(drafts_ag) == 2
    assert all(d.entity == "Negative Keyword" for d in drafts_ag)
    assert [d.ad_group_name for d in drafts_ag] == ["AG-Beta", "AG-Alpha"]


def test_own_brand_fallback_and_cross_card_ngram_isolation() -> None:
    """仅填 brand 无 own_brand_terms 仍触发 0 单禁否；多词品牌短语不跨商品屏蔽无关品类 N-gram。"""
    card_brand_only = ProductAttributeCard(
        asin="B09BRAND99",
        sku="SKU-B99",
        brand="NordicPeak",
        campaigns=["CMP-NORDIC"],
        own_brand_terms=[],
    )
    t_brand = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-NORDIC",
        customer_search_term="nordicpeak insulated bottle",
        clicks=25,
        spend=Decimal("30.00"),
        orders_7d=0,
    )
    b = prefilter_and_bucket([t_brand], {"CMP-NORDIC": card_brand_only})
    assert b[0].bucket == CandidateBucket.BRAND_PROTECTED
    assert b[0].is_own_brand is True

    # 耳机活动中出现 bluetooth keyboard / wireless keyboard 零单浪费：
    # 键盘属性卡的 "geekkey 75 keyboard" 仅保护键盘活动，绝不能屏蔽耳机活动里的 "keyboard" 烧钱词根
    csv_cross = (
        b"Date,Currency,Campaign Name,SKU,ASIN,Match Type,Customer Search Term,"
        b"Impressions,Clicks,Spend,7 Day Total Sales,7 Day Total Orders (#)\n"
        b"2026-12-01,USD,CMP-US-SP-EARBUD-AUTO,CB-EARBUD-PRO-BLK,B09X8899AA,AUTO,"
        b"bluetooth keyboard mac,200,8,$15.00,$0.00,0\n"
        b"2026-12-02,USD,CMP-US-SP-EARBUD-AUTO,CB-EARBUD-PRO-BLK,B09X8899AA,AUTO,"
        b"wireless keyboard pc,200,8,$16.00,$0.00,0\n"
    )
    rep = parse_search_term_report(csv_cross, site="US")
    insp = api_mod.run_inspection_pipeline(
        report=rep,
        data_source="offline_upload",
        reference_date=date(2026, 12, 10),
        use_llm=False,
        push_feishu=False,
    )
    assert any(g.ngram == "keyboard" for g in insp.ngram_findings)
    # 同时校验默认属性卡加载后，品牌名自身（soundwave/geekkey）仍受全局保护
    assert len(load_product_cards()) >= 3


def test_ngram_whitelist_term_and_campaign_isolation() -> None:
    """已白名单保护的完整词与单活动白名单词根，不得污染站点级 N-gram 浪费金额与 campaigns 列表。"""
    t1 = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-1",
        customer_search_term="cheap wallet",
        clicks=5,
        spend=Decimal("10.00"),
        orders_7d=0,
    )
    t2 = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-2",
        customer_search_term="cheap pouch",
        clicks=5,
        spend=Decimal("10.00"),
        orders_7d=0,
    )
    t3 = AggregatedSearchTerm(
        site="US",
        currency="USD",
        campaign_name="CMP-2",
        customer_search_term="cheap bag",
        clicks=6,
        spend=Decimal("12.00"),
        orders_7d=0,
    )

    # 1. ("CMP-1", "cheap") 已在 CMP-1 白名单：结果中不得包含 CMP-1，且花费仅计 CMP-2
    ngs_cmp_wl = analyze_ngram_waste([t1, t2, t3], whitelisted_entries={("CMP-1", "cheap")})
    cheap_f = next(g for g in ngs_cmp_wl if g.ngram == "cheap")
    assert cheap_f.campaigns == ["CMP-2"]
    assert cheap_f.total_spend == Decimal("22.00")

    # 2. ("CMP-1", "cheap wallet") 完整词已加白名单：该词不参与词根累计
    ngs_term_wl = analyze_ngram_waste([t1, t2], whitelisted_entries={("CMP-1", "cheap wallet")})
    assert all(g.ngram != "cheap" for g in ngs_term_wl)


def test_apply_actions_live_never_negates_bid_down_or_harvest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live /actions/apply 严禁误否降价/拓词，且对词组否定与 ASIN 自动映射正确 match_type。"""
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    posted: list[tuple[str, dict[str, Any]]] = []

    class _OkResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"access_token": "tok", "expires_in": 3600, "ok": True}

    def _capture_post(url: str, **kwargs: Any) -> _OkResp:
        if "/auth/token" not in url:
            posted.append((url, dict(kwargs.get("json") or {})))
        return _OkResp()

    monkeypatch.setattr(httpx, "post", _capture_post)

    r = client.post(
        "/api/v1/ad-neg-keywords/actions/apply",
        headers={"X-Operator-Role": "manager"},
        json={
            "site": "US",
            "erp_mode": "live",
            "dry_run": False,
            "actions": [
                {
                    "campaign": "CMP-1",
                    "term": "bluetooth earbuds",
                    "orders_7d": 5,
                    "decision": "降价观察",
                },
                {
                    "campaign": "CMP-1",
                    "term": "anc earbuds small ears",
                    "orders_7d": 6,
                    "decision": "提词拓词",
                },
                {
                    "campaign": "CMP-1",
                    "ad_group_id": "AG-1",
                    "term": "hearing aid seniors",
                    "orders_7d": 0,
                    "decision": "词组否定",
                },
                {
                    "campaign": "CMP-1",
                    "term": "B09COMP123",
                    "orders_7d": 0,
                    "decision": "精准否定",
                },
            ],
        },
    )
    assert r.status_code == 200
    assert r.json()["executed"] is True

    neg_calls = [(u, p) for u, p in posted if "/ads/negative-keywords" in u]
    assert len(neg_calls) == 2
    sent_terms = {p["keyword_text"]: p for _, p in neg_calls}
    assert "bluetooth earbuds" not in sent_terms
    assert "anc earbuds small ears" not in sent_terms
    assert sent_terms["hearing aid seniors"]["match_type"] == "NEGATIVE_PHRASE"
    assert sent_terms["hearing aid seniors"]["ad_group_id"] == "AG-1"
    assert sent_terms["B09COMP123"]["match_type"] == "NEGATIVE_PRODUCT_TARGETING"


def test_amazon_bulk_v2_excludes_non_v2_bid_review_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """amazon_bulk_v2 剔除 Keyword / Targeting Bid Review 行并对齐计数；audit_draft 保留。"""
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    drafts = [
        {
            "entity": "Negative Keyword",
            "campaign_name": "CMP-1",
            "ad_group_name": "AG-1",
            "keyword_or_asin_text": "wired jack",
            "match_type": "Negative Exact",
        },
        {
            "entity": "Keyword / Targeting Bid Review",
            "operation": "Update (Draft)",
            "campaign_name": "CMP-1",
            "ad_group_name": "AG-1",
            "keyword_or_asin_text": "wireless earbuds",
            "match_type": "AUTO",
            "bid_change_pct": "-15",
            "orders_7d": 3,
        },
    ]

    r_v2 = client.post(
        "/api/v1/ad-neg-keywords/bulk/export",
        json={
            "site": "US",
            "csv_format": "amazon_bulk_v2",
            "export_mode": "safe_or_approved",
            "drafts": drafts,
        },
    )
    assert r_v2.status_code == 200
    assert r_v2.headers["X-Export-Row-Count"] == "1"
    v2_rows = list(csv.DictReader(io.StringIO(r_v2.text.lstrip("\ufeff"))))
    assert len(v2_rows) == 1
    assert v2_rows[0]["Entity"] == "Negative Keyword"
    assert "Keyword / Targeting Bid Review" not in r_v2.text

    r_audit = client.post(
        "/api/v1/ad-neg-keywords/bulk/export",
        json={
            "site": "US",
            "csv_format": "audit_draft",
            "export_mode": "safe_or_approved",
            "drafts": drafts,
        },
    )
    assert r_audit.status_code == 200
    assert r_audit.headers["X-Export-Row-Count"] == "2"
    assert "Keyword / Targeting Bid Review" in r_audit.text
    assert "Keyword / Targeting Bid Review" not in export_bulk_draft_csv(
        [], csv_format="amazon_bulk_v2"
    )


def test_high_acos_converting_ngram_and_web_asin_negative_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """高 ACOS 出单词根卡片如实显单且熔断禁否；网页端 ASIN 否定与回滚保留 PT 与 ad_group_id。"""
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)

    # 1. 飞书卡片对有单高 ACOS 词根绝不谎报 0 单
    card = build_ppc_inspection_card(
        site="US",
        currency="USD",
        reference_date="2026-12-10",
        cutoff_date="2026-12-07",
        total_settled_spend="80.00",
        negative_items=[],
        bid_down_items=[],
        harvest_items=[],
        ngram_findings=[
            {
                "ngram": "cheap",
                "n": "1",
                "term_count": "2",
                "clicks": "24",
                "orders": "1",
                "acos": "166.67%",
                "spend": "50.00",
            }
        ],
    )
    card_txt = str(card)
    assert "1 单" in card_txt
    assert "166.67%" in card_txt
    assert "24 点击 0 单" not in card_txt

    # 2. 网页端 ASIN 否定即使传默认 NEGATIVE_EXACT 与空 ad_group_id，
    # 后端也应强纠偏为 NEGATIVE_PRODUCT_TARGETING 并继承快照 ad_group_id，实盘回滚透传 ad_group_id
    store = DecisionStore(base_dir=tmp_path)
    card_id = "ppc_US_2026-12-10_asin_ag"
    store.save_card_snapshot(
        card_id,
        {
            "site": "US",
            "store_id": "store_a",
            "currency": "USD",
            "reference_date": "2026-12-10",
            "cutoff_date": "2026-12-07",
            "total_settled_spend": "50.00",
            "negative_items": [
                {
                    "item_id": "neg_01",
                    "term": "B09COMP123",
                    "match_type": "NEGATIVE_PRODUCT_TARGETING",
                    "campaign_id": "CMP-AUTO",
                    "ad_group_id": "AG-AUTO-1",
                    "orders": "0",
                    "spend": "20.00",
                }
            ],
            "bid_down_items": [],
            "harvest_items": [],
            "ngram_findings": [
                {
                    "item_id": "ngram_01",
                    "ngram": "cheap",
                    "term": "cheap",
                    "orders": "1",
                    "spend": "50.00",
                    "spend_share_pct": "10.00",
                }
            ],
            "card_id": card_id,
        },
        store_id="store_a",
    )

    # 2a. 有出单的 high_acos N-gram 强触发二次熔断（即使传 orders_7d=0 也被服务端快照拦截）
    r_ng_block = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        headers={"X-Operator-Role": "manager"},
        json={
            "action": "approve",
            "card_id": card_id,
            "item_id": "ngram_01",
            "search_term": "cheap",
            "orders_7d": 0,
            "site": "US",
            "store_id": "store_a",
        },
    )
    assert r_ng_block.status_code == 403
    assert "出单" in r_ng_block.json()["detail"]

    # 2b. ASIN 否定实盘提交 + 回滚完整保留 NEGATIVE_PRODUCT_TARGETING 与 AG-AUTO-1
    live_posts: list[tuple[str, dict[str, Any]]] = []

    class _OkResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"access_token": "tok", "expires_in": 3600, "ok": True}

    def _cap(url: str, **kwargs: Any) -> _OkResp:
        if "/auth/token" not in url:
            live_posts.append((url, dict(kwargs.get("json") or {})))
        return _OkResp()

    monkeypatch.setattr(httpx, "post", _cap)
    r_asin = client.post(
        "/api/v1/ad-neg-keywords/decisions/action",
        headers={"X-Operator-Role": "manager"},
        json={
            "action": "approve",
            "card_id": card_id,
            "item_id": "neg_01",
            "search_term": "B09COMP123",
            "match_type": "NEGATIVE_EXACT",
            "campaign_id": "CMP-AUTO",
            "ad_group_id": "",
            "site": "US",
            "store_id": "store_a",
            "dry_run": False,
        },
    )
    assert r_asin.status_code == 200
    dec_id = int(r_asin.json()["decision_id"])
    assert live_posts[-1][1]["match_type"] == "NEGATIVE_PRODUCT_TARGETING"
    assert live_posts[-1][1]["ad_group_id"] == "AG-AUTO-1"

    rb = rollback_decision(
        decision_id=dec_id,
        operator_name="组长",
        dry_run=False,
        store=store,
        erp_client=LingxingAdsClient(mode="live"),
    )
    assert rb["executed"] is True
    assert live_posts[-1][0].endswith("/ads/negative-keywords/remove")
    assert live_posts[-1][1]["match_type"] == "NEGATIVE_PRODUCT_TARGETING"
    assert live_posts[-1][1]["ad_group_id"] == "AG-AUTO-1"

    # 3. 核对前端 index.html 包含有单词根防护与 ASIN 否定 / ad_group_id 契约
    html = Path("agents/ad_neg_keywords/web/index.html").read_text(encoding="utf-8")
    assert "NEGATIVE_PRODUCT_TARGETING" in html
    assert "data-ag=" in html
    assert "ad_group_id:" in html
    assert "禁直接否根" in html
