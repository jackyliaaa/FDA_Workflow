"""本地保存工作簿与 ERP 分析结果、补货认领留痕、飞书推送日志与策略配置。"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agents.fba_stock_alert.enterprise_engine import FX_TO_CNY
from agents.fba_stock_alert.erp_sync import DEFAULT_ERP_STORES
from agents.fba_stock_alert.projection import analyze

DATABASE = Path(__file__).resolve().parents[2] / "logs" / "fba_workbooks.sqlite3"
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_VALID_SCHEDULE_SITES = {"US", "UK", "DE", "FR", "IT", "ES", "JP", "CA", "AU"}


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _exec(sql: str, params: tuple[Any, ...] | list[Any] = (), *, fetch: str = "none") -> Any:
    with closing(connect()) as conn, conn:
        cur = conn.execute(sql, params)
        if fetch == "one":
            return cur.fetchone()
        if fetch == "all":
            return cur.fetchall()
        if fetch == "lastrowid":
            return int(cur.lastrowid or 0)
        return None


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
            revoked_at TEXT,
            store_id TEXT NOT NULL DEFAULT '',
            estimated_po_cost_cny TEXT NOT NULL DEFAULT '0.00'
        )
        """
    )
    act_cols = {row["name"] for row in conn.execute("PRAGMA table_info(replenishment_actions)")}
    for col, col_def in (
        ("store_id", "TEXT NOT NULL DEFAULT ''"),
        ("estimated_po_cost_cny", "TEXT NOT NULL DEFAULT '0.00'"),
    ):
        if col not in act_cols:
            conn.execute(f"ALTER TABLE replenishment_actions ADD COLUMN {col} {col_def}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS push_logs (
            id INTEGER PRIMARY KEY,
            owner TEXT NOT NULL,
            run_id INTEGER,
            store TEXT NOT NULL,
            store_id TEXT NOT NULL DEFAULT '',
            snapshot TEXT NOT NULL,
            transport TEXT NOT NULL,
            dry_run INTEGER NOT NULL,
            status TEXT NOT NULL,
            summary TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    push_cols = {row["name"] for row in conn.execute("PRAGMA table_info(push_logs)")}
    if "store_id" not in push_cols:
        conn.execute("ALTER TABLE push_logs ADD COLUMN store_id TEXT NOT NULL DEFAULT ''")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fba_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            default_coverage_days INTEGER NOT NULL DEFAULT 21,
            spike_ratio_pct INTEGER NOT NULL DEFAULT 150,
            default_transport TEXT NOT NULL DEFAULT 'auto',
            schedule_timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
            monthly_po_budget_cny TEXT NOT NULL DEFAULT '450000.00',
            air_freight_min_roi_ratio TEXT NOT NULL DEFAULT '1.50',
            low_inventory_fee_dos_threshold INTEGER NOT NULL DEFAULT 28,
            capacity_utilization_warn_pct TEXT NOT NULL DEFAULT '85.00',
            ipi_min_threshold INTEGER NOT NULL DEFAULT 450,
            alert_dedup_hours INTEGER NOT NULL DEFAULT 24,
            fc_transfer_delay_days INTEGER NOT NULL DEFAULT 5,
            lead_3pl_to_fba INTEGER NOT NULL DEFAULT 10,
            lead_local_to_3pl INTEGER NOT NULL DEFAULT 25,
            lead_factory_to_local INTEGER NOT NULL DEFAULT 15,
            safety_days_fba INTEGER NOT NULL DEFAULT 7,
            safety_days_3pl INTEGER NOT NULL DEFAULT 7,
            safety_days_local INTEGER NOT NULL DEFAULT 5,
            fx_rates_json TEXT NOT NULL DEFAULT '',
            schedule_enabled INTEGER NOT NULL DEFAULT 1,
            schedule_time TEXT NOT NULL DEFAULT '08:30',
            schedule_live_push INTEGER NOT NULL DEFAULT 0,
            schedule_sites TEXT NOT NULL DEFAULT 'US,DE,JP',
            updated_at TEXT NOT NULL
        )
        """
    )
    settings_cols = {row["name"] for row in conn.execute("PRAGMA table_info(fba_settings)")}
    for col, col_def in (
        ("schedule_timezone", "TEXT NOT NULL DEFAULT 'Asia/Shanghai'"),
        ("monthly_po_budget_cny", "TEXT NOT NULL DEFAULT '450000.00'"),
        ("air_freight_min_roi_ratio", "TEXT NOT NULL DEFAULT '1.50'"),
        ("low_inventory_fee_dos_threshold", "INTEGER NOT NULL DEFAULT 28"),
        ("capacity_utilization_warn_pct", "TEXT NOT NULL DEFAULT '85.00'"),
        ("ipi_min_threshold", "INTEGER NOT NULL DEFAULT 450"),
        ("alert_dedup_hours", "INTEGER NOT NULL DEFAULT 24"),
        ("fc_transfer_delay_days", "INTEGER NOT NULL DEFAULT 5"),
        ("lead_3pl_to_fba", "INTEGER NOT NULL DEFAULT 10"),
        ("lead_local_to_3pl", "INTEGER NOT NULL DEFAULT 25"),
        ("lead_factory_to_local", "INTEGER NOT NULL DEFAULT 15"),
        ("safety_days_fba", "INTEGER NOT NULL DEFAULT 7"),
        ("safety_days_3pl", "INTEGER NOT NULL DEFAULT 7"),
        ("safety_days_local", "INTEGER NOT NULL DEFAULT 5"),
        ("fx_rates_json", "TEXT NOT NULL DEFAULT ''"),
        ("schedule_enabled", "INTEGER NOT NULL DEFAULT 1"),
        ("schedule_time", "TEXT NOT NULL DEFAULT '08:30'"),
        ("schedule_live_push", "INTEGER NOT NULL DEFAULT 0"),
        ("schedule_sites", "TEXT NOT NULL DEFAULT 'US,DE,JP'"),
    ):
        if col not in settings_cols:
            conn.execute(f"ALTER TABLE fba_settings ADD COLUMN {col} {col_def}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fba_monitored_stores (
            id INTEGER PRIMARY KEY,
            site TEXT NOT NULL,
            store_id TEXT NOT NULL,
            store_name TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            feishu_chat_id TEXT NOT NULL DEFAULT '',
            feishu_webhook_env_key TEXT NOT NULL DEFAULT '',
            owner_name TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            UNIQUE(site, store_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fba_promo_plans (
            id INTEGER PRIMARY KEY,
            site TEXT NOT NULL,
            store_id TEXT NOT NULL,
            sku TEXT NOT NULL,
            event_name TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            extra_daily_units INTEGER NOT NULL DEFAULT 0,
            uplift_pct TEXT NOT NULL DEFAULT '0',
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fba_ignore_whitelist (
            id INTEGER PRIMARY KEY,
            site TEXT NOT NULL,
            store_id TEXT NOT NULL,
            sku TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            expires_at TEXT NOT NULL DEFAULT '',
            operator TEXT NOT NULL DEFAULT '运营',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fba_alert_dedup (
            id INTEGER PRIMARY KEY,
            dedup_key TEXT NOT NULL UNIQUE,
            site TEXT NOT NULL,
            store_id TEXT NOT NULL,
            sku TEXT NOT NULL,
            risk_level TEXT NOT NULL,
            max_delay_days INTEGER NOT NULL DEFAULT 0,
            last_sent_at TEXT NOT NULL
        )
        """
    )
    return conn


