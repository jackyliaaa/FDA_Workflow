"""FBA 逐日预测、ERP 实时同步、AI 问答、补货执行与飞书推送接口。"""

from __future__ import annotations

import csv
import io
import json
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import Response
from openpyxl import Workbook
from pydantic import BaseModel, Field

from agents.fba_stock_alert import forecast_store
from agents.fba_stock_alert.erp_sync import (
    DEFAULT_ERP_STORES,
    ErpSyncError,
    fetch_erp_fba_workbook,
)
from agents.fba_stock_alert.feishu_cards import get_feishu_channel_status, push_forecast_card
from agents.fba_stock_alert.projection import analyze
from agents.fba_stock_alert.qa_assistant import answer_fba_question
from agents.fba_stock_alert.workbook import FIELDS, MAX_UPLOAD, load_workbook
from shared.config import get_settings
from shared.domain_rules.marketplace import get_marketplace_config, site_today
from shared.enterprise_auth import resolve_workspace_identity
from shared.multi_agent_scheduler import run_fba_scheduled_job

router = APIRouter(prefix="/api/v1/fba-stock-alert/forecast", tags=["fba-stock-alert"])
Site = Literal["US", "DE", "JP"]


def browser_scope(fba_history: Annotated[UUID | None, Cookie()] = None) -> str:
    if fba_history is None:
        raise HTTPException(403, "请先打开 FBA 看板并允许本站 Cookie，再查看分析历史。")
    return sha256(fba_history.bytes).hexdigest()


def optional_browser_scope(fba_history: Annotated[UUID | None, Cookie()] = None) -> str:
    if fba_history is None:
        return "anonymous"
    return sha256(fba_history.bytes).hexdigest()


Owner = Annotated[str, Depends(browser_scope)]
OptionalOwner = Annotated[str, Depends(optional_browser_scope)]


class SyncErpRequest(BaseModel):
    site: Site = "US"
    store_id: str = Field(default="ST-AMZ-US-01", min_length=1, max_length=100)
    coverage: int = Field(default=14, ge=1, le=90)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    sku: str | None = Field(default=None, max_length=200)
    run_id: int | None = None
    run_data: dict[str, Any] | None = None
    use_llm: bool = True


class FeishuPushRequest(BaseModel):
    run_id: int | None = None
    run_data: dict[str, Any] | None = None
    transport: Literal["auto", "webhook", "app"] = "auto"
    dry_run: bool = True


class ActionCreateRequest(BaseModel):
    run_id: int | None = None
    sku: str = Field(min_length=1, max_length=120)
    sku_name: str = Field(default="", max_length=200)
    risk: str = Field(default="", max_length=40)
    action_type: Literal["confirm_po", "expedite_inbound", "verify_data", "hold"] = "confirm_po"
    recommended_units: int | None = Field(default=None, ge=0)
    operator: str = Field(default="运营", max_length=80)
    note: str = Field(default="", max_length=400)


class FbaSettingsPayload(BaseModel):
    default_coverage_days: int = Field(default=14, ge=1, le=90)
    spike_ratio_pct: int = Field(default=150, ge=110, le=500)
    default_transport: Literal["auto", "webhook", "app"] = "auto"
    schedule_enabled: bool = False
    schedule_time: str = Field(default="08:00", pattern=r"^\d{2}:\d{2}$")
    schedule_timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=80)
    schedule_live_push: bool = False


