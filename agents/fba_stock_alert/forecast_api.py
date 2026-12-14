"""FBA 逐日预测、ERP 实时同步、AI 问答、补货认领与飞书推送接口。"""

from __future__ import annotations

import io
import json
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import (
    APIRouter,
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
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field

from agents.fba_stock_alert import forecast_store
from agents.fba_stock_alert.demo_data import build_demo_workbook
from agents.fba_stock_alert.enterprise_engine import FX_TO_CNY
from agents.fba_stock_alert.erp_sync import (
    ErpSyncError,
    fetch_erp_fba_workbook,
)
from agents.fba_stock_alert.projection import analyze
from agents.fba_stock_alert.qa_assistant import answer_fba_question
from agents.fba_stock_alert.workbook import FIELDS, MAX_UPLOAD, load_workbook
from shared.config import get_settings
from shared.domain_rules.marketplace import get_marketplace_config, site_today
from shared.enterprise_auth import (
    RequestIdentity,
    filter_by_allowed_stores,
    resolve_workspace_identity,
)

router = APIRouter(prefix="/api/v1/fba-stock-alert/forecast", tags=["fba-stock-alert"])
Site = Literal["US", "UK", "DE", "FR", "IT", "ES", "JP", "CA", "AU"]

_STORE_SITE_HINTS = {
    "Amazon.com": "US",
    "Amazon.co.uk": "UK",
    "Amazon.de": "DE",
    "Amazon.fr": "FR",
    "Amazon.it": "IT",
    "Amazon.es": "ES",
    "Amazon.co.jp": "JP",
    "Amazon.ca": "CA",
    "Amazon.com.au": "AU",
}
_TZ_SITE_HINTS = {
    "America/Los_Angeles": "US",
    "Europe/London": "UK",
    "Europe/Berlin": "DE",
    "Europe/Paris": "FR",
    "Europe/Rome": "IT",
    "Europe/Madrid": "ES",
    "Asia/Tokyo": "JP",
    "America/Toronto": "CA",
    "Australia/Sydney": "AU",
}


def _identity(
    x_session_token: str = "",
    x_operator_role: str | None = None,
    *,
    store_id: str | None = None,
    require_mgr: bool = False,
) -> RequestIdentity:
    return resolve_workspace_identity(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        fallback_role="manager",
        store_id=store_id,
        require_mgr=require_mgr,
    )


def _check_store_perm(ident: RequestIdentity, store_id: str) -> None:
    clean = store_id.strip()
    if not clean or "*" in ident.allowed_stores:
        return
    allowed = {s.strip() for s in ident.allowed_stores if s.strip()}
    if clean not in allowed:
        raise HTTPException(403, f"当前账号无权访问店铺 `{clean}`")


def _infer_site_from_workbook(wb: dict[str, Any]) -> str:
    store = str(wb.get("store") or "").split("(", 1)[0].strip()
    if store in _STORE_SITE_HINTS:
        return _STORE_SITE_HINTS[store]
    tz = str(wb.get("timezone") or "").strip()
    return _TZ_SITE_HINTS.get(tz, "US")


class SyncErpRequest(BaseModel):
    site: Site = "US"
    store_id: str = Field(default="ST-AMZ-US-01", min_length=1, max_length=100)
    coverage: int = Field(default=21, ge=1, le=90)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    sku: str | None = Field(default=None, max_length=200)
    run_id: int | None = None
    run_data: dict[str, Any] | None = None
    use_llm: bool = True


class ActionCreateRequest(BaseModel):
    run_id: int | None = None
    store_id: str = Field(default="", max_length=100)
    sku: str = Field(min_length=1, max_length=120)
    sku_name: str = Field(default="", max_length=200)
    risk: str = Field(default="", max_length=40)
    action_type: Literal["confirm_po", "expedite_inbound", "verify_data", "hold"] = "confirm_po"
    recommended_units: int | None = Field(default=None, ge=0)
    estimated_po_cost_cny: str = Field(default="0.00", max_length=32)
    operator: str = Field(default="运营", max_length=80)
    note: str = Field(default="", max_length=400)


class FbaSettingsPayload(BaseModel):
    default_coverage_days: int = Field(default=21, ge=1, le=90)
    spike_ratio_pct: int = Field(default=150, ge=110, le=500)
    default_transport: Literal["auto", "webhook", "app"] = "auto"
    schedule_enabled: bool = True
    schedule_time: str = Field(default="08:30", pattern=r"^\d{1,2}:\d{2}$")
    schedule_timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=80)
    schedule_live_push: bool = False
    schedule_sites: list[Site] = Field(default=["US", "DE", "JP"])
    monthly_po_budget_cny: str = Field(default="450000.00")
    air_freight_min_roi_ratio: str = Field(default="1.50")
    low_inventory_fee_dos_threshold: int = Field(default=28, ge=7, le=90)
    capacity_utilization_warn_pct: str = Field(default="85.00")
    ipi_min_threshold: int = Field(default=450, ge=100, le=1000)
    alert_dedup_hours: int = Field(default=24, ge=1, le=168)
    fc_transfer_delay_days: int = Field(default=5, ge=0, le=30)
    lead_3pl_to_fba: int = Field(default=10, ge=1, le=180)
    lead_local_to_3pl: int = Field(default=25, ge=1, le=180)
    lead_factory_to_local: int = Field(default=15, ge=1, le=180)
    safety_days_fba: int = Field(default=7, ge=0, le=90)
    safety_days_3pl: int = Field(default=7, ge=0, le=90)
    safety_days_local: int = Field(default=5, ge=0, le=90)
    fx_rates: dict[str, str] = Field(
        default_factory=lambda: {k: str(v) for k, v in FX_TO_CNY.items()}
    )