def list_runs() -> list[dict[str, Any]]:
    rows = _exec(
        "SELECT id, account, store, timezone, snapshot, version, captured_at, source "
        "FROM forecasts ORDER BY id DESC",
        fetch="all",
    )
    return [dict(row) for row in rows]


def get_run(run_id: int) -> dict[str, Any] | None:
    row = _exec(
        "SELECT id, account, store, version, result FROM forecasts WHERE id=?",
        (run_id,),
        fetch="one",
    )
    if not row:
        return None
    return {**json.loads(row["result"]), "id": row["id"], "version": row["version"]}


def save_run(
    owner: str,
    account: str,
    workbook: dict[str, Any],
    coverage: int,
    *,
    history_override: dict[tuple[str, date], int] | None = None,
    source: str = "workbook",
    policy: dict[str, Any] | None = None,
    promo_plans: list[dict[str, Any]] | None = None,
    ignored_skus: set[str] | None = None,
) -> dict[str, Any]:
    snapshot = workbook["date"]
    team_owner = "team"
    scope = (team_owner, account, workbook["store"], workbook["timezone"])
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
            **analyze(
                workbook,
                history,
                coverage,
                policy=policy,
                promo_plans=promo_plans,
                ignored_skus=ignored_skus,
            ),
            "account": account,
            "source": effective_source,
            "created_by": owner,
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
    store_id: str = "",
    estimated_po_cost_cny: str = "0.00",
) -> dict[str, Any]:
    now = _utc_now_iso()
    cost_str = str(Decimal(str(estimated_po_cost_cny or "0.00")).quantize(Decimal("0.01")))
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            INSERT INTO replenishment_actions(
                owner, run_id, sku, sku_name, risk, action_type,
                recommended_units, operator, note, status, created_at,
                store_id, estimated_po_cost_cny
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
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
                store_id.strip(),
                cost_str,
            ),
        )
        row = conn.execute(
            "SELECT * FROM replenishment_actions WHERE id=?", (cur.lastrowid,)
        ).fetchone()
        return dict(row)