def _demo_run_payload() -> dict[str, Any]:
    cfg = get_marketplace_config("US")
    day = site_today(cfg.site) - timedelta(days=1)
    stock = {
        "DEMO-POUCH": ("旅行数码收纳袋", 0),
        "DEMO-CLIP": ("桌面磁吸理线夹", 3),
        "DEMO-HOOK": ("重型免打孔挂钩", 6),
        "DEMO-STAND": ("铝合金折叠支架", 42),
        "DEMO-WEBCAM": ("4K 自动对焦摄像头", 28),
        "DEMO-MAT": ("加厚防滑硅胶垫", 220),
    }
    sales: dict[tuple[str, Any], int] = {}
    for sku in stock:
        for i in range(7):
            d = day - timedelta(days=i)
            if sku == "DEMO-MAT":
                sales[sku, d] = 0
            elif sku == "DEMO-WEBCAM" and i in (2, 3):
                continue
            elif sku == "DEMO-CLIP" and i == 0:
                sales[sku, d] = 9
            else:
                sales[sku, d] = 4 if sku != "DEMO-STAND" else 3
    workbook = {
        "store": "Amazon.com",
        "timezone": cfg.timezone.key,
        "date": day,
        "start": day - timedelta(days=6),
        "inventory": stock,
        "sales": sales,
        "shipments": {
            ("DEMO-POUCH", "DEMO-IN-101"): {
                "eta": day + timedelta(days=4),
                "open_units": 80,
                "received_units": 20,
                "status": "SHIPPED",
            },
            ("DEMO-HOOK", "DEMO-IN-102"): {
                "eta": day + timedelta(days=2),
                "open_units": 48,
                "received_units": 0,
                "status": "IN_TRANSIT",
            },
            ("DEMO-WEBCAM", "DEMO-IN-103"): {
                "eta": None,
                "open_units": 30,
                "received_units": 0,
                "status": "WORKING",
            },
        },
        "settings": {
            sku: {"lead_days": 7, "safety_stock": 20, "carton_units": 12, "minimum_units": 24}
            for sku in stock
        },
        "meta_by_sku": {
            "DEMO-POUCH": {
                "asin": "B0DEMO0001",
                "supplier_name": "深圳精工箱包厂",
                "unit_cost_cny": "24.0",
            },
            "DEMO-CLIP": {
                "asin": "B0DEMO0002",
                "supplier_name": "东莞硅胶制品厂",
                "unit_cost_cny": "6.5",
            },
            "DEMO-HOOK": {
                "asin": "B0DEMO0003",
                "supplier_name": "宁波五金智造",
                "unit_cost_cny": "9.0",
            },
            "DEMO-STAND": {
                "asin": "B0DEMO0004",
                "supplier_name": "深圳铝合金加工厂",
                "unit_cost_cny": "38.0",
            },
            "DEMO-WEBCAM": {
                "asin": "B0DEMO0005",
                "supplier_name": "深圳光学电子厂",
                "unit_cost_cny": "85.0",
            },
            "DEMO-MAT": {
                "asin": "B0DEMO0006",
                "supplier_name": "东莞硅胶制品厂",
                "unit_cost_cny": "11.0",
            },
        },
    }
    result = analyze(workbook)
    return {**result, "source": "mock", "account": "演示店铺"}


def _resolve_run(owner: str, run_id: int | None, run_data: dict[str, Any] | None) -> dict[str, Any]:
    if run_id is not None and owner != "anonymous":
        found = forecast_store.get_run(owner, run_id)
        if found is not None:
            return found
    if run_data and isinstance(run_data.get("items"), list):
        return run_data
    return _demo_run_payload()


@router.get("/runs")
def history(owner: Owner):
    return forecast_store.list_runs(owner)


@router.get("/runs/as-of")
def run_as_of(
    owner: Owner,
    at: Annotated[str, Query(min_length=8, max_length=64)],
    account: str | None = None,
    store: str | None = None,
):
    found = forecast_store.as_of_run(owner, at, account=account, store=store)
    if found is None:
        raise HTTPException(404, "该时点之前没有匹配的已保存分析快照。")
    return found


@router.get("/runs/{run_id}")
def historical_run(owner: Owner, run_id: int):
    run = forecast_store.get_run(owner, run_id)
    if run is None:
        raise HTTPException(404, "找不到该分析记录。")
    return run


@router.post("/workbook")
def upload(
    owner: Owner,
    workbook: Annotated[UploadFile, File()],
    account: Annotated[str, Form(min_length=1, max_length=100)],
    coverage: Annotated[int, Form(ge=1, le=90)] = 14,
):
    if Path(workbook.filename or "").suffix.lower() != ".xlsx" or not account.strip():
        raise HTTPException(422, "请填写店铺 ID 并上传 .xlsx 工作簿。")
    try:
        data = load_workbook(workbook.file.read(MAX_UPLOAD + 1))
        return forecast_store.save_run(owner, account.strip(), data, coverage, source="workbook")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/template-workbook")
