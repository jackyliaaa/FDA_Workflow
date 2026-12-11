"""FBA 断货预警的离线上传、模板及 Mock 演示接口。"""

from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from agents.fba_stock_alert.analysis import AlertReport
from agents.fba_stock_alert.reports import (
    INVENTORY_REQUIRED,
    MAX_FILE_BYTES,
    SALES_REQUIRED,
)
from agents.fba_stock_alert.service import build_card, demo, from_reports

router = APIRouter(prefix="/api/v1/fba-stock-alert", tags=["fba-stock-alert"])
Site = Literal["US", "DE", "JP"]


class AlertResponse(BaseModel):
    source: Literal["upload", "mock"]
    report: AlertReport
    card: dict[str, Any]


@router.get("/demo")
def demo_report(site: Site = "US") -> AlertResponse:
    report = demo(site)
    return AlertResponse(source="mock", report=report, card=build_card(report))


@router.get("/templates/{kind}")
def report_template(kind: Literal["inventory", "sales"]) -> Response:
    columns = (
        (*INVENTORY_REQUIRED, "asin", "site", "store_id")
        if kind == "inventory"
        else (*SALES_REQUIRED, "site", "store_id")
    )
    # The scope columns are optional in imports; populated examples make the contract explicit.
    sample = (
        "EXAMPLE-01,48,24,B000000001,US,example"
        if kind == "inventory"
        else "EXAMPLE-01,2026-01-01,2,40,0,US,example"
    )
    return Response(
        ("\ufeff" + ",".join(columns) + "\r\n" + sample + "\r\n").encode(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="fba-{kind}-template.csv"'},
    )


@router.post("/analyze")
def analyze_upload(
    inventory: Annotated[UploadFile, File()],
    sales: Annotated[UploadFile, File()],
    site: Annotated[Site, Form()],
    store: Annotated[str, Form(min_length=1, max_length=100)],
    reference_date: Annotated[date | None, Form()] = None,
) -> AlertResponse:
    try:
        report = from_reports(
            (inventory.filename or "", inventory.file.read(MAX_FILE_BYTES + 1)),
            (sales.filename or "", sales.file.read(MAX_FILE_BYTES + 1)),
            site=site,
            store=store,
            reference_date=reference_date,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return AlertResponse(source="upload", report=report, card=build_card(report))