def list_actions(limit: int = 100) -> list[dict[str, Any]]:
    rows = _exec(
        "SELECT * FROM replenishment_actions ORDER BY id DESC LIMIT ?",
        (max(1, min(500, limit)),),
        fetch="all",
    )
    return [dict(r) for r in rows]


def get_active_confirmed_skus(store_id: str = "") -> set[str]:
    """查询当前处于 active 状态的已确认补货 SKU 集合。"""
    clean_store = store_id.strip()
    if clean_store:
        rows = _exec(
            "SELECT DISTINCT sku FROM replenishment_actions "
            "WHERE status='active' AND (store_id=? OR store_id='')",
            (clean_store,),
            fetch="all",
        )
    else:
        rows = _exec(
            "SELECT DISTINCT sku FROM replenishment_actions WHERE status='active'",
            fetch="all",
        )
    return {str(r["sku"]).strip() for r in rows if str(r["sku"] or "").strip()}


def get_action_by_id(action_id: int) -> dict[str, Any] | None:
    row = _exec("SELECT * FROM replenishment_actions WHERE id=?", (action_id,), fetch="one")
    return dict(row) if row is not None else None


def revoke_action(action_id: int) -> dict[str, Any] | None:
    now = _utc_now_iso()
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM replenishment_actions WHERE id=?",
            (action_id,),
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE replenishment_actions SET status='revoked', revoked_at=? WHERE id=?",
            (now, action_id),
        )
        updated = conn.execute(
            "SELECT * FROM replenishment_actions WHERE id=?", (action_id,)
        ).fetchone()
        return dict(updated)


_DEFAULT_FX_RATES: dict[str, str] = {k: str(v) for k, v in FX_TO_CNY.items()}

_DEFAULT_SETTINGS: dict[str, Any] = {
    "default_coverage_days": 21,
    "spike_ratio_pct": 150,
    "default_transport": "auto",
    "schedule_enabled": True,
    "schedule_time": "08:30",
    "schedule_timezone": "Asia/Shanghai",
    "schedule_live_push": False,
    "schedule_sites": ["US", "DE", "JP"],
    "monthly_po_budget_cny": "450000.00",
    "air_freight_min_roi_ratio": "1.50",
    "low_inventory_fee_dos_threshold": 28,
    "capacity_utilization_warn_pct": "85.00",
    "ipi_min_threshold": 450,
    "alert_dedup_hours": 24,
    "fc_transfer_delay_days": 5,
    "lead_3pl_to_fba": 10,
    "lead_local_to_3pl": 25,
    "lead_factory_to_local": 15,
    "safety_days_fba": 7,
    "safety_days_3pl": 7,
    "safety_days_local": 5,
    "fx_rates": dict(_DEFAULT_FX_RATES),
    "updated_at": "",
}