def download_template_workbook() -> Response:
    """动态生成可立即上传验证的 5 表 FBA 预测标准 Excel 模板。"""
    cfg = get_marketplace_config("US")
    snap = site_today(cfg.site) - timedelta(days=1)
    start = snap - timedelta(days=6)
    wb = Workbook()
    if wb.active is not None:
        wb.remove(wb.active)
    for sheet_name, cols in FIELDS.items():
        wb.create_sheet(sheet_name).append(cols.split())

    for field, val in (
        ("marketplace", "Amazon.com"),
        ("timezone", cfg.timezone.key),
        ("snapshot_date", snap.isoformat()),
        ("sales_window_start", start.isoformat()),
        ("sales_window_end", snap.isoformat()),
    ):
        wb["Metadata"].append([field, val])

    wb["FBA_Inventory"].append(["Amazon.com", "DEMO-POUCH", "旅行收纳袋", 12])
    wb["FBA_Inventory"].append(["Amazon.com", "DEMO-STAND", "折叠支架", 180])
    for offset in range(7):
        d = (start + timedelta(days=offset)).isoformat()
        wb["Daily_Sales"].append(["Amazon.com", d, "DEMO-POUCH", 5])
        wb["Daily_Sales"].append(["Amazon.com", d, "DEMO-STAND", 3])
    wb["Inbound"].append(
        [
            snap.isoformat(),
            "Amazon.com",
            "FBA-DEMO-101",
            "DEMO-POUCH",
            48,
            0,
            48,
            "SHIPPED",
            (snap + timedelta(days=3)).isoformat(),
        ]
    )
    wb["SKU_Settings"].append(["Amazon.com", "DEMO-POUCH", 10, 20, 12, 24])
    wb["SKU_Settings"].append(["Amazon.com", "DEMO-STAND", 10, 20, 12, 24])

    buf = io.BytesIO()
    wb.save(buf)
    return Response(
        buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="fba-5sheet-template.xlsx"'},
    )


@router.get("/erp-stores")
def list_erp_stores() -> dict[str, Any]:
    ws = get_settings()
    return {
        "provider": ws.erp_provider,
        "erp_base_url": ws.erp_base_url,
        "stores": DEFAULT_ERP_STORES,
    }


@router.post("/sync-erp")
def sync_erp(
    owner: Owner,
    body: SyncErpRequest,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    resolve_workspace_identity(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        store_id=body.store_id.strip(),
    )
    try:
        workbook, history = fetch_erp_fba_workbook(body.site, body.store_id)
    except ErpSyncError as exc:
        raise HTTPException(502, str(exc)) from exc
    return forecast_store.save_run(
        owner,
        body.store_id.strip(),
        workbook,
        body.coverage,
        history_override=history,
        source="erp",
    )


@router.get("/demo")
def demo_forecast():
    return _demo_run_payload()


@router.post("/ask")
def ask_inventory_question(owner: OptionalOwner, body: AskRequest):
    run = _resolve_run(owner, body.run_id, body.run_data)
    return answer_fba_question(run, body.question, body.sku, use_llm=body.use_llm)


@router.get("/feishu/status")
def feishu_status(owner: OptionalOwner):
    logs = forecast_store.list_push_logs(owner, limit=20) if owner != "anonymous" else []
    return {**get_feishu_channel_status(), "logs": logs}


@router.post("/feishu/push")
def feishu_push(owner: OptionalOwner, body: FeishuPushRequest):
    run = _resolve_run(owner, body.run_id, body.run_data)
    try:
        res = push_forecast_card(run, transport=body.transport, dry_run=body.dry_run)
    except Exception as exc:
        if owner != "anonymous":
            forecast_store.record_push(
                owner,
                run_id=body.run_id,
                store=str(run.get("store") or ""),
                snapshot=str(run.get("snapshot_date") or ""),
                transport=body.transport,
                dry_run=body.dry_run,
                status="failed",
                summary=str(exc),
            )
        raise HTTPException(422, str(exc)) from exc

    if owner != "anonymous":
        forecast_store.record_push(
            owner,
            run_id=body.run_id,
            store=str(run.get("store") or ""),
            snapshot=str(run.get("snapshot_date") or ""),
            transport=str(res.get("transport") or body.transport),
            dry_run=bool(res.get("dry_run", True)),
            status="preview" if res.get("dry_run") else "sent",
            summary=str(res.get("message") or ""),
        )
    return res


@router.get("/actions")
def list_replenishment_actions(owner: Owner):
    return {"items": forecast_store.list_actions(owner)}


@router.post("/actions")
def create_replenishment_action(owner: Owner, body: ActionCreateRequest):
    return forecast_store.create_action(
        owner,
        run_id=body.run_id,
        sku=body.sku,
        sku_name=body.sku_name,
        risk=body.risk,
        action_type=body.action_type,
        recommended_units=body.recommended_units,
        operator=body.operator,
        note=body.note,
    )


@router.post("/actions/{action_id}/revoke")
def revoke_replenishment_action(owner: Owner, action_id: int):
    updated = forecast_store.revoke_action(owner, action_id)
    if updated is None:
        raise HTTPException(404, "未找到对应的补货认领记录。")
    return updated


@router.get("/settings")
def read_fba_settings():
    return forecast_store.get_fba_settings()


@router.put("/settings")
def update_fba_settings(
    body: FbaSettingsPayload,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    resolve_workspace_identity(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        fallback_role="manager",
        require_mgr=True,
    )
    return forecast_store.save_fba_settings(body.model_dump())


@router.post("/schedule/run-now")
def trigger_fba_schedule_now(
    dry_run: bool = Query(default=True),
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    resolve_workspace_identity(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        fallback_role="manager",
        require_mgr=True,
    )
    return run_fba_scheduled_job(dry_run_override=dry_run, force=True)


def _csv_safe(val: Any) -> str:
    text = str(val if val is not None else "")
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r", "\n"):
        return "'" + text
    return text


@router.get("/export-po")
def export_purchase_order_csv(owner: Owner, run_id: int) -> Response:
    run = forecast_store.get_run(owner, run_id)
    if run is None:
        raise HTTPException(404, "找不到该分析记录。")
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "店铺",
            "站点",
            "快照日期",
            "SKU",
            "品名",
            "ASIN",
            "风险状态",
            "可售库存",
            "在途库存",
            "日均需求",
            "可售覆盖天数",
            "首次缺口日",
            "建议采购量",
            "最晚下单日",
            "建议可售日",
            "装箱规格",
            "起订量",
            "供应商",
            "建议动作",
        ]
    )
    for item in run.get("items") or []:
        purchase = item.get("purchase") or {}
        units = purchase.get("units") or 0
        if not units and item.get("risk") not in {"out", "shortage", "same_day", "review"}:
            continue
        writer.writerow(
            [
                _csv_safe(run.get("account") or run.get("store")),
                _csv_safe(run.get("store")),
                _csv_safe(run.get("snapshot_date")),
                _csv_safe(item.get("sku")),
                _csv_safe(item.get("name")),
                _csv_safe(item.get("asin")),
                _csv_safe(item.get("risk_label")),
                item.get("available", 0),
                item.get("inbound_total", 0),
                _csv_safe(item.get("daily_demand")),
                _csv_safe(item.get("days_of_cover")),
                _csv_safe(item.get("first_gap_date") or item.get("same_day_date")),
                _csv_safe(purchase.get("units")),
                _csv_safe(purchase.get("latest_order_date")),
                _csv_safe(purchase.get("available_date")),
                _csv_safe(purchase.get("carton_units") or item.get("carton_units")),
                _csv_safe(purchase.get("minimum_units") or item.get("minimum_units")),
                _csv_safe(item.get("supplier_name")),
                _csv_safe((item.get("guidance") or {}).get("action")),
            ]
        )
    content = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(
        content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": (
                f'attachment; filename="fba-po-draft-{run.get("snapshot_date")}.csv"'
            )
        },
    )