class MonitoredStoreRequest(BaseModel):
    site: Site = "US"
    store_id: str = Field(min_length=1, max_length=100)
    store_name: str = Field(default="", max_length=120)
    enabled: bool = True
    feishu_chat_id: str = Field(default="", max_length=120)
    feishu_webhook_env_key: str = Field(default="", max_length=64)
    owner_name: str = Field(default="", max_length=80)


class PromoPlanRequest(BaseModel):
    site: Site = "US"
    store_id: str = Field(default="ST-AMZ-US-01", min_length=1, max_length=100)
    sku: str = Field(min_length=1, max_length=120)
    event_name: str = Field(min_length=1, max_length=120)
    start_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    end_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    extra_daily_units: int = Field(default=0, ge=0, le=100000)
    uplift_pct: str = Field(default="0", max_length=16)
    note: str = Field(default="", max_length=300)


class WhitelistRequest(BaseModel):
    site: Site = "US"
    store_id: str = Field(default="ST-AMZ-US-01", min_length=1, max_length=100)
    sku: str = Field(min_length=1, max_length=120)
    reason: str = Field(default="清仓淘汰不补货", max_length=300)
    expires_at: str = Field(default="", max_length=32)
    operator: str = Field(default="运营", max_length=80)


def _demo_run_payload() -> dict[str, Any]:
    workbook, history = build_demo_workbook("US", "ST-AMZ-US-01")
    policy = forecast_store.get_fba_settings()
    result = analyze(
        workbook,
        history,
        int(policy.get("default_coverage_days") or 21),
        policy=policy,
        promo_plans=forecast_store.list_promo_plans(site="US", store_id="ST-AMZ-US-01"),
        ignored_skus=forecast_store.get_active_whitelist_skus(site="US", store_id="ST-AMZ-US-01"),
    )
    return {**result, "source": "mock", "account": "演示店铺"}


def _resolve_run(
    ident: RequestIdentity, run_id: int | None, run_data: dict[str, Any] | None
) -> dict[str, Any]:
    if run_id is not None:
        found = forecast_store.get_run(run_id)
        if found is not None:
            _check_store_perm(ident, str(found.get("account") or ""))
            return found
    if run_data and isinstance(run_data.get("items"), list):
        return run_data
    return _demo_run_payload()


