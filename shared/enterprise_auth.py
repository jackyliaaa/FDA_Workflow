"""跨 5 个 Agent 复用的企业级服务端鉴权、RBAC 角色与多店铺访问隔离中间件。"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from agents.ad_neg_keywords.decision_store import DecisionStore
from agents.ad_neg_keywords.enterprise_service import (
    RequestIdentity,
    require_role,
    require_store_access,
    resolve_request_identity,
)
from shared.config import get_settings


def resolve_workspace_identity(
    *,
    x_session_token: str = "",
    x_operator_role: str | None = None,
    fallback_role: str = "manager",
    fallback_name: str = "网页端运营",
    store_id: str | None = None,
    require_mgr: bool = False,
) -> RequestIdentity:
    """统一解析飞书 SSO Session / 开发模式角色，并校验店铺访问权限与角色权限。"""
    effective_fallback = x_operator_role.strip().lower() if x_operator_role else fallback_role
    try:
        identity = resolve_request_identity(
            DecisionStore().db,
            session_token=x_session_token,
            fallback_role=effective_fallback,
            fallback_name=fallback_name,
            app_env=get_settings().app_env,
        )
        if store_id is not None:
            require_store_access(identity, store_id)
        if require_mgr:
            require_role(identity.role, {"manager", "admin"})
        return identity
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def filter_by_allowed_stores(
    items: list[dict[str, Any]],
    identity: RequestIdentity,
    *,
    store_key: str = "store_id",
) -> list[dict[str, Any]]:
    """按允许店铺范围隔离业务记录（'*' 表示全店可见）。"""
    if "*" in identity.allowed_stores:
        return items
    allowed = {s.strip() for s in identity.allowed_stores if s.strip()}
    return [
        it
        for it in items
        if not str(it.get(store_key) or "").strip()
        or str(it.get(store_key) or "").strip() in allowed
    ]
