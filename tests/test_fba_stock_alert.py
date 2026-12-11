import io
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from agents.fba_stock_alert.analysis import analyze
from agents.fba_stock_alert.cli import main
from agents.fba_stock_alert.reports import DailySales, Inventory
from shared.api_entry import app
from shared.feishu_push.webhook import send_webhook_card

REF = date(2026, 1, 31)


def test_coverage_boundaries_and_inbound_do_not_change_status() -> None:
    inventory = {
        "out": Inventory(0, 999),
        "high": Inventory(49, 999),
        "watch-low": Inventory(50, 0),
        "watch-high": Inventory(70, 0),
        "normal": Inventory(71, 0),
    }
    history = {
        REF - timedelta(i): DailySales(
            900 if i in {2, 9} else 2,
            0 if i == 2 else 4,
            i == 9,
        )
        for i in range(1, 31)
    }
    report = analyze(
        inventory,
        dict.fromkeys(inventory, history),
        site="US",
        store="test",
        timezone="America/Los_Angeles",
        reference_date=REF,
    )
    by_sku = {row.msku: row for row in report.rows}
    assert [by_sku[sku].status for sku in inventory] == [
        "stockout",
        "high",
        "watch",
        "watch",
        "normal",
    ]
    assert by_sku["high"].daily_sales == Decimal("2")
    assert by_sku["high"].cover == Decimal("24.50")
    assert by_sku["high"].cover_with_inbound == Decimal("524.00")
    assert (by_sku["high"].valid_days_7, by_sku["high"].valid_days_30) == (6, 28)


def test_missing_days_zero_sales_and_unmatched_skus() -> None:
    dates = [REF - timedelta(i) for i in range(1, 31)]
    no_sales = dict.fromkeys(dates, DailySales(0, 10, False))
    all_excluded_recent = {
        day: DailySales(2, 0 if index < 7 else 8, False) for index, day in enumerate(dates)
    }
    report = analyze(
        {
            "zero": Inventory(2, 0),
            "missing": Inventory(2, 0),
            "excluded": Inventory(2, 0),
            "out": Inventory(0, 5),
        },
        {
            "zero": no_sales,
            "missing": {dates[0]: no_sales[dates[0]]},
            "excluded": all_excluded_recent,
            "unmatched": no_sales,
            "old": {date(2020, 1, 1): DailySales(2, 9, False)},
        },
        site="JP",
        store="test",
        timezone="Asia/Tokyo",
        reference_date=REF,
    )
    by_sku = {row.msku: row for row in report.rows}
    assert by_sku["zero"].status == "no_sales"
    assert by_sku["missing"].missing_days == 29
    assert by_sku["excluded"].status == by_sku["unmatched"].status == "review"
    assert by_sku["out"].status == "stockout" and by_sku["out"].cover is None
    assert "old" not in by_sku


def _sales_csv() -> bytes:
    rows = ["msku,date,units_sold,ending_fulfillable,promotion"]
    rows.extend(f"EU-01,{REF - timedelta(i)},2,8,0" for i in range(1, 31))
    return "\n".join(rows).encode()


def test_workbench_and_offline_api() -> None:
    client = TestClient(app)
    assert 'href="/fba-stock-alert"' in client.get("/").text
    assert "飞书预警卡片预览" in client.get("/fba-stock-alert").text
    assert client.get("/api/v1/fba-stock-alert/demo?site=JP").json()["source"] == "mock"
    assert "ending_fulfillable" in client.get("/api/v1/fba-stock-alert/templates/sales").text
    data = {"site": "DE", "store": "shop-de", "reference_date": REF.isoformat()}
    workbook = Workbook()
    workbook.active.append(["msku", "FBA可售库存", "在途库存", "site", "store_id"])
    workbook.active.append(["EU-01", "48,00", "1.250", "DE", "shop-de"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    files = {"inventory": ("stock.xlsx", buffer.getvalue()), "sales": ("sales.csv", _sales_csv())}
    response = client.post("/api/v1/fba-stock-alert/analyze", data=data, files=files)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["source"] == "upload"
    row = result["report"]["rows"][0]
    assert result["report"]["timezone"] == "Europe/Berlin"
    assert row["status"] == "high" and row["cover"] == "24.00"
    assert row["inbound"] == 1250 and row["cover_with_inbound"] == "649.00"
    data["store"] = "wrong-store"
    assert client.post("/api/v1/fba-stock-alert/analyze", data=data, files=files).status_code == 422


def test_duplicate_and_fraction_rejected() -> None:
    client = TestClient(app)
    data = {"site": "DE", "store": "shop-de", "reference_date": REF.isoformat()}
    for body, message in [
        (b"msku;fulfillable;inbound\nEU-01;19,99;0", "非负整数"),
        (b"msku;fulfillable;inbound\nEU-01;19;0\nEU-01;21;0", "重复 MSKU"),
    ]:
        response = client.post(
            "/api/v1/fba-stock-alert/analyze",
            data=data,
            files={"inventory": ("i.csv", body), "sales": ("s.csv", _sales_csv())},
        )
        assert response.status_code == 422
        assert message in response.json()["detail"]


def test_cli_and_webhook_default_to_no_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    inventory = tmp_path / "stock.csv"
    inventory.write_bytes(b"msku,fulfillable,inbound\nEU-01,48,0")
    sales = tmp_path / "sales.csv"
    sales.write_bytes(_sales_csv())
    monkeypatch.setattr(
        "sys.argv",
        [
            "fba",
            "--inventory",
            str(inventory),
            "--sales",
            str(sales),
            "--site",
            "DE",
            "--store",
            "shop-de",
            "--reference-date",
            REF.isoformat(),
        ],
    )

    def no_network(*args, **kwargs):
        pytest.fail("Dry run made a network request")

    monkeypatch.setattr(httpx, "post", no_network)
    assert main() == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["counts"]["high"] == 1
    assert "DRY-RUN" in captured.err
    assert send_webhook_card({}, "")["dry_run"] is True
