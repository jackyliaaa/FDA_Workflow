"""跨平台多 Agent 定时巡检调度器（FBA 断货预警，默认 dry_run=True）。"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from agents.fba_stock_alert import forecast_store
from agents.fba_stock_alert.erp_sync import ErpSyncError, fetch_erp_fba_workbook
from agents.fba_stock_alert.feishu_cards import push_forecast_card

STATE_PATH = Path(__file__).resolve().parent.parent / "logs" / ".multi_scheduler_state.json"


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def run_fba_scheduled_job(
    *,
    dry_run_override: bool | None = None,
    force: bool = False,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """执行一次 FBA 断货预警定时同步与飞书推送（含站点时区当日防重锁）。"""
    cfg = forecast_store.get_fba_settings()
    tz = ZoneInfo(cfg["schedule_timezone"])
    today_str = datetime.now(tz).date().isoformat()
    lock_file = state_path or STATE_PATH
    state = _read_state(lock_file)
    if not force and state.get("fba_last_date") == today_str:
        return {
            "agent": "fba_stock_alert",
            "skipped": True,
            "reason": "already_ran_today",
            "date": today_str,
        }

    dry_run = dry_run_override if dry_run_override is not None else (not cfg["schedule_live_push"])
    results: list[dict[str, Any]] = []
    for site, store_id in (("US", "ST-AMZ-US-01"), ("DE", "ST-AMZ-DE-02")):
        try:
            wb, hist = fetch_erp_fba_workbook(site, store_id)
            run = forecast_store.save_run(
                "scheduler",
                store_id,
                wb,
                int(cfg["default_coverage_days"]),
                history_override=hist,
                source="erp",
            )
            push_res = push_forecast_card(run, transport=cfg["default_transport"], dry_run=dry_run)
            results.append(
                {
                    "site": site,
                    "store_id": store_id,
                    "ok": True,
                    "dry_run": dry_run,
                    "sent": push_res.get("sent", False),
                }
            )
        except ErpSyncError as exc:
            results.append({"site": site, "store_id": store_id, "ok": False, "error": str(exc)})

    state["fba_last_date"] = today_str
    state["fba_last_run_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    _write_state(lock_file, state)
    return {
        "agent": "fba_stock_alert",
        "skipped": False,
        "dry_run": dry_run,
        "date": today_str,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="多 Agent 定时巡检调度器")
    parser.add_argument("--agent", choices=["all", "fba"], default="all")
    parser.add_argument("--once", action="store_true", help="立即执行单次调度检查并退出")
    parser.add_argument("--dry-run", action="store_true", default=True)
    args = parser.parse_args()

    out: list[dict[str, Any]] = []
    if args.agent in {"all", "fba"}:
        out.append(run_fba_scheduled_job(dry_run_override=args.dry_run, force=args.once))
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
