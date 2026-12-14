from datetime import date, timedelta
from io import BytesIO

from fastapi.testclient import TestClient
from openpyxl import Workbook

from agents.fba_stock_alert import forecast_store
from agents.fba_stock_alert.workbook import FIELDS
from shared.api_entry import app

API = "/api/v1/fba-stock-alert/forecast"
DAY = date(2026, 1, 20)


def daily_book(day, available, eta=None):
    book = Workbook()
    del book["Sheet"]
    for name, fields in FIELDS.items():
        book.create_sheet(name).append(fields.split())
    for attr, value in {
        "marketplace": "Amazon.de",
        "timezone": "Europe/Berlin",
        "snapshot_date": day,
        "sales_window_start": day - timedelta(days=6),
        "sales_window_end": day,
    }.items():
        book["Metadata"].append([attr, value])
    book["FBA_Inventory"].append(["Amazon.de", "SKU", "示例", available])
    for i in range(7):
        book["Daily_Sales"].append(["Amazon.de", day - timedelta(days=i), "SKU", 0 if not i else 4])
    book["SKU_Settings"].append(["Amazon.de", "SKU", 7, 5, 12, 24])
    book["Inbound"].append([day, "Amazon.de", "batch", "SKU", 48, 8, 40, "在途", eta])
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def upload(client, payload, account="store-a", coverage=14):
    return client.post(
        API + "/workbook",
        files={"workbook": ("day.xlsx", payload)},
        data={"account": account, "coverage": coverage},
    )


def test_workbook_history_and_site_day_forecast(tmp_path, monkeypatch):
    monkeypatch.setattr(forecast_store, "DATABASE", tmp_path / "runs.db")
    client = TestClient(app)
    page = client.get("/fba-stock-alert")
    assert 'href="/"' in page.text and 'href="/ppc"' in page.text
    assert client.get("/fba-stock-alert/coverage").status_code == 404
    previous = upload(client, daily_book(DAY - timedelta(days=1), 0)).json()
    sample = daily_book(DAY, 0)
    latest = upload(client, sample).json()
    item = latest["items"][0]
    assert item["risk"] == "out" and item["excluded_days"] == [DAY.isoformat()]
    assert item["unknown_units"] == 40 and item["purchase"]["units"] is None
    assert upload(client, sample).json()["id"] == latest["id"]
    fixed = upload(client, daily_book(DAY, "2,00", DAY + timedelta(days=1))).json()
    row = fixed["items"][0]
    assert fixed["version"] == 2 and row["same_day_date"] == (DAY + timedelta(days=1)).isoformat()
    assert row["risk"] == "same_day" and row["purchase"]["units"] % 12 == 0
    assert row["purchase"]["units"] >= 24
    assert client.get(API + "/runs").json()[0]["id"] == fixed["id"]
    assert client.get(API + f"/runs/{previous['id']}").json()["items"][0]["available"] == 0
    assert upload(client, sample, "store-b").json()["items"][0]["excluded_days"] == []
    other = TestClient(app)
    other.get("/fba-stock-alert")
    # 团队共享：不同浏览器客户端可看到同一运行历史
    assert len(other.get(API + "/runs").json()) == 4
    assert other.get(API + f"/runs/{latest['id']}").status_code == 200
    assert upload(client, b"broken").status_code == 422
    assert upload(client, sample, coverage=0).status_code == 422
    assert upload(client, daily_book(DAY, "2,50")).status_code == 422
    assert len(client.get(API + "/runs").json()) == 4
