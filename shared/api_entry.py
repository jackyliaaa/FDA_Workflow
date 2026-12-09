"""统一 FastAPI 工具服务入口：按需挂载各业务场景（agents/<scene_name>/tools_api.py）路由供 Dify 调用。"""

from fastapi import FastAPI

app = FastAPI(
    title="Cross-Border FDE Deterministic Tools API",
    description="跨境电商 AI FDE 确定性工具内核服务（提供合规拉数、脏表清洗、Decimal 计算与安全护栏）",
    version="0.1.0",
)


@app.get("/health", tags=["system"])
def health_check() -> dict[str, str]:
    """服务健康检查接口。"""
    return {"status": "ok", "service": "crossborder-fde-tools-api"}
