"""统一 FastAPI 工具服务入口：挂载各业务场景路由与企业级中文工作台页面。"""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from agents.ad_neg_keywords.tools_api import router as ad_neg_keywords_router
from agents.fba_stock_alert.tools_api import router as fba_stock_alert_router

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_HTML = WORKSPACE_ROOT / "agents" / "ad_neg_keywords" / "web" / "index.html"
FBA_FRONTEND_HTML = WORKSPACE_ROOT / "agents" / "fba_stock_alert" / "web" / "index.html"

app = FastAPI(
    title="Cross-Border FDE Deterministic Tools API",
    description="跨境电商 AI FDE 确定性工具内核服务（合规拉数、脏表清洗、Decimal 计算与护栏）",
    version="0.1.0",
)

app.include_router(ad_neg_keywords_router)
app.include_router(fba_stock_alert_router)


@app.get("/", include_in_schema=False)
def enterprise_workbench() -> FileResponse:
    """返回全中文企业级 PPC 搜索词巡检前端工作台。"""
    return FileResponse(FRONTEND_HTML, media_type="text/html; charset=utf-8")


@app.get("/fba-stock-alert", include_in_schema=False)
def fba_workbench() -> FileResponse:
    return FileResponse(FBA_FRONTEND_HTML, media_type="text/html; charset=utf-8")


@app.get("/health", tags=["system"])
def health_check() -> dict[str, str]:
    """服务健康检查接口。"""
    return {"status": "ok", "service": "crossborder-fde-tools-api"}
