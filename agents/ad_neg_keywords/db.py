"""PPC 企业级 SQLite 持久化数据库（WAL 模式：卡片快照、审批留痕、白名单、策略、路由与 BadCase）。"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DB_PATH = WORKSPACE_ROOT / "logs" / "ppc_enterprise.db"
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_DB_LOCK = threading.Lock()


def _now(now: datetime | None = None) -> datetime:
    return now.astimezone(_SHANGHAI_TZ) if now is not None else datetime.now(_SHANGHAI_TZ)


def _norm_dec(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["operator"] = d.get("operator_name", "运营")
    d["dry_run"] = bool(d.get("dry_run", 1))
    d["executed"] = bool(d.get("executed", 0))
    d["rolled_back"] = bool(d.get("rolled_back", 0))
    return d


class PpcEnterpriseDB:
    """线程安全的 PPC 企业级 SQLite 存储引擎。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _exec(
        self, sql: str, params: tuple[Any, ...] | list[Any] = (), *, fetch: str = "none"
    ) -> Any:
        with _DB_LOCK, self._connect() as conn:
            cur = conn.execute(sql, params)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            if fetch == "lastrowid":
                return int(cur.lastrowid or 0)
            if fetch == "rowcount":
                return cur.rowcount or 0
            return None

    def _init_schema(self) -> None:
        with _DB_LOCK, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS card_snapshots (
                    card_id TEXT PRIMARY KEY, site TEXT NOT NULL,
                    store_id TEXT NOT NULL DEFAULT 'default',
                    feishu_message_id TEXT NOT NULL DEFAULT '',
                    feishu_chat_id TEXT NOT NULL DEFAULT '',
                    card_kwargs_json TEXT NOT NULL, item_states_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
                    card_id TEXT NOT NULL, item_id TEXT NOT NULL,
                    store_id TEXT NOT NULL DEFAULT 'default', site TEXT NOT NULL,
                    action_category TEXT NOT NULL, action TEXT NOT NULL,
                    operator_name TEXT NOT NULL, operator_role TEXT NOT NULL DEFAULT 'operator',
                    search_term TEXT NOT NULL, match_type TEXT NOT NULL DEFAULT '',
                    campaign_id TEXT NOT NULL DEFAULT '', ad_group_id TEXT NOT NULL DEFAULT '',
                    target_id TEXT NOT NULL DEFAULT '', asin TEXT NOT NULL DEFAULT '',
                    old_bid TEXT NOT NULL DEFAULT '', new_bid TEXT NOT NULL DEFAULT '',
                    spend_7d TEXT NOT NULL DEFAULT '0', currency TEXT NOT NULL DEFAULT 'USD',
                    dry_run INTEGER NOT NULL DEFAULT 1, executed INTEGER NOT NULL DEFAULT 0,
                    execution_status TEXT NOT NULL DEFAULT 'simulated',
                    execution_error TEXT NOT NULL DEFAULT '',
                    rolled_back INTEGER NOT NULL DEFAULT 0,
                    rollback_of_id INTEGER, reason_note TEXT NOT NULL DEFAULT '',
                    erp_receipt_json TEXT NOT NULL DEFAULT '{}',
                    export_batch_id TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS rejected_whitelist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    store_id TEXT NOT NULL DEFAULT 'default', site TEXT NOT NULL,
                    campaign_id TEXT NOT NULL DEFAULT '', search_term_norm TEXT NOT NULL,
                    search_term TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
                    operator_name TEXT NOT NULL DEFAULT '运营',
                    created_at TEXT NOT NULL, expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS strategy_config (
                    key TEXT PRIMARY KEY, value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL, updated_by TEXT NOT NULL DEFAULT 'system'
                );
                CREATE TABLE IF NOT EXISTS routing_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    store_id TEXT NOT NULL DEFAULT 'default', site TEXT NOT NULL,
                    scope_key TEXT NOT NULL DEFAULT '*', owner_name TEXT NOT NULL,
                    owner_open_id TEXT NOT NULL DEFAULT '', feishu_chat_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL, UNIQUE(store_id, site, scope_key)
                );
                CREATE TABLE IF NOT EXISTS bad_cases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
                    site TEXT NOT NULL, search_term TEXT NOT NULL,
                    ai_decision TEXT NOT NULL DEFAULT '', operator_reason TEXT NOT NULL DEFAULT '',
                    exported INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS bulk_export_batches (
                    batch_id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
                    store_id TEXT NOT NULL DEFAULT 'default', site TEXT NOT NULL,
                    card_id TEXT NOT NULL DEFAULT '', operator_name TEXT NOT NULL,
                    export_mode TEXT NOT NULL, row_count INTEGER NOT NULL,
                    decision_ids_json TEXT NOT NULL DEFAULT '[]',
                    csv_filename TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    session_token TEXT PRIMARY KEY, user_id TEXT NOT NULL DEFAULT '',
                    open_id TEXT NOT NULL DEFAULT '', user_name TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'operator',
                    allowed_stores_json TEXT NOT NULL DEFAULT '["*"]',
                    created_at TEXT NOT NULL, expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS user_permissions (
                    open_id TEXT PRIMARY KEY, user_name TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'operator',
                    allowed_stores_json TEXT NOT NULL DEFAULT '["*"]', updated_at TEXT NOT NULL
                );
                """
            )
            migrations = {
                "card_snapshots": [
                    ("store_id", "TEXT NOT NULL DEFAULT 'default'"),
                    ("feishu_message_id", "TEXT NOT NULL DEFAULT ''"),
                    ("feishu_chat_id", "TEXT NOT NULL DEFAULT ''"),
                ],
                "decisions": [
                    ("store_id", "TEXT NOT NULL DEFAULT 'default'"),
                    ("execution_status", "TEXT NOT NULL DEFAULT 'simulated'"),
                    ("execution_error", "TEXT NOT NULL DEFAULT ''"),
                    ("export_batch_id", "TEXT NOT NULL DEFAULT ''"),
                ],
                "rejected_whitelist": [("store_id", "TEXT NOT NULL DEFAULT 'default'")],
                "routing_rules": [("store_id", "TEXT NOT NULL DEFAULT 'default'")],
            }
            for tbl, cols in migrations.items():
                existing = {
                    str(r["name"]) for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()
                }
                for col, col_def in cols:
                    if col not in existing:
                        conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {col_def}")
            rt_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='routing_rules'"
            ).fetchone()
            rt_sql = str(rt_row["sql"] or "") if rt_row else ""
            if "UNIQUE(store_id, site, scope_key)" not in rt_sql:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS routing_rules_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        store_id TEXT NOT NULL DEFAULT 'default', site TEXT NOT NULL,
                        scope_key TEXT NOT NULL DEFAULT '*', owner_name TEXT NOT NULL,
                        owner_open_id TEXT NOT NULL DEFAULT '', feishu_chat_id TEXT NOT NULL,
                        updated_at TEXT NOT NULL, UNIQUE(store_id, site, scope_key)
                    );
                    INSERT OR IGNORE INTO routing_rules_new (
                        id, store_id, site, scope_key, owner_name,
                        owner_open_id, feishu_chat_id, updated_at
                    )
                    SELECT id, COALESCE(NULLIF(store_id, ''), 'default'), site, scope_key,
                           owner_name, owner_open_id, feishu_chat_id, updated_at
                    FROM routing_rules;
                    DROP TABLE routing_rules;
                    ALTER TABLE routing_rules_new RENAME TO routing_rules;
                    """
                )
            idx_row = conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type='index' AND name='idx_decisions_card_item_active'"
            ).fetchone()
            if idx_row and "rolled_back = 0" not in str(idx_row["sql"] or ""):
                conn.execute("DROP INDEX IF EXISTS idx_decisions_card_item_active")
            try:
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_decisions_card_item_active "
                    "ON decisions(card_id, item_id) "
                    "WHERE card_id != '' AND card_id != 'web_session' "
                    "AND action != 'rollback' AND rolled_back = 0"
                )
            except sqlite3.IntegrityError:
                pass

    # ---- 卡片快照 ----
    def save_card_snapshot(
        self, card_id: str, card_kwargs: dict[str, Any], *, store_id: str = "default"
    ) -> None:
        now_str = _now().isoformat()
        resolved_store = str(card_kwargs.get("store_id") or store_id or "default")
        self._exec(
            """
            INSERT INTO card_snapshots (
                card_id, site, store_id, card_kwargs_json, item_states_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(card_id) DO UPDATE SET
                store_id = excluded.store_id,
                card_kwargs_json = excluded.card_kwargs_json,
                updated_at = excluded.updated_at
            """,
            (
                card_id,
                str(card_kwargs.get("site") or "US"),
                resolved_store,
                json.dumps(card_kwargs, ensure_ascii=False, default=str),
                "{}",
                now_str,
                now_str,
            ),
        )

    def set_card_feishu_message(self, card_id: str, message_id: str, chat_id: str = "") -> None:
        if card_id and message_id:
            self._exec(
                "UPDATE card_snapshots SET feishu_message_id=?, feishu_chat_id=?, "
                "updated_at=? WHERE card_id=?",
                (message_id, chat_id, _now().isoformat(), card_id),
            )

    def get_card_snapshot(self, card_id: str) -> dict[str, Any] | None:
        row = self._exec(
            "SELECT store_id, feishu_message_id, feishu_chat_id, "
            "card_kwargs_json, item_states_json "
            "FROM card_snapshots WHERE card_id = ?",
            (card_id,),
            fetch="one",
        )
        if row is None:
            return None
        return {
            "store_id": str(row["store_id"] or "default"),
            "feishu_message_id": str(row["feishu_message_id"] or ""),
            "feishu_chat_id": str(row["feishu_chat_id"] or ""),
            "card_kwargs": json.loads(row["card_kwargs_json"]),
            "item_states": json.loads(row["item_states_json"]),
        }

    def update_card_item_state(
        self, card_id: str, item_id: str, state_entry: dict[str, str]
    ) -> dict[str, Any] | None:
        now_str = _now().isoformat()
        with _DB_LOCK, self._connect() as conn:
            row = conn.execute(
                "SELECT card_kwargs_json, item_states_json FROM card_snapshots WHERE card_id = ?",
                (card_id,),
            ).fetchone()
            if row is None:
                return None
            states: dict[str, dict[str, str]] = json.loads(row["item_states_json"])
            if item_id in states:
                return None
            states[item_id] = state_entry
            conn.execute(
                "UPDATE card_snapshots SET item_states_json = ?, updated_at = ? WHERE card_id = ?",
                (json.dumps(states, ensure_ascii=False), now_str, card_id),
            )
            return {"card_kwargs": json.loads(row["card_kwargs_json"]), "item_states": states}

    # ---- 审批、批次与回滚 ----
    def insert_decision(self, record: dict[str, Any]) -> int:
        default_status = (
            "executed"
            if record.get("executed")
            else ("simulated" if record.get("dry_run", True) else "pending_execution")
        )
        return int(
            self._exec(
                """
                INSERT INTO decisions (
                    timestamp, card_id, item_id, store_id, site, action_category, action,
                    operator_name, operator_role, search_term, match_type,
                    campaign_id, ad_group_id, target_id, asin, old_bid, new_bid,
                    spend_7d, currency, dry_run, executed, execution_status, execution_error,
                    rolled_back, rollback_of_id, reason_note, erp_receipt_json
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    str(record.get("timestamp") or _now().isoformat()),
                    str(record.get("card_id") or ""),
                    str(record.get("item_id") or ""),
                    str(record.get("store_id") or "default"),
                    str(record.get("site") or "US"),
                    str(record.get("action_category") or "negative"),
                    str(record.get("action") or ""),
                    str(record.get("operator") or "运营"),
                    str(record.get("operator_role") or "operator"),
                    str(record.get("search_term") or ""),
                    str(record.get("match_type") or ""),
                    str(record.get("campaign_id") or ""),
                    str(record.get("ad_group_id") or ""),
                    str(record.get("target_id") or ""),
                    str(record.get("asin") or ""),
                    str(record.get("old_bid") or ""),
                    str(record.get("new_bid") or ""),
                    str(record.get("spend_7d") or "0"),
                    str(record.get("currency") or "USD"),
                    1 if record.get("dry_run", True) else 0,
                    1 if record.get("executed", False) else 0,
                    str(record.get("execution_status") or default_status),
                    str(record.get("execution_error") or ""),
                    1 if record.get("rolled_back", False) else 0,
                    record.get("rollback_of_id"),
                    str(record.get("reason_note") or ""),
                    json.dumps(record.get("execution") or {}, ensure_ascii=False, default=str),
                ),
                fetch="lastrowid",
            )
        )

    def update_decision_execution(
        self,
        decision_id: int,
        *,
        executed: bool,
        execution_status: str,
        execution_error: str = "",
        erp_receipt: dict[str, Any] | None = None,
    ) -> None:
        self._exec(
            "UPDATE decisions SET executed=?, execution_status=?, execution_error=?, "
            "erp_receipt_json=? WHERE id=?",
            (
                1 if executed else 0,
                execution_status,
                execution_error,
                json.dumps(erp_receipt or {}, ensure_ascii=False, default=str),
                decision_id,
            ),
        )

    def list_decisions_for_card(self, card_id: str) -> list[dict[str, Any]]:
        if not card_id:
            return []
        rows = self._exec(
            "SELECT * FROM decisions WHERE card_id = ? AND action != 'rollback' ORDER BY id DESC",
            (card_id,),
            fetch="all",
        )
        return [dict(r) for r in rows]

    def record_bulk_export_batch(
        self,
        *,
        store_id: str = "default",
        site: str,
        card_id: str = "",
        operator_name: str = "网页端运营",
        export_mode: str = "exclude_rejected",
        row_count: int = 0,
        decision_ids: list[int] | None = None,
        csv_filename: str = "",
        now: datetime | None = None,
    ) -> str:
        cur = _now(now)
        batch_id = f"bulk_{site.upper()}_{cur.strftime('%Y%m%d%H%M%S')}_{uuid4().hex[:6]}"
        ids = decision_ids or []
        with _DB_LOCK, self._connect() as conn:
            conn.execute(
                "INSERT INTO bulk_export_batches "
                "(batch_id, created_at, store_id, site, card_id, operator_name, "
                "export_mode, row_count, decision_ids_json, csv_filename) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_id,
                    cur.isoformat(),
                    store_id or "default",
                    site.upper(),
                    card_id,
                    operator_name,
                    export_mode,
                    row_count,
                    json.dumps(ids),
                    csv_filename,
                ),
            )
            if ids:
                ph = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE decisions SET export_batch_id=? WHERE id IN ({ph})", [batch_id, *ids]
                )
        return batch_id

    def list_bulk_export_batches(self, limit: int = 20) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._exec(
                "SELECT * FROM bulk_export_batches ORDER BY created_at DESC LIMIT ?",
                (limit,),
                fetch="all",
            )
        ]

    def list_recent_decisions(self, limit: int = 20) -> list[dict[str, Any]]:
        return [
            _norm_dec(r)
            for r in self._exec(
                "SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,), fetch="all"
            )
        ]

    def get_decision(self, decision_id: int) -> dict[str, Any] | None:
        row = self._exec("SELECT * FROM decisions WHERE id = ?", (decision_id,), fetch="one")
        return _norm_dec(row) if row is not None else None

    def mark_decision_rolled_back(self, decision_id: int) -> None:
        self._exec("UPDATE decisions SET rolled_back = 1 WHERE id = ?", (decision_id,))

    # ---- 白名单 ----
    def add_whitelist(
        self,
        *,
        site: str,
        campaign_id: str,
        search_term: str,
        reason: str = "",
        operator_name: str = "运营",
        cooldown_days: int = 14,
        store_id: str = "default",
        now: datetime | None = None,
    ) -> int:
        cur = _now(now)
        expires = cur + timedelta(days=max(1, cooldown_days))
        norm = " ".join(search_term.strip().lower().split())
        return int(
            self._exec(
                "INSERT INTO rejected_whitelist (store_id, site, campaign_id, "
                "search_term_norm, search_term, reason, operator_name, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    store_id or "default",
                    site.upper(),
                    campaign_id,
                    norm,
                    search_term,
                    reason,
                    operator_name,
                    cur.isoformat(),
                    expires.isoformat(),
                ),
                fetch="lastrowid",
            )
        )

    def get_active_whitelist_terms(
        self, site: str, now: datetime | None = None, store_id: str = "default"
    ) -> set[str]:
        rows = self._exec(
            "SELECT search_term_norm FROM rejected_whitelist "
            "WHERE site=? AND store_id IN (?, '*') AND expires_at > ?",
            (site.upper(), store_id or "default", _now(now).isoformat()),
            fetch="all",
        )
        return {str(r["search_term_norm"]) for r in rows}

    def get_active_whitelist_entries(
        self, site: str, store_id: str = "default", now: datetime | None = None
    ) -> set[tuple[str, str]]:
        """返回 (campaign_id, search_term_norm) 白名单元组，按店铺+站点+活动精准隔离。"""
        rows = self._exec(
            "SELECT campaign_id, search_term_norm FROM rejected_whitelist "
            "WHERE site=? AND store_id IN (?, '*') AND expires_at > ?",
            (site.upper(), store_id or "default", _now(now).isoformat()),
            fetch="all",
        )
        return {(str(r["campaign_id"] or ""), str(r["search_term_norm"])) for r in rows}

    def list_active_whitelist(
        self, site: str | None = None, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        ts = _now(now).isoformat()
        sql = (
            "SELECT * FROM rejected_whitelist WHERE site = ? AND expires_at > ? ORDER BY id DESC"
            if site
            else "SELECT * FROM rejected_whitelist WHERE expires_at > ? ORDER BY id DESC"
        )
        params = (site.upper(), ts) if site else (ts,)
        return [dict(r) for r in self._exec(sql, params, fetch="all")]

    def delete_whitelist_item(self, item_id: int) -> bool:
        return bool(
            self._exec("DELETE FROM rejected_whitelist WHERE id = ?", (item_id,), fetch="rowcount")
            > 0
        )

    # ---- 策略配置与路由 ----
    def get_strategy_config(self, key: str = "global") -> dict[str, Any] | None:
        row = self._exec(
            "SELECT value_json FROM strategy_config WHERE key = ?", (key,), fetch="one"
        )
        if row is None:
            return None
        val = json.loads(row["value_json"])
        return val if isinstance(val, dict) else None

    def save_strategy_config(
        self, config: dict[str, Any], updated_by: str = "manager", key: str = "global"
    ) -> None:
        self._exec(
            "INSERT INTO strategy_config (key, value_json, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, "
            "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (
                key,
                json.dumps(config, ensure_ascii=False, default=str),
                _now().isoformat(),
                updated_by,
            ),
        )

    def upsert_routing_rule(
        self,
        *,
        store_id: str = "default",
        site: str,
        scope_key: str,
        owner_name: str,
        owner_open_id: str,
        feishu_chat_id: str,
    ) -> int:
        return int(
            self._exec(
                "INSERT INTO routing_rules (store_id, site, scope_key, owner_name, owner_open_id, "
                "feishu_chat_id, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(store_id, site, scope_key) DO UPDATE SET "
                "owner_name=excluded.owner_name, owner_open_id=excluded.owner_open_id, "
                "feishu_chat_id=excluded.feishu_chat_id, updated_at=excluded.updated_at",
                (
                    store_id.strip() or "default",
                    site.upper(),
                    scope_key.strip() or "*",
                    owner_name.strip(),
                    owner_open_id.strip(),
                    feishu_chat_id.strip(),
                    _now().isoformat(),
                ),
                fetch="lastrowid",
            )
        )

    def list_routing_rules(self, store_id: str | None = None) -> list[dict[str, Any]]:
        if store_id:
            return [
                dict(r)
                for r in self._exec(
                    "SELECT * FROM routing_rules WHERE store_id IN (?, '*') "
                    "ORDER BY store_id DESC, site, scope_key",
                    (store_id.strip() or "default",),
                    fetch="all",
                )
            ]
        return [
            dict(r)
            for r in self._exec(
                "SELECT * FROM routing_rules ORDER BY store_id, site, scope_key", fetch="all"
            )
        ]

    # ---- Bad Case 沉淀 ----
    def add_bad_case(
        self,
        *,
        site: str,
        search_term: str,
        ai_decision: str = "",
        operator_reason: str = "",
        now: datetime | None = None,
    ) -> int:
        return int(
            self._exec(
                "INSERT INTO bad_cases (created_at, site, search_term, ai_decision, "
                "operator_reason, exported) VALUES (?, ?, ?, ?, ?, 0)",
                (_now(now).isoformat(), site.upper(), search_term, ai_decision, operator_reason),
                fetch="lastrowid",
            )
        )

    def list_bad_cases(self, only_unexported: bool = False) -> list[dict[str, Any]]:
        sql = (
            "SELECT * FROM bad_cases WHERE exported = 0 ORDER BY id DESC"
            if only_unexported
            else "SELECT * FROM bad_cases ORDER BY id DESC"
        )
        return [dict(r) for r in self._exec(sql, fetch="all")]

    def mark_bad_cases_exported(self, ids: list[int]) -> None:
        if ids:
            ph = ",".join("?" for _ in ids)
            self._exec(f"UPDATE bad_cases SET exported = 1 WHERE id IN ({ph})", ids)

    # ---- 7/14 天 ROI 纯 Decimal 多币种隔离聚合 ----
    def compute_roi_metrics(self, now: datetime | None = None) -> dict[str, Any]:
        cur = _now(now)
        c7, c14 = (cur - timedelta(days=7)).isoformat(), (cur - timedelta(days=14)).isoformat()
        rows = self._exec("SELECT * FROM decisions ORDER BY id DESC", fetch="all")

        counts = {
            "total_decisions": len(rows),
            "approved_count": 0,
            "simulated_approved_count": 0,
            "live_executed_count": 0,
            "failed_execution_count": 0,
            "rejected_count": 0,
            "skipped_count": 0,
            "rolled_back_count": 0,
        }
        by_cur: dict[str, dict[str, Any]] = {}
        by_site: dict[str, dict[str, Any]] = {}

        for r in rows:
            act, site = str(r["action"]), str(r["site"] or "US")
            currency = str(r["currency"] or "USD").upper()
            ts, rb = str(r["timestamp"] or ""), bool(r["rolled_back"])
            is_live = bool(r["executed"]) and not bool(r["dry_run"])
            spend = Decimal(str(r["spend_7d"] or "0"))

            ca = by_cur.setdefault(
                currency,
                {
                    "currency": currency,
                    "approved_count": 0,
                    "live_executed_count": 0,
                    "simulated_approved_7d": Decimal("0.00"),
                    "simulated_approved_14d": Decimal("0.00"),
                    "live_executed_7d": Decimal("0.00"),
                    "live_executed_14d": Decimal("0.00"),
                },
            )
            sa = by_site.setdefault(
                site,
                {
                    "currency": currency,
                    "approved": 0,
                    "live_executed": 0,
                    "rejected": 0,
                    "skipped": 0,
                    "simulated_saved": Decimal("0.00"),
                    "live_executed_saved": Decimal("0.00"),
                    "estimated_saved": Decimal("0.00"),
                },
            )
            counts["rolled_back_count"] += int(rb)
            counts["failed_execution_count"] += int(str(r["execution_status"] or "") == "failed")
            if act in {"approve", "approve_bid_down", "approve_harvest"}:
                counts["approved_count"] += 1
                sa["approved"] += 1
                ca["approved_count"] += 1
                counts["live_executed_count" if is_live else "simulated_approved_count"] += 1
                if is_live:
                    sa["live_executed"] += 1
                    ca["live_executed_count"] += 1
                if not rb and act in {"approve", "approve_bid_down"}:
                    sa["estimated_saved"] += spend
                    sa["live_executed_saved" if is_live else "simulated_saved"] += spend
                    pfx = "live_executed" if is_live else "simulated_approved"
                    if ts >= c7:
                        ca[f"{pfx}_7d"] += spend
                    if ts >= c14:
                        ca[f"{pfx}_14d"] += spend
            elif act == "reject":
                counts["rejected_count"] += 1
                sa["rejected"] += 1
            elif act == "skip":
                counts["skipped_count"] += 1
                sa["skipped"] += 1

        q = Decimal("0.01")
        by_cur_out = {
            c: {
                "currency": c,
                "approved_count": d["approved_count"],
                "live_executed_count": d["live_executed_count"],
                "simulated_approved_7d": str(d["simulated_approved_7d"].quantize(q)),
                "simulated_approved_14d": str(d["simulated_approved_14d"].quantize(q)),
                "live_executed_7d": str(d["live_executed_7d"].quantize(q)),
                "live_executed_14d": str(d["live_executed_14d"].quantize(q)),
                "total_7d": str((d["simulated_approved_7d"] + d["live_executed_7d"]).quantize(q)),
                "total_14d": str(
                    (d["simulated_approved_14d"] + d["live_executed_14d"]).quantize(q)
                ),
            }
            for c, d in by_cur.items()
        }
        by_site_out = {
            k: {
                **v,
                "simulated_saved": str(v["simulated_saved"].quantize(q)),
                "live_executed_saved": str(v["live_executed_saved"].quantize(q)),
                "estimated_saved": str(v["estimated_saved"].quantize(q)),
            }
            for k, v in by_site.items()
        }
        curs = list(by_cur_out.keys())
        est_7d: str | None = (
            by_cur_out[curs[0]]["total_7d"] if len(curs) == 1 else ("0.00" if not curs else None)
        )
        est_14d: str | None = (
            by_cur_out[curs[0]]["total_14d"] if len(curs) == 1 else ("0.00" if not curs else None)
        )
        return {
            **counts,
            "multi_currency": len(curs) > 1,
            "estimated_saved_currency": curs[0]
            if len(curs) == 1
            else ("USD" if not curs else "MULTI"),
            "estimated_saved_7d": est_7d,
            "estimated_saved_14d": est_14d,
            "by_currency": by_cur_out,
            "by_site": by_site_out,
        }

    # ---- 服务端鉴权会话与店铺权限 ----
    def create_auth_session(
        self,
        *,
        user_name: str,
        role: str = "operator",
        open_id: str = "",
        user_id: str = "",
        allowed_stores: list[str] | None = None,
        ttl_hours: int = 12,
        now: datetime | None = None,
    ) -> str:
        cur = _now(now)
        token = f"ppc_sess_{uuid4().hex}"
        self._exec(
            "INSERT INTO auth_sessions (session_token, user_id, open_id, user_name, "
            "role, allowed_stores_json, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                token,
                user_id,
                open_id,
                user_name,
                role.strip().lower() or "operator",
                json.dumps(
                    allowed_stores if allowed_stores is not None else ["*"], ensure_ascii=False
                ),
                cur.isoformat(),
                (cur + timedelta(hours=max(1, ttl_hours))).isoformat(),
            ),
        )
        return token

    def get_auth_session(
        self, session_token: str, now: datetime | None = None
    ) -> dict[str, Any] | None:
        if not session_token.strip():
            return None
        row = self._exec(
            "SELECT * FROM auth_sessions WHERE session_token = ?",
            (session_token.strip(),),
            fetch="one",
        )
        if row is None or str(row["expires_at"]) <= _now(now).isoformat():
            return None
        d = dict(row)
        d["allowed_stores"] = json.loads(str(d.get("allowed_stores_json") or '["*"]'))
        return d

    def delete_auth_session(self, session_token: str) -> None:
        if session_token.strip():
            self._exec("DELETE FROM auth_sessions WHERE session_token = ?", (session_token,))

    def upsert_user_permission(
        self,
        *,
        open_id: str,
        user_name: str,
        role: str = "operator",
        allowed_stores: list[str] | None = None,
    ) -> None:
        self._exec(
            "INSERT INTO user_permissions (open_id, user_name, role, allowed_stores_json, "
            "updated_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(open_id) DO UPDATE SET "
            "user_name=excluded.user_name, role=excluded.role, "
            "allowed_stores_json=excluded.allowed_stores_json, updated_at=excluded.updated_at",
            (
                open_id.strip(),
                user_name.strip(),
                role.strip().lower() or "operator",
                json.dumps(
                    allowed_stores if allowed_stores is not None else ["default"],
                    ensure_ascii=False,
                ),
                _now().isoformat(),
            ),
        )

    def get_user_permission(self, open_id: str) -> dict[str, Any] | None:
        if not open_id.strip():
            return None
        row = self._exec(
            "SELECT * FROM user_permissions WHERE open_id = ?", (open_id.strip(),), fetch="one"
        )
        if row is None:
            return None
        d = dict(row)
        d["allowed_stores"] = json.loads(str(d.get("allowed_stores_json") or '["default"]'))
        return d

    def list_user_permissions(self) -> list[dict[str, Any]]:
        rows = self._exec("SELECT * FROM user_permissions ORDER BY updated_at DESC", fetch="all")
        return [
            {
                **dict(r),
                "allowed_stores": json.loads(str(r["allowed_stores_json"] or '["default"]')),
            }
            for r in rows
        ]
