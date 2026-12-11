"""LLM 语义判定模块：分批推理、主备模型秒切、确定性硬护栏与规则兜底。"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

from openai import OpenAI

from agents.ad_neg_keywords.engine import compute_rpc_bid_plan
from agents.ad_neg_keywords.models import (
    AggregatedSearchTerm,
    CandidateBucket,
    DecisionType,
    InspectionThresholds,
    ProductAttributeCard,
    TermDecision,
)
from agents.ad_neg_keywords.product_cards import resolve_product_card
from shared.config import WorkspaceSettings, get_settings
from shared.dify_sync.client import strip_think_tags
from shared.domain_rules.guards import (
    matches_token_phrase,
    normalize_term,
    to_simplified_chinese,
)

_SYSTEM_PROMPT = """你是资深跨境电商亚马逊 PPC 广告投放专家。
请严格基于传入的确定性指标、预过滤分桶（bucket）和《商品核心属性卡》，对每个搜索词做出精准决策。

五分类定义与边界：
1. "精准否定"：仅适用于 ZERO_ORDER_CANDIDATE。属于具体错误规格、特定配件
   （如 replacement ear tips）、特定竞品品牌/型号词（如 sony wf 1000xm5, keychron k2 pro），
   或明确不兼容的具体产品词（如 wired headphones 3.5mm jack,
   hundefutter trockenfutter 15kg, trinkbrunnen, nassfutter, 補聴器 高齢者）。
2. "词组否定"：仅适用于 ZERO_ORDER_CANDIDATE。属于整个核心品类词根或高危合规词根完全不匹配，
   适合按词组大面拦截（如 hearing aid, bone conduction swimming,
   replacement keyboard, katzenklo, 骨伝導イヤホン 水泳）。
3. "降价观察"：适用于 HIGH_ACOS_CANDIDATE（有出单但 ACOS 偏高的核心大词/场景词）；
   或 ZERO_ORDER_CANDIDATE 中“虽 0 单但与产品强相关/仅容量或泛度偏大（如 xxl 10l），
   先降价测试而非直接否定”的词。
4. "提词拓词"：适用于 HARVEST_CANDIDATE。低 ACOS、高转化、订单达标的优质长尾词或竞品 ASIN。
5. "暂不处理"：适用于已保护或样本不足词。

铁律：
- 严禁修改或编造任何数值。
- **诊断原因（reason）硬性要求**：
  - 严格控制在 **15~20 个中文字以内**，2 秒看懂；
  - 用亚马逊运营日常大白话，直接说结论，不要书面腔和长句，格式优先「核心不匹配点 + 结论」；
  - 必须参考以下改写标杆：
    - 否词：`买家要3.5mm有线耳机，本品纯无线不兼容`
    - 否词：`找iPad键盘壳的，与本品完全无关`
    - 否词：`只买替换耳塞配件，非整机买家`
    - 降价：`核心大词有单但ACOS太高，先降价`
    - 拓词：`高转化低ACOS长尾词，提词放量`
- **简体中文铁律**：所有中文输出（`search_term_zh_translation` 和 `reason`）必须一律使用
  中国大陆规范简体中文，严禁出现繁体字、港台用语或未翻译的日文汉字（例如必须输出
  `无线蓝牙耳机`、`保护壳`、`键盘`、`助听器`、`骨传导`，严禁 `無線藍牙耳機`、`保護殼`、
  `鍵盤`、`補聴器`、`骨伝導`）。
- 若站点为 DE（德语）或 JP（日语），每个词必须提供非空的 search_term_zh_translation
  （逐词简体中文直译对照，例如 "hundefutter trockenfutter 15kg" -> "狗粮 干粮 15公斤"）；
  US 站点提供简短简体中文翻译。
