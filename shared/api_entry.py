"""统一 FastAPI 工具服务入口：挂载 PPC 搜索词巡检与 FBA 断货预警双 Agent 路由与企业级中文工作台。"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, Request
from fastapi.responses import FileResponse

from agents.ad_neg_keywords.decision_store import DecisionStore
from agents.ad_neg_keywords.tools_api import router as ad_neg_keywords_router
from agents.fba_stock_alert import forecast_store
from agents.fba_stock_alert.forecast_api import router as forecast_router
from agents.fba_stock_alert.tools_api import router as fba_stock_alert_router
from shared.config import get_settings
from shared.dify_sync.client import is_valid_dify_key
from shared.enterprise_auth import resolve_workspace_identity

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_HTML = WORKSPACE_ROOT / "agents" / "ad_neg_keywords" / "web" / "index.html"
FBA_FRONTEND_HTML = WORKSPACE_ROOT / "agents" / "fba_stock_alert" / "web" / "index.html"

app = FastAPI(
    title="Cross-Border FDE Deterministic Tools API",
    description="跨境电商 AI FDE 确定性工具内核服务（合规拉数、脏表清洗、Decimal 计算与护栏）",
    version="0.2.0",
)

app.include_router(ad_neg_keywords_router)
app.include_router(fba_stock_alert_router)
app.include_router(forecast_router)


@app.get("/", include_in_schema=False)
@app.get("/ppc", include_in_schema=False)
@app.get("/ad-neg-keywords", include_in_schema=False)
def enterprise_workbench() -> FileResponse:
    """返回全中文企业级 PPC 搜索词巡检前端工作台。"""
    return FileResponse(FRONTEND_HTML, media_type="text/html; charset=utf-8")


@app.get("/fba-stock-alert", include_in_schema=False)
def fba_workbench(request: Request) -> FileResponse:
    response = FileResponse(
        FBA_FRONTEND_HTML.with_name("forecast.html"),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "private, no-store"},
    )
    try:
        UUID(request.cookies.get("fba_history", ""))
    except ValueError:
        response.set_cookie(
            "fba_history",
            str(uuid4()),
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
    return response


@app.get("/fba-stock-alert/coverage", include_in_schema=False)
def fba_coverage_workbench() -> FileResponse:
    return FileResponse(FBA_FRONTEND_HTML, media_type="text/html; charset=utf-8")


@app.get("/health", tags=["system"])
def health_check() -> dict[str, str]:
    """服务健康检查接口。"""
    return {"status": "ok", "service": "crossborder-fde-tools-api"}


@app.get("/api/v1/workspace/auth-context", tags=["system"])
def workspace_auth_context(
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
) -> dict[str, object]:
    """返回当前工作台统一企业身份、RBAC 角色与授权店铺范围。"""
    ws = get_settings()
    try:
        identity = resolve_workspace_identity(
            x_session_token=x_session_token,
            x_operator_role=x_operator_role,
            fallback_role="manager",
        )
        return {
            "authenticated": identity.authenticated,
            "name": identity.user_name,
            "operator_name": identity.user_name,
            "role": identity.role,
            "allowed_stores": identity.allowed_stores,
            "app_env": ws.app_env,
        }
    except Exception:
        return {
            "authenticated": False,
            "name": "未登录",
            "role": "guest",
            "allowed_stores": [],
            "app_env": ws.app_env,
        }


@app.get("/api/v1/workspace/toolbox-summary", tags=["system"])
def workspace_toolbox_summary(
    request: Request,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
) -> dict[str, Any]:
    """返回跨境AI工具箱双 Agent 只读实时指标与工作台状态摘要。"""
    ws = get_settings()
    ident_payload: dict[str, Any] = {
        "authenticated": False,
        "name": "未登录",
        "role": "guest",
        "allowed_stores": [],
    }
    try:
        identity = resolve_workspace_identity(
            x_session_token=x_session_token,
            x_operator_role=x_operator_role,
            fallback_role="manager",
        )
        ident_payload = {
            "authenticated": identity.authenticated,
            "name": identity.user_name,
            "role": identity.role,
            "allowed_stores": identity.allowed_stores,
        }
    except Exception:
        pass

    ppc_decisions = 0
    try:
        ppc_decisions = len(DecisionStore().list_recent_decisions(limit=100))
    except Exception:
        ppc_decisions = 0

    fba_actions = 0
    try:
        fba_cookie = request.cookies.get("fba_history", "")
        if fba_cookie:
            owner_hash = sha256(fba_cookie.encode("utf-8")).hexdigest()
            fba_actions = len(forecast_store.list_actions(owner_hash, limit=100))
    except Exception:
        fba_actions = 0

    agents_list = [
        {
            "id": "ppc",
            "name": "亚马逊 PPC 搜索词巡检",
            "href": "/ppc",
            "category": "广告增长",
            "metric_label": "近期审批记录",
            "metric_count": ppc_decisions,
            "dify_connected": is_valid_dify_key(ws.dify_app_api_key),
        },
        {
            "id": "fba",
            "name": "FBA 断货预警与智能补货",
            "href": "/fba-stock-alert",
            "category": "供应链库存",
            "metric_label": "采购补货动作",
            "metric_count": fba_actions,
            "dify_connected": is_valid_dify_key(ws.dify_fba_app_api_key),
        },
    ]

    return {
        "toolbox_name": "跨境AI工具箱",
        "agent_count": 2,
        "dify_connected_count": sum(1 for a in agents_list if a["dify_connected"]),
        "default_dry_run": ws.default_dry_run,
        "erp_provider": ws.erp_provider,
        "feishu_configured": bool(ws.feishu_app_id and ws.feishu_app_secret),
        "identity": ident_payload,
        "agents": agents_list,
    }