def _normalize_schedule_time(raw: Any) -> str:
    text = str(raw or "08:30").strip()
    m = _HHMM_RE.match(text)
    if not m:
        raise ValueError("每日触发时间格式必须为 HH:MM（如 08:30）")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError("每日触发时间超出合法范围（00:00–23:59）")
    return f"{hh:02d}:{mm:02d}"


def _normalize_schedule_sites(raw: Any) -> list[str]:
    if isinstance(raw, str):
        items = [x.strip().upper() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x).strip().upper() for x in raw if str(x).strip()]
    else:
        items = []
    cleaned = list(dict.fromkeys(s for s in items if s in _VALID_SCHEDULE_SITES))
    return cleaned or ["US", "DE", "JP"]


def _normalize_fx_rates(raw: Any) -> dict[str, str]:
    merged = dict(_DEFAULT_FX_RATES)
    parsed: Any = raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {}
    if isinstance(parsed, Mapping):
        for cur, val in parsed.items():
            code = str(cur or "").strip().upper()
            if not code or val in (None, ""):
                continue
            try:
                dec = Decimal(str(val))
                if dec > 0 and dec.is_finite():
                    merged[code] = str(dec)
            except (InvalidOperation, ValueError):
                continue
    merged["CNY"] = "1.00"
    return merged


def get_fba_settings() -> dict[str, Any]:
    row = _exec("SELECT * FROM fba_settings WHERE id = 1", fetch="one")
    if row is None:
        return {
            **_DEFAULT_SETTINGS,
            "schedule_sites": list(_DEFAULT_SETTINGS["schedule_sites"]),
            "fx_rates": dict(_DEFAULT_FX_RATES),
        }
    return {
        "default_coverage_days": int(row["default_coverage_days"]),
        "spike_ratio_pct": int(row["spike_ratio_pct"]),
        "default_transport": str(row["default_transport"]),
        "schedule_enabled": bool(int(row["schedule_enabled"])),
        "schedule_time": str(row["schedule_time"] or "08:30"),
        "schedule_timezone": str(row["schedule_timezone"]),
        "schedule_live_push": bool(int(row["schedule_live_push"])),
        "schedule_sites": _normalize_schedule_sites(row["schedule_sites"]),
        "monthly_po_budget_cny": str(row["monthly_po_budget_cny"]),
        "air_freight_min_roi_ratio": str(row["air_freight_min_roi_ratio"]),
        "low_inventory_fee_dos_threshold": int(row["low_inventory_fee_dos_threshold"]),
        "capacity_utilization_warn_pct": str(row["capacity_utilization_warn_pct"]),
        "ipi_min_threshold": int(row["ipi_min_threshold"]),
        "alert_dedup_hours": int(row["alert_dedup_hours"]),
        "fc_transfer_delay_days": int(row["fc_transfer_delay_days"]),
        "lead_3pl_to_fba": int(row["lead_3pl_to_fba"]),
        "lead_local_to_3pl": int(row["lead_local_to_3pl"]),
        "lead_factory_to_local": int(row["lead_factory_to_local"]),
        "safety_days_fba": int(row["safety_days_fba"]),
        "safety_days_3pl": int(row["safety_days_3pl"]),
        "safety_days_local": int(row["safety_days_local"]),
        "fx_rates": _normalize_fx_rates(row["fx_rates_json"]),
        "updated_at": str(row["updated_at"]),
    }