@router.get("/runs")
def history(
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    ident = _identity(x_session_token, x_operator_role)
    return filter_by_allowed_stores(forecast_store.list_runs(), ident, store_key="account")


@router.get("/runs/{run_id}")
def historical_run(
    run_id: int,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    ident = _identity(x_session_token, x_operator_role)
    run = forecast_store.get_run(run_id)
    if run is None:
        raise HTTPException(404, "找不到该分析记录。")
    _check_store_perm(ident, str(run.get("account") or ""))
    return run


@router.post("/workbook")
def upload(
    workbook: Annotated[UploadFile, File()],
    account: Annotated[str, Form(min_length=1, max_length=100)],
    coverage: Annotated[int, Form(ge=1, le=90)] = 21,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    clean_account = account.strip()
    if Path(workbook.filename or "").suffix.lower() != ".xlsx" or not clean_account:
        raise HTTPException(422, "请填写店铺 ID 并上传 .xlsx 工作簿。")
    ident = _identity(x_session_token, x_operator_role, store_id=clean_account)
    try:
        data = load_workbook(workbook.file.read(MAX_UPLOAD + 1))
        inferred_site = _infer_site_from_workbook(data)
        return forecast_store.save_run(
            ident.user_name,
            clean_account,
            data,
            coverage,
            source="workbook",
            policy=forecast_store.get_fba_settings(),
            promo_plans=forecast_store.list_promo_plans(site=inferred_site, store_id=clean_account),
            ignored_skus=forecast_store.get_active_whitelist_skus(
                site=inferred_site, store_id=clean_account
            ),
        )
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
def list_erp_stores(
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
) -> dict[str, Any]:
    ws = get_settings()
    ident = _identity(x_session_token, x_operator_role)
    stores = filter_by_allowed_stores(
        forecast_store.list_monitored_stores(enabled_only=True),
        ident,
        store_key="store_id",
    )
    return {
        "provider": ws.erp_provider,
        "erp_base_url": ws.erp_base_url,
        "stores": stores,
    }


@router.post("/sync-erp")
def sync_erp(
    body: SyncErpRequest,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    ident = _identity(x_session_token, x_operator_role, store_id=body.store_id.strip())
    try:
        workbook, history = fetch_erp_fba_workbook(body.site, body.store_id)
    except ErpSyncError as exc:
        raise HTTPException(502, str(exc)) from exc
    return forecast_store.save_run(
        ident.user_name,
        body.store_id.strip(),
        workbook,
        body.coverage,
        history_override=history,
        source="erp",
        policy=forecast_store.get_fba_settings(),
        promo_plans=forecast_store.list_promo_plans(site=body.site, store_id=body.store_id.strip()),
        ignored_skus=forecast_store.get_active_whitelist_skus(
            site=body.site, store_id=body.store_id.strip()
        ),
    )


@router.get("/demo")
def demo_forecast():
    return _demo_run_payload()


@router.post("/ask")
def ask_inventory_question(
    body: AskRequest,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    ident = _identity(x_session_token, x_operator_role)
    run = _resolve_run(ident, body.run_id, body.run_data)
    return answer_fba_question(run, body.question, body.sku, use_llm=body.use_llm)


@router.get("/actions")
def list_replenishment_actions(
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    ident = _identity(x_session_token, x_operator_role)
    items = filter_by_allowed_stores(forecast_store.list_actions(), ident, store_key="store_id")
    return {"items": items}


@router.post("/actions")
def create_replenishment_action(
    body: ActionCreateRequest,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    resolved_store = body.store_id.strip()
    if not resolved_store and body.run_id is not None:
        run = forecast_store.get_run(body.run_id)
        if run is not None:
            resolved_store = str(run.get("account") or "").strip()
    ident = _identity(
        x_session_token,
        x_operator_role,
        store_id=resolved_store or None,
    )
    return forecast_store.create_action(
        ident.user_name,
        run_id=body.run_id,
        sku=body.sku,
        sku_name=body.sku_name,
        risk=body.risk,
        action_type=body.action_type,
        recommended_units=body.recommended_units,
        operator=body.operator or ident.user_name,
        note=body.note,
        store_id=resolved_store,
        estimated_po_cost_cny=body.estimated_po_cost_cny,
    )


@router.post("/actions/{action_id}/revoke")
def revoke_replenishment_action(
    action_id: int,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    ident = _identity(x_session_token, x_operator_role)
    existing = forecast_store.get_action_by_id(action_id)
    if existing is None:
        raise HTTPException(404, "未找到对应的补货认领记录。")
    _check_store_perm(ident, str(existing.get("store_id") or ""))
    updated = forecast_store.revoke_action(action_id)
    assert updated is not None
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
    try:
        return forecast_store.save_fba_settings(body.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/settings/reset-defaults")
def reset_fba_settings_defaults(
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    resolve_workspace_identity(
        x_session_token=x_session_token,
        x_operator_role=x_operator_role,
        fallback_role="manager",
        require_mgr=True,
    )
    return forecast_store.reset_fba_settings_defaults()


@router.get("/promo-plans")
def get_promo_plans(
    site: Site | None = None,
    store_id: str | None = None,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    ident = _identity(x_session_token, x_operator_role, store_id=store_id)
    items = filter_by_allowed_stores(
        forecast_store.list_promo_plans(site=site, store_id=store_id), ident, store_key="store_id"
    )
    return {"items": items}


@router.post("/promo-plans")
def create_promo_plan(
    body: PromoPlanRequest,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    _identity(x_session_token, x_operator_role, store_id=body.store_id.strip())
    return forecast_store.create_promo_plan(**body.model_dump())


@router.delete("/promo-plans/{plan_id}")
def delete_promo_plan(
    plan_id: int,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    _identity(x_session_token, x_operator_role)
    if not forecast_store.delete_promo_plan(plan_id):
        raise HTTPException(404, "未找到对应的促销计划。")
    return {"deleted": True, "id": plan_id}


@router.get("/whitelist")
def get_whitelist(
    site: Site | None = None,
    store_id: str | None = None,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    ident = _identity(x_session_token, x_operator_role, store_id=store_id)
    items = filter_by_allowed_stores(
        forecast_store.list_whitelist(site=site, store_id=store_id), ident, store_key="store_id"
    )
    return {"items": items}


@router.post("/whitelist")
def add_whitelist(
    body: WhitelistRequest,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    _identity(x_session_token, x_operator_role, store_id=body.store_id.strip())
    return forecast_store.add_whitelist_item(**body.model_dump())


@router.delete("/whitelist/{item_id}")
def delete_whitelist(
    item_id: int,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    _identity(x_session_token, x_operator_role)
    if not forecast_store.delete_whitelist_item(item_id):
        raise HTTPException(404, "未找到对应的白名单记录。")
    return {"deleted": True, "id": item_id}


@router.get("/budget-summary")
def monthly_budget_summary(
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    ident = _identity(x_session_token, x_operator_role)
    return forecast_store.get_monthly_budget_summary(
        month=month, allowed_stores=ident.allowed_stores
    )


@router.get("/monitored-stores")
def get_monitored_stores(
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    ident = _identity(x_session_token, x_operator_role)
    items = filter_by_allowed_stores(
        forecast_store.list_monitored_stores(enabled_only=False), ident, store_key="store_id"
    )
    return {"items": items}


@router.post("/monitored-stores")
def save_monitored_store(
    body: MonitoredStoreRequest,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    _identity(
        x_session_token,
        x_operator_role,
        store_id=body.store_id.strip(),
        require_mgr=True,
    )
    try:
        return forecast_store.upsert_monitored_store(**body.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.delete("/monitored-stores/{store_record_id}")
def remove_monitored_store(
    store_record_id: int,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
):
    _identity(x_session_token, x_operator_role, require_mgr=True)
    if not forecast_store.delete_monitored_store(store_record_id):
        raise HTTPException(404, "未找到对应的监控店铺记录。")
    return {"deleted": True, "id": store_record_id}


def _csv_safe(val: Any) -> str:
    text = str(val if val is not None else "")
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r", "\n"):
        return "'" + text
    return text


def _excel_display_width(value: Any) -> int:
    """估算单元格内容在 Excel 中的显示宽度（中文/全角按 2 计）。"""
    text = str(value if value is not None else "")
    if not text:
        return 0
    return max(sum(1 if ord(ch) < 128 else 2 for ch in line) for line in text.splitlines())


@router.get("/export-po")
def export_purchase_order_csv(
    run_id: int,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
) -> Response:
    ident = _identity(x_session_token, x_operator_role)
    run = forecast_store.get_run(run_id)
    if run is None:
        raise HTTPException(404, "找不到该分析记录。")
    _check_store_perm(ident, str(run.get("account") or ""))
    confirmed_skus = forecast_store.get_active_confirmed_skus(
        store_id=str(run.get("account") or "")
    )
    headers = [
        "店铺",
        "站点",
        "快照日期",
        "SKU",
        "品名",
        "ASIN",
        "风险状态",
        "确认状态",
        "可售库存",
        "在途库存",
        "日均需求",
        "可售覆盖天数",
        "首次缺口日",
        "建议采购量",
        "最晚补货日",
        "建议可售日",
        "装箱规格",
        "起订量",
        "供应商",
        "建议动作",
        "FBA最晚补货日",
        "3PL最晚补货日",
        "国内仓最晚下单日",
        "分仓补货计划",
    ]
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "采购建议"
    ws.append(headers)

    thin = Side(border_style="thin", color="D0D5DD")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill(fill_type="solid", fgColor="EEF4FF")
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="1F2329")
    body_font = Font(name="Microsoft YaHei", size=10, color="1F2329")
    confirmed_fill = PatternFill(fill_type="solid", fgColor="ECFDF3")
    confirmed_font = Font(name="Microsoft YaHei", size=10, bold=True, color="008A20")
    unconfirmed_font = Font(name="Microsoft YaHei", size=10, color="646A73")
    header_align = Alignment(horizontal="left", vertical="center", wrap_text=False)
    body_align = Alignment(horizontal="left", vertical="center", wrap_text=True)

    ws.row_dimensions[1].height = 26
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
        cell.border = border

    max_widths = [_excel_display_width(h) for h in headers]

    for item in run.get("items") or []:
        purchase = item.get("purchase") or {}
        wh_plan = item.get("warehouse_plan") or {}
        active_stages = wh_plan.get("active_stages") or []
        units = purchase.get("units") or 0
        if (
            not units
            and not active_stages
            and item.get("risk") not in {"out", "shortage", "same_day", "review"}
        ):
            continue
        stages = wh_plan.get("stages") or {}
        fba_date = (stages.get("fba") or {}).get("latest_restock_date") or ""
        tpl_date = (stages.get("overseas_3pl") or {}).get("latest_restock_date") or ""
        loc_date = (stages.get("local") or {}).get("latest_restock_date") or ""
        wh_summary = "; ".join(
            f"{st.get('label')}: {st.get('recommended_units')}件"
            f"(最晚 {st.get('latest_restock_date')})"
            for st in active_stages
        )
        confirm_status = (
            "已确认补货"
            if str(item.get("sku") or "").strip() in confirmed_skus
            else "未确认"
        )
        row_values: list[Any] = [
            _csv_safe(run.get("account") or run.get("store")),
            _csv_safe(run.get("store")),
            _csv_safe(run.get("snapshot_date")),
            _csv_safe(item.get("sku")),
            _csv_safe(item.get("name")),
            _csv_safe(item.get("asin")),
            _csv_safe(item.get("risk_label")),
            confirm_status,
            item.get("available", 0),
            item.get("inbound_total", 0),
            _csv_safe(item.get("daily_demand")),
            _csv_safe(item.get("days_of_cover")),
            _csv_safe(item.get("first_gap_date") or item.get("same_day_date")),
            purchase.get("units") if purchase.get("units") not in (None, "") else "",
            _csv_safe(purchase.get("latest_order_date")),
            _csv_safe(purchase.get("available_date")),
            _csv_safe(purchase.get("carton_units") or item.get("carton_units")),
            _csv_safe(purchase.get("minimum_units") or item.get("minimum_units")),
            _csv_safe(item.get("supplier_name")),
            _csv_safe((item.get("guidance") or {}).get("action")),
            _csv_safe(fba_date),
            _csv_safe(tpl_date),
            _csv_safe(loc_date),
            _csv_safe(wh_summary),
        ]
        ws.append(row_values)
        r_idx = ws.max_row
        has_wide_text = False
        for c_idx, val in enumerate(row_values, 1):
            w = _excel_display_width(val)
            if w > max_widths[c_idx - 1]:
                max_widths[c_idx - 1] = w
            if w > 42:
                has_wide_text = True
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.border = border
            cell.alignment = body_align
            if c_idx == 8:
                if confirm_status == "已确认补货":
                    cell.fill = confirmed_fill
                    cell.font = confirmed_font
                else:
                    cell.font = unconfirmed_font
            else:
                cell.font = body_font
        ws.row_dimensions[r_idx].height = 34 if has_wide_text else 22

    for c_idx, max_w in enumerate(max_widths, 1):
        ws.column_dimensions[get_column_letter(c_idx)].width = min(46, max(12, max_w + 4))

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, ws.max_row)}"

    buf = io.BytesIO()
    wb.save(buf)
    return Response(
        buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": (
                f'attachment; filename="fba-po-draft-{run.get("snapshot_date")}.xlsx"'
            )
        },
    )


def _build_dify_summary(run: dict[str, Any]) -> str:
    rc = run.get("risk_counts") or {}
    fin = run.get("financial_summary") or {}
    return (
        f"站点 {run.get('store') or ''}（快照 {run.get('snapshot_date')}）："
        f"已耗尽 {rc.get('out', 0)} 个、预计缺货 {rc.get('shortage', 0)} 个、"
        f"同日到货风险 {rc.get('same_day', 0)} 个、计划补货 {rc.get('reorder', 0)} 个；"
        f"建议采购总件数 {run.get('total_recommended_units', 0)} 件"
        f"（预计采购额 ¥{fin.get('total_po_amount_cny', '0.00')}）。"
    )


@router.post("/dify")
async def dify_thin_shell(
    request: Request,
    x_session_token: str = Header(default=""),
    x_operator_role: str | None = Header(default=None),
) -> dict[str, Any]:
    """兼容 Dify x-www-form-urlencoded（ADR-004）与 JSON 调用，支持 precomputed_json 透传。"""
    ctype = (request.headers.get("content-type") or "").lower()
    data = await request.json() if "application/json" in ctype else dict(await request.form())

    site = str(data.get("marketplace") or data.get("site") or "US").strip().upper()
    valid_sites = {"US", "UK", "DE", "FR", "IT", "ES", "JP", "CA", "AU"}
    if site not in valid_sites:
        site = "US"
    monitored = forecast_store.list_monitored_stores(enabled_only=True)
    default_store = next(
        (str(s["store_id"]) for s in monitored if str(s.get("site")) == site),
        f"ST-AMZ-{site}-01",
    )
    store_id = str(data.get("store_id") or default_store).strip() or default_store
    if get_settings().app_env.strip().lower() == "production":
        _identity(x_session_token, x_operator_role, store_id=store_id)

    pre_raw = str(data.get("precomputed_json") or "").strip()
    if pre_raw:
        try:
            pre_obj = json.loads(pre_raw)
            if isinstance(pre_obj, dict):
                return pre_obj
        except ValueError:
            pass

    question = str(data.get("question") or "").strip()
    policy = forecast_store.get_fba_settings()
    cov_days = max(1, min(90, int(policy.get("default_coverage_days") or 21)))

    source = "erp"
    try:
        workbook, history = fetch_erp_fba_workbook(site, store_id)
        run = analyze(
            workbook,
            history,
            coverage=cov_days,
            policy=policy,
            promo_plans=forecast_store.list_promo_plans(site=site, store_id=store_id),
            ignored_skus=forecast_store.get_active_whitelist_skus(site=site, store_id=store_id),
        )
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
        "summary": _build_dify_summary(run),
        "flagged_skus": flagged,
    }
