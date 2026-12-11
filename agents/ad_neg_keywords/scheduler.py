"""跨平台 PPC 每日定时巡检调度器（随 Git 仓库与 compose.yaml 移植，内置当日幂等防重锁）。"""

from __future__ import annotations

import argparse
import json
import re
import signal
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from agents.ad_neg_keywords.daily_job import run_daily_inspection  # noqa: E402
from agents.ad_neg_keywords.decision_store import DecisionStore  # noqa: E402
from agents.ad_neg_keywords.enterprise_service import (  # noqa: E402
    ScheduleConfigModel,
    get_schedule_config,
    send_ops_alert,
)
from shared.config import WorkspaceSettings  # noqa: E402

DEFAULT_LOCK_PATH = Path(__file__).resolve().parent / "outputs" / ".scheduler_last_run.json"
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def parse_hhmm(time_str: str) -> tuple[int, int]:
    m = _HHMM_RE.match(time_str.strip())
    if not m:
        raise ValueError(f"无效的每日运行时间格式 '{time_str}'，期望 HH:MM（如 08:30）")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时间超出合法范围 '{time_str}'，小时需在 0-23，分钟需在 0-59")
    return hour, minute


def parse_sites_csv(sites_str: str) -> list[str]:
    sites = [s.strip().upper() for s in sites_str.split(",") if s.strip()]
    if not sites:
        raise ValueError("PPC_DAILY_SITES 不能为空，请至少配置一个站点（如 US,DE）")
    return sites


def next_run_datetime(
    now: datetime, hour: int, minute: int, already_ran_today: bool = False
) -> datetime:
    if now.tzinfo is None:
        raise ValueError("now 必须显式绑定时区 (ZoneInfo)")
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return candidate + timedelta(days=1) if (already_ran_today or now >= candidate) else candidate


def should_run_now(
    now: datetime, hour: int, minute: int, *, completed_sites: set[str], target_sites: list[str]
) -> bool:
    if now.tzinfo is None:
        raise ValueError("now 必须显式绑定时区 (ZoneInfo)")
    return any(s not in completed_sites for s in target_sites) and now >= now.replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )


def _completed_sites_for_date(lock_path: Path, date_str: str) -> set[str]:
    if not lock_path.exists():
        return set()
    try:
        state = json.loads(lock_path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    if not isinstance(state, dict) or str(state.get("last_run_date") or "") != date_str:
        return set()
    comp = state.get("completed_sites")
    return {str(s).upper() for s in comp if str(s).strip()} if isinstance(comp, list) else {"*"}


def _resolve_schedule(settings: WorkspaceSettings | None) -> ScheduleConfigModel:
    if settings is None:
        return get_schedule_config(DecisionStore().db)
    return ScheduleConfigModel(
        enabled=settings.ppc_daily_schedule_enabled,
        run_time=settings.ppc_daily_run_time,
        timezone=settings.ppc_daily_timezone,
        sites=parse_sites_csv(settings.ppc_daily_sites),
        erp_mode=settings.ppc_daily_erp_mode,
        use_llm=settings.ppc_daily_use_llm,
        live_push=settings.ppc_daily_live_push,
    )


def run_scheduled_cycle(
    *,
    settings: WorkspaceSettings | None = None,
    now: datetime | None = None,
    force: bool = False,
    dry_run_override: bool | None = None,
    lock_path: Path | None = None,
    runner: Callable[..., list[dict[str, Any]]] = run_daily_inspection,
) -> dict[str, Any]:
    """执行单次调度周期（含当日幂等防重锁与部分失败同日重试）。"""
    sched_cfg = _resolve_schedule(settings)
    tz = ZoneInfo(sched_cfg.timezone)
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    today_str = current.date().isoformat()
    resolved_lock = lock_path or DEFAULT_LOCK_PATH
    sites = list(sched_cfg.sites)
    done_today = _completed_sites_for_date(resolved_lock, today_str)

    if not force:
        if "*" in done_today or all(s in done_today for s in sites):
            return {
                "skipped": True,
                "reason": "already_ran_today",
                "date": today_str,
                "completed_sites": sorted(done_today),
            }
        pending = [s for s in sites if s not in done_today]
    else:
        pending = list(sites)

    live_push = (not dry_run_override) if dry_run_override is not None else sched_cfg.live_push
    results = runner(
        sites=pending,
        erp_mode=sched_cfg.erp_mode,
        use_llm=sched_cfg.use_llm,
        push_feishu=True,
        live_push=live_push,
    )

    ok_sites = set(done_today - {"*"})
    failed: list[str] = []
    for item in results:
        item_sites = [
            s.strip().upper() for s in str(item.get("site") or "").split(",") if s.strip()
        ]
        if item.get("status") == "ok":
            ok_sites.update(item_sites)
        else:
            failed.extend(item_sites or pending)
    if not failed and ok_sites:
        ok_sites.update(pending)
    if failed:
        send_ops_alert(
            title=f"每日 PPC 定时巡检部分站点失败 ({','.join(failed)})",
            detail=json.dumps(results, ensure_ascii=False),
            dry_run=not live_push,
        )
    if dry_run_override is not True and (ok_sites or not failed):
        resolved_lock.parent.mkdir(parents=True, exist_ok=True)
        resolved_lock.write_text(
            json.dumps(
                {
                    "last_run_date": today_str,
                    "ran_at": current.isoformat(),
                    "completed_sites": sorted(ok_sites),
                    "failed_sites": sorted(set(failed)),
                    "status": "partial_failed" if failed else "ok",
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    return {
        "skipped": False,
        "date": today_str,
        "ran_at": current.isoformat(),
        "sites": pending,
        "completed_sites": sorted(ok_sites),
        "failed_sites": sorted(set(failed)),
        "live_push": live_push,
        "results": results,
    }


def serve_forever(
    *,
    settings: WorkspaceSettings | None = None,
    lock_path: Path | None = None,
    poll_interval_seconds: float = 30.0,
    now_fn: Callable[[], datetime] | None = None,
    runner: Callable[..., list[dict[str, Any]]] = run_daily_inspection,
    max_loops: int | None = None,
    retry_backoff_seconds: float = 300.0,
) -> None:
    """常驻调度循环：按配置时区与每日时间定时触发，支持失败同日重试与优雅退出。"""
    if settings is not None and not settings.ppc_daily_schedule_enabled:
        print("[PPC Scheduler] PPC_DAILY_SCHEDULE_ENABLED=false，调度器未启用并安全退出。")
        return
    init_sched = _resolve_schedule(settings)
    tz, (hour, minute) = ZoneInfo(init_sched.timezone), parse_hhmm(init_sched.run_time)
    sites, resolved_lock, running = (
        list(init_sched.sites),
        lock_path or DEFAULT_LOCK_PATH,
        True,
    )

    def _stop(signum: int, _frame: Any) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    def _get_now(cur_tz: ZoneInfo) -> datetime:
        dt = now_fn() if now_fn else datetime.now(cur_tz)
        return dt.astimezone(cur_tz) if dt.tzinfo else dt.replace(tzinfo=cur_tz)

    now = _get_now(tz)
    done = _completed_sites_for_date(resolved_lock, now.date().isoformat())
    nxt = next_run_datetime(
        now, hour, minute, already_ran_today=("*" in done or all(s in done for s in sites))
    )
    print(
        f"[PPC Scheduler] 已启动 | 启用={init_sched.enabled} | 时区={init_sched.timezone} | "
        f"每日时间={init_sched.run_time} | 站点={','.join(sites)} | 下次推送={nxt.isoformat()}",
        flush=True,
    )

    loops, last_attempt = 0, None
    while running and (max_loops is None or loops < max_loops):
        loops += 1
        cur_sched = _resolve_schedule(settings)
        tz = ZoneInfo(cur_sched.timezone)
        hour, minute = parse_hhmm(cur_sched.run_time)
        sites = list(cur_sched.sites)
        now = _get_now(tz)
        done = _completed_sites_for_date(resolved_lock, now.date().isoformat())
        eff_done = set(sites) if "*" in done else done
        in_backoff = (
            last_attempt is not None
            and last_attempt.date() == now.date()
            and (now - last_attempt).total_seconds() < retry_backoff_seconds
        )
        if (
            cur_sched.enabled
            and not in_backoff
            and should_run_now(now, hour, minute, completed_sites=eff_done, target_sites=sites)
        ):
            last_attempt = now
            try:
                res = run_scheduled_cycle(
                    settings=settings, now=now, lock_path=resolved_lock, runner=runner
                )
                print(
                    f"[PPC Scheduler] 执行完成: {json.dumps(res, ensure_ascii=False)}", flush=True
                )
            except Exception as exc:
                send_ops_alert(
                    title="每日 PPC 调度循环异常",
                    detail=str(exc),
                    dry_run=not cur_sched.live_push,
                )
            now = _get_now(tz)
            done = _completed_sites_for_date(resolved_lock, now.date().isoformat())
            eff_done = set(sites) if "*" in done else done

        all_done = all(s in eff_done for s in sites)
        target = next_run_datetime(now, hour, minute, already_ran_today=all_done)
        if not all_done and last_attempt is not None and last_attempt.date() == now.date():
            retry_at = last_attempt + timedelta(seconds=retry_backoff_seconds)
            if retry_at > now:
                target = min(target, retry_at)
        if max_loops is not None and loops >= max_loops:
            break
        sleep_sec = min(max((target - now).total_seconds(), 0.0), poll_interval_seconds)
        if sleep_sec > 0 and running:
            time.sleep(sleep_sec)


def main() -> None:
    parser = argparse.ArgumentParser(description="亚马逊 PPC 每日定时巡检跨平台调度器")
    parser.add_argument("--run-now", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if args.run_now:
        print(
            json.dumps(
                run_scheduled_cycle(
                    settings=None, force=args.force, dry_run_override=True if args.dry_run else None
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    serve_forever(settings=None)


if __name__ == "__main__":
    main()