def save_fba_settings(data: dict[str, Any]) -> dict[str, Any]:
    now = _utc_now_iso()
    cov = max(1, min(90, int(data.get("default_coverage_days", 21))))
    spike = max(110, min(500, int(data.get("spike_ratio_pct", 150))))
    transport = str(data.get("default_transport", "auto"))
    if transport not in {"auto", "webhook", "app"}:
        transport = "auto"
    sch_enabled = bool(data.get("schedule_enabled", True))
    sch_time = _normalize_schedule_time(data.get("schedule_time", "08:30"))
    sch_tz = str(data.get("schedule_timezone", "Asia/Shanghai")).strip() or "Asia/Shanghai"
    try:
        ZoneInfo(sch_tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"无效调度时区 '{sch_tz}'") from exc
    sch_live = bool(data.get("schedule_live_push", False))
    sch_sites = ",".join(_normalize_schedule_sites(data.get("schedule_sites")))
    monthly_budget = str(
        Decimal(str(data.get("monthly_po_budget_cny", "450000.00"))).quantize(Decimal("0.01"))
    )
    air_roi = str(
        Decimal(str(data.get("air_freight_min_roi_ratio", "1.50"))).quantize(Decimal("0.01"))
    )
    dos_threshold = max(7, min(90, int(data.get("low_inventory_fee_dos_threshold", 28))))
    cap_warn = str(
        Decimal(str(data.get("capacity_utilization_warn_pct", "85.00"))).quantize(Decimal("0.01"))
    )
    ipi_min = max(100, min(1000, int(data.get("ipi_min_threshold", 450))))
    dedup_h = max(1, min(168, int(data.get("alert_dedup_hours", 24))))
    fc_delay = max(0, min(30, int(data.get("fc_transfer_delay_days", 5))))
    lead_fba = max(1, min(180, int(data.get("lead_3pl_to_fba", 10))))
    lead_3pl = max(1, min(180, int(data.get("lead_local_to_3pl", 25))))
    lead_local = max(1, min(180, int(data.get("lead_factory_to_local", 15))))
    safety_fba = max(0, min(90, int(data.get("safety_days_fba", 7))))
    safety_3pl = max(0, min(90, int(data.get("safety_days_3pl", 7))))
    safety_local = max(0, min(90, int(data.get("safety_days_local", 5))))
    fx_rates_json = json.dumps(_normalize_fx_rates(data.get("fx_rates")), ensure_ascii=False)

    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO fba_settings (
                id, default_coverage_days, spike_ratio_pct, default_transport,
                schedule_timezone, monthly_po_budget_cny, air_freight_min_roi_ratio,
                low_inventory_fee_dos_threshold, capacity_utilization_warn_pct,
                ipi_min_threshold, alert_dedup_hours, fc_transfer_delay_days,
                lead_3pl_to_fba, lead_local_to_3pl, lead_factory_to_local,
                safety_days_fba, safety_days_3pl, safety_days_local,
                fx_rates_json, schedule_enabled, schedule_time, schedule_live_push,
                schedule_sites, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                default_coverage_days=excluded.default_coverage_days,
                spike_ratio_pct=excluded.spike_ratio_pct,
                default_transport=excluded.default_transport,
                schedule_timezone=excluded.schedule_timezone,
                monthly_po_budget_cny=excluded.monthly_po_budget_cny,
                air_freight_min_roi_ratio=excluded.air_freight_min_roi_ratio,
                low_inventory_fee_dos_threshold=excluded.low_inventory_fee_dos_threshold,
                capacity_utilization_warn_pct=excluded.capacity_utilization_warn_pct,
                ipi_min_threshold=excluded.ipi_min_threshold,
                alert_dedup_hours=excluded.alert_dedup_hours,
                fc_transfer_delay_days=excluded.fc_transfer_delay_days,
                lead_3pl_to_fba=excluded.lead_3pl_to_fba,
                lead_local_to_3pl=excluded.lead_local_to_3pl,
                lead_factory_to_local=excluded.lead_factory_to_local,
                safety_days_fba=excluded.safety_days_fba,
                safety_days_3pl=excluded.safety_days_3pl,
                safety_days_local=excluded.safety_days_local,
                fx_rates_json=excluded.fx_rates_json,
                schedule_enabled=excluded.schedule_enabled,
                schedule_time=excluded.schedule_time,
                schedule_live_push=excluded.schedule_live_push,
                schedule_sites=excluded.schedule_sites,
                updated_at=excluded.updated_at
            """,
            (
                cov,
                spike,
                transport,
                sch_tz,
                monthly_budget,
                air_roi,
                dos_threshold,
                cap_warn,
                ipi_min,
                dedup_h,
                fc_delay,
                lead_fba,
                lead_3pl,
                lead_local,
                safety_fba,
                safety_3pl,
                safety_local,
                fx_rates_json,
                int(sch_enabled),
                sch_time,
                int(sch_live),
                sch_sites,
                now,
            ),
        )
    return get_fba_settings()


def reset_fba_settings_defaults() -> dict[str, Any]:
    """恢复企业级默认策略参数。"""
    return save_fba_settings(dict(_DEFAULT_SETTINGS))


def list_monitored_stores(*, enabled_only: bool = False) -> list[dict[str, Any]]:
    where = "WHERE enabled=1" if enabled_only else ""
    rows = _exec(
        f"SELECT * FROM fba_monitored_stores {where} ORDER BY id ASC",
        fetch="all",
    )
    if rows:
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["enabled"] = bool(item.get("enabled", 1))
            item["label"] = item.get("store_name") or f"{item['site']} · {item['store_id']}"
            out.append(item)
        return out
    return [
        {
            "id": idx,
            "site": s["site"],
            "store_id": s["store_id"],
            "store_name": s["label"],
            "label": s["label"],
            "marketplace": s["marketplace"],
            "enabled": True,
            "feishu_chat_id": "",
            "feishu_webhook_env_key": "",
            "owner_name": "",
            "is_default": True,
        }
        for idx, s in enumerate(DEFAULT_ERP_STORES, start=1)
    ]


def get_monitored_store(site: str, store_id: str) -> dict[str, Any] | None:
    row = _exec(
        "SELECT * FROM fba_monitored_stores WHERE site=? AND store_id=?",
        (site.strip().upper(), store_id.strip()),
        fetch="one",
    )
    if row is None:
        return None
    item = dict(row)
    item["enabled"] = bool(item.get("enabled", 1))
    return item


def upsert_monitored_store(
    *,
    site: str,
    store_id: str,
    store_name: str = "",
    enabled: bool = True,
    feishu_chat_id: str = "",
    feishu_webhook_env_key: str = "",
    owner_name: str = "",
) -> dict[str, Any]:
    clean_site = site.strip().upper()
    clean_store = store_id.strip()
    if not clean_store:
        raise ValueError("store_id 不能为空")
    env_key = feishu_webhook_env_key.strip()
    if env_key and not _ENV_KEY_RE.fullmatch(env_key):
        raise ValueError(
            "feishu_webhook_env_key 仅允许填入环境变量名（如 FBA_FEISHU_WEBHOOK_US），"
            "严禁填入 URL 或密钥原文"
        )
    now = _utc_now_iso()
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO fba_monitored_stores (
                site, store_id, store_name, enabled, feishu_chat_id,
                feishu_webhook_env_key, owner_name, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(site, store_id) DO UPDATE SET
                store_name=excluded.store_name,
                enabled=excluded.enabled,
                feishu_chat_id=excluded.feishu_chat_id,
                feishu_webhook_env_key=excluded.feishu_webhook_env_key,
                owner_name=excluded.owner_name,
                updated_at=excluded.updated_at
            """,
            (
                clean_site,
                clean_store,
                store_name.strip() or f"{clean_site} · {clean_store}",
                int(bool(enabled)),
                feishu_chat_id.strip(),
                env_key,
                owner_name.strip(),
                now,
            ),
        )
    saved = get_monitored_store(clean_site, clean_store)
    assert saved is not None
    return saved