- 只返回合法 JSON 对象：
  {"items": [{"campaign_name": "...", "customer_search_term": "...",
  "decision": "精准否定|词组否定|降价观察|提词拓词|暂不处理",
  "search_term_zh_translation": "...", "reason": "15到20个中文字的运营大白话结论",
  "suggested_bid_change_pct": -15 或 null}]}。"""

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_PHRASE_CONFLICT_TOKENS = (
    "hearing aid",
    "bone conduction",
    "swimming",
    "replacement keyboard",
    "katzenklo",
    "骨伝導",
    "水泳",
)
_HOLD_BUCKETS = {
    CandidateBucket.WHITELIST_PROTECTED,
    CandidateBucket.INSUFFICIENT_DATA,
    CandidateBucket.BRAND_PROTECTED,
    CandidateBucket.HEALTHY_HOLD,
}
_NEGATIVE_DECISIONS = {DecisionType.EXACT_NEGATIVE, DecisionType.PHRASE_NEGATIVE}
_NON_EXACT_MATCH_TYPES = frozenset({"AUTO", "BROAD", "PHRASE", "PT", "-"})


def _is_valid_api_key(key: str) -> bool:
    k = key.strip()
    return bool(k) and "replace-with" not in k and not k.startswith("#")


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = strip_think_tags(raw_text).strip()
    match = _JSON_BLOCK_RE.search(text)
    if match:
        text = match.group(1)
    else:
        s, e = text.find("{"), text.rfind("}")
        if s != -1 and e > s:
            text = text[s : e + 1]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("LLM 返回的 JSON 顶层不是对象")
    return parsed


def _is_own_brand_term(term: AggregatedSearchTerm, card: ProductAttributeCard | None) -> bool:
    if term.is_own_brand:
        return True
    if card is None:
        return False
    brand_terms = [bt for bt in card.own_brand_terms if bt.strip()]
    if card.brand.strip() and card.brand.strip() != "ERP同步商品":
        brand_terms.append(card.brand.strip())
    return any(matches_token_phrase(term.customer_search_term, bt) for bt in brand_terms)


def _format_bid_down_action(term: AggregatedSearchTerm, bid_pct: Decimal) -> str:
    base = f"建议降价 {abs(bid_pct)}%"
    mt_upper = {m.upper() for m in term.match_types}
    if term.orders_7d > 0 and (mt_upper & _NON_EXACT_MATCH_TYPES) and "EXACT" not in mt_upper:
        return (
            f"{base}｜非精准组搜索词：建议评估原投放词整体 ACOS，"
            "必要时单提精准控价 + 原组精准否定隔离"
        )
    return base


def _make_decision(
    term: AggregatedSearchTerm,
    card: ProductAttributeCard | None,
    *,
    decision: DecisionType,
    reason: str,
    action: str,
    zh: str = "",
    bid_pct: Decimal | None = None,
) -> TermDecision:
    return TermDecision(
        site=term.site,
        store_id=term.store_id,
        currency=term.currency,
        campaign_name=term.campaign_name,
        ad_group_name=term.ad_group_names[0] if term.ad_group_names else "",
        match_types=list(term.match_types),
        asin=(card.asin if card and card.asin else term.asin),
        sku=(card.sku if card and card.sku else term.sku),
        customer_search_term=term.customer_search_term,
        search_term_zh_translation=zh,
        bucket=term.bucket,
        decision=decision,
        reason=reason,
        suggested_action=action,
        suggested_bid_change_pct=bid_pct,
        is_asin_term=term.is_asin_term,
        attribution_trap_warning=term.attribution_trap_warning,
        clicks=term.clicks,
        spend=term.spend,
        sales_7d=term.sales_7d,
        orders_7d=term.orders_7d,
        acos_pct=term.acos_pct,
        cpc=term.cpc,
        rpc=term.rpc,
        formula_target_bid=term.formula_target_bid,
        cvr_pct=term.cvr_pct,
        spend_share_pct=term.spend_share_pct,
    )


def _deterministic_hold_decision(
    term: AggregatedSearchTerm, card: ProductAttributeCard | None
) -> TermDecision:
    if term.bucket == CandidateBucket.WHITELIST_PROTECTED:
        reason = "已入运营驳回白名单，冷却期内跳过"
    elif term.bucket == CandidateBucket.INSUFFICIENT_DATA:
        reason = f"仅{term.clicks}次点击或未达CPA止损线，先观察"
    elif term.bucket == CandidateBucket.BRAND_PROTECTED or _is_own_brand_term(term, card):
        reason = "自家品牌防御词严禁否定，保持投放观察"
    elif term.attribution_trap_warning:
        reason = "已归因期出单稳，近72h延迟防误杀"
    elif term.existing_exact_campaign:
        reason = f"同品已在 {term.existing_exact_campaign} 精准投放，观察既有精准组"
    elif "EXACT" in {m.upper() for m in term.match_types}:
        reason = "精准组出单稳且ACOS健康，保持"
    else:
        reason = "当前ACOS与转化正常，暂不调整"
    return _make_decision(term, card, decision=DecisionType.HOLD, reason=reason, action="保持观察")


def _rule_fallback_decision(
    term: AggregatedSearchTerm, card: ProductAttributeCard | None, th: InspectionThresholds
) -> TermDecision:
    norm = normalize_term(term.customer_search_term)
    target_acos = card.target_acos_pct if card is not None else th.default_target_acos_pct
    own_brand = _is_own_brand_term(term, card)
    bid_pct: Decimal | None = None

    if term.bucket == CandidateBucket.HARVEST_CANDIDATE:
        dec = DecisionType.HARVEST_KEYWORD
        act = "单独建ASIN定投组" if term.is_asin_term else "提取至手动精准组"
        reason = f"已归因期出单 {term.orders_7d} 单、ACOS {term.acos_pct}%，高转化低成本建议{act}"
    elif term.bucket == CandidateBucket.HIGH_ACOS_CANDIDATE:
        dec = DecisionType.BID_DOWN_WATCH
        _, _, rpc_pct, _ = compute_rpc_bid_plan(
            site=term.site,
            clicks=term.clicks,
            sales_7d=term.sales_7d,
            target_acos_pct=target_acos,
            cpc=term.cpc,
        )
        bid_pct = rpc_pct if rpc_pct is not None else th.default_bid_down_pct
        act = _format_bid_down_action(term, bid_pct)
        reason = f"强相关词已出单 {term.orders_7d} 单但 ACOS {term.acos_pct}% 偏高，建议降价观察"
    elif term.bucket == CandidateBucket.ZERO_ORDER_CANDIDATE:
        if own_brand or term.orders_7d > 0 or term.attribution_trap_warning:
            return _deterministic_hold_decision(term, card)
        if not term.is_asin_term and any(tok in norm for tok in _PHRASE_CONFLICT_TOKENS):
            dec, act, reason = (
                DecisionType.PHRASE_NEGATIVE,
                "添加词组否定",
                "命中明确不兼容核心品类词根且高点击 0 转化，建议词组否定",
            )
        else:
            dec = DecisionType.EXACT_NEGATIVE
            act = "添加商品定投否定" if term.is_asin_term else "添加精准否定"
            reason = f"已过归因窗口累计 {term.clicks} 次点击 0 转化，建议精准否定止损"
    else:
        return _deterministic_hold_decision(term, card)
    return _make_decision(
        term,
        card,
        decision=dec,
        reason=reason,
        action=act,
        zh="[待离线直译]" if term.site in {"DE", "JP"} else "",
        bid_pct=bid_pct,
    )


class SearchTermSemanticClassifier:
    """支持分批推理、主备大模型秒切、后置确定性硬护栏与规则兜底的搜索词分类器。"""

    def __init__(self, settings: WorkspaceSettings | None = None) -> None:
        self.settings = settings or get_settings()
        self.last_warnings: list[str] = []
        self._client_cache: dict[tuple[str, str], OpenAI] = {}

    def _get_client(self, base_url: str, api_key: str) -> OpenAI:
        key = (base_url.strip(), api_key.strip())
        if key not in self._client_cache:
            self._client_cache[key] = OpenAI(base_url=base_url, api_key=api_key, timeout=60.0)
        return self._client_cache[key]

    def _call_openai_compatible(
        self, *, base_url: str, api_key: str, model: str, user_prompt: str
    ) -> list[dict[str, Any]]:
        client = self._get_client(base_url, api_key)
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
            max_tokens=4096,
        )
        items = _extract_json_object(resp.choices[0].message.content or "").get("items", [])
        if not isinstance(items, list):
            raise ValueError("LLM 返回的 items 字段不是数组")
        return [it for it in items if isinstance(it, dict)]

    def _build_batch_prompt(
        self,
        batch: list[AggregatedSearchTerm],
        campaign_card_map: dict[str, ProductAttributeCard],
        asin_card_map: dict[str, ProductAttributeCard] | None = None,
    ) -> str:
        used_cards: dict[str, str] = {}
        rows: list[dict[str, Any]] = []
        for term in batch:
            card = resolve_product_card(
                term.campaign_name, term.asin, campaign_card_map, asin_card_map
            )
            if card and card.asin not in used_cards:
                used_cards[card.asin] = card.summary_context
            rows.append(
                {
                    "store_id": term.store_id,
                    "site": term.site,
                    "campaign_name": term.campaign_name,
                    "asin": card.asin if card else term.asin,
                    "bucket": term.bucket.value,
                    "customer_search_term": term.customer_search_term,
                    "is_asin_term": term.is_asin_term,
                    "clicks": term.clicks,
                    "spend": str(term.spend),
                    "currency": term.currency,
                    "orders_7d": term.orders_7d,
                    "acos_pct": str(term.acos_pct) if term.acos_pct is not None else "N/A(0转化)",
                }
            )
        cards_text = "\n\n".join(used_cards.values()) if used_cards else "暂无对应商品属性卡"
        return (
            f"### 商品核心属性卡\n{cards_text}\n\n"
            f"### 待判定候选搜索词清单（共 {len(rows)} 条）\n"
            f"{json.dumps(rows, ensure_ascii=False, indent=2)}"
        )

    def classify_terms(
        self,
        terms: list[AggregatedSearchTerm],
        campaign_card_map: dict[str, ProductAttributeCard],
        thresholds: InspectionThresholds | None = None,
        use_llm: bool = True,
        asin_card_map: dict[str, ProductAttributeCard] | None = None,
    ) -> tuple[list[TermDecision], int, str]:
        """对全量分桶词执行分类，返回 (decisions, llm_candidate_count, llm_mode)。"""
        th = thresholds or InspectionThresholds()
        self.last_warnings = []
        candidates: list[AggregatedSearchTerm] = []
        direct: dict[tuple[str, str, str, str], TermDecision] = {}

        for term in terms:
            card = resolve_product_card(
                term.campaign_name, term.asin, campaign_card_map, asin_card_map
            )
            key4 = (
                term.store_id,
                term.site,
                term.campaign_name,
                normalize_term(term.customer_search_term),
            )
            if term.bucket in _HOLD_BUCKETS and not (
                term.bucket in {CandidateBucket.HEALTHY_HOLD, CandidateBucket.BRAND_PROTECTED}
                and term.attribution_trap_warning
            ):
                direct[key4] = _deterministic_hold_decision(term, card)
            else:
                candidates.append(term)

        llm_mode = "rule_fallback"
        llm_results: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        has_primary = _is_valid_api_key(self.settings.primary_llm_api_key)
        has_fallback = _is_valid_api_key(self.settings.fallback_llm_api_key)
        providers = [
            (
                "primary_llm",
                self.settings.primary_llm_base_url,
                self.settings.primary_llm_api_key,
                self.settings.primary_llm_model,
                "主大模型语义诊断异常（{}），尝试切换备用模型。",
            )
            for _ in ([1] if has_primary else [])
        ] + [
            (
                "fallback_llm",
                self.settings.fallback_llm_base_url,
                self.settings.fallback_llm_api_key,
                self.settings.fallback_llm_model,
                "备用大模型语义诊断异常（{}），将降级至确定性规则。",
            )
            for _ in ([1] if has_fallback else [])
        ]

        if use_llm and candidates and providers:
            succeeded_modes: list[str] = []
            failed_batches = 0
            for i in range(0, len(candidates), th.llm_batch_size):
                batch = candidates[i : i + th.llm_batch_size]
                batch_lookup = {
                    (t.campaign_name, normalize_term(t.customer_search_term)): (
                        t.store_id,
                        t.site,
                    )
                    for t in batch
                }
                prompt = self._build_batch_prompt(batch, campaign_card_map, asin_card_map)
                items: list[dict[str, Any]] | None = None
                batch_mode: str | None = None
                for mode_name, url, key, model, warn_tpl in providers:
                    try:
                        items = self._call_openai_compatible(
                            base_url=url, api_key=key, model=model, user_prompt=prompt
                        )
                        batch_mode = mode_name
                        break
                    except Exception as exc:
                        self.last_warnings.append(warn_tpl.format(type(exc).__name__))
                if items is None or batch_mode is None:
                    failed_batches += 1
                    if not has_fallback:
                        self.last_warnings.append(
                            "大模型调用失败且未配置有效备用模型 Key，"
                            "已降级为确定性规则（无小语种直译）。"
                        )
                else:
                    succeeded_modes.append(batch_mode)
                    for it in items:
                        cmp_name = str(it.get("campaign_name", "")).strip()
                        st = str(it.get("customer_search_term", "")).strip()
                        norm_st = normalize_term(st)
                        if not (cmp_name and norm_st):
                            continue
                        st_id = str(it.get("store_id") or "").strip()
                        site_val = str(it.get("site") or "").strip().upper()
                        if not st_id or not site_val:
                            found = batch_lookup.get((cmp_name, norm_st))
                            if found is not None:
                                st_id, site_val = found
                        if st_id and site_val:
                            llm_results[(st_id, site_val, cmp_name, norm_st)] = it

            if succeeded_modes and failed_batches > 0:
                llm_mode = "partial_fallback"
            elif succeeded_modes:
                llm_mode = (
                    "fallback_llm" if "fallback_llm" in succeeded_modes else succeeded_modes[-1]
                )
            else:
                llm_mode = "rule_fallback"

        final: list[TermDecision] = []
        valid_decs = {d.value for d in DecisionType}
        for term in terms:
            key4 = (
                term.store_id,
                term.site,
                term.campaign_name,
                normalize_term(term.customer_search_term),
            )
            if key4 in direct:
                final.append(direct[key4])
                continue
            card = resolve_product_card(
                term.campaign_name, term.asin, campaign_card_map, asin_card_map
            )
            llm_item = llm_results.get(key4)
            if term.bucket in _HOLD_BUCKETS:
                hold = _deterministic_hold_decision(term, card)
                zh = to_simplified_chinese(
                    str((llm_item or {}).get("search_term_zh_translation") or "").strip()
                )
                final.append(
                    hold.model_copy(update={"search_term_zh_translation": zh}) if zh else hold
                )
                continue
            if llm_item is None or str(llm_item.get("decision", "")).strip() not in valid_decs:
                final.append(_rule_fallback_decision(term, card, th))
                continue

            dec = DecisionType(str(llm_item["decision"]).strip())
            # LLM 后置确定性硬护栏：零误杀纠偏
            if term.bucket == CandidateBucket.HARVEST_CANDIDATE and dec in _NEGATIVE_DECISIONS:
                dec = DecisionType.HARVEST_KEYWORD
                self.last_warnings.append(
                    f"硬护栏拦截：模型对高转化拓词「{term.customer_search_term}」误判为否词，已纠偏为提词拓词。"
                )
            if _is_own_brand_term(term, card) and dec in _NEGATIVE_DECISIONS:
                dec = (
                    DecisionType.BID_DOWN_WATCH
                    if term.bucket == CandidateBucket.HIGH_ACOS_CANDIDATE
                    else DecisionType.HOLD
                )
                self.last_warnings.append(
                    f"硬护栏拦截：自有品牌词「{term.customer_search_term}」禁止否定，已纠偏为{dec.value}。"
                )
            if (term.orders_7d > 0 or term.attribution_trap_warning) and dec in _NEGATIVE_DECISIONS:
                dec = (
                    DecisionType.BID_DOWN_WATCH
                    if term.bucket == CandidateBucket.HIGH_ACOS_CANDIDATE
                    else DecisionType.HOLD
                )
                self.last_warnings.append(
                    f"硬护栏拦截：出单词/归因保护词「{term.customer_search_term}」禁止否定，已纠偏为{dec.value}。"
                )
            if term.is_asin_term and dec == DecisionType.PHRASE_NEGATIVE:
                dec = DecisionType.EXACT_NEGATIVE
                self.last_warnings.append(
                    f"硬护栏拦截：ASIN 词「{term.customer_search_term}」禁止词组否定，"
                    "已纠偏为精准否定（商品定投否定）。"
                )

            bid_pct: Decimal | None = None
            if dec == DecisionType.BID_DOWN_WATCH:
                raw_bid = llm_item.get("suggested_bid_change_pct")
                if raw_bid is None:
                    target_acos = card.target_acos_pct if card else th.default_target_acos_pct
                    _, _, rpc_pct, _ = compute_rpc_bid_plan(
                        site=term.site,
                        clicks=term.clicks,
                        sales_7d=term.sales_7d,
                        target_acos_pct=target_acos,
                        cpc=term.cpc,
                    )
                    bid_pct = rpc_pct if rpc_pct is not None else th.default_bid_down_pct
                else:
                    try:
                        parsed = Decimal(str(raw_bid))
                        if Decimal("-50") <= parsed <= Decimal("-1"):
                            bid_pct = parsed
                        else:
                            bid_pct = th.default_bid_down_pct
                            self.last_warnings.append(
                                f"模型对「{term.customer_search_term}」返回非法降价幅度 "
                                f"{raw_bid}%，已由护栏重置为 {th.default_bid_down_pct}%"
                            )
                    except Exception:
                        bid_pct = th.default_bid_down_pct
                        self.last_warnings.append(
                            f"模型对「{term.customer_search_term}」返回无法解析的降价幅度 "
                            f"'{raw_bid}'，已由护栏重置为 {th.default_bid_down_pct}%"
                        )

            zh_trans = to_simplified_chinese(
                str(llm_item.get("search_term_zh_translation") or "").strip()
            )
            if term.site in {"DE", "JP"} and not zh_trans:
                zh_trans = "[待补充中文直译]"
            act_map = {
                DecisionType.EXACT_NEGATIVE: (
                    "添加商品定投否定" if term.is_asin_term else "添加精准否定"
                ),
                DecisionType.PHRASE_NEGATIVE: "添加词组否定",
                DecisionType.BID_DOWN_WATCH: _format_bid_down_action(
                    term, bid_pct or th.default_bid_down_pct
                ),
                DecisionType.HARVEST_KEYWORD: (
                    "单独建ASIN定投组" if term.is_asin_term else "提取至手动精准组"
                ),
                DecisionType.HOLD: "保持观察",
            }
            final.append(
                _make_decision(
                    term,
                    card,
                    decision=dec,
                    reason=to_simplified_chinese(
                        str(llm_item.get("reason") or "模型语义判定完成").strip()
                    ),
                    action=act_map[dec],
                    zh=zh_trans,
                    bid_pct=bid_pct,
                )
            )
        return final, len(candidates), llm_mode
