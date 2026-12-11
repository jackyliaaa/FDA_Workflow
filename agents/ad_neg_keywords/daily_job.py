"""亚马逊 PPC 搜索词每日定时巡检脚本（交付 A：拉数 -> 诊断 -> 落盘 Bulk 草稿 -> 推飞书卡片）。"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from agents.ad_neg_keywords.engine import export_bulk_draft_csv  # noqa: E402
from agents.ad_neg_keywords.enterprise_service import send_ops_alert  # noqa: E402
from agents.ad_neg_keywords.models import InspectionReport  # noqa: E402
from agents.ad_neg_keywords.tools_api import (  # noqa: E402
    run_inspection_pipeline,
    run_multi_site_feishu_push,
)
from shared.config import get_settings  # noqa: E402
from shared.domain_rules.marketplace import site_today  # noqa: E402
from shared.erp_clients.lingxing_client import LingxingAdsClient  # noqa: E402


def _save_and_summarize(
    target_dir: Path,
    site: str,
    inspection: InspectionReport,
    feishu_res: dict[str, Any] | None,
    **extra: Any,
) -> dict[str, Any]:
    bulk_path = target_dir / f"bulk_draft_{site}.csv"
    bulk_path.write_text(export_bulk_draft_csv(inspection.bulk_drafts), encoding="utf-8")
    report_path = target_dir / f"inspection_report_{site}.json"
    report_path.write_text(inspection.model_dump_json(indent=2), encoding="utf-8")
    return {
        "site": site,
        "status": "ok",
        "data_source": inspection.summary.data_source,
        "llm_mode": inspection.summary.llm_mode,
        "reference_date": inspection.summary.reference_date.isoformat(),
        "cutoff_date": inspection.summary.attribution_cutoff_date.isoformat(),
        "unique_term_count": inspection.summary.unique_term_count,
        "total_settled_spend": str(inspection.summary.total_settled_spend),
        "currency": inspection.summary.currency,
        "decision_counts": inspection.summary.decision_counts,
        "degraded_warnings": inspection.degraded_warnings,
        "bulk_draft_path": str(bulk_path),
        "report_json_path": str(report_path),
        "feishu_push_result": feishu_res,
        **extra,
    }


def run_daily_inspection(
    sites: list[str],
    *,
    erp_mode: str = "live",
    reference_date: date | None = None,
    use_llm: bool = True,
    push_feishu: bool = True,
    live_push: bool = False,
    consolidated_card: bool = True,
    output_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """执行多站点每日 PPC 搜索词巡检，写保护默认 dry_run=True（仅 live_push=True 时外发飞书）。"""
    settings, dry_run = get_settings(), not live_push
    run_date_str = (reference_date or site_today(sites[0] if sites else "US")).isoformat()
    target_dir = output_dir or (Path(__file__).resolve().parent / "outputs" / run_date_str)
    target_dir.mkdir(parents=True, exist_ok=True)

    if len(sites) > 1 and consolidated_card and push_feishu:
        try:
            multi, by_site = run_multi_site_feishu_push(
                sites=sites,
                erp_mode=erp_mode,
                reference_date=reference_date,
                use_llm=use_llm,
                dry_run=dry_run,
                fallback_to_mock=True,
            )
            failed_map = {
                str(f.get("site") or "").strip().upper(): str(f.get("error") or "巡检失败")
                for f in (multi.get("failed_sites") or [])
            }
            results = []
            for s in sites:
                s_up = s.strip().upper()
                if s_up in by_site:
                    results.append(
                        _save_and_summarize(
                            target_dir,
                            s_up,
                            by_site[s_up],
                            multi["feishu_push_result"],
                            consolidated_card_id=multi["card_id"],
                        )
                    )
                else:
                    results.append(
                        {
                            "site": s_up,
                            "status": "error",
                            "error": failed_map.get(s_up, "巡检失败"),
                        }
                    )
            if notes := [
                f"{s}: {'；'.join(i.degraded_warnings)}"
                for s, i in by_site.items()
                if i.degraded_warnings
            ]:
                send_ops_alert(
                    "每日 PPC 巡检发生降级（ERP 辅助接口或大模型异常）",
                    "\n".join(notes),
                    dry_run=dry_run,
                )
            return results
        except Exception as exc:
            send_ops_alert("全站点每日 PPC 汇总巡检异常", str(exc), dry_run=dry_run)
            return [{"site": ",".join(sites), "status": "error", "error": str(exc)}]

    client = LingxingAdsClient(
        base_url=settings.erp_base_url,
        app_id=settings.erp_app_id,
        app_secret=settings.erp_app_secret,
        mode=erp_mode,
    )
    results = []
    for raw_site in sites:
        site = raw_site.strip().upper()
        try:
            report, src = client.fetch_search_term_report(site=site)
            insp = run_inspection_pipeline(
                report=report,
                data_source=src,
                reference_date=reference_date,
                use_llm=use_llm,
                push_feishu=push_feishu,
                dry_run=dry_run,
                erp_client=client,
            )
            results.append(_save_and_summarize(target_dir, site, insp, insp.feishu_push_result))
        except Exception as exc:
            send_ops_alert(f"{site}站每日 PPC 巡检异常", str(exc), dry_run=dry_run)
            results.append({"site": site, "status": "error", "error": str(exc)})
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="亚马逊 PPC 搜索词每日定时巡检")
    parser.add_argument("--sites", nargs="+", default=["US", "DE", "JP"])
    parser.add_argument("--erp-mode", choices=["live", "mock"], default="live")
    parser.add_argument("--reference-date", default=None)
    parser.add_argument("--use-llm", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--push-feishu", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--consolidated-card", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--live-push", action="store_true", default=False)
    parser.add_argument("--output-dir", default=None)
    args = parser.parse_args()
    summary = run_daily_inspection(
        sites=args.sites,
        erp_mode=args.erp_mode,
        reference_date=date.fromisoformat(args.reference_date) if args.reference_date else None,
        use_llm=args.use_llm,
        push_feishu=args.push_feishu,
        live_push=args.live_push,
        consolidated_card=args.consolidated_card,
        output_dir=Path(args.output_dir) if args.output_dir else None,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