def delete_monitored_store(record_id: int) -> bool:
    row = _exec("SELECT id FROM fba_monitored_stores WHERE id=?", (record_id,), fetch="one")
    if row is None:
        return False
    _exec("DELETE FROM fba_monitored_stores WHERE id=?", (record_id,))
    return True


def get_monthly_budget_summary(
    *,
    month: str | None = None,
    allowed_stores: list[str] | None = None,
) -> dict[str, Any]:
    """跨店铺月度采购预算汇总（当月各店铺最新运行建议 PO + 已认领 PO）。"""
    target_month = (month or datetime.now(UTC).strftime("%Y-%m")).strip()
    settings = get_fba_settings()
    budget = Decimal(str(settings.get("monthly_po_budget_cny") or "450000.00"))
    restrict = allowed_stores is not None and "*" not in allowed_stores
    allowed_set = {s.strip() for s in (allowed_stores or []) if s.strip()}

    rows = _exec(
        "SELECT id, account, store, snapshot, result FROM forecasts "
        "WHERE snapshot LIKE ? ORDER BY snapshot DESC, id DESC",
        (f"{target_month}-%",),
        fetch="all",
    )
    latest_by_store: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        acct = str(row["account"] or "").strip()
        if restrict and acct not in allowed_set:
            continue
        key = (acct, str(row["store"] or ""))
        if key in latest_by_store:
            continue
        parsed = json.loads(row["result"])
        fin = parsed.get("financial_summary") or {}
        latest_by_store[key] = {
            "account": acct,
            "store": str(row["store"] or ""),
            "snapshot": str(row["snapshot"] or ""),
            "recommended_po_cny": str(
                Decimal(str(fin.get("total_po_amount_cny") or "0.00")).quantize(Decimal("0.01"))
            ),
        }

    recommended_total = sum(
        (Decimal(v["recommended_po_cny"]) for v in latest_by_store.values()),
        Decimal("0.00"),
    )

    act_rows = _exec(
        "SELECT store_id, estimated_po_cost_cny FROM replenishment_actions "
        "WHERE status='active' AND action_type='confirm_po' AND created_at LIKE ?",
        (f"{target_month}-%",),
        fetch="all",
    )
    claimed_total = Decimal("0.00")
    for act in act_rows:
        st_id = str(act["store_id"] or "").strip()
        if restrict and st_id and st_id not in allowed_set:
            continue
        claimed_total += Decimal(str(act["estimated_po_cost_cny"] or "0.00"))

    util_pct = (
        (recommended_total * Decimal("100") / budget).quantize(Decimal("0.01"))
        if budget > 0
        else Decimal("0.00")
    )
    return {
        "month": target_month,
        "monthly_po_budget_cny": str(budget.quantize(Decimal("0.01"))),
        "recommended_po_cny": str(recommended_total.quantize(Decimal("0.01"))),
        "claimed_po_cny": str(claimed_total.quantize(Decimal("0.01"))),
        "budget_utilization_pct": str(util_pct),
        "over_budget": recommended_total > budget,
        "store_count": len(latest_by_store),
        "stores": list(latest_by_store.values()),
    }


