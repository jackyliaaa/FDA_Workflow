"""统一 FastAPI 工具服务入口：挂载 PPC 搜索词巡检与 FBA 断货预警双 Agent 路由与企业级中文工作台。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Header
from fastapi.responses import FileResponse

from agents.ad_neg_keywords.tools_api import router as ad_neg_keywords_router
from agents.fba_stock_alert.forecast_api import router as forecast_router
from shared.config import get_settings
from shared.enterprise_auth import resolve_workspace_identity

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_HTML = WORKSPACE_ROOT / "agents" / "ad_neg_keywords" / "web" / "index.html"
FBA_FRONTEND_HTML = WORKSPACE_ROOT / "agents" / "fba_stock_alert" / "web" / "forecast.html"

app = FastAPI(
    title="Cross-Border FDE Deterministic Tools API",
    description="跨境电商 AI FDE 确定性工具内核服务（合规拉数、脏表清洗、Decimal 计算与护栏）",
    version="0.2.0",
)

app.include_router(ad_neg_keywords_router)
app.include_router(forecast_router)


@app.get("/", include_in_schema=False)
@app.get("/ppc", include_in_schema=False)
@app.get("/ad-neg-keywords", include_in_schema=False)
def enterprise_workbench() -> FileResponse:
    """返回全中文企业级 PPC 搜索词巡检前端工作台。"""
    return FileResponse(FRONTEND_HTML, media_type="text/html; charset=utf-8")


@app.get("/fba-stock-alert", include_in_schema=False)
def fba_workbench() -> FileResponse:
    return FileResponse(
        FBA_FRONTEND_HTML,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "private, no-store"},
    )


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
