"""本地保存工作簿与 ERP 分析结果、补货认领留痕、飞书推送日志与规则配置。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from agents.fba_stock_alert.projection import analyze

DATABASE = Path(__file__).resolve().parents[2] / "logs" / "fba_workbooks.sqlite3"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATABASE, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS forecasts (
            id INTEGER PRIMARY KEY, owner TEXT NOT NULL, account TEXT NOT NULL,
            store TEXT NOT NULL, timezone TEXT NOT NULL, snapshot TEXT NOT NULL,
            version INTEGER NOT NULL, result TEXT NOT NULL,
            captured_at TEXT, source TEXT DEFAULT 'workbook',
            UNIQUE(owner, account, store, timezone, snapshot, version)
        )
        """
    )
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(forecasts)")}
    for col, col_def in (("captured_at", "TEXT"), ("source", "TEXT DEFAULT 'workbook'")):
        if col not in cols:
            conn.execute(f"ALTER TABLE forecasts ADD COLUMN {col} {col_def}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_forecasts_owner_time "
        "ON forecasts (owner, snapshot, captured_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS replenishment_actions (
            id INTEGER PRIMARY KEY,
            owner TEXT NOT NULL,
            run_id INTEGER,
            sku TEXT NOT NULL,
            sku_name TEXT NOT NULL DEFAULT '',
            risk TEXT NOT NULL DEFAULT '',
            action_type TEXT NOT NULL,
            recommended_units INTEGER,
            operator TEXT NOT NULL DEFAULT '运营',
            note TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            revoked_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS push_logs (
            id INTEGER PRIMARY KEY,
            owner TEXT NOT NULL,
            run_id INTEGER,
            store TEXT NOT NULL,
            snapshot TEXT NOT NULL,
            transport TEXT NOT NULL,
            dry_run INTEGER NOT NULL,
            status TEXT NOT NULL,
            summary TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fba_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            default_coverage_days INTEGER NOT NULL DEFAULT 14,
            spike_ratio_pct INTEGER NOT NULL DEFAULT 150,
            default_transport TEXT NOT NULL DEFAULT 'auto',
            schedule_enabled INTEGER NOT NULL DEFAULT 0,
            schedule_time TEXT NOT NULL DEFAULT '08:00',
            schedule_timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
            schedule_live_push INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    return conn


def list_runs(owner: str) -> list[dict[str, Any]]:
    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT id, account, store, timezone, snapshot, version, captured_at, source
            FROM forecasts
            WHERE owner=?
            ORDER BY snapshot DESC, id DESC
            """,
            (owner,),
        )
        return [dict(row) for row in rows]


def get_run(owner: str, run_id: int) -> dict[str, Any] | None:
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT id, version, result FROM forecasts WHERE owner=? AND id=?", (owner, run_id)
        ).fetchone()
        if row:
            return {**json.loads(row["result"]), "id": row["id"], "version": row["version"]}
        return None


def as_of_run(
    owner: str,
    at_iso: str,
    *,
    account: str | None = None,
    store: str | None = None,
) -> dict[str, Any] | None:
    """查询指定时间点（ISO 时间戳或 YYYY-MM-DD）之前最近一次分析快照。"""
    clean_at = at_iso.strip()
    target_date = clean_at[:10]
    filters = ["owner=?"]
    args: list[Any] = [owner]
    if account:
        filters.append("account=?")
        args.append(account.strip())
    if store:
        filters.append("store=?")
        args.append(store.strip())
    where = " AND ".join(filters)

    with closing(connect()) as conn:
        row = conn.execute(
            f"""
            SELECT id, version, result FROM forecasts
            WHERE {where} AND captured_at IS NOT NULL AND captured_at <= ?
            ORDER BY captured_at DESC, id DESC LIMIT 1
            """,
            (*args, clean_at),
        ).fetchone()
        if row is None:
            row = conn.execute(
                f"""
                SELECT id, version, result FROM forecasts
                WHERE {where} AND snapshot <= ?
                ORDER BY snapshot DESC, version DESC, id DESC LIMIT 1
                """,
                (*args, target_date),
            ).fetchone()
        if row:
            return {**json.loads(row["result"]), "id": row["id"], "version": row["version"]}
        return None


def save_run(
    owner: str,
    account: str,
    workbook: dict[str, Any],
    coverage: int,
    *,
    history_override: dict[tuple[str, date], int] | None = None,
    source: str = "workbook",
) -> dict[str, Any]:
    snapshot = workbook["date"]
    scope = (owner, account, workbook["store"], workbook["timezone"])
    captured_at = workbook.get("captured_at")
    effective_source = workbook.get("source") or source

    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            """
            SELECT snapshot, result FROM forecasts
            WHERE owner=? AND account=? AND store=? AND timezone=? AND snapshot>=? AND snapshot<?
            AND version=(SELECT MAX(b.version) FROM forecasts b
                         WHERE (b.owner,b.account,b.store,b.timezone,b.snapshot)=
                               (forecasts.owner,forecasts.account,forecasts.store,
                                forecasts.timezone,forecasts.snapshot))
            """,
            (*scope, (workbook["start"] - timedelta(days=1)).isoformat(), snapshot.isoformat()),
        )
        history: dict[tuple[str, date], int] = {}
        for row in previous:
            day = date.fromisoformat(row["snapshot"])
            for item in json.loads(row["result"])["items"]:
                history[item["sku"], day] = item["available"]
        if history_override:
            history.update(history_override)

        result = {
            **analyze(workbook, history, coverage),
            "account": account,
            "source": effective_source,
        }
        payload = json.dumps(result, ensure_ascii=False, default=str)
        latest = conn.execute(
            """
            SELECT id, version, result FROM forecasts WHERE owner=? AND account=? AND store=?
            AND timezone=? AND snapshot=? ORDER BY version DESC LIMIT 1
            """,
            (*scope, snapshot.isoformat()),
        ).fetchone()
        if latest and latest["result"] == payload:
            return {
                **json.loads(payload),
                "id": latest["id"],
                "version": latest["version"],
                "reused": True,
            }
        version = latest["version"] + 1 if latest else 1
        cursor = conn.execute(
            """
            INSERT INTO forecasts(
                owner,account,store,timezone,snapshot,version,result,captured_at,source
            )
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (*scope, snapshot.isoformat(), version, payload, captured_at, effective_source),
        )
        return {**json.loads(payload), "id": cursor.lastrowid, "version": version, "reused": False}


def create_action(
    owner: str,
    *,
    run_id: int | None,
    sku: str,
    sku_name: str,
    risk: str,
    action_type: str,
    recommended_units: int | None,
    operator: str,
    note: str,
) -> dict[str, Any]:
    now = _utc_now_iso()
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            INSERT INTO replenishment_actions(
                owner, run_id, sku, sku_name, risk, action_type,
                recommended_units, operator, note, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
            """,
            (
                owner,
                run_id,
                sku.strip(),
                sku_name.strip(),
                risk.strip(),
                action_type.strip(),
                recommended_units,
                operator.strip() or "运营",
                note.strip(),
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM replenishment_actions WHERE id=?", (cur.lastrowid,)
        ).fetchone()
        return dict(row)


def list_actions(owner: str, limit: int = 100) -> list[dict[str, Any]]:
    with closing(connect()) as conn:
        rows = conn.execute(
            """
            SELECT * FROM replenishment_actions
            WHERE owner=?
            ORDER BY id DESC LIMIT ?
            """,
            (owner, max(1, min(500, limit))),
        )
        return [dict(r) for r in rows]


def revoke_action(owner: str, action_id: int) -> dict[str, Any] | None:
    now = _utc_now_iso()
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM replenishment_actions WHERE owner=? AND id=?", (owner, action_id)
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE replenishment_actions SET status='revoked', revoked_at=? "
            "WHERE owner=? AND id=?",
            (now, owner, action_id),
        )
        updated = conn.execute(
            "SELECT * FROM replenishment_actions WHERE owner=? AND id=?", (owner, action_id)
        ).fetchone()
        return dict(updated)


def record_push(
    owner: str,
    *,
    run_id: int | None,
    store: str,
    snapshot: str,
    transport: str,
    dry_run: bool,
    status: str,
    summary: str,
) -> dict[str, Any]:
    now = _utc_now_iso()
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            INSERT INTO push_logs(
                owner, run_id, store, snapshot, transport, dry_run, status, summary, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (owner, run_id, store, snapshot, transport, int(dry_run), status, summary, now),
        )
        row = conn.execute("SELECT * FROM push_logs WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(row)


def list_push_logs(owner: str, limit: int = 30) -> list[dict[str, Any]]:
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM push_logs WHERE owner=? ORDER BY id DESC LIMIT ?",
            (owner, max(1, min(200, limit))),
        )
        return [dict(r) for r in rows]


_DEFAULT_SETTINGS: dict[str, Any] = {
    "default_coverage_days": 14,
    "spike_ratio_pct": 150,
    "default_transport": "auto",
    "schedule_enabled": False,
    "schedule_time": "08:00",
    "schedule_timezone": "Asia/Shanghai",
    "schedule_live_push": False,
    "updated_at": "",
}


def get_fba_settings() -> dict[str, Any]:
    with closing(connect()) as conn:
        row = conn.execute("SELECT * FROM fba_settings WHERE id = 1").fetchone()
        if row is None:
            return dict(_DEFAULT_SETTINGS)
        return {
            "default_coverage_days": int(row["default_coverage_days"]),
            "spike_ratio_pct": int(row["spike_ratio_pct"]),
            "default_transport": str(row["default_transport"]),
            "schedule_enabled": bool(row["schedule_enabled"]),
            "schedule_time": str(row["schedule_time"]),
            "schedule_timezone": str(row["schedule_timezone"]),
            "schedule_live_push": bool(row["schedule_live_push"]),
            "updated_at": str(row["updated_at"]),
        }


def save_fba_settings(data: dict[str, Any]) -> dict[str, Any]:
    now = _utc_now_iso()
    cov = max(1, min(90, int(data.get("default_coverage_days", 14))))
    spike = max(110, min(500, int(data.get("spike_ratio_pct", 150))))
    transport = str(data.get("default_transport", "auto"))
    if transport not in {"auto", "webhook", "app"}:
        transport = "auto"
    sch_enabled = int(bool(data.get("schedule_enabled", False)))
    sch_time = str(data.get("schedule_time", "08:00")).strip() or "08:00"
    sch_tz = str(data.get("schedule_timezone", "Asia/Shanghai")).strip() or "Asia/Shanghai"
    sch_live = int(bool(data.get("schedule_live_push", False)))

    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO fba_settings (
                id, default_coverage_days, spike_ratio_pct, default_transport,
                schedule_enabled, schedule_time, schedule_timezone, schedule_live_push, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                default_coverage_days=excluded.default_coverage_days,
                spike_ratio_pct=excluded.spike_ratio_pct,
                default_transport=excluded.default_transport,
                schedule_enabled=excluded.schedule_enabled,
                schedule_time=excluded.schedule_time,
                schedule_timezone=excluded.schedule_timezone,
                schedule_live_push=excluded.schedule_live_push,
                updated_at=excluded.updated_at
            """,
            (cov, spike, transport, sch_enabled, sch_time, sch_tz, sch_live, now),
        )
    return get_fba_settings()
