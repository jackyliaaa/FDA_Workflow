"""广告写操作二次安全熔断器与 ERP 真实执行器（默认 dry_run=True）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from shared.erp_clients.lingxing_client import LingxingAdsClient


@dataclass(frozen=True, slots=True)
class CircuitBreakerResult:
    allowed: bool
    requires_manager_approval: bool
    hard_blocked: bool = False
    blocked_reasons: list[str] = field(default_factory=list)


def evaluate_circuit_breaker(
    *,
    action_category: str,
    operator_role: str = "operator",
    spend_share_pct: Decimal = Decimal("0"),
    orders_7d: int = 0,
    bid_change_pct: Decimal = Decimal("0"),
    inventory_warning: str = "",
    max_spend_share_pct: Decimal = Decimal("25.00"),
    max_bid_down_pct: Decimal = Decimal("30.00"),
) -> CircuitBreakerResult:
    """执行前二次安全熔断检查，防止高危操作由普通权限直接写入线上广告。"""
    reasons: list[str] = []
    needs_mgr = False
    is_mgr = operator_role in {"manager", "admin"}

    if action_category == "negative":
        if orders_7d > 0:
            return CircuitBreakerResult(
                allowed=False,
                requires_manager_approval=False,
                hard_blocked=True,
                blocked_reasons=[f"该词近7天已出单 {orders_7d} 单，熔断禁止作为否词执行"],
            )
        if spend_share_pct > max_spend_share_pct and not is_mgr:
            needs_mgr = True
            reasons.append(
                f"单条否词花费占比达 {spend_share_pct}% "
                f"(>{max_spend_share_pct}%)，需广告组长二级审批"
            )
    elif action_category == "bid_down" and abs(bid_change_pct) > max_bid_down_pct and not is_mgr:
        needs_mgr = True
        reasons.append(
            f"单次调价幅度 {bid_change_pct}% 超过 ±{max_bid_down_pct}%，需广告组长二级审批"
        )
    elif action_category == "harvest" and inventory_warning and not is_mgr:
        needs_mgr = True
        reasons.append(f"{inventory_warning}，需广告组长强确认才可拓词放量")

    return CircuitBreakerResult(
        allowed=not reasons, requires_manager_approval=needs_mgr, blocked_reasons=reasons
    )


def execute_approved_action(
    *,
    client: LingxingAdsClient,
    action_category: str,
    campaign_id: str,
    search_term: str,
    match_type: str = "NEGATIVE_EXACT",
    ad_group_id: str = "",
    target_id: str = "",
    new_bid: Decimal | None = None,
    reason: str = "FDE 审批通过",
    site: str = "US",
    currency: str = "",
    store_id: str = "",
    dry_run: bool = True,
) -> dict[str, Any]:
    if action_category == "bid_down" and target_id and new_bid is not None:
        if isinstance(client, LingxingAdsClient):
            return client.adjust_target_bid(
                target_id=target_id,
                new_bid=new_bid,
                reason=reason,
                site=site,
                currency=currency,
                store_id=store_id or None,
                dry_run=dry_run,
            )
        return client.adjust_target_bid(
            target_id=target_id,
            new_bid=new_bid,
            reason=reason,
            dry_run=dry_run,
        )
    if action_category == "negative":
        if isinstance(client, LingxingAdsClient):
            return client.submit_negative_keyword(
                campaign_id=campaign_id,
                keyword_text=search_term,
                match_type=match_type,
                reason=reason,
                ad_group_id=ad_group_id or None,
                store_id=store_id or None,
                dry_run=dry_run,
            )
        return client.submit_negative_keyword(
            campaign_id=campaign_id,
            keyword_text=search_term,
            match_type=match_type,
            reason=reason,
            ad_group_id=ad_group_id or None,
            dry_run=dry_run,
        )
    return {
        "executed": False,
        "dry_run": dry_run,
        "action_category": action_category,
        "search_term": search_term,
        "message": "DRY-RUN 模拟执行成功：已记录待新建精准/定投拓词参数。"
        if dry_run
        else "已记录拓词执行请求（请配合 Bulk 草稿或 Ads Campaign API 建组）。",
    }


def execute_rollback_action(
    *,
    client: LingxingAdsClient,
    action_category: str,
    campaign_id: str,
    search_term: str,
    match_type: str = "NEGATIVE_EXACT",
    ad_group_id: str = "",
    target_id: str = "",
    old_bid: Decimal | None = None,
    reason: str = "运营撤销回滚",
    site: str = "US",
    currency: str = "",
    store_id: str = "",
    dry_run: bool = True,
) -> dict[str, Any]:
    if action_category == "bid_down" and target_id and old_bid is not None:
        if isinstance(client, LingxingAdsClient):
            return client.adjust_target_bid(
                target_id=target_id,
                new_bid=old_bid,
                reason=reason,
                site=site,
                currency=currency,
                store_id=store_id or None,
                dry_run=dry_run,
            )
        return client.adjust_target_bid(
            target_id=target_id,
            new_bid=old_bid,
            reason=reason,
            dry_run=dry_run,
        )
    if action_category == "negative":
        if isinstance(client, LingxingAdsClient):
            return client.rollback_negative_keyword(
                campaign_id=campaign_id,
                keyword_text=search_term,
                match_type=match_type,
                reason=reason,
                ad_group_id=ad_group_id or None,
                store_id=store_id or None,
                dry_run=dry_run,
            )
        return client.rollback_negative_keyword(
            campaign_id=campaign_id,
            keyword_text=search_term,
            match_type=match_type,
            reason=reason,
            dry_run=dry_run,
        )
    return {
        "executed": False,
        "dry_run": dry_run,
        "action_category": action_category,
        "search_term": search_term,
        "message": "已记录回滚状态（拓词新建组需在广告后台手动暂停）。",
    }
