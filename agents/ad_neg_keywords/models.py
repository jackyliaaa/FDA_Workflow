"""亚马逊 PPC 搜索词巡检 Agent 数据模型与接口契约（全 Decimal 精度）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class DecisionType(StrEnum):
    """运营标准五分类决策。"""

    EXACT_NEGATIVE = "精准否定"
    PHRASE_NEGATIVE = "词组否定"
    BID_DOWN_WATCH = "降价观察"
    HARVEST_KEYWORD = "提词拓词"
    HOLD = "暂不处理"


class CandidateBucket(StrEnum):
    """Python 确定性预过滤分桶。"""

    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    WHITELIST_PROTECTED = "WHITELIST_PROTECTED"
    BRAND_PROTECTED = "BRAND_PROTECTED"
    ZERO_ORDER_CANDIDATE = "ZERO_ORDER_CANDIDATE"
    HIGH_ACOS_CANDIDATE = "HIGH_ACOS_CANDIDATE"
    HARVEST_CANDIDATE = "HARVEST_CANDIDATE"
    HEALTHY_HOLD = "HEALTHY_HOLD"


class InspectionThresholds(BaseModel):
    """巡检确定性阈值配置（待业务确认后可按站点/类目覆盖）。"""

    attribution_delay_days: int = Field(default=3, ge=0, le=14)
    min_clicks: int = Field(default=10, ge=1)
    min_harvest_orders: int = Field(default=3, ge=1)
    harvest_max_acos_pct: Decimal = Field(default=Decimal("15.00"))
    bid_down_warning_ratio: Decimal = Field(default=Decimal("0.85"))
    default_bid_down_pct: Decimal = Field(default=Decimal("-15"))
    default_target_acos_pct: Decimal = Field(default=Decimal("25.00"))
    spend_stop_multiplier: Decimal = Field(default=Decimal("1.0"), ge=Decimal("0"))
    harvest_isolation_enabled: bool = False
    llm_batch_size: int = Field(default=10, ge=1, le=25)


class ProductAttributeCard(BaseModel):
    """商品核心属性卡（供 LLM 区分强相关大词与不兼容垃圾词）。"""

    asin: str
    sku: str
    msku: str = ""
    brand: str
    campaigns: list[str] = Field(default_factory=list)
    selling_price: Decimal | None = None
    currency: str = "USD"
    site_prices: dict[str, Decimal] = Field(default_factory=dict)
    target_acos_pct: Decimal = Field(default=Decimal("25.00"))
    breakeven_acos_pct: Decimal = Field(default=Decimal("38.00"))
    lifecycle_stage: Literal["launch", "mature", "clearance"] = "mature"
    default_negative_level: Literal["auto", "ad_group", "campaign"] = "auto"
    product_title: str = ""
    core_features: list[str] = Field(default_factory=list)
    exclusions: list[str] = Field(default_factory=list)
    own_brand_terms: list[str] = Field(default_factory=list)
    competitor_terms: list[str] = Field(default_factory=list)
    summary_context: str = ""


class AggregatedSearchTerm(BaseModel):
    """按 (store_id, site, campaign_name, normalized customer_search_term) 聚合后的确定性指标。"""

    site: str
    store_id: str = "default"
    currency: str
    campaign_name: str
    asin: str = ""
    asins: list[str] = Field(default_factory=list)
    sku: str = ""
    ad_group_names: list[str] = Field(default_factory=list)
    match_types: list[str] = Field(default_factory=list)
    customer_search_term: str
    is_asin_term: bool = False
    is_own_brand: bool = False
    term_utf8_bytes: int = 0
    impressions: int = 0
    clicks: int = 0
    spend: Decimal = Decimal("0")
    sales_7d: Decimal = Decimal("0")
    orders_7d: int = 0
    ctr_pct: Decimal | None = None
    cpc: Decimal | None = None
    rpc: Decimal | None = None
    formula_target_bid: Decimal | None = None
    cvr_pct: Decimal | None = None
    acos_pct: Decimal | None = None
    roas: Decimal | None = None
    spend_share_pct: Decimal = Decimal("0.00")
    unsettled_clicks: int = 0
    unsettled_spend: Decimal = Decimal("0")
    unsettled_orders_7d: int = 0
    attribution_trap_warning: bool = False
    existing_exact_campaign: str = ""
    bucket: CandidateBucket = CandidateBucket.HEALTHY_HOLD


class TermDecision(BaseModel):
    """单条搜索词最终输出（确定性指标 + 语义判定 + 小语种回译）。"""

    site: str
    store_id: str = "default"
    currency: str
    campaign_name: str
    ad_group_name: str = ""
    match_types: list[str] = Field(default_factory=list)
    asin: str = ""
    sku: str = ""
    customer_search_term: str
    search_term_zh_translation: str = ""
    bucket: CandidateBucket
    decision: DecisionType
    reason: str
    suggested_action: str = ""
    suggested_bid_change_pct: Decimal | None = None
    negative_level: Literal["campaign", "ad_group", ""] = ""
    is_asin_term: bool = False
    attribution_trap_warning: bool = False
    clicks: int
    spend: Decimal
    sales_7d: Decimal
    orders_7d: int
    acos_pct: Decimal | None = None
    cpc: Decimal | None = None
    rpc: Decimal | None = None
    formula_target_bid: Decimal | None = None
    cvr_pct: Decimal | None = None
    spend_share_pct: Decimal = Decimal("0.00")
    inventory_warning: str = ""
    target_id: str = ""
    current_bid: Decimal | None = None
    proposed_bid: Decimal | None = None
    prior_action: str = ""
    prior_handled_at: str = ""
    prior_decision_id: int | None = None


class NgramWasteFinding(BaseModel):
    """N-gram 词根聚合浪费发现（零单隐性出血词根 + 极高 ACOS 劣质词根）。"""

    ngram: str
    n: int
    currency: str
    term_count: int
    zero_order_term_count: int
    total_clicks: int
    total_spend: Decimal
    total_sales: Decimal = Decimal("0.00")
    total_orders: int
    acos_pct: Decimal | None = None
    waste_type: Literal["zero_order", "high_acos"] = "zero_order"
    suggested_action: str = "建议词组否定"
    sample_terms: list[str] = Field(default_factory=list)
    campaigns: list[str] = Field(default_factory=list)
    asins: list[str] = Field(default_factory=list)
    spend_share_pct: Decimal = Decimal("0.00")
    prior_action: str = ""
    prior_handled_at: str = ""
    prior_decision_id: int | None = None


class BulkDraftRow(BaseModel):
    """亚马逊 Bulk 批量操作草稿行（兼容官方 Bulk v2 与中文人工复核表）。"""

    product: str = "Sponsored Products"
    entity: str
    operation: str = "Create"
    campaign_id: str = ""
    ad_group_id: str = ""
    campaign_name: str
    ad_group_name: str = ""
    state: str = "enabled"
    keyword_or_asin_text: str
    product_targeting_expression: str = ""
    match_type: str = ""
    bid: str = ""
    bid_change_note: str = ""
    reason: str = ""
    orders_7d: int = 0
    spend_share_pct: str = "0"
    bid_change_pct: str = "0"
    inventory_warning: str = ""


class InspectionSummary(BaseModel):
    """巡检总览统计。"""

    site: str
    store_id: str = "default"
    currency: str
    data_source: str
    encoding_used: str
    reference_date: date
    attribution_cutoff_date: date
    raw_row_count: int
    settled_row_count: int
    excluded_unsettled_row_count: int
    unique_term_count: int
    llm_candidate_count: int
    llm_mode: str
    total_settled_spend: Decimal
    total_settled_sales: Decimal
    total_settled_orders: int
    overall_acos_pct: Decimal | None = None
    decision_counts: dict[str, int] = Field(default_factory=dict)
    card_id: str = ""


class InspectionReport(BaseModel):
    """完整搜索词巡检输出报告。"""

    summary: InspectionSummary
    decisions: list[TermDecision]
    bulk_drafts: list[BulkDraftRow] = Field(default_factory=list)
    ngram_findings: list[NgramWasteFinding] = Field(default_factory=list)
    inventory_alerts: list[dict[str, Any]] = Field(default_factory=list)
    promo_mode_active: bool = False
    whitelisted_skipped_count: int = 0
    degraded_warnings: list[str] = Field(default_factory=list)
    feishu_preview: dict[str, Any] | None = None
    feishu_push_result: dict[str, Any] | None = None


class ErpInspectRequest(BaseModel):
    site: str = "US"
    store_id: str = "default"
    erp_mode: str = "mock"
    reference_date: date | None = None
    lookback_days: int | None = Field(default=None, ge=1, le=90)
    use_llm: bool = True
    push_feishu: bool = False
    dry_run: bool = True
    thresholds: InspectionThresholds | None = None


class ApplyActionsRequest(BaseModel):
    site: str
    store_id: str = "default"
    card_id: str = ""
    erp_mode: str = "mock"
    dry_run: bool = True
    actions: list[dict[str, Any]]


class ApplyActionsResponse(BaseModel):
    executed: bool
    dry_run: bool
    mode: str
    idempotency_key: str
    action_count: int
    message: str
    actions_preview: list[dict[str, Any]] = Field(default_factory=list)


class DifyInspectRequest(BaseModel):
    site: str = "US"
    store_id: str = "default"
    erp_mode: str = "live"
    offline_csv_text: str = ""
    precomputed_json: str = ""
    notes: str = ""
    use_llm: bool = True
    push_feishu: bool = False
    dry_run: bool = True


class DifyInspectResponse(BaseModel):
    summary: InspectionSummary
    markdown_report: str
    bulk_draft_count: int
    bulk_draft_csv_preview: str
    decisions: list[TermDecision]
    feishu_push_result: dict[str, Any] | None = None


class WebDecisionActionRequest(BaseModel):
    action: str
    card_id: str = ""
    item_id: str
    search_term: str
    match_type: str = "NEGATIVE_EXACT"
    campaign_id: str = ""
    ad_group_id: str = ""
    asin: str = ""
    site: str = "US"
    store_id: str = "default"
    operator_name: str = "网页端运营"
    operator_role: str = "operator"
    reason_note: str = ""
    spend_7d: str = "0"
    currency: str = "USD"
    orders_7d: int = 0
    spend_share_pct: Decimal = Decimal("0")
    bid_change_pct: Decimal = Decimal("0")
    inventory_warning: str = ""
    target_id: str = ""
    old_bid: str = ""
    new_bid: str = ""
    dry_run: bool = True
    auto_escalate: bool = False


class WebDecisionActionResponse(BaseModel):
    toast_type: str
    toast_content: str
    item_id: str
    action: str
    dry_run: bool
    handled_at: str
    decision_id: int | None = None
    execution_status: str = "simulated"
    escalated: bool = False
    escalation_id: int | None = None
    assigned_manager: str = ""
    feishu_synced: bool = False


class BulkExportRequest(BaseModel):
    card_id: str = ""
    site: str = "US"
    store_id: str = "default"
    export_mode: str = "safe_or_approved"
    csv_format: Literal["audit_draft", "amazon_bulk_v2"] = "audit_draft"
    include_harvest_isolation: bool = False
    operator_name: str = "网页端运营"
    drafts: list[BulkDraftRow] = Field(default_factory=list)


class FeishuPushCardRequest(BaseModel):
    card_id: str
    store_id: str = "default"
    dry_run: bool = True


class MultiSiteFeishuPushRequest(BaseModel):
    sites: list[str] = Field(default_factory=lambda: ["US", "DE", "JP"])
    store_id: str = "default"
    erp_mode: str = "live"
    reference_date: date | None = None
    use_llm: bool = True
    dry_run: bool = True
    fallback_to_mock: bool = True


class PpcAssistantAskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    history: list[dict[str, str]] = Field(default_factory=list)
    report_context: dict[str, Any] | None = None


class PpcAssistantAskResponse(BaseModel):
    answer: str
    refused: bool = False
    knowledge_source: str = "dify_kb"
    llm_mode: str = "primary_llm"
    citations: list[dict[str, str]] = Field(default_factory=list)


class ProductCardUpsertRequest(BaseModel):
    asin: str = Field(min_length=4, max_length=32)
    sku: str = ""
    msku: str = ""
    brand: str = ""
    campaigns: list[str] = Field(default_factory=list)
    selling_price: str = ""
    currency: str = "USD"
    target_acos_pct: str = "25.00"
    breakeven_acos_pct: str = "38.00"
    lifecycle_stage: Literal["launch", "mature", "clearance"] = "mature"
    default_negative_level: Literal["auto", "ad_group", "campaign"] = "auto"
    product_title: str = ""
    core_features: list[str] = Field(default_factory=list)
    exclusions: list[str] = Field(default_factory=list)
    own_brand_terms: list[str] = Field(default_factory=list)
    competitor_terms: list[str] = Field(default_factory=list)


class EscalationReviewRequest(BaseModel):
    decision: Literal["approve", "reject"]
    review_note: str = ""
    dry_run: bool | None = None
