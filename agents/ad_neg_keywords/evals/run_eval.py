"""亚马逊 PPC 搜索词巡检 Agent 脱敏评测脚本（覆盖 US/DE/JP 40 条人工真值）。"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from agents.ad_neg_keywords.engine import aggregate_search_terms, prefilter_and_bucket  # noqa: E402
from agents.ad_neg_keywords.models import InspectionThresholds, TermDecision  # noqa: E402
from agents.ad_neg_keywords.product_cards import (  # noqa: E402
    build_asin_card_map,
    build_campaign_card_map,
    load_product_cards,
)
from agents.ad_neg_keywords.semantic_classifier import SearchTermSemanticClassifier  # noqa: E402
from shared.excel_parsers.search_term_parser import parse_search_term_report  # noqa: E402

SAMPLES_DIR = Path(__file__).resolve().parent / "samples"
EVAL_CSV = SAMPLES_DIR / "05_Historical_Manual_Decisions_Eval.csv"
REPORT_OUT = Path(__file__).resolve().parent / "last_eval_report.json"

SITE_FILES: list[tuple[str, str]] = [
    ("US", "01_US_Sponsored_Products_Search_Term_Report.csv"),
    ("DE", "02_DE_Sponsored_Products_Search_Term_Report_EU.csv"),
    ("JP", "03_JP_Sponsored_Products_Search_Term_Report_SJIS.csv"),
]


def run_evaluation(use_llm: bool) -> dict[str, object]:
    """运行全量 40 条脱敏样本评测并返回统计结果。"""
    cards = load_product_cards(SAMPLES_DIR / "04_Product_Attribute_Cards.md")
    card_map = build_campaign_card_map(cards)
    asin_map = build_asin_card_map(cards)
    thresholds = InspectionThresholds(attribution_delay_days=3)
    classifier = SearchTermSemanticClassifier()

    decision_map: dict[tuple[str, str, str], TermDecision] = {}
    llm_modes: dict[str, str] = {}

    for site, filename in SITE_FILES:
        report = parse_search_term_report(SAMPLES_DIR / filename, site=site)
        agg = aggregate_search_terms(
            report,
            reference_date=date(2026, 12, 10),
            thresholds=thresholds,
        )
        bucketed = prefilter_and_bucket(
            agg.terms, card_map, thresholds=thresholds, asin_card_map=asin_map
        )
        decisions, _, llm_mode = classifier.classify_terms(
            bucketed,
            card_map,
            thresholds=thresholds,
            use_llm=use_llm,
            asin_card_map=asin_map,
        )
        llm_modes[site] = llm_mode
        for d in decisions:
            decision_map[(d.site, d.campaign_name, d.customer_search_term)] = d

    with EVAL_CSV.open("r", encoding="utf-8-sig", newline="") as f:
        eval_rows = list(csv.DictReader(f))

    metric_exact_matches = 0
    decision_matches = 0
    zh_required = 0
    zh_present = 0
    mismatches: list[dict[str, str]] = []

    for row in eval_rows:
        key = (row["site"], row["campaign_name"], row["customer_search_term"])
        got = decision_map.get(key)
        assert got is not None, f"Eval key missing from aggregated decisions: {key}"

        exp_clicks = int(row["settled_clicks"])
        exp_spend = Decimal(row["settled_spend"])
        exp_orders = int(row["settled_orders_7d"])
        exp_acos_str = row["settled_acos_pct"]
        got_acos_str = f"{got.acos_pct}%" if got.acos_pct is not None else "N/A(0转化)"

        if (
            got.clicks == exp_clicks
            and got.spend == exp_spend
            and got.orders_7d == exp_orders
            and got_acos_str == exp_acos_str
        ):
            metric_exact_matches += 1

        if got.site in {"DE", "JP"}:
            zh_required += 1
            if got.search_term_zh_translation and "[待" not in got.search_term_zh_translation:
                zh_present += 1

        if got.decision.value == row["manual_decision"]:
            decision_matches += 1
        else:
            mismatches.append(
                {
                    "eval_id": row["eval_id"],
                    "site": row["site"],
                    "term": row["customer_search_term"],
                    "expected": row["manual_decision"],
                    "got": got.decision.value,
                    "reason": got.reason,
                }
            )

    total = len(eval_rows)
    metric_acc = f"{metric_exact_matches}/{total} ({metric_exact_matches * 100 / total:.1f}%)"
    dec_acc = f"{decision_matches}/{total} ({decision_matches * 100 / total:.1f}%)"
    summary: dict[str, object] = {
        "mode": "live_llm" if use_llm else "deterministic",
        "llm_modes_by_site": llm_modes,
        "total_eval_rows": total,
        "deterministic_metric_accuracy": metric_acc,
        "decision_accuracy": dec_acc,
        "zh_translation_coverage": f"{zh_present}/{zh_required}",
        "mismatches": mismatches,
    }
    REPORT_OUT.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run ad_neg_keywords 40-row evaluation")
    parser.add_argument(
        "--mode",
        choices=["deterministic", "live_llm"],
        default="deterministic",
        help="deterministic=仅规则兜底离线评测, live_llm=调用真实大模型",
    )
    args = parser.parse_args()
    result = run_evaluation(use_llm=(args.mode == "live_llm"))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
