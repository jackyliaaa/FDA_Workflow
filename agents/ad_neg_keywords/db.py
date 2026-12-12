"""PPC 企业级 SQLite 持久化数据库（WAL 模式：卡片快照、审批留痕、白名单、策略、路由与 BadCase）。"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from shared.domain_rules.guards import matches_token_phrase, normalize_term
from shared.domain_rules.marketplace import currency_quantizer, quantize_currency_amount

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


def _norm_filter(val: str | None, *, upper: bool = False) -> str:
    s = val.strip() if val and val.strip() else ""
    if upper:
        s = s.upper()
    return "" if s.upper() == "ALL" else s


def _pct(num: int, den: int) -> str:
    if den <= 0:
        return "0.00"
    return str((Decimal(num) * Decimal("100") / Decimal(den)).quantize(Decimal("0.01")))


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
        with _DB_LOCK, contextlib.closing(self._connect()) as conn, conn:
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
        with _DB_LOCK, contextlib.closing(self._connect()) as conn, conn:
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
                CREATE TABLE IF NOT EXISTS product_cards (
                    asin TEXT PRIMARY KEY,
                    sku TEXT NOT NULL DEFAULT '',
                    msku TEXT NOT NULL DEFAULT '',
                    brand TEXT NOT NULL DEFAULT '',
                    campaigns_json TEXT NOT NULL DEFAULT '[]',
                    selling_price TEXT NOT NULL DEFAULT '',
                    currency TEXT NOT NULL DEFAULT 'USD',
                    target_acos_pct TEXT NOT NULL DEFAULT '25.00',
                    breakeven_acos_pct TEXT NOT NULL DEFAULT '38.00',
                    lifecycle_stage TEXT NOT NULL DEFAULT 'mature',
                    default_negative_level TEXT NOT NULL DEFAULT 'auto',
                    product_title TEXT NOT NULL DEFAULT '',
                    core_features_json TEXT NOT NULL DEFAULT '[]',
                    exclusions_json TEXT NOT NULL DEFAULT '[]',
                    own_brand_terms_json TEXT NOT NULL DEFAULT '[]',
                    competitor_terms_json TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL,
                    updated_by TEXT NOT NULL DEFAULT '运营'
                );
                CREATE TABLE IF NOT EXISTS approval_escalations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    card_id TEXT NOT NULL DEFAULT '',
                    item_id TEXT NOT NULL DEFAULT '',
                    store_id TEXT NOT NULL DEFAULT 'default',
                    site TEXT NOT NULL DEFAULT 'US',
                    action TEXT NOT NULL,
                    action_category TEXT NOT NULL DEFAULT 'negative',
                    search_term TEXT NOT NULL,
                    match_type TEXT NOT NULL DEFAULT 'NEGATIVE_EXACT',
                    campaign_id TEXT NOT NULL DEFAULT '',
                    ad_group_id TEXT NOT NULL DEFAULT '',
                    target_id TEXT NOT NULL DEFAULT '',
                    asin TEXT NOT NULL DEFAULT '',
                    spend_7d TEXT NOT NULL DEFAULT '0',
                    currency TEXT NOT NULL DEFAULT 'USD',
                    orders_7d INTEGER NOT NULL DEFAULT 0,
                    spend_share_pct TEXT NOT NULL DEFAULT '0',
                    bid_change_pct TEXT NOT NULL DEFAULT '0',
                    inventory_warning TEXT NOT NULL DEFAULT '',
                    old_bid TEXT NOT NULL DEFAULT '',
                    new_bid TEXT NOT NULL DEFAULT '',
                    dry_run INTEGER NOT NULL DEFAULT 1,
                    requester_name TEXT NOT NULL DEFAULT '网页端运营',
                    requester_role TEXT NOT NULL DEFAULT 'operator',
                    blocked_reason TEXT NOT NULL DEFAULT '',
                    assigned_manager_name TEXT NOT NULL DEFAULT '广告主管',
                    assigned_manager_open_id TEXT NOT NULL DEFAULT '',
                    feishu_chat_id TEXT NOT NULL DEFAULT '',
                    feishu_notified INTEGER NOT NULL DEFAULT 0,
                    reviewer_name TEXT NOT NULL DEFAULT '',
                    review_note TEXT NOT NULL DEFAULT '',
                    decision_id INTEGER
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
                    ("bid_change_pct", "TEXT NOT NULL DEFAULT ''"),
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
        with _DB_LOCK, contextlib.closing(self._connect()) as conn, conn:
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

    def remove_card_item_state(self, card_id: str, item_id: str) -> dict[str, Any] | None:
        """回滚后移除卡片快照中对应词条的已处理标记，恢复可重审状态。"""
        if not card_id or not item_id:
            return None
        now_str = _now().isoformat()
        with _DB_LOCK, contextlib.closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT feishu_message_id, card_kwargs_json, item_states_json "
                "FROM card_snapshots WHERE card_id = ?",
                (card_id,),
            ).fetchone()
            if row is None:
                return None
            states: dict[str, dict[str, str]] = json.loads(row["item_states_json"])
            if item_id not in states:
                return {
                    "feishu_message_id": str(row["feishu_message_id"] or ""),
                    "card_kwargs": json.loads(row["card_kwargs_json"]),
                    "item_states": states,
                }
            states.pop(item_id, None)
            conn.execute(
                "UPDATE card_snapshots SET item_states_json = ?, updated_at = ? WHERE card_id = ?",
                (json.dumps(states, ensure_ascii=False), now_str, card_id),
            )
            return {
                "feishu_message_id": str(row["feishu_message_id"] or ""),
                "card_kwargs": json.loads(row["card_kwargs_json"]),
                "item_states": states,
            }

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
                    rolled_back, rollback_of_id, reason_note, erp_receipt_json, bid_change_pct
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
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
                    str(record.get("bid_change_pct") or ""),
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

    def get_recent_handled_decisions(
        self,
        site: str,
        *,
        store_id: str = "default",
        days: int = 14,
        now: datetime | None = None,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """返回近期未撤销的已审批搜索词/词根映射，供巡检刷新时幂等去重与置灰沉底。"""
        cutoff = (_now(now) - timedelta(days=days)).isoformat()
        rows = self._exec(
            """
            SELECT id, timestamp, action, action_category, item_id,
                   search_term, campaign_id, operator_name
            FROM decisions
            WHERE UPPER(site) = UPPER(?)
              AND store_id = ?
              AND rolled_back = 0
              AND action IN ('approve', 'approve_bid_down', 'approve_harvest', 'skip')
              AND timestamp >= ?
            ORDER BY id DESC
            """,
            (site, store_id or "default", cutoff),
            fetch="all",
        )
        result: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            norm_term = " ".join(str(row["search_term"] or "").strip().lower().split())
            if not norm_term:
                continue
            campaign_id = str(row["campaign_id"] or "").strip()
            info = {
                "action": str(row["action"]),
                "handled_at": str(row["timestamp"] or "").replace("T", " ")[:19],
                "decision_id": int(row["id"]),
                "operator": str(row["operator_name"] or ""),
            }
            key = (campaign_id, norm_term)
            if key not in result:
                result[key] = info
            is_ngram = str(row["action_category"] or "") == "ngram" or str(
                row["item_id"] or ""
            ).startswith("ngram_")
            if is_ngram and ("", norm_term) not in result:
                result[("", norm_term)] = info
        return result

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
        with _DB_LOCK, contextlib.closing(self._connect()) as conn, conn:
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

    @staticmethod
    def _filter_allowed_stores(
        rows: list[dict[str, Any]],
        allowed_stores: list[str] | None,
        *,
        store_key: str = "store_id",
        include_wildcard: bool = False,
    ) -> list[dict[str, Any]]:
        if allowed_stores is None:
            return rows
        allowed_set = {s.strip() for s in allowed_stores if s.strip()}
        if "*" in allowed_set:
            return rows
        if include_wildcard:
            allowed_set.add("*")
        return [r for r in rows if str(r.get(store_key) or "default") in allowed_set]

    def list_bulk_export_batches(
        self, limit: int = 20, *, allowed_stores: list[str] | None = None
    ) -> list[dict[str, Any]]:
        rows = [
            dict(r)
            for r in self._exec(
                "SELECT * FROM bulk_export_batches ORDER BY created_at DESC LIMIT ?",
                (max(limit * 4, 200) if allowed_stores is not None else limit,),
                fetch="all",
            )
        ]
        return self._filter_allowed_stores(rows, allowed_stores)[:limit]

    def list_recent_decisions(
        self, limit: int = 20, *, allowed_stores: list[str] | None = None
    ) -> list[dict[str, Any]]:
        rows = [
            _norm_dec(r)
            for r in self._exec(
                "SELECT * FROM decisions ORDER BY id DESC LIMIT ?",
                (max(limit * 4, 200) if allowed_stores is not None else limit,),
                fetch="all",
            )
        ]
        return self._filter_allowed_stores(rows, allowed_stores)[:limit]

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
        self,
        site: str | None = None,
        now: datetime | None = None,
        *,
        allowed_stores: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        ts = _now(now).isoformat()
        sql = (
            "SELECT * FROM rejected_whitelist WHERE site = ? AND expires_at > ? ORDER BY id DESC"
            if site
            else "SELECT * FROM rejected_whitelist WHERE expires_at > ? ORDER BY id DESC"
        )
        params = (site.upper(), ts) if site else (ts,)
        rows = [dict(r) for r in self._exec(sql, params, fetch="all")]
        return self._filter_allowed_stores(rows, allowed_stores, include_wildcard=True)

    def get_whitelist_item(self, item_id: int) -> dict[str, Any] | None:
        row = self._exec("SELECT * FROM rejected_whitelist WHERE id = ?", (item_id,), fetch="one")
        return dict(row) if row is not None else None

    def delete_whitelist_item(self, item_id: int) -> bool:
        return bool(
            self._exec("DELETE FROM rejected_whitelist WHERE id = ?", (item_id,), fetch="rowcount")
            > 0
        )

    def remove_active_whitelist_by_term(
        self,
        *,
        store_id: str,
        site: str,
        campaign_id: str,
        search_term: str,
        now: datetime | None = None,
    ) -> int:
        """撤销驳回决策时同步清理对应未过期的白名单记录。"""
        norm = normalize_term(search_term)
        ts = _now(now).isoformat()
        return int(
            self._exec(
                "DELETE FROM rejected_whitelist WHERE store_id = ? AND site = ? "
                "AND campaign_id = ? AND search_term_norm = ? AND expires_at > ?",
                (store_id or "default", site.upper(), campaign_id or "", norm, ts),
                fetch="rowcount",
            )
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

    def list_routing_rules(
        self,
        store_id: str | None = None,
        *,
        allowed_stores: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        if store_id:
            rows = [
                dict(r)
                for r in self._exec(
                    "SELECT * FROM routing_rules WHERE store_id IN (?, '*') "
                    "ORDER BY store_id DESC, site, scope_key",
                    (store_id.strip() or "default",),
                    fetch="all",
                )
            ]
        else:
            rows = [
                dict(r)
                for r in self._exec(
                    "SELECT * FROM routing_rules ORDER BY store_id, site, scope_key", fetch="all"
                )
            ]
        return self._filter_allowed_stores(rows, allowed_stores, include_wildcard=True)

    def get_routing_rule(self, rule_id: int) -> dict[str, Any] | None:
        row = self._exec("SELECT * FROM routing_rules WHERE id = ?", (rule_id,), fetch="one")
        return dict(row) if row is not None else None

    def delete_routing_rule(self, rule_id: int) -> bool:
        return bool(
            self._exec("DELETE FROM routing_rules WHERE id = ?", (rule_id,), fetch="rowcount") > 0
        )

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

    # ---- 7/14 天 ROI 纯 Decimal 多币种隔离聚合（含降价按幅度核算与 N-gram 覆盖去重） ----
    @staticmethod
    def _effective_saved_amount(
        row: dict[str, Any],
        approved_ngrams_by_card_cmp: dict[tuple[str, str], list[str]],
    ) -> Decimal:
        """计算单条审批记录的真实预估节省花费（纯 Decimal）。

        - approve（否词）：若同卡片同活动已被批准的 N-gram 词根覆盖则记 0，
          否则按 100% * spend_7d 核算。
        - approve_bid_down（降价）：按 spend_7d * min(abs(bid_change_pct), 50) / 100
          （默认 15%）核算。
        """
        act = str(row.get("action") or "")
        if bool(row.get("rolled_back")) or act not in {"approve", "approve_bid_down"}:
            return Decimal("0")
        try:
            spend = Decimal(str(row.get("spend_7d") or "0"))
        except (InvalidOperation, ValueError):
            spend = Decimal("0")
        if spend <= Decimal("0"):
            return Decimal("0")

        if act == "approve":
            item_id = str(row.get("item_id") or "")
            card_id = str(row.get("card_id") or "")
            cmp_id = str(row.get("campaign_id") or "").strip()
            if not item_id.startswith("ngram_") and card_id and card_id != "web_session":
                covered_grams = approved_ngrams_by_card_cmp.get((card_id, cmp_id), [])
                if any(
                    matches_token_phrase(str(row.get("search_term") or ""), g)
                    for g in covered_grams
                ):
                    return Decimal("0")
            return spend

        # approve_bid_down：仅按降价幅度折算预估节省
        pct: Decimal | None = None
        raw_pct = str(row.get("bid_change_pct") or "").strip()
        if raw_pct:
            try:
                parsed = abs(Decimal(raw_pct))
                if parsed > Decimal("0"):
                    pct = parsed
            except (InvalidOperation, ValueError):
                pct = None
        if pct is None:
            raw_old = str(row.get("old_bid") or "").strip()
            raw_new = str(row.get("new_bid") or "").strip()
            if raw_old and raw_new:
                try:
                    ob, nb = Decimal(raw_old), Decimal(raw_new)
                    if ob > Decimal("0") and nb < ob:
                        pct = ((ob - nb) / ob) * Decimal("100")
                except (InvalidOperation, ValueError):
                    pct = None
        eff_pct = min(
            pct if (pct is not None and pct > Decimal("0")) else Decimal("15"), Decimal("50")
        )
        return spend * eff_pct / Decimal("100")

    @staticmethod
    def _build_approved_ngram_index(rows: list[dict[str, Any]]) -> dict[tuple[str, str], list[str]]:
        idx: dict[tuple[str, str], list[str]] = {}
        for r in rows:
            if (
                str(r.get("action") or "") == "approve"
                and not bool(r.get("rolled_back"))
                and str(r.get("item_id") or "").startswith("ngram_")
            ):
                card_id = str(r.get("card_id") or "")
                gram = normalize_term(str(r.get("search_term") or ""))
                if not card_id or card_id == "web_session" or not gram:
                    continue
                cmps = [c.strip() for c in str(r.get("campaign_id") or "").split(",") if c.strip()]
                for c in cmps or [""]:
                    idx.setdefault((card_id, c), []).append(gram)
        return idx

    def _query_filtered_decisions(
        self,
        *,
        site: str | None = None,
        store_id: str | None = None,
        allowed_stores: list[str] | None = None,
        cutoff_iso: str = "",
    ) -> tuple[list[dict[str, Any]], str, str]:
        site_f = _norm_filter(site, upper=True)
        store_f = _norm_filter(store_id)
        raw_rows = [
            _norm_dec(r)
            for r in self._exec("SELECT * FROM decisions ORDER BY id DESC", fetch="all")
        ]
        rows = [
            r
            for r in self._filter_allowed_stores(raw_rows, allowed_stores)
            if (not cutoff_iso or str(r["timestamp"] or "") >= cutoff_iso)
            and (not site_f or str(r["site"] or "").upper() == site_f)
            and (not store_f or str(r["store_id"] or "default") == store_f)
        ]
        return rows, site_f, store_f

    def compute_roi_metrics(
        self,
        now: datetime | None = None,
        *,
        site: str | None = None,
        store_id: str | None = None,
        allowed_stores: list[str] | None = None,
    ) -> dict[str, Any]:
        cur = _now(now)
        c7, c14 = (cur - timedelta(days=7)).isoformat(), (cur - timedelta(days=14)).isoformat()
        rows, site_f, store_f = self._query_filtered_decisions(
            site=site, store_id=store_id, allowed_stores=allowed_stores
        )
        ngram_idx = self._build_approved_ngram_index(rows)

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
            saved_amt = self._effective_saved_amount(r, ngram_idx)

            ca = by_cur.setdefault(
                currency,
                {
                    "currency": currency,
                    "approved_count": 0,
                    "live_executed_count": 0,
                    "simulated_approved_7d": Decimal("0"),
                    "simulated_approved_14d": Decimal("0"),
                    "live_executed_7d": Decimal("0"),
                    "live_executed_14d": Decimal("0"),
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
                    "simulated_saved": Decimal("0"),
                    "live_executed_saved": Decimal("0"),
                    "estimated_saved": Decimal("0"),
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
                if not rb and saved_amt > Decimal("0"):
                    sa["estimated_saved"] += saved_amt
                    sa["live_executed_saved" if is_live else "simulated_saved"] += saved_amt
                    pfx = "live_executed" if is_live else "simulated_approved"
                    if ts >= c7:
                        ca[f"{pfx}_7d"] += saved_amt
                    if ts >= c14:
                        ca[f"{pfx}_14d"] += saved_amt
            elif act == "reject":
                counts["rejected_count"] += 1
                sa["rejected"] += 1
            elif act == "skip":
                counts["skipped_count"] += 1
                sa["skipped"] += 1

        by_cur_out: dict[str, dict[str, Any]] = {}
        for c, d in by_cur.items():
            qc = currency_quantizer(c)
            by_cur_out[c] = {
                "currency": c,
                "approved_count": d["approved_count"],
                "live_executed_count": d["live_executed_count"],
                "simulated_approved_7d": str(
                    d["simulated_approved_7d"].quantize(qc, rounding=ROUND_HALF_UP)
                ),
                "simulated_approved_14d": str(
                    d["simulated_approved_14d"].quantize(qc, rounding=ROUND_HALF_UP)
                ),
                "live_executed_7d": str(d["live_executed_7d"].quantize(qc, rounding=ROUND_HALF_UP)),
                "live_executed_14d": str(
                    d["live_executed_14d"].quantize(qc, rounding=ROUND_HALF_UP)
                ),
                "total_7d": str(
                    (d["simulated_approved_7d"] + d["live_executed_7d"]).quantize(
                        qc, rounding=ROUND_HALF_UP
                    )
                ),
                "total_14d": str(
                    (d["simulated_approved_14d"] + d["live_executed_14d"]).quantize(
                        qc, rounding=ROUND_HALF_UP
                    )
                ),
            }
        by_site_out: dict[str, dict[str, Any]] = {}
        for k, v in by_site.items():
            qs = currency_quantizer(str(v["currency"]))
            by_site_out[k] = {
                **v,
                "simulated_saved": str(v["simulated_saved"].quantize(qs, rounding=ROUND_HALF_UP)),
                "live_executed_saved": str(
                    v["live_executed_saved"].quantize(qs, rounding=ROUND_HALF_UP)
                ),
                "estimated_saved": str(v["estimated_saved"].quantize(qs, rounding=ROUND_HALF_UP)),
            }
        curs = list(by_cur_out.keys())
        site_default_cur = {"US": "USD", "DE": "EUR", "JP": "JPY"}.get(site_f, "USD")
        empty_zero = "0" if site_default_cur == "JPY" else "0.00"
        est_7d: str | None = (
            by_cur_out[curs[0]]["total_7d"]
            if len(curs) == 1
            else (empty_zero if not curs else None)
        )
        est_14d: str | None = (
            by_cur_out[curs[0]]["total_14d"]
            if len(curs) == 1
            else (empty_zero if not curs else None)
        )
        return {
            **counts,
            "site_filter": site_f or "ALL",
            "store_filter": store_f or "ALL",
            "multi_currency": len(curs) > 1,
            "estimated_saved_currency": curs[0]
            if len(curs) == 1
            else (site_default_cur if not curs else "MULTI"),
            "estimated_saved_7d": est_7d,
            "estimated_saved_14d": est_14d,
            "by_currency": by_cur_out,
            "by_site": by_site_out,
        }

    # ---- 企业级多维巡检复盘聚合（纯 Decimal + 多币种隔离） ----
    def compute_review_dashboard(
        self,
        *,
        days: int = 14,
        site: str | None = None,
        store_id: str | None = None,
        allowed_stores: list[str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        win_days = max(1, min(int(days), 365))
        cur = _now(now)
        cutoff_iso = (cur - timedelta(days=win_days)).isoformat()
        allowed_set = (
            {s.strip() for s in allowed_stores if s.strip()} if allowed_stores is not None else None
        )
        restrict_stores = allowed_set is not None and "*" not in allowed_set
        rows, site_f, store_f = self._query_filtered_decisions(
            site=site, store_id=store_id, allowed_stores=allowed_stores, cutoff_iso=cutoff_iso
        )

        summary_cnt: dict[str, int] = {
            "total_decisions": len(rows),
            "approved_count": 0,
            "active_approved_count": 0,
            "simulated_approved_count": 0,
            "live_executed_count": 0,
            "exported_approved_count": 0,
            "pending_landing_count": 0,
            "failed_execution_count": 0,
            "rejected_count": 0,
            "skipped_count": 0,
            "rolled_back_count": 0,
        }
        by_cur: dict[str, dict[str, Any]] = {}
        by_ss: dict[tuple[str, str, str], dict[str, Any]] = {}
        act_counts: dict[str, int] = {
            "approve": 0,
            "approve_bid_down": 0,
            "approve_harvest": 0,
            "reject": 0,
            "skip": 0,
            "rollback": 0,
        }
        daily_map: dict[str, dict[str, Any]] = {
            (cur.date() - timedelta(days=offset)).isoformat(): {
                "date": (cur.date() - timedelta(days=offset)).isoformat(),
                "approved": 0,
                "rejected": 0,
                "skipped": 0,
                "rolled_back": 0,
                "saved_by_currency": {},
            }
            for offset in range(min(win_days, 30) - 1, -1, -1)
        }
        op_map: dict[str, dict[str, Any]] = {}
        saved_candidates: list[dict[str, Any]] = []
        ngram_idx = self._build_approved_ngram_index(rows)

        for r in rows:
            act = str(r["action"] or "")
            st = str(r["store_id"] or "default")
            si = str(r["site"] or "US").upper()
            cu = str(r["currency"] or "USD").upper()
            rb = bool(r["rolled_back"])
            is_live = bool(r["executed"]) and not bool(r["dry_run"])
            has_batch = bool(str(r.get("export_batch_id") or "").strip())
            exec_status = str(r.get("execution_status") or "")
            saved_amt = self._effective_saved_amount(r, ngram_idx)
            day_key = str(r["timestamp"] or "")[:10]
            op_name = str(r.get("operator") or "运营")

            if act in act_counts:
                act_counts[act] += 1
            if exec_status == "failed":
                summary_cnt["failed_execution_count"] += 1
            if rb or act == "rollback":
                if rb:
                    summary_cnt["rolled_back_count"] += 1

            ca = by_cur.setdefault(
                cu,
                {
                    "currency": cu,
                    "approved_count": 0,
                    "live_executed_count": 0,
                    "simulated_saved": Decimal("0.00"),
                    "live_executed_saved": Decimal("0.00"),
                },
            )
            ss = by_ss.setdefault(
                (st, si, cu),
                {
                    "store_id": st,
                    "site": si,
                    "currency": cu,
                    "total_decisions": 0,
                    "approved": 0,
                    "neg_count": 0,
                    "bid_count": 0,
                    "harvest_count": 0,
                    "rejected": 0,
                    "skipped": 0,
                    "rolled_back": 0,
                    "live_executed": 0,
                    "pending_landing": 0,
                    "simulated_saved": Decimal("0.00"),
                    "live_executed_saved": Decimal("0.00"),
                },
            )
            op = op_map.setdefault(
                op_name,
                {
                    "operator": op_name,
                    "total_actions": 0,
                    "approved": 0,
                    "rejected": 0,
                    "rolled_back": 0,
                    "saved_by_currency": {},
                },
            )
            ss["total_decisions"] += 1
            op["total_actions"] += 1
            if rb:
                ss["rolled_back"] += 1
                op["rolled_back"] += 1

            if act in {"approve", "approve_bid_down", "approve_harvest"}:
                summary_cnt["approved_count"] += 1
                ca["approved_count"] += 1
                ss["approved"] += 1
                op["approved"] += 1
                if act == "approve":
                    ss["neg_count"] += 1
                elif act == "approve_bid_down":
                    ss["bid_count"] += 1
                else:
                    ss["harvest_count"] += 1

                if is_live:
                    summary_cnt["live_executed_count"] += 1
                    ca["live_executed_count"] += 1
                    ss["live_executed"] += 1
                else:
                    summary_cnt["simulated_approved_count"] += 1

                if not rb:
                    summary_cnt["active_approved_count"] += 1
                    if has_batch:
                        summary_cnt["exported_approved_count"] += 1
                    if not is_live and not has_batch:
                        summary_cnt["pending_landing_count"] += 1
                        ss["pending_landing"] += 1

                if day_key in daily_map:
                    daily_map[day_key]["approved"] += 1

                if not rb and saved_amt > Decimal("0"):
                    ca["live_executed_saved" if is_live else "simulated_saved"] += saved_amt
                    ss["live_executed_saved" if is_live else "simulated_saved"] += saved_amt
                    op_cur = op["saved_by_currency"]
                    op_cur[cu] = op_cur.get(cu, Decimal("0")) + saved_amt
                    if day_key in daily_map:
                        d_cur = daily_map[day_key]["saved_by_currency"]
                        d_cur[cu] = d_cur.get(cu, Decimal("0")) + saved_amt
                    saved_candidates.append(
                        {
                            "id": r["id"],
                            "timestamp": r["timestamp"],
                            "site": si,
                            "store_id": st,
                            "search_term": r["search_term"],
                            "campaign_id": r["campaign_id"],
                            "asin": r["asin"],
                            "action": act,
                            "spend_7d": str(quantize_currency_amount(saved_amt, cu)),
                            "spend_num": saved_amt,
                            "currency": cu,
                            "execution_status": exec_status
                            or ("executed" if is_live else "simulated"),
                            "export_batch_id": r.get("export_batch_id") or "",
                            "operator": op_name,
                        }
                    )
            elif act == "reject":
                summary_cnt["rejected_count"] += 1
                ss["rejected"] += 1
                op["rejected"] += 1
                if day_key in daily_map:
                    daily_map[day_key]["rejected"] += 1
            elif act == "skip":
                summary_cnt["skipped_count"] += 1
                ss["skipped"] += 1
                if day_key in daily_map:
                    daily_map[day_key]["skipped"] += 1
            elif act == "rollback" and day_key in daily_map:
                daily_map[day_key]["rolled_back"] += 1

        active_app = summary_cnt["active_approved_count"]
        landed = sum(
            1
            for r in rows
            if r["action"] in {"approve", "approve_bid_down", "approve_harvest"}
            and not r["rolled_back"]
            and (
                (r["executed"] and not r["dry_run"]) or str(r.get("export_batch_id") or "").strip()
            )
        )
        summary = {
            **summary_cnt,
            "ai_adoption_rate_pct": _pct(
                summary_cnt["approved_count"],
                summary_cnt["approved_count"] + summary_cnt["rejected_count"],
            ),
            "reject_rate_pct": _pct(
                summary_cnt["rejected_count"],
                summary_cnt["approved_count"] + summary_cnt["rejected_count"],
            ),
            "rollback_rate_pct": _pct(
                summary_cnt["rolled_back_count"], summary_cnt["approved_count"]
            ),
            "closure_rate_pct": _pct(landed, active_app),
        }

        by_cur_out = {
            c: {
                "currency": c,
                "approved_count": d["approved_count"],
                "live_executed_count": d["live_executed_count"],
                "simulated_saved": str(quantize_currency_amount(d["simulated_saved"], c)),
                "live_executed_saved": str(quantize_currency_amount(d["live_executed_saved"], c)),
                "total_saved": str(
                    quantize_currency_amount(d["simulated_saved"] + d["live_executed_saved"], c)
                ),
            }
            for c, d in sorted(by_cur.items())
        }

        by_ss_out = []
        for _, v in sorted(by_ss.items()):
            vc = str(v["currency"])
            tot_saved = quantize_currency_amount(
                v["simulated_saved"] + v["live_executed_saved"], vc
            )
            by_ss_out.append(
                {
                    **v,
                    "ai_adoption_rate_pct": _pct(v["approved"], v["approved"] + v["rejected"]),
                    "simulated_saved": str(quantize_currency_amount(v["simulated_saved"], vc)),
                    "live_executed_saved": str(
                        quantize_currency_amount(v["live_executed_saved"], vc)
                    ),
                    "total_saved": str(tot_saved),
                }
            )

        action_labels = {
            "approve": "确认否词",
            "approve_bid_down": "确认降价",
            "approve_harvest": "确认提词",
            "reject": "驳回并保护",
            "skip": "跳过观察",
            "rollback": "撤销回滚",
        }
        tot_dec = max(summary_cnt["total_decisions"], 1)
        action_breakdown = [
            {
                "action": k,
                "label": action_labels[k],
                "count": cnt,
                "pct": _pct(cnt, tot_dec) if summary_cnt["total_decisions"] else "0.00",
            }
            for k, cnt in act_counts.items()
        ]

        daily_trend = [
            {
                **d,
                "saved_by_currency": {
                    ck: str(quantize_currency_amount(cv, ck))
                    for ck, cv in sorted(d["saved_by_currency"].items())
                },
            }
            for d in daily_map.values()
        ]

        saved_candidates.sort(key=lambda x: x["spend_num"], reverse=True)
        top_saved_terms = [
            {k: v for k, v in it.items() if k != "spend_num"} for it in saved_candidates[:10]
        ]

        by_operator = [
            {
                **op,
                "saved_by_currency": {
                    ck: str(quantize_currency_amount(cv, ck))
                    for ck, cv in sorted(op["saved_by_currency"].items())
                },
            }
            for op in sorted(op_map.values(), key=lambda x: x["total_actions"], reverse=True)
        ]

        batches_raw = self.list_bulk_export_batches(limit=30)
        export_batches = [
            b
            for b in batches_raw
            if str(b.get("created_at") or "") >= cutoff_iso
            and (not site_f or str(b.get("site") or "").upper() == site_f)
            and (not store_f or str(b.get("store_id") or "default") == store_f)
            and (
                not restrict_stores or str(b.get("store_id") or "default") in (allowed_set or set())
            )
        ][:20]

        bcs_raw = self.list_bad_cases(only_unexported=False)
        bad_cases = [
            bc
            for bc in bcs_raw
            if str(bc.get("created_at") or "") >= cutoff_iso
            and (not site_f or str(bc.get("site") or "").upper() == site_f)
        ][:30]

        return {
            "window_days": win_days,
            "site_filter": site_f or "ALL",
            "store_filter": store_f or "ALL",
            "summary": summary,
            "by_currency": by_cur_out,
            "by_site_store": by_ss_out,
            "action_breakdown": action_breakdown,
            "daily_trend": daily_trend,
            "top_saved_terms": top_saved_terms,
            "by_operator": by_operator,
            "export_batches": export_batches,
            "bad_cases": bad_cases,
            "recent_decisions": rows[:50],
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

    def delete_user_permission(self, open_id: str) -> bool:
        if not open_id.strip():
            return False
        return bool(
            self._exec(
                "DELETE FROM user_permissions WHERE open_id = ?",
                (open_id.strip(),),
                fetch="rowcount",
            )
            > 0
        )

    def upsert_product_card(
        self,
        card: dict[str, Any],
        *,
        updated_by: str = "运营",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        asin = str(card.get("asin") or "").strip().upper()
        if not asin:
            raise ValueError("ASIN 不能为空")
        ts = _now(now).isoformat()
        with _DB_LOCK, contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO product_cards (
                    asin, sku, msku, brand, campaigns_json, selling_price, currency,
                    target_acos_pct, breakeven_acos_pct, lifecycle_stage,
                    default_negative_level, product_title, core_features_json,
                    exclusions_json, own_brand_terms_json, competitor_terms_json,
                    updated_at, updated_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(asin) DO UPDATE SET
                    sku=excluded.sku,
                    msku=excluded.msku,
                    brand=excluded.brand,
                    campaigns_json=excluded.campaigns_json,
                    selling_price=excluded.selling_price,
                    currency=excluded.currency,
                    target_acos_pct=excluded.target_acos_pct,
                    breakeven_acos_pct=excluded.breakeven_acos_pct,
                    lifecycle_stage=excluded.lifecycle_stage,
                    default_negative_level=excluded.default_negative_level,
                    product_title=excluded.product_title,
                    core_features_json=excluded.core_features_json,
                    exclusions_json=excluded.exclusions_json,
                    own_brand_terms_json=excluded.own_brand_terms_json,
                    competitor_terms_json=excluded.competitor_terms_json,
                    updated_at=excluded.updated_at,
                    updated_by=excluded.updated_by
                """,
                (
                    asin,
                    str(card.get("sku") or "").strip(),
                    str(card.get("msku") or "").strip(),
                    str(card.get("brand") or "").strip(),
                    json.dumps(list(card.get("campaigns") or []), ensure_ascii=False),
                    str(card.get("selling_price") or "").strip(),
                    str(card.get("currency") or "USD").strip().upper() or "USD",
                    str(card.get("target_acos_pct") or "25.00").strip(),
                    str(card.get("breakeven_acos_pct") or "38.00").strip(),
                    str(card.get("lifecycle_stage") or "mature").strip() or "mature",
                    str(card.get("default_negative_level") or "auto").strip() or "auto",
                    str(card.get("product_title") or "").strip(),
                    json.dumps(list(card.get("core_features") or []), ensure_ascii=False),
                    json.dumps(list(card.get("exclusions") or []), ensure_ascii=False),
                    json.dumps(list(card.get("own_brand_terms") or []), ensure_ascii=False),
                    json.dumps(list(card.get("competitor_terms") or []), ensure_ascii=False),
                    ts,
                    updated_by or "运营",
                ),
            )
            row = conn.execute("SELECT * FROM product_cards WHERE asin = ?", (asin,)).fetchone()
        return dict(row) if row else {}

    def list_product_cards(self) -> list[dict[str, Any]]:
        rows = self._exec(
            "SELECT * FROM product_cards ORDER BY updated_at DESC, asin ASC", fetch="all"
        )
        return [dict(r) for r in rows]

    def delete_product_card(self, asin: str) -> bool:
        clean = asin.strip().upper()
        if not clean:
            return False
        return bool(
            self._exec("DELETE FROM product_cards WHERE asin = ?", (clean,), fetch="rowcount") > 0
        )

    def create_escalation(
        self, record: dict[str, Any], *, now: datetime | None = None
    ) -> tuple[dict[str, Any], bool]:
        """创建二级审批转交工单（同卡片/词条若已有 pending 工单则幂等复用）。"""
        ts = _now(now).isoformat()
        card_id = str(record.get("card_id") or "")
        item_id = str(record.get("item_id") or "")
        store_id = str(record.get("store_id") or "default")
        site = str(record.get("site") or "US").upper()
        search_term = str(record.get("search_term") or "")
        action = str(record.get("action") or "")
        with _DB_LOCK, contextlib.closing(self._connect()) as conn, conn:
            existing = conn.execute(
                """
                SELECT * FROM approval_escalations
                WHERE status='pending' AND card_id=? AND item_id=?
                  AND store_id=? AND site=? AND search_term=? AND action=?
                ORDER BY id DESC LIMIT 1
                """,
                (card_id, item_id, store_id, site, search_term, action),
            ).fetchone()
            if existing is not None:
                return dict(existing), True
            cur = conn.execute(
                """
                INSERT INTO approval_escalations (
                    created_at, updated_at, status, card_id, item_id, store_id, site,
                    action, action_category, search_term, match_type, campaign_id,
                    ad_group_id, target_id, asin, spend_7d, currency, orders_7d,
                    spend_share_pct, bid_change_pct, inventory_warning, old_bid, new_bid,
                    dry_run, requester_name, requester_role, blocked_reason,
                    assigned_manager_name, assigned_manager_open_id, feishu_chat_id,
                    feishu_notified
                ) VALUES (
                    ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    ts,
                    ts,
                    card_id,
                    item_id,
                    store_id,
                    site,
                    action,
                    str(record.get("action_category") or "negative"),
                    search_term,
                    str(record.get("match_type") or "NEGATIVE_EXACT"),
                    str(record.get("campaign_id") or ""),
                    str(record.get("ad_group_id") or ""),
                    str(record.get("target_id") or ""),
                    str(record.get("asin") or ""),
                    str(record.get("spend_7d") or "0"),
                    str(record.get("currency") or "USD"),
                    int(record.get("orders_7d") or 0),
                    str(record.get("spend_share_pct") or "0"),
                    str(record.get("bid_change_pct") or "0"),
                    str(record.get("inventory_warning") or ""),
                    str(record.get("old_bid") or ""),
                    str(record.get("new_bid") or ""),
                    1 if record.get("dry_run", True) else 0,
                    str(record.get("requester_name") or "网页端运营"),
                    str(record.get("requester_role") or "operator"),
                    str(record.get("blocked_reason") or ""),
                    str(record.get("assigned_manager_name") or "广告主管"),
                    str(record.get("assigned_manager_open_id") or ""),
                    str(record.get("feishu_chat_id") or ""),
                    1 if record.get("feishu_notified") else 0,
                ),
            )
            row = conn.execute(
                "SELECT * FROM approval_escalations WHERE id = ?", (int(cur.lastrowid or 0),)
            ).fetchone()
        return (dict(row) if row else {}), False

    def mark_escalation_notified(self, escalation_id: int) -> None:
        self._exec(
            "UPDATE approval_escalations SET feishu_notified = 1 WHERE id = ?", (escalation_id,)
        )

    def list_escalations(
        self,
        *,
        status: str | None = None,
        allowed_stores: list[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if status and status.strip():
            rows = self._exec(
                "SELECT * FROM approval_escalations WHERE status = ? ORDER BY id DESC LIMIT ?",
                (status.strip(), max(1, limit)),
                fetch="all",
            )
        else:
            rows = self._exec(
                "SELECT * FROM approval_escalations ORDER BY id DESC LIMIT ?",
                (max(1, limit),),
                fetch="all",
            )
        return self._filter_allowed_stores([dict(r) for r in rows], allowed_stores)

    def get_escalation(self, escalation_id: int) -> dict[str, Any] | None:
        row = self._exec(
            "SELECT * FROM approval_escalations WHERE id = ?", (escalation_id,), fetch="one"
        )
        return dict(row) if row else None

    def resolve_escalation(
        self,
        escalation_id: int,
        *,
        status: str,
        reviewer_name: str,
        review_note: str = "",
        decision_id: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        ts = _now(now).isoformat()
        self._exec(
            """
            UPDATE approval_escalations
            SET status=?, reviewer_name=?, review_note=?, decision_id=?, updated_at=?
            WHERE id=?
            """,
            (status, reviewer_name, review_note, decision_id, ts, escalation_id),
        )
        return self.get_escalation(escalation_id)
