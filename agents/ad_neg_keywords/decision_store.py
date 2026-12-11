"""PPC 飞书交互审批状态持久化（SQLite 主存储 + JSONL 审计镜像）与 DRY-RUN 执行模块。"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from agents.ad_neg_keywords.db import PpcEnterpriseDB
from agents.ad_neg_keywords.enterprise_service import get_strategy_config
from agents.ad_neg_keywords.execution_guard import (
    evaluate_circuit_breaker,
    execute_approved_action,
    execute_rollback_action,
)
from shared.config import get_settings
from shared.erp_clients.lingxing_client import LingxingAdsClient
from shared.feishu_push.app_bot import FeishuAppBot
from shared.feishu_push.cards import build_multi_site_ppc_card, build_ppc_inspection_card

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_LOGS_DIR = WORKSPACE_ROOT / "logs"
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_APPROVE_ACTIONS = {"approve", "approve_bid_down", "approve_harvest"}
_VALID_ACTIONS = _APPROVE_ACTIONS | {"reject", "skip"}
_APPROVE_LABELS = {
    "approve": "确认否词",
    "approve_bid_down": "确认降价",
    "approve_harvest": "确认提词",
}
_BOT_CACHE: dict[tuple[str, str], FeishuAppBot] = {}


def get_feishu_app_bot(app_id: str, app_secret: str) -> FeishuAppBot:
    """按 (app_id, app_secret) 缓存 FeishuAppBot 实例以复用 tenant_access_token。"""
    key = (app_id.strip(), app_secret.strip())
    if key not in _BOT_CACHE:
        _BOT_CACHE[key] = FeishuAppBot(app_id=key[0], app_secret=key[1])
    return _BOT_CACHE[key]


def execute_negative_keyword_action(
    payload: dict[str, Any], dry_run: bool = True
) -> dict[str, Any]:
    """预留的否定词执行函数（默认 DRY_RUN=true 模拟执行，不直接改动真实亚马逊广告）。"""
    action_params = {
        k: payload.get(k, d)
        for k, d in [
            ("campaign_id", ""),
            ("ad_group_id", ""),
            ("search_term", ""),
            ("match_type", "NEGATIVE_EXACT"),
            ("asin", ""),
        ]
    }
    msg = (
        "DRY-RUN 模拟执行成功：已记录待执行否定词参数，未写入真实亚马逊广告。"
        if dry_run
        else "已预留真实执行接口，请对接 Amazon Ads API 后启用。"
    )
    tag = (
        "[PPC Action][DRY-RUN] 模拟添加否定词（未改动真实亚马逊广告）:"
        if dry_run
        else "[PPC Action][LIVE] 待调用 Amazon Ads / ERP 否定词接口:"
    )
    print(tag, json.dumps(action_params, ensure_ascii=False), flush=True)
    return {"executed": False, "dry_run": dry_run, "action_params": action_params, "message": msg}


class DecisionStore:
    """飞书卡片快照与运营审批日志存储器（底层由 SQLite 驱动并保留 JSONL 镜像）。"""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = base_dir or DEFAULT_LOGS_DIR
        self.states_path = self.base_dir / "ppc_card_states.json"
        self.decisions_log_path = self.base_dir / "ppc_decisions.jsonl"
        self.whitelist_path = self.base_dir / "ppc_rejected_whitelist.jsonl"
        self.db = PpcEnterpriseDB(self.base_dir / "ppc_enterprise.db")

    def save_card_snapshot(
        self, card_id: str, card_kwargs: dict[str, Any], *, store_id: str = "default"
    ) -> None:
        self.db.save_card_snapshot(card_id, card_kwargs, store_id=store_id)

    def get_card_snapshot(self, card_id: str) -> dict[str, Any] | None:
        return self.db.get_card_snapshot(card_id)

    def append_jsonl(self, path: Path, record: dict[str, Any]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def list_recent_decisions(
        self, limit: int = 20, *, allowed_stores: list[str] | None = None
    ) -> list[dict[str, Any]]:
        return self.db.list_recent_decisions(limit=limit, allowed_stores=allowed_stores)

    def update_item_state(
        self, card_id: str, item_id: str, state_entry: dict[str, str]
    ) -> dict[str, Any] | None:
        return self.db.update_card_item_state(card_id, item_id, state_entry)


def _infer_action_category(action: str, item_id: str) -> str:
    raw_id = item_id.split("::", 1)[-1] if "::" in item_id else item_id
    if action == "approve_bid_down" or raw_id.startswith("bid_"):
        return "bid_down"
    if action == "approve_harvest" or raw_id.startswith("harv_"):
        return "harvest"
    return "negative"


def _resolve_clicked_site(
    action_value: dict[str, Any], item_id: str, card_kwargs: dict[str, Any]
) -> str:
    explicit = str(action_value.get("site") or "").strip().upper()
    if explicit:
        return explicit
    if "::" in item_id and item_id.split("::", 1)[0].strip():
        return item_id.split("::", 1)[0].strip().upper()
    fallback = str(card_kwargs.get("site") or "US").strip().upper()
    return fallback if fallback != "ALL" else "US"


def _resolve_site_currency(site: str, card_kwargs: dict[str, Any]) -> str:
    for sec in card_kwargs.get("site_sections") or []:
        if str(sec.get("site") or "").strip().upper() == site and sec.get("currency"):
            return str(sec["currency"]).strip()
    return str(card_kwargs.get("currency") or "USD")


def _rebuild_card_from_snapshot(
    card_kwargs: dict[str, Any],
    item_states: dict[str, dict[str, str]],
    expanded_site: str | None = None,
) -> dict[str, Any]:
    if card_kwargs.get("card_type") == "multi_site" or "site_sections" in card_kwargs:
        return build_multi_site_ppc_card(
            site_sections=card_kwargs["site_sections"],
            reference_date=str(card_kwargs.get("reference_date") or ""),
            card_id=str(card_kwargs.get("card_id") or ""),
            dry_run=bool(card_kwargs.get("dry_run", True)),
            item_states=item_states,
            expanded_sites={expanded_site} if expanded_site else None,
        )
    return build_ppc_inspection_card(
        **{k: v for k, v in card_kwargs.items() if k != "store_id"}, item_states=item_states
    )


def _action_feedback(
    action: str, search_term: str, dry_run: bool, *, action_value: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any] | None]:
    if action in _APPROVE_ACTIONS:
        exec_res = (
            execute_negative_keyword_action(action_value, dry_run=dry_run)
            if action == "approve"
            else None
        )
        suffix = "（DRY-RUN 模拟执行）" if dry_run else ""
        return (
            "success",
            f"已{_APPROVE_LABELS[action]}「{search_term}」{suffix}",
            "simulated" if dry_run else "pending_execution",
            exec_res,
        )
    if action == "reject":
        return "info", f"已驳回「{search_term}」，并加入本地白名单", "rejected", None
    return "info", f"已跳过「{search_term}」，暂缓观察", "skipped", None


def _persist_decision(
    *,
    dec_store: DecisionStore,
    log_record: dict[str, Any],
    now: datetime,
    cooldown_days: int | None = None,
) -> int:
    resolved_cooldown = (
        cooldown_days
        if cooldown_days is not None
        else get_strategy_config(dec_store.db).whitelist_cooldown_days
    )
    dec_id = dec_store.db.insert_decision(log_record)
    dec_store.append_jsonl(dec_store.decisions_log_path, {"id": dec_id, **log_record})
    if log_record.get("action") == "reject":
        dec_store.append_jsonl(dec_store.whitelist_path, {"id": dec_id, **log_record})
        dec_store.db.add_whitelist(
            site=str(log_record.get("site") or "US"),
            store_id=str(log_record.get("store_id") or "default"),
            campaign_id=str(log_record.get("campaign_id") or ""),
            search_term=str(log_record.get("search_term") or ""),
            reason=str(log_record.get("reason_note") or "运营驳回"),
            operator_name=str(log_record.get("operator") or "运营"),
            cooldown_days=resolved_cooldown,
            now=now,
        )
        dec_store.db.add_bad_case(
            site=str(log_record.get("site") or "US"),
            search_term=str(log_record.get("search_term") or ""),
            ai_decision=str(log_record.get("action_category") or "negative"),
            operator_reason=str(log_record.get("reason_note") or "运营驳回"),
            now=now,
        )
    return dec_id


def _find_snapshot_item(card_kwargs: dict[str, Any], item_id: str) -> dict[str, Any]:
    for key in ("negative_items", "bid_down_items", "harvest_items", "ngram_findings"):
        for it in card_kwargs.get(key) or []:
            if isinstance(it, dict) and str(it.get("item_id") or "") == item_id:
                return it
    for sec in card_kwargs.get("site_sections") or []:
        if not isinstance(sec, dict):
            continue
        for key in ("negative_items", "bid_down_items", "harvest_items", "ngram_findings"):
            for it in sec.get(key) or []:
                if isinstance(it, dict) and str(it.get("item_id") or "") == item_id:
                    return it
    return {}


def _to_decimal(val: Any, default: str = "0") -> Decimal:
    try:
        txt = str(val if val is not None and str(val).strip() else default).strip()
        return Decimal(txt)
    except (InvalidOperation, ValueError):
        return Decimal(default)


def _process_card_action_internal(
    *,
    action_value: dict[str, Any],
    operator_name: str,
    operator_role: str = "operator",
    operator_open_id: str = "",
    enforce_circuit_breaker: bool = True,
    store: DecisionStore | None = None,
    dry_run: bool = True,
    now: datetime | None = None,
) -> tuple[dict[str, str], dict[str, Any] | None, int | None, str]:
    dec_store = store or DecisionStore()
    action = str(action_value.get("action") or "").strip()
    card_id = str(action_value.get("card_id") or "").strip()
    item_id = str(action_value.get("item_id") or "").strip()
    search_term = str(action_value.get("search_term") or "").strip()
    if action not in _VALID_ACTIONS or not card_id or not item_id:
        return ({"type": "error", "content": "无效的卡片回调参数"}, None, None, "invalid")

    current = now.astimezone(_SHANGHAI_TZ) if now is not None else datetime.now(_SHANGHAI_TZ)
    snap = dec_store.get_card_snapshot(card_id)
    if snap is None:
        return (
            {"type": "warning", "content": "未找到该卡片快照（可能已过期）"},
            None,
            None,
            "missing",
        )

    store_id = str(
        action_value.get("store_id")
        or snap.get("store_id")
        or snap["card_kwargs"].get("store_id")
        or "default"
    )
    eff_role = operator_role or "operator"
    if operator_open_id.strip():
        perm = dec_store.db.get_user_permission(operator_open_id.strip())
        if perm is not None:
            eff_role = str(perm.get("role") or eff_role)
            allowed = {str(s).strip() for s in (perm.get("allowed_stores") or []) if str(s).strip()}
            if "*" not in allowed and store_id not in allowed:
                return (
                    {"type": "error", "content": f"当前账号无权操作店铺 `{store_id}`"},
                    None,
                    None,
                    "forbidden",
                )

    clicked_site = _resolve_clicked_site(action_value, item_id, snap["card_kwargs"])
    if item_id in snap.get("item_states", {}):
        rebuilt = _rebuild_card_from_snapshot(
            snap["card_kwargs"], snap["item_states"], expanded_site=clicked_site
        )
        return (
            {"type": "warning", "content": f"「{search_term}」已处理过，无需重复点击"},
            rebuilt,
            None,
            "duplicate",
        )

    snap_item = _find_snapshot_item(snap["card_kwargs"], item_id)
    # 服务端快照存在时强制以服务端真实指标为准，严禁信任客户端篡改的 0 值绕过二次熔断
    if snap_item:
        srv_orders_raw = snap_item.get("orders", action_value.get("orders_7d", 0))
        srv_share_raw = snap_item.get("spend_share_pct", action_value.get("spend_share_pct", "0"))
        srv_bid_pct_raw = snap_item.get("bid_change_pct", action_value.get("bid_change_pct", "0"))
        srv_inv_warn = str(
            snap_item.get("inventory_warning") or action_value.get("inventory_warning") or ""
        )
    else:
        srv_orders_raw = action_value.get("orders_7d", 0)
        srv_share_raw = action_value.get("spend_share_pct", "0")
        srv_bid_pct_raw = action_value.get("bid_change_pct", "0")
        srv_inv_warn = str(action_value.get("inventory_warning") or "")

    if enforce_circuit_breaker and action in _APPROVE_ACTIONS:
        strat_cfg = get_strategy_config(dec_store.db)
        cat = _infer_action_category(action, item_id)
        try:
            orders_7d = int(str(srv_orders_raw or 0))
        except ValueError:
            orders_7d = 0
        cb = evaluate_circuit_breaker(
            action_category=cat,
            operator_role=eff_role,
            spend_share_pct=_to_decimal(srv_share_raw),
            orders_7d=orders_7d,
            bid_change_pct=_to_decimal(srv_bid_pct_raw),
            inventory_warning=srv_inv_warn,
            max_spend_share_pct=strat_cfg.breaker_spend_share_pct,
            max_bid_down_pct=strat_cfg.breaker_max_bid_down_pct,
        )
        if not cb.allowed:
            return (
                {"type": "error", "content": "；".join(cb.blocked_reasons)},
                None,
                None,
                "blocked",
            )

    toast_type, toast_msg, exec_status, exec_res = _action_feedback(
        action, search_term, dry_run, action_value=action_value
    )
    updated = dec_store.update_item_state(
        card_id,
        item_id,
        {
            "action": action,
            "operator": operator_name or "运营",
            "handled_at": current.strftime("%H:%M:%S"),
            "dry_run": "1" if dry_run else "0",
        },
    )
    if updated is None:
        again = dec_store.get_card_snapshot(card_id)
        rebuilt_again = (
            _rebuild_card_from_snapshot(
                again["card_kwargs"], again.get("item_states", {}), expanded_site=clicked_site
            )
            if again
            else None
        )
        return (
            {"type": "warning", "content": f"「{search_term}」已处理过，无需重复点击"},
            rebuilt_again,
            None,
            "duplicate",
        )

    site = _resolve_clicked_site(action_value, item_id, updated["card_kwargs"])
    old_bid_val = str(action_value.get("old_bid") or snap_item.get("old_bid") or "")
    new_bid_val = str(action_value.get("new_bid") or snap_item.get("new_bid") or "")
    bid_pct_val = str(
        srv_bid_pct_raw
        if str(srv_bid_pct_raw or "").strip() not in {"", "0", "0.00"}
        else (action_value.get("bid_change_pct") or "")
    )
    raw_spend = str(action_value.get("spend") or "").strip()
    spend_val = (
        raw_spend
        if (raw_spend and raw_spend != "0")
        else str(snap_item.get("spend") or raw_spend or "0")
    )
    dec_id = _persist_decision(
        dec_store=dec_store,
        log_record={
            "timestamp": current.isoformat(),
            "card_id": card_id,
            "item_id": item_id,
            "store_id": store_id,
            "site": site,
            "action_category": _infer_action_category(action, item_id),
            "action": action,
            "operator": operator_name or "运营",
            "operator_role": eff_role,
            "search_term": search_term,
            "match_type": action_value.get("match_type") or snap_item.get("match_type", ""),
            "campaign_id": action_value.get("campaign_id") or snap_item.get("campaign_id", ""),
            "ad_group_id": action_value.get("ad_group_id") or snap_item.get("ad_group_id", ""),
            "target_id": action_value.get("target_id") or snap_item.get("target_id", ""),
            "asin": action_value.get("asin") or snap_item.get("asin", ""),
            "old_bid": old_bid_val,
            "new_bid": new_bid_val,
            "bid_change_pct": bid_pct_val,
            "spend_7d": spend_val,
            "currency": _resolve_site_currency(site, updated["card_kwargs"]),
            "dry_run": dry_run,
            "executed": False,
            "execution_status": exec_status,
            "reason_note": str(action_value.get("reason_note") or ""),
            "execution": exec_res,
        },
        now=current,
    )
    rebuilt_card = _rebuild_card_from_snapshot(
        updated["card_kwargs"], updated["item_states"], expanded_site=site
    )
    return ({"type": toast_type, "content": toast_msg}, rebuilt_card, dec_id, exec_status)


def process_card_action(
    *,
    action_value: dict[str, Any],
    operator_name: str,
    operator_open_id: str = "",
    store: DecisionStore | None = None,
    erp_client: LingxingAdsClient | None = None,
    dry_run: bool = True,
    now: datetime | None = None,
) -> tuple[dict[str, str], dict[str, Any] | None]:
    """处理飞书卡片按钮点击回调，返回 (toast_info, updated_card_payload)。"""
    dec_store = store or DecisionStore()
    toast, rebuilt, dec_id, _ = _process_card_action_internal(
        action_value=action_value,
        operator_name=operator_name,
        operator_open_id=operator_open_id,
        store=dec_store,
        dry_run=dry_run,
        now=now,
    )
    act = str(action_value.get("action") or "").strip()
    if not dry_run and act in _APPROVE_ACTIONS and dec_id is not None:
        settings = get_settings()
        cli = erp_client or LingxingAdsClient(
            base_url=settings.erp_base_url,
            app_id=settings.erp_app_id,
            app_secret=settings.erp_app_secret,
            mode="live",
        )
        orig = dec_store.db.get_decision(dec_id)
        if orig is not None:
            try:
                raw_nb = str(orig.get("new_bid") or "").strip()
                receipt = execute_approved_action(
                    client=cli,
                    action_category=str(orig.get("action_category") or "negative"),
                    campaign_id=str(orig.get("campaign_id") or ""),
                    search_term=str(orig.get("search_term") or ""),
                    match_type=str(orig.get("match_type") or "NEGATIVE_EXACT"),
                    ad_group_id=str(orig.get("ad_group_id") or ""),
                    target_id=str(orig.get("target_id") or ""),
                    new_bid=_to_decimal(raw_nb) if raw_nb else None,
                    reason=str(orig.get("reason_note") or "飞书卡片审批确认"),
                    site=str(orig.get("site") or "US"),
                    currency=str(orig.get("currency") or ""),
                    dry_run=False,
                )
                exec_ok = bool(receipt.get("executed"))
                dec_store.db.update_decision_execution(
                    dec_id,
                    executed=exec_ok,
                    execution_status="executed" if exec_ok else "pending_manual",
                    erp_receipt=receipt,
                )
            except Exception as exc:
                dec_store.db.update_decision_execution(
                    dec_id, executed=False, execution_status="failed", execution_error=str(exc)
                )
                toast = {"type": "error", "content": f"审批已记录但 ERP 写入失败：{exc}"}
    return toast, rebuilt


def record_web_decision(
    *,
    action: str,
    card_id: str,
    item_id: str,
    search_term: str,
    match_type: str = "NEGATIVE_EXACT",
    campaign_id: str = "",
    ad_group_id: str = "",
    target_id: str = "",
    asin: str = "",
    site: str = "US",
    store_id: str = "default",
    spend_7d: str = "0",
    currency: str = "USD",
    old_bid: str = "",
    new_bid: str = "",
    bid_change_pct: str = "",
    operator_name: str = "网页端运营",
    operator_role: str = "operator",
    reason_note: str = "",
    dry_run: bool = True,
    sync_feishu_card: bool = True,
    store: DecisionStore | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """处理网页端直接触发的确认/驳回/跳过动作，并与飞书卡片状态保持互通。"""
    if action not in _VALID_ACTIONS:
        raise ValueError(f"不支持的审批动作: {action}")
    dec_store = store or DecisionStore()
    current = now.astimezone(_SHANGHAI_TZ) if now is not None else datetime.now(_SHANGHAI_TZ)
    handled_at = current.strftime("%H:%M:%S")
    action_value: dict[str, Any] = {
        "action": action,
        "card_id": card_id,
        "item_id": item_id,
        "search_term": search_term,
        "match_type": match_type,
        "campaign_id": campaign_id,
        "ad_group_id": ad_group_id,
        "target_id": target_id,
        "asin": asin,
        "site": site,
        "store_id": store_id,
        "spend": spend_7d,
        "old_bid": old_bid,
        "new_bid": new_bid,
        "bid_change_pct": bid_change_pct,
        "reason_note": reason_note,
    }
    snap = dec_store.get_card_snapshot(card_id) if card_id else None
    if card_id and snap is not None:
        toast, rebuilt_card, dec_id, exec_status = _process_card_action_internal(
            action_value=action_value,
            operator_name=operator_name,
            operator_role=operator_role,
            enforce_circuit_breaker=False,
            store=dec_store,
            dry_run=dry_run,
            now=current,
        )
        feishu_synced = False
        msg_id = str(snap.get("feishu_message_id") or "").strip()
        if sync_feishu_card and msg_id and rebuilt_card is not None and dec_id is not None:
            try:
                settings = get_settings()
                bot = get_feishu_app_bot(settings.feishu_app_id, settings.feishu_app_secret)
                feishu_synced = bool(
                    bot.patch_card(msg_id, rebuilt_card, dry_run=False).get("patched")
                )
            except Exception:
                feishu_synced = False
        return {
            "decision_id": dec_id,
            "toast_type": toast["type"],
            "toast_content": toast["content"],
            "item_id": item_id,
            "action": action,
            "dry_run": dry_run,
            "handled_at": handled_at,
            "execution_status": exec_status,
            "feishu_synced": feishu_synced,
        }

    toast_type, toast_content, exec_status, exec_res = _action_feedback(
        action, search_term, dry_run, action_value=action_value
    )
    dec_id = _persist_decision(
        dec_store=dec_store,
        log_record={
            "timestamp": current.isoformat(),
            "card_id": card_id or "web_session",
            "item_id": item_id,
            "store_id": store_id or "default",
            "site": site.upper(),
            "action_category": _infer_action_category(action, item_id),
            "action": action,
            "operator": operator_name or "网页端运营",
            "operator_role": operator_role,
            "search_term": search_term,
            "match_type": match_type,
            "campaign_id": campaign_id,
            "ad_group_id": ad_group_id,
            "target_id": target_id,
            "asin": asin,
            "old_bid": old_bid,
            "new_bid": new_bid,
            "bid_change_pct": bid_change_pct,
            "spend_7d": spend_7d,
            "currency": currency,
            "dry_run": dry_run,
            "executed": False,
            "execution_status": exec_status,
            "reason_note": reason_note,
            "execution": exec_res,
        },
        now=current,
    )
    return {
        "decision_id": dec_id,
        "toast_type": toast_type,
        "toast_content": toast_content,
        "item_id": item_id,
        "action": action,
        "dry_run": dry_run,
        "handled_at": handled_at,
        "execution_status": exec_status,
        "feishu_synced": False,
    }


def _extract_rollback_campaigns(orig: dict[str, Any]) -> list[str]:
    """提取需要回滚的活动列表（支持多活动 N-gram 逗号分隔与 multi_campaign_receipts）。"""
    cmps: list[str] = []
    raw_receipt = orig.get("erp_receipt_json") or "{}"
    try:
        receipt = json.loads(raw_receipt) if isinstance(raw_receipt, str) else raw_receipt
    except Exception:
        receipt = {}
    if isinstance(receipt, dict) and isinstance(receipt.get("multi_campaign_receipts"), list):
        for item in receipt["multi_campaign_receipts"]:
            if isinstance(item, dict):
                raw_pl = item.get("payload")
                pl: dict[str, Any] = raw_pl if isinstance(raw_pl, dict) else {}
                cid = str(item.get("campaign_id") or pl.get("campaign_id") or "").strip()
                if cid and cid not in cmps:
                    cmps.append(cid)
    raw_cmp = str(orig.get("campaign_id") or "").strip()
    if not cmps and raw_cmp:
        for part in raw_cmp.split(","):
            if clean := part.strip():
                if clean not in cmps:
                    cmps.append(clean)
    return cmps or [""]


def _sync_rollback_side_effects(
    *,
    dec_store: DecisionStore,
    orig: dict[str, Any],
    now: datetime,
) -> None:
    """有效回滚后恢复卡片快照可重审状态，并在撤销驳回时同步清理对应白名单。"""
    card_id = str(orig.get("card_id") or "").strip()
    item_id = str(orig.get("item_id") or "").strip()
    if card_id and item_id and card_id != "web_session":
        updated = dec_store.db.remove_card_item_state(card_id, item_id)
        if updated and str(updated.get("feishu_message_id") or "").strip():
            try:
                settings = get_settings()
                bot = get_feishu_app_bot(settings.feishu_app_id, settings.feishu_app_secret)
                rebuilt = _rebuild_card_from_snapshot(
                    updated["card_kwargs"],
                    updated["item_states"],
                    expanded_site=str(orig.get("site") or "US"),
                )
                bot.patch_card(str(updated["feishu_message_id"]), rebuilt, dry_run=False)
            except Exception:
                pass
    if str(orig.get("action") or "") == "reject":
        dec_store.db.remove_active_whitelist_by_term(
            store_id=str(orig.get("store_id") or "default"),
            site=str(orig.get("site") or "US"),
            campaign_id=str(orig.get("campaign_id") or ""),
            search_term=str(orig.get("search_term") or ""),
            now=now,
        )


def rollback_decision(
    *,
    decision_id: int,
    operator_name: str = "网页端运营",
    dry_run: bool = True,
    store: DecisionStore | None = None,
    erp_client: LingxingAdsClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """一键撤销/回滚历史审批决策（严格区分模拟草稿与实盘记录，默认 dry_run=True）。"""
    dec_store = store or DecisionStore()
    orig = dec_store.db.get_decision(decision_id)
    if orig is None:
        raise ValueError(f"未找到审批记录 ID={decision_id}")
    if orig.get("rolled_back"):
        raise ValueError(f"审批记录 ID={decision_id} 已经回滚过，请勿重复操作")

    current = now.astimezone(_SHANGHAI_TZ) if now is not None else datetime.now(_SHANGHAI_TZ)
    term = str(orig.get("search_term") or "")
    is_live_executed = bool(orig.get("executed"))
    campaigns = _extract_rollback_campaigns(orig)

    # 实盘已执行记录在 dry_run=True 下仅做预览，严禁置 rolled_back=1 锁死原记录！
    if is_live_executed and dry_run:
        return {
            "rollback_id": None,
            "rollback_of_id": decision_id,
            "search_term": term,
            "dry_run": True,
            "preview_only": True,
            "rolled_back": False,
            "executed": False,
            "execution_status": "preview_only",
            "execution_error": "",
            "campaigns_preview": campaigns,
            "message": (
                f"撤销预览（DRY-RUN）：实盘记录「{term}」尚未撤销，"
                "确认实盘回滚请以 dry_run=False 执行。"
            ),
        }

    erp_res: dict[str, Any] | None = None
    rb_exec = False
    rb_status = "simulated" if dry_run else "rolled_back_local"
    rb_err = ""
    should_mark_rolled_back = True

    if is_live_executed and not dry_run:
        if erp_client is None:
            should_mark_rolled_back = False
            rb_status = "failed"
            rb_err = "实盘记录回滚必须提供有效 Live ERP 客户端"
        else:
            try:
                raw_old_bid = str(orig.get("old_bid") or "").strip()
                action_cat = str(orig.get("action_category") or "negative")
                if action_cat == "negative" and len(campaigns) > 1:
                    receipts = [
                        execute_rollback_action(
                            client=erp_client,
                            action_category=action_cat,
                            campaign_id=cid,
                            search_term=term,
                            match_type=str(orig.get("match_type") or "NEGATIVE_EXACT"),
                            ad_group_id=str(orig.get("ad_group_id") or ""),
                            target_id=str(orig.get("target_id") or ""),
                            old_bid=_to_decimal(raw_old_bid) if raw_old_bid else None,
                            reason=f"运营 {operator_name} 撤销审批 #{decision_id}",
                            site=str(orig.get("site") or "US"),
                            currency=str(orig.get("currency") or ""),
                            dry_run=False,
                        )
                        for cid in campaigns
                    ]
                    rb_exec = bool(receipts) and all(bool(r.get("executed")) for r in receipts)
                    erp_res = {"executed": rb_exec, "multi_campaign_receipts": receipts}
                else:
                    erp_res = execute_rollback_action(
                        client=erp_client,
                        action_category=action_cat,
                        campaign_id=campaigns[0],
                        search_term=term,
                        match_type=str(orig.get("match_type") or "NEGATIVE_EXACT"),
                        ad_group_id=str(orig.get("ad_group_id") or ""),
                        target_id=str(orig.get("target_id") or ""),
                        old_bid=_to_decimal(raw_old_bid) if raw_old_bid else None,
                        reason=f"运营 {operator_name} 撤销审批 #{decision_id}",
                        site=str(orig.get("site") or "US"),
                        currency=str(orig.get("currency") or ""),
                        dry_run=False,
                    )
                    rb_exec = bool(erp_res.get("executed"))
                if rb_exec:
                    rb_status = "executed"
                else:
                    should_mark_rolled_back = False
                    rb_status = "failed"
                    rb_err = str((erp_res or {}).get("message") or "ERP 撤销接口未返回成功执行回执")
            except Exception as exc:
                should_mark_rolled_back = False
                rb_status, rb_err = "failed", str(exc)

    if should_mark_rolled_back:
        dec_store.db.mark_decision_rolled_back(decision_id)
        _sync_rollback_side_effects(dec_store=dec_store, orig=orig, now=current)

    rb_record = {
        "timestamp": current.isoformat(),
        "card_id": orig.get("card_id", ""),
        "item_id": orig.get("item_id", ""),
        "store_id": orig.get("store_id", "default"),
        "site": orig.get("site", "US"),
        "action_category": orig.get("action_category", "negative"),
        "action": "rollback",
        "operator": operator_name,
        "operator_role": "manager",
        "search_term": term,
        "match_type": orig.get("match_type", ""),
        "campaign_id": orig.get("campaign_id", ""),
        "ad_group_id": orig.get("ad_group_id", ""),
        "target_id": orig.get("target_id", ""),
        "asin": orig.get("asin", ""),
        "spend_7d": "0",
        "currency": orig.get("currency", "USD"),
        "dry_run": dry_run,
        "executed": rb_exec,
        "execution_status": rb_status,
        "execution_error": rb_err,
        "rollback_of_id": decision_id,
        "reason_note": f"撤销原审批 #{decision_id}",
        "execution": erp_res or {},
    }
    rb_id = dec_store.db.insert_decision(rb_record)
    dec_store.append_jsonl(dec_store.decisions_log_path, {"id": rb_id, **rb_record})
    msg = (
        f"撤销失败（原记录保持未回滚状态，可重试）：{rb_err}"
        if not should_mark_rolled_back
        else (
            f"已生成撤销草稿（DRY-RUN）：恢复「{term}」"
            if dry_run
            else f"已执行撤销：恢复「{term}」"
        )
    )
    return {
        "rollback_id": rb_id,
        "rollback_of_id": decision_id,
        "search_term": term,
        "dry_run": dry_run,
        "preview_only": False,
        "rolled_back": should_mark_rolled_back,
        "executed": rb_exec,
        "execution_status": rb_status,
        "execution_error": rb_err,
        "message": msg,
    }
