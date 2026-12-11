"""N-gram 词根聚合引擎：识别多个低点击/零单长尾词共享同一垃圾词根的隐性出血浪费。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from agents.ad_neg_keywords.models import AggregatedSearchTerm, NgramWasteFinding
from shared.domain_rules.guards import is_asin_term, normalize_term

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
    }
)
_TOKEN_RE = re.compile(r"[a-z0-9äöüß\u3040-\u30ff\u4e00-\u9fff]+", re.IGNORECASE)


@dataclass
class _NgramAcc:
    clicks: int = 0
    spend: Decimal = Decimal("0")
    orders: int = 0
    currency: str = "USD"
    terms: set[str] = field(default_factory=set)
    zero_terms: set[str] = field(default_factory=set)


def analyze_ngram_waste(
    terms: list[AggregatedSearchTerm],
    *,
    min_term_count: int = 2,
    min_clicks: int = 4,
    single_term_min_clicks: int = 20,
    max_findings: int = 12,
) -> list[NgramWasteFinding]:
    """按 1-gram / 2-gram 词根聚合零单花费，揪出蚂蚁搬家式隐性烧钱词根。"""
    acc: dict[tuple[int, str], _NgramAcc] = {}
    for t in terms:
        norm = normalize_term(t.customer_search_term)
        toks = (
            []
            if is_asin_term(norm)
            else [x for x in _TOKEN_RE.findall(norm) if len(x) >= 2 and x not in _STOPWORDS]
        )
        if not toks:
            continue
        grams = {(1, tok) for tok in toks} | {
            (2, f"{toks[i]} {toks[i + 1]}") for i in range(len(toks) - 1)
        }
        for gram in grams:
            b = acc.setdefault(gram, _NgramAcc(currency=t.currency))
            b.clicks += t.clicks
            b.spend += t.spend
            b.orders += t.orders_7d
            b.currency = t.currency
            b.terms.add(t.customer_search_term)
            if t.orders_7d == 0 and t.clicks > 0:
                b.zero_terms.add(t.customer_search_term)

    findings = [
        NgramWasteFinding(
            ngram=gram_text,
            n=n_val,
            currency=b.currency,
            term_count=len(b.terms),
            zero_order_term_count=len(b.zero_terms),
            total_clicks=b.clicks,
            total_spend=b.spend.quantize(Decimal("0.01")),
            total_orders=b.orders,
            sample_terms=sorted(b.zero_terms)[:4],
        )
        for (n_val, gram_text), b in acc.items()
        if b.orders == 0
        and b.spend > Decimal("0")
        and (
            (len(b.zero_terms) >= min_term_count and b.clicks >= min_clicks)
            or b.clicks >= single_term_min_clicks
        )
    ]
    findings.sort(key=lambda f: (f.total_spend, f.zero_order_term_count, f.n), reverse=True)
    return findings[:max_findings]