@router.post("/dify")
async def dify_thin_shell(request: Request) -> dict[str, Any]:
    """兼容 Dify x-www-form-urlencoded（ADR-004）与 JSON 调用，支持 precomputed_json 透传。"""
    ctype = (request.headers.get("content-type") or "").lower()
    data = await request.json() if "application/json" in ctype else dict(await request.form())
    pre_raw = str(data.get("precomputed_json") or "").strip()
    if pre_raw:
        try:
            pre_obj = json.loads(pre_raw)
            if isinstance(pre_obj, dict):
                return pre_obj
        except ValueError:
            pass

    site = str(data.get("marketplace") or data.get("site") or "US").strip().upper()
    if site not in {"US", "DE", "JP"}:
        site = "US"
    default_store = next(
        (s["store_id"] for s in DEFAULT_ERP_STORES if s["site"] == site), "ST-AMZ-US-01"
    )
    store_id = str(data.get("store_id") or default_store).strip() or default_store
    question = str(data.get("question") or "").strip()

    source = "erp"
    try:
        workbook, history = fetch_erp_fba_workbook(site, store_id)
        run = analyze(workbook, coverage=30, history=history)
    except ErpSyncError:
        source = "demo"
        run = _demo_run_payload()

    flagged = [
        {
            "sku": item.get("sku"),
            "name": item.get("name"),
            "risk": item.get("risk"),
            "risk_label": item.get("risk_label"),
            "available": item.get("available"),
            "inbound_total": item.get("inbound_total"),
            "daily_demand": item.get("daily_demand"),
            "days_of_cover": item.get("days_of_cover"),
            "first_gap_date": item.get("first_gap_date"),
            "purchase": item.get("purchase"),
        }
        for item in (run.get("items") or [])
        if item.get("risk") in {"out", "shortage", "same_day", "reorder"}
    ][:10]
    return {
        "site": site,
        "store_id": store_id,
        "source": source,
        "snapshot_date": run.get("snapshot_date"),
        "question": question,
        "summary": run.get("summary"),
        "flagged_skus": flagged,
    }