def _scope_where(
    site: str | None = None, store_id: str | None = None, sku: str | None = None
) -> tuple[str, list[Any]]:
    filters: list[str] = []
    args: list[Any] = []
    if site:
        filters.append("site=?")
        args.append(site.strip().upper())
    if store_id:
        filters.append("store_id=?")
        args.append(store_id.strip())
    if sku:
        filters.append("sku=?")
        args.append(sku.strip())
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    return where, args


def list_promo_plans(
    *, site: str | None = None, store_id: str | None = None, sku: str | None = None
) -> list[dict[str, Any]]:
    where, args = _scope_where(site, store_id, sku)
    rows = _exec(
        f"SELECT * FROM fba_promo_plans {where} ORDER BY start_date ASC, id DESC",
        args,
        fetch="all",
    )
    return [dict(r) for r in rows]


def create_promo_plan(
    *,
    site: str,
    store_id: str,
    sku: str,
    event_name: str,
    start_date: str,
    end_date: str,
    extra_daily_units: int = 0,
    uplift_pct: str = "0",
    note: str = "",
) -> dict[str, Any]:
    row_id = _exec(
        """
        INSERT INTO fba_promo_plans (
            site, store_id, sku, event_name, start_date, end_date,
            extra_daily_units, uplift_pct, note, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            site.strip().upper(),
            store_id.strip(),
            sku.strip(),
            event_name.strip(),
            start_date.strip(),
            end_date.strip(),
            max(0, int(extra_daily_units)),
            str(Decimal(str(uplift_pct or "0")).quantize(Decimal("0.01"))),
            note.strip(),
            _utc_now_iso(),
        ),
        fetch="lastrowid",
    )
    return dict(_exec("SELECT * FROM fba_promo_plans WHERE id=?", (row_id,), fetch="one"))


def delete_promo_plan(plan_id: int) -> bool:
    row = _exec("SELECT id FROM fba_promo_plans WHERE id=?", (plan_id,), fetch="one")
    if row is None:
        return False
    _exec("DELETE FROM fba_promo_plans WHERE id=?", (plan_id,))
    return True


def list_whitelist(
    *, site: str | None = None, store_id: str | None = None
) -> list[dict[str, Any]]:
    where, args = _scope_where(site, store_id)
    rows = _exec(
        f"SELECT * FROM fba_ignore_whitelist {where} ORDER BY id DESC",
        args,
        fetch="all",
    )
    return [dict(r) for r in rows]


def get_active_whitelist_skus(
    *, site: str | None = None, store_id: str | None = None, as_of: date | None = None
) -> set[str]:
    ref_day = (as_of or datetime.now(UTC).date()).isoformat()
    rows = list_whitelist(site=site, store_id=store_id)
    return {
        str(r["sku"])
        for r in rows
        if not str(r.get("expires_at") or "").strip() or str(r["expires_at"]) >= ref_day
    }


def add_whitelist_item(
    *,
    site: str,
    store_id: str,
    sku: str,
    reason: str = "",
    expires_at: str = "",
    operator: str = "运营",
) -> dict[str, Any]:
    row_id = _exec(
        """
        INSERT INTO fba_ignore_whitelist (
            site, store_id, sku, reason, expires_at, operator, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            site.strip().upper(),
            store_id.strip(),
            sku.strip(),
            reason.strip(),
            expires_at.strip(),
            operator.strip() or "运营",
            _utc_now_iso(),
        ),
        fetch="lastrowid",
    )
    return dict(_exec("SELECT * FROM fba_ignore_whitelist WHERE id=?", (row_id,), fetch="one"))


