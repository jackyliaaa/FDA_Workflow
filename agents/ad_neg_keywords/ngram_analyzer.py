"""N-gram 词根聚合引擎：严格连续词组窗口、日文词块切分与零单/高 ACOS 劣质词根识别。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from agents.ad_neg_keywords.models import AggregatedSearchTerm, CandidateBucket, NgramWasteFinding
from shared.domain_rules.guards import is_asin_term, matches_token_phrase, normalize_term
from shared.domain_rules.marketplace import quantize_currency_amount
from shared.domain_rules.metrics import calc_acos_pct, calc_spend_share_pct

_STOPWORDS = frozenset(
    {
        "for",
        "with",
        "and",
        "the",
        "of",
        "in",
        "to",
        "a",
        "an",
        "on",
        "by",
        "or",
        "pro",
        "für",
        "mit",
        "und",
        "der",
        "die",
        "das",
        "im",
        "zu",
        "の",
        "に",
        "を",
        "は",
        "が",
        "で",
        "と",
        "へ",
        "や",
        "用",
    }
)
_SPEC_UNIT_RE = re.compile(r"^\d+[a-z]+$|^[a-z]\d+$", re.IGNORECASE)
_JP_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_JP_SCRIPT_TOKEN_RE = re.compile(
    r"[\u30a0-\u30ffー]+|[\u4e00-\u9fff]+|[\u3040-\u309f]+|[a-z0-9]+(?:\.[0-9]+[a-z0-9]*)?",
    re.IGNORECASE,
)
_LATIN_TOKEN_RE = re.compile(
    r"[a-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f]+"
    r"(?:\.[0-9]+[a-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f]*)*",
    re.IGNORECASE,
)


@dataclass
class _NgramAcc:
    clicks: int = 0
    spend: Decimal = Decimal("0")
    sales: Decimal = Decimal("0")
    orders: int = 0
    currency: str = "USD"
    terms: set[str] = field(default_factory=set)
    zero_terms: set[str] = field(default_factory=set)
    campaigns: set[str] = field(default_factory=set)
    asins: set[str] = field(default_factory=set)


def _tokenize_contiguous(norm_term: str, site: str) -> list[tuple[str, bool]]:
    """提取保持原词相邻顺序的连续 token 列表：[(token, joined_without_space), ...]。

    - 仅过滤纯标点，绝不提前删除停用词或单字符规格词（保留 usb c / type c / iphone 8 / 5g / 4l）。
    - 对包含日文假名/汉字的无空格搜索词，按假名/汉字/ASCII 词块边界切分。
    """
    if not norm_term or is_asin_term(norm_term):
        return []
    if site.strip().upper() == "JP" or _JP_CHAR_RE.search(norm_term):
        segments: list[tuple[str, bool]] = []
        for chunk in norm_term.split():
            parts = _JP_SCRIPT_TOKEN_RE.findall(chunk)
            for idx, p in enumerate(parts):
                # 同一无空格日文词块内部相邻子块无空格拼接，跨空格处保留空格
                segments.append((p, idx > 0))
        return segments
    return [(tok, False) for tok in _LATIN_TOKEN_RE.findall(norm_term)]


def _join_window(window: list[tuple[str, bool]]) -> str:
    out: list[str] = []
    for idx, (tok, tight) in enumerate(window):
        if idx == 0:
            out.append(tok)
        elif tight:
            out.append(tok)
        else:
            out.append(" " + tok)
    return "".join(out)


def _is_valid_ngram(tokens: list[str], n: int) -> bool:
    if n == 1:
        tok = tokens[0]
        if tok in _STOPWORDS:
            return False
        if len(tok) == 1 and not _SPEC_UNIT_RE.match(tok):
            return False
        # 过滤纯平假名功能助词 1-gram
        if re.fullmatch(r"[\u3040-\u309f]+", tok):
            return False
        return True
    # 2-gram / 3-gram：严禁全为停用词，也丢弃“首尾皆为停用词”的无意义词组；允许 "for kids"、"usb c"
    if all(t in _STOPWORDS for t in tokens):
        return False
    if tokens[0] in _STOPWORDS and tokens[-1] in _STOPWORDS:
        return False
    return True


def extract_contiguous_ngrams(
    term: str, *, site: str = "US", max_n: int = 3
) -> set[tuple[int, str]]:
    """从原始搜索词连续滑动窗口提取合法 1/2/3-gram（每个输出必为原词连续子串）。"""
    norm = normalize_term(term)
    seq = _tokenize_contiguous(norm, site)
    if not seq:
        return set()
    grams: set[tuple[int, str]] = set()
    upper = min(max(1, max_n), 3)
    for n in range(1, upper + 1):
        for i in range(len(seq) - n + 1):
            win = seq[i : i + n]
            toks = [t for t, _ in win]
            if not _is_valid_ngram(toks, n):
                continue
            grams.add((n, _join_window(win)))
    return grams


def _is_protected_gram(gram_text: str, norm_protected: set[str]) -> bool:
    """判断词根是否命中自有品牌词保护（词边界匹配）。"""
    if not norm_protected:
        return False
    return any(
        matches_token_phrase(gram_text, p) or matches_token_phrase(p, gram_text)
        for p in norm_protected
        if p
    )


def _is_whitelisted_gram(gram_text: str, campaigns: set[str], wl: set[tuple[str, str]]) -> bool:
    """判断词根是否在白名单保护范围内。"""
    if not wl:
        return False
    if ("", gram_text) in wl or ("*", gram_text) in wl:
        return True
    return bool(campaigns) and all((cmp_name, gram_text) in wl for cmp_name in campaigns)


def analyze_ngram_waste(
    terms: list[AggregatedSearchTerm],
    *,
    min_term_count: int = 2,
    min_clicks: int = 4,
    single_term_min_clicks: int | None = None,
    high_acos_min_clicks: int = 20,
    target_acos_pct: Decimal = Decimal("25.00"),
    high_acos_multiplier: Decimal = Decimal("2.5"),
    scope: Literal["site", "campaign", "asin"] = "site",
    max_findings: int = 12,
    protected_terms: set[str] | None = None,
    campaign_protected_terms: dict[str, set[str]] | None = None,
    asin_protected_terms: dict[str, set[str]] | None = None,
    whitelisted_entries: set[tuple[str, str]] | None = None,
) -> list[NgramWasteFinding]:
    """按连续 1/2/3-gram 词根聚合零单与极高 ACOS 浪费，精准匹配亚马逊 Negative Phrase 机制。"""
    acc: dict[tuple[str, int, str], _NgramAcc] = {}
    total_settled_spend = sum((t.spend for t in terms), Decimal("0"))
    wl = whitelisted_entries or set()
    cmp_prot_norm = {
        k: {normalize_term(p) for p in v if normalize_term(p)}
        for k, v in (campaign_protected_terms or {}).items()
    }
    asin_prot_norm = {
        k.upper(): {normalize_term(p) for p in v if normalize_term(p)}
        for k, v in (asin_protected_terms or {}).items()
    }

    for t in terms:
        norm_t = normalize_term(t.customer_search_term)
        if t.bucket == CandidateBucket.WHITELIST_PROTECTED or (
            norm_t
            and (
                ("", norm_t) in wl
                or ("*", norm_t) in wl
                or (t.campaign_name, norm_t) in wl
            )
        ):
            continue
        grams = extract_contiguous_ngrams(t.customer_search_term, site=t.site, max_n=3)
        if not grams:
            continue
        if scope == "asin":
            scope_key = t.asin.upper() or t.campaign_name or "ALL"
        elif scope == "campaign":
            scope_key = t.campaign_name or t.asin.upper() or "ALL"
        else:
            scope_key = t.site.upper() or "ALL"
        local_prot = cmp_prot_norm.get(t.campaign_name, set()) | asin_prot_norm.get(
            t.asin.upper(), set()
        )
        for n_val, gram_text in grams:
            if (
                ("", gram_text) in wl
                or ("*", gram_text) in wl
                or (t.campaign_name, gram_text) in wl
            ):
                continue
            if local_prot and _is_protected_gram(gram_text, local_prot):
                continue
            b = acc.setdefault((scope_key, n_val, gram_text), _NgramAcc(currency=t.currency))
            b.clicks += t.clicks
            b.spend += t.spend
            b.sales += t.sales_7d
            b.orders += t.orders_7d
            b.currency = t.currency
            b.terms.add(t.customer_search_term)
            if t.orders_7d == 0 and t.clicks > 0:
                b.zero_terms.add(t.customer_search_term)
            if t.campaign_name:
                b.campaigns.add(t.campaign_name)
            if t.asin:
                b.asins.add(t.asin)

    norm_protected = {normalize_term(p) for p in (protected_terms or set()) if normalize_term(p)}
    high_acos_threshold = target_acos_pct * high_acos_multiplier

    candidates: dict[
        tuple[str, int, str], tuple[_NgramAcc, Literal["zero_order", "high_acos"], Decimal | None]
    ] = {}
    for (scope_key, n_val, gram_text), b in acc.items():
        if b.spend <= Decimal("0"):
            continue
        if _is_protected_gram(gram_text, norm_protected):
            continue
        if _is_whitelisted_gram(gram_text, b.campaigns, wl):
            continue

        if b.orders == 0:
            if (len(b.zero_terms) >= min_term_count and b.clicks >= min_clicks) or (
                single_term_min_clicks is not None and b.clicks >= single_term_min_clicks
            ):
                candidates[(scope_key, n_val, gram_text)] = (b, "zero_order", None)
        else:
            acos_val = calc_acos_pct(b.spend, b.sales)
            if (
                len(b.terms) >= min_term_count
                and b.clicks >= high_acos_min_clicks
                and b.sales > Decimal("0")
                and acos_val is not None
                and acos_val >= high_acos_threshold
            ):
                candidates[(scope_key, n_val, gram_text)] = (b, "high_acos", acos_val)

    # 同一作用域内，若 1-gram 被更长 2/3-gram 完全覆盖且命中同一批词集合，则去重保留更精准词组
    longer_grams_by_scope: dict[str, list[tuple[str, set[str]]]] = {}
    for (scope_key, n_val, gram_text), (b, _, _) in candidates.items():
        if n_val >= 2:
            longer_grams_by_scope.setdefault(scope_key, []).append((gram_text, b.terms))

    findings: list[NgramWasteFinding] = []
    for (scope_key, n_val, gram_text), (b, waste_type, acos_val) in candidates.items():
        if n_val == 1 and any(
            matches_token_phrase(g_long, gram_text) and b.terms == long_terms
            for g_long, long_terms in longer_grams_by_scope.get(scope_key, [])
        ):
            continue
        sample_pool = b.zero_terms if waste_type == "zero_order" else b.terms
        action_text = (
            "建议词组否定"
            if waste_type == "zero_order"
            else f"极高ACOS词根（{acos_val}%），建议降价或词组否定评估"
        )
        findings.append(
            NgramWasteFinding(
                ngram=gram_text,
                n=n_val,
                currency=b.currency,
                term_count=len(b.terms),
                zero_order_term_count=len(b.zero_terms),
                total_clicks=b.clicks,
                total_spend=quantize_currency_amount(b.spend, b.currency),
                total_sales=quantize_currency_amount(b.sales, b.currency),
                total_orders=b.orders,
                acos_pct=acos_val,
                waste_type=waste_type,
                suggested_action=action_text,
                sample_terms=sorted(sample_pool)[:4],
                campaigns=sorted(b.campaigns),
                asins=sorted(b.asins),
                spend_share_pct=calc_spend_share_pct(b.spend, total_settled_spend),
            )
        )
    findings.sort(key=lambda f: (f.total_spend, f.zero_order_term_count, f.n), reverse=True)
    return findings[:max_findings]