def delete_whitelist_item(item_id: int) -> bool:
    row = _exec("SELECT id FROM fba_ignore_whitelist WHERE id=?", (item_id,), fetch="one")
    if row is None:
        return False
    _exec("DELETE FROM fba_ignore_whitelist WHERE id=?", (item_id,))
    return True


_RISK_SEVERITY = {
    "ignored": 0,
    "normal": 0,
    "no_demand": 0,
    "review": 1,
    "reorder": 2,
    "same_day": 3,
    "shortage": 4,
    "out": 5,
}


def check_and_record_alert_dedup(
    *,
    site: str,
    store_id: str,
    sku: str,
    risk_level: str,
    max_delay_days: int = 0,
    dedup_hours: int = 24,
    record: bool = True,
) -> dict[str, Any]:
    """24h 同级防刷屏去重，若风险升级或物流延误加剧则强制穿透。"""
    clean_site = site.strip().upper()
    clean_store = store_id.strip()
    clean_sku = sku.strip()
    key = f"{clean_site}:{clean_store}:{clean_sku}"
    row = _exec("SELECT * FROM fba_alert_dedup WHERE dedup_key=?", (key,), fetch="one")
    now = datetime.now(UTC)
    now_iso = now.isoformat(timespec="seconds")

    should_send = True
    reason = "first_alert"
    if row is not None:
        prev_sev = _RISK_SEVERITY.get(str(row["risk_level"]), 0)
        curr_sev = _RISK_SEVERITY.get(risk_level, 0)
        prev_delay = int(row["max_delay_days"] or 0)
        last_sent = datetime.fromisoformat(str(row["last_sent_at"]))
        if last_sent.tzinfo is None:
            last_sent = last_sent.replace(tzinfo=UTC)
        within_window = (now - last_sent) < timedelta(hours=max(1, dedup_hours))
        if curr_sev > prev_sev:
            should_send = True
            reason = "risk_escalated"
        elif max_delay_days > prev_delay:
            should_send = True
            reason = "shipment_delay_worsened"
        elif within_window:
            should_send = False
            reason = "dedup_suppressed"
        else:
            should_send = True
            reason = "window_expired"

    if should_send and record:
        with closing(connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO fba_alert_dedup (
                    dedup_key, site, store_id, sku, risk_level, max_delay_days, last_sent_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dedup_key) DO UPDATE SET
                    risk_level=excluded.risk_level,
                    max_delay_days=excluded.max_delay_days,
                    last_sent_at=excluded.last_sent_at
                """,
                (key, clean_site, clean_store, clean_sku, risk_level, int(max_delay_days), now_iso),
            )
    return {"should_send": should_send, "reason": reason, "dedup_key": key}
