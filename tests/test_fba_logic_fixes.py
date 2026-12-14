"""FBA 断货预警核心算法修复（P0）与企业级协同升级（P1）回归测试。"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from agents.ad_neg_keywords.decision_store import DecisionStore
from agents.fba_stock_alert import forecast_store
from agents.fba_stock_alert.enterprise_engine import (
    build_air_sea_split,
    build_sourcing_plan,
    get_effective_policy,
)
from agents.fba_stock_alert.erp_sync import ErpSyncError, fetch_erp_fba_workbook
from agents.fba_stock_alert.projection import analyze
from agents.fba_stock_alert.workbook import FIELDS, load_workbook
from shared.api_entry import app
from shared.config import WorkspaceSettings, get_settings
from shared.domain_rules.marketplace import get_marketplace_config

API = "/api/v1/fba-stock-alert/forecast"
DAY = date(2026, 12, 10)


def _base_workbook(
    *,
    available: int = 10,
    daily_sold: int = 4,
    lead_days: int = 7,
    safety_stock: int = 12,
    carton_units: int = 12,
    minimum_units: int = 24,
    shipments: dict | None = None,
    meta: dict | None = None,
    sales_30d: dict | None = None,
) -> dict:
    return {
        "store": "Amazon.com",
        "timezone": "America/Los_Angeles",
        "date": DAY,
        "start": DAY - timedelta(days=6),
        "end": DAY,
        "inventory": {"SKU-1": ("测试商品", available)},
        "sales": {("SKU-1", DAY - timedelta(days=i)): daily_sold for i in range(7)},
        "sales_30d": sales_30d or {},
        "shipments": shipments or {},
        "settings": {
            "SKU-1": {
                "lead_days": lead_days,
                "safety_stock": safety_stock,
                "carton_units": carton_units,
                "minimum_units": minimum_units,
            }
        },
        "meta_by_sku": {"SKU-1": meta or {}},
    }


def test_1_sourcing_no_moq_double_inflation_when_internal_stock_sufficient() -> None:
    """3PL/国内仓充足时 new_po_units == 0，不触发 MOQ 双重放大。"""
    plan = build_sourcing_plan(
        needed_units=50,
        layers={"overseas_3pl": 30, "local_warehouse": 30, "open_po": 20},
        carton_units=12,
        moq=200,
    )
    assert plan["from_overseas_3pl"] == 30
    assert plan["from_local_warehouse"] == 20
    assert plan["from_open_po"] == 0
    assert plan["new_po_units"] == 0

    # End-to-end analyze(): raw_units <= 3PL + local => new_po_units == 0 & po_cost == 0.00
    wb = _base_workbook(
        available=10,
        daily_sold=5,
        lead_days=7,
        safety_stock=20,
        carton_units=12,
        minimum_units=500,
        meta={
            "overseas_3pl_qty": 100,
            "local_warehouse_qty": 200,
            "unit_cost_cny": "30.00",
        },
    )
    res = analyze(wb, coverage=14)
    row = res["items"][0]
    assert row["sourcing_plan"]["new_po_units"] == 0
    assert row["estimated_po_cost_cny"] == "0.00"


def test_2_purchase_plan_incorporates_future_promo_uplifts() -> None:
    """覆盖期内未来促销计划准确抬高 purchase.units。"""
    wb = _base_workbook(available=50, daily_sold=4, lead_days=7, safety_stock=12)
    base_res = analyze(wb, coverage=14)
    base_units = base_res["items"][0]["purchase"]["units"]

    promo_res = analyze(
        wb,
        coverage=14,
        promo_plans=[
            {
                "sku": "SKU-1",
                "start_date": (DAY + timedelta(days=8)).isoformat(),
                "end_date": (DAY + timedelta(days=15)).isoformat(),
                "extra_daily_units": 10,
            }
        ],
    )
    promo_units = promo_res["items"][0]["purchase"]["units"]
    assert promo_units > base_units


def test_3_healthy_reorder_sku_has_zero_unavoidable_loss() -> None:
    """健康 reorder SKU（first_gap_date >= earliest_arrival）不可避免断货损失为 0。"""
    wb = _base_workbook(
        available=45,  # 足够撑过 7 天交期（7*4=28 < 45），但在 90 天内会低于安全库存/出现缺口
        daily_sold=4,
        lead_days=7,
        safety_stock=20,
        meta={"sale_price": "25.00", "unit_gross_profit": "10.00"},
    )
    res = analyze(wb, coverage=14)
    row = res["items"][0]
    assert row["risk"] == "reorder"
    assert row["unavoidable_gap_units"] == 0
    assert row["horizon_gap_units"] > 0
    assert Decimal(row["estimated_loss_gmv"]) == Decimal("0.00")
    assert Decimal(row["estimated_loss_profit"]) == Decimal("0.00")


def test_4_air_sea_split_accounts_for_midway_inbound_and_spot_lead_warning() -> None:
    """中途海运到港场景下 air_sea_split 仅空派真实空窗缺口，无现货则提示现产交期风险。"""
    pol = get_effective_policy()
    receipts = {DAY + timedelta(days=8): 130}  # 第 8 天大货到港，覆盖第 8-20 天需求（13*10=130）
    split = build_air_sea_split(
        sku_meta={
            "air_lead_days": 5,
            "sea_lead_days": 20,
            "air_freight_cny": "36.00",
            "sea_freight_cny": "7.20",
            "unit_gross_profit": "12.00",
            "local_warehouse_qty": 0,
            "overseas_3pl_qty": 0,
        },
        daily_demand=Decimal("10"),
        available=0,
        first_gap_date=DAY + timedelta(days=1),
        snapshot_date=DAY,
        total_recommended_units=0,  # 即使海运不需要下大单，也应评估近期空派
        currency="USD",
        policy=pol,
        start_date=DAY + timedelta(days=1),
        receipts=receipts,
        carton_units=10,
    )
    assert split["needed"] is True
    # 空派第 6 天到港（DAY+6），第 8 天（DAY+8）有 120 件到港
    # 仅 DAY+6, DAY+7 两天共 20 件真实缺口
    assert split["rescued_units"] == 20
    assert split["air_units"] == 20
    assert split["requires_production_lead"] is True
    assert "需工厂现产" in split["summary"]


def test_5_new_sku_15_days_produces_valid_purchase_plan() -> None:
    """上架 15 天新品不把上架前空白日判为缺失日，可正常产出带提示的建议采购量。"""
    sales_30d = {("SKU-1", DAY - timedelta(days=i)): 6 for i in range(1, 16)}
    wb = _base_workbook(
        available=18,
        daily_sold=6,
        lead_days=7,
        safety_stock=12,
        sales_30d=sales_30d,
        meta={"lifecycle_stage": "new"},
    )
    res = analyze(wb, coverage=14)
    row = res["items"][0]
    assert row["missing_sales_days"] == []
    assert row["sample_days"] == 15
    assert row["purchase"]["state"] == "recommended"
    assert row["purchase"]["units"] > 0


def test_6_whitelist_and_clearance_no_red_alert_and_zero_loss() -> None:
    """白名单/清仓 SKU 不报红警且不计入断货损失。"""
    wb = _base_workbook(
        available=0,
        daily_sold=10,
        meta={"sale_price": "30.00", "unit_gross_profit": "12.00"},
    )
    res = analyze(wb, coverage=14, ignored_skus={"SKU-1"})
    row = res["items"][0]
    assert row["whitelisted_no_restock"] is True
    assert row["risk"] == "ignored"
    assert row["purchase"]["units"] == 0
    assert Decimal(row["estimated_loss_gmv"]) == Decimal("0.00")
    assert Decimal(row["estimated_loss_profit"]) == Decimal("0.00")


def test_7_shortage_priority_higher_than_same_day_and_fc_transfer_avoids_false_out() -> None:
    """shortage 优先级必须高于 same_day；fc_transfer 按延迟天数计入避免误报 out。"""
    # 第 1 天 balance=5 < demand=6 <= 5+1=6（same_day），但第 2 天 balance=0 断货（shortage）
    wb_prio = _base_workbook(
        available=5,
        daily_sold=6,
        lead_days=7,
        shipments={
            ("SKU-1", "S1"): {
                "open_units": 1,
                "received_units": 0,
                "eta": DAY + timedelta(days=1),
                "status": "SHIPPED",
            }
        },
    )
    res_prio = analyze(wb_prio, coverage=14)
    assert res_prio["items"][0]["risk"] == "shortage"

    # available=0 但 fc_transfer_qty=50 在 5 天后转可售 -> 不再报 out
    wb_fc = _base_workbook(
        available=0,
        daily_sold=4,
        lead_days=7,
        meta={"fc_transfer_qty": 50},
    )
    res_fc = analyze(wb_fc, coverage=14)
    row_fc = res_fc["items"][0]
    assert row_fc["risk"] != "out"
    assert row_fc["fc_transfer_injected"] == 50


def test_8_erp_pagination_handles_150_skus_4500_sales_and_errors_on_limit() -> None:
    """150+ SKU（4,500+ 行销量）ERP 分页完整拉取无截断，超过上限时显式报错。"""
    skus = [f"SKU-{i:03d}" for i in range(1, 156)]
    sales_all = [
        {"msku": s, "date": (DAY - timedelta(days=d)).isoformat(), "units_sold": 3}
        for s in skus
        for d in range(1, 31)
    ]  # 155 * 30 = 4,650 rows

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/erp/v1/auth/token":
            return httpx.Response(200, json={"data": {"access_token": "tok"}})
        page = int(request.url.params.get("page", "1"))
        ps = int(request.url.params.get("page_size", "100"))
        if path == "/api/erp/v1/fba/inventory-snapshot":
            rows = [
                {
                    "site": "US",
                    "store_id": "ST-AMZ-US-01",
                    "snapshot_date": DAY.isoformat(),
                    "msku": s,
                    "fulfillable_qty": 20,
                    "inbound_qty": 0,
                }
                for s in skus
            ]
            return httpx.Response(
                200, json={"data": {"total": len(rows), "list": rows[(page - 1) * ps : page * ps]}}
            )
        if path == "/api/erp/v1/fba/daily-sales":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "total": len(sales_all),
                        "list": sales_all[(page - 1) * ps : page * ps],
                    }
                },
            )
        return httpx.Response(200, json={"data": {"list": []}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        wb, _ = fetch_erp_fba_workbook(
            "US",
            "ST-AMZ-US-01",
            settings=WorkspaceSettings(erp_base_url="http://mock.erp.local"),
            client=client,
        )
    assert len(wb["inventory"]) == 155
    assert len(wb["sales_30d"]) == 4650

    # 模拟超过 max_pages 仍未拉完 -> 显式抛出 ErpSyncError
    def endless_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/erp/v1/auth/token":
            return httpx.Response(200, json={"data": {"access_token": "tok"}})
        page = int(request.url.params.get("page", "1"))
        if request.url.path == "/api/erp/v1/fba/inventory-snapshot":
            rows = [
                {
                    "site": "US",
                    "store_id": "ST-AMZ-US-01",
                    "snapshot_date": DAY.isoformat(),
                    "msku": f"END-{page}-{i}",
                    "fulfillable_qty": 10,
                    "inbound_qty": 0,
                }
                for i in range(50)
            ]
            return httpx.Response(200, json={"data": {"total": 999999, "list": rows}})
        return httpx.Response(200, json={"data": {"list": []}})

    with (
        httpx.Client(transport=httpx.MockTransport(endless_handler)) as client,
        pytest.raises(ErpSyncError, match="超过最大页数限制"),
    ):
        fetch_erp_fba_workbook(
            "US",
            "ST-AMZ-US-01",
            settings=WorkspaceSettings(erp_base_url="http://mock.erp.local"),
            client=client,
        )


def test_9_amazon_fr_eu_decimal_comma_and_extended_sites() -> None:
    """Amazon.fr 欧站小数逗号解析成功，且扩展主流站点配置完整。"""
    for site_code, expected_cur in (
        ("UK", "GBP"),
        ("FR", "EUR"),
        ("IT", "EUR"),
        ("ES", "EUR"),
        ("CA", "CAD"),
        ("AU", "AUD"),
    ):
        assert get_marketplace_config(site_code).currency == expected_cur

    book = Workbook()
    del book["Sheet"]
    for name, cols in FIELDS.items():
        book.create_sheet(name).append(cols.split())
    book["FBA_Inventory"].append(["Amazon.fr", "FR-SKU-1", "法站测试", "12,00"])
    for i in range(10):
        d = (DAY - timedelta(days=i)).isoformat()
        book["Daily_Sales"].append(["Amazon.fr", d, "FR-SKU-1", "4,00"])
    book["SKU_Settings"].append(["Amazon.fr", "FR-SKU-1", 7, 10, 12, 24])
    book["SKU_Settings"].cell(row=1, column=7, value="sale_price")
    book["SKU_Settings"].cell(row=2, column=7, value="19,99")
    for k, v in {
        "marketplace": "Amazon.fr",
        "timezone": "Europe/Paris",
        "snapshot_date": DAY.isoformat(),
        "sales_window_start": (DAY - timedelta(days=9)).isoformat(),
        "sales_window_end": DAY.isoformat(),
    }.items():
        book["Metadata"].append([k, v])

    buf = BytesIO()
    book.save(buf)
    wb = load_workbook(buf.getvalue())
    assert wb["inventory"]["FR-SKU-1"][1] == 12
    assert len(wb["sales_30d"]) == 10
    assert wb["meta_by_sku"]["FR-SKU-1"]["sale_price"] == "19.99"


def test_10_team_sharing_and_rbac_store_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """不同用户访问同一授权店铺共享历史与认领记录，未授权用户调用写接口返回 403。"""
    monkeypatch.setattr(forecast_store, "DATABASE", tmp_path / "fba_rbac.sqlite3")
    monkeypatch.setattr(
        "agents.ad_neg_keywords.decision_store.DEFAULT_LOGS_DIR",
        tmp_path,
    )
    ds = DecisionStore()
    tok_a = ds.db.create_auth_session(
        open_id="ou_a",
        user_name="运营A",
        role="operator",
        allowed_stores=["STORE-A"],
    )
    tok_a2 = ds.db.create_auth_session(
        open_id="ou_a2",
        user_name="采购A",
        role="operator",
        allowed_stores=["STORE-A"],
    )

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("FEISHU_SESSION_SECRET", "unit-test-secret")
    get_settings.cache_clear()
    try:
        c1 = TestClient(app)
        c2 = TestClient(app)

        # 未携带会话令牌访问写接口 -> 403
        unauth = c1.post(
            f"{API}/whitelist",
            json={"site": "US", "store_id": "STORE-A", "sku": "SKU-1"},
        )
        assert unauth.status_code == 403

        # 授权 STORE-A 的用户访问 STORE-B -> 403
        cross_store = c1.post(
            f"{API}/whitelist",
            json={"site": "US", "store_id": "STORE-B", "sku": "SKU-1"},
            headers={"X-Session-Token": tok_a},
        )
        assert cross_store.status_code == 403

        # 用户 1 创建认领记录，用户 2（同授权 STORE-A）立即可见
        act = c1.post(
            f"{API}/actions",
            json={"store_id": "STORE-A", "sku": "SKU-1", "action_type": "confirm_po"},
            headers={"X-Session-Token": tok_a},
        )
        assert act.status_code == 200
        shared_actions = c2.get(
            f"{API}/actions",
            headers={"X-Session-Token": tok_a2},
        ).json()["items"]
        assert len(shared_actions) == 1 and shared_actions[0]["sku"] == "SKU-1"

        # 预算汇总与监控店铺配置化接口正常返回
        budget = c2.get(
            f"{API}/budget-summary",
            headers={"X-Session-Token": tok_a2},
        )
        assert budget.status_code == 200
        assert "recommended_po_cny" in budget.json()
    finally:
        monkeypatch.delenv("APP_ENV", raising=False)
        monkeypatch.delenv("FEISHU_SESSION_SECRET", raising=False)
        get_settings.cache_clear()


def test_12_three_tier_warehouse_plan_and_settings_roundtrip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """三段分仓独立触发、无3PL自动跳过及6项交期/安全天数设置持久化与CSV导出。"""
    from fractions import Fraction

    from agents.fba_stock_alert.enterprise_engine import (
        ENTERPRISE_3M_DEFAULTS,
        build_warehouse_replenishment_plan,
    )

    plan = build_warehouse_replenishment_plan(
        snapshot_date=date(2026, 12, 14),
        daily_demand=Fraction(10),
        layers={"fulfillable": 120, "overseas_3pl": 260, "local_warehouse": 180, "open_po": 0},
        known_inbound_units=0,
        coverage_days=21,
        carton_units=20,
        moq=100,
        sku_lead_days=14,
        sku_meta={},
        policy=ENTERPRISE_3M_DEFAULTS,
    )
    assert plan["uses_3pl"] is True
    assert len(plan["active_stages"]) == 3
    assert plan["stages"]["fba"]["recommended_units"] == 260
    assert plan["stages"]["fba"]["latest_restock_date"] == "2026-12-09"
    assert plan["stages"]["fba"]["safety_units"] == 70
    assert plan["stages"]["overseas_3pl"]["recommended_units"] == 280
    assert plan["stages"]["overseas_3pl"]["latest_restock_date"] == "2026-12-08"
    assert plan["stages"]["overseas_3pl"]["safety_units"] == 70
    assert plan["stages"]["local"]["recommended_units"] == 240
    assert plan["stages"]["local"]["latest_restock_date"] == "2026-12-12"
    assert plan["stages"]["local"]["safety_units"] == 50

    no_3pl = build_warehouse_replenishment_plan(
        snapshot_date=date(2026, 12, 14),
        daily_demand=Fraction(10),
        layers={"fulfillable": 120, "overseas_3pl": 0, "local_warehouse": 180, "open_po": 0},
        known_inbound_units=0,
        coverage_days=21,
        carton_units=20,
        moq=100,
        sku_lead_days=35,
        sku_meta={},
        policy=ENTERPRISE_3M_DEFAULTS,
    )
    assert no_3pl["uses_3pl"] is False
    assert no_3pl["uses_local"] is True
    assert "overseas_3pl" not in no_3pl["stages"]
    assert no_3pl["stages"]["fba"]["label"] == "国内→FBA"

    # 3PL=0 且 国内=0（工厂直发 FBA）：库存充足时不误报“工厂→国内仓”
    factory_ok = build_warehouse_replenishment_plan(
        snapshot_date=date(2026, 12, 14),
        daily_demand=Fraction(10),
        layers={"fulfillable": 400, "overseas_3pl": 0, "local_warehouse": 0, "open_po": 0},
        known_inbound_units=0,
        coverage_days=21,
        carton_units=20,
        moq=100,
        sku_lead_days=14,
        sku_meta={},
        policy=ENTERPRISE_3M_DEFAULTS,
    )
    assert factory_ok["uses_3pl"] is False
    assert factory_ok["uses_local"] is False
    assert "local" not in factory_ok["stages"]
    assert factory_ok["stages"]["fba"]["label"] == "工厂→FBA"
    assert factory_ok["active_stages"] == []

    # 工厂直发 FBA：将 open_po 并入有效库存抵扣并应用 MOQ
    factory_trig = build_warehouse_replenishment_plan(
        snapshot_date=date(2026, 12, 14),
        daily_demand=Fraction(10),
        layers={"fulfillable": 100, "overseas_3pl": 0, "local_warehouse": 0, "open_po": 50},
        known_inbound_units=0,
        coverage_days=21,
        carton_units=20,
        moq=100,
        sku_lead_days=14,
        sku_meta={},
        policy=ENTERPRISE_3M_DEFAULTS,
    )
    assert factory_trig["stages"]["fba"]["effective_qty"] == 150
    assert factory_trig["stages"]["fba"]["triggered"] is True
    assert factory_trig["stages"]["fba"]["label"] == "工厂→FBA"

    monkeypatch.setattr(forecast_store, "DATABASE", tmp_path / "fba_wh.sqlite3")
    client = TestClient(app)
    put_res = client.put(
        f"{API}/settings",
        json={
            "lead_3pl_to_fba": 12,
            "lead_local_to_3pl": 28,
            "lead_factory_to_local": 18,
            "safety_days_fba": 8,
            "safety_days_3pl": 6,
            "safety_days_local": 4,
        },
    )
    assert put_res.status_code == 200
    got = client.get(f"{API}/settings").json()
    assert got["lead_3pl_to_fba"] == 12
    assert got["lead_local_to_3pl"] == 28
    assert got["lead_factory_to_local"] == 18
    assert got["safety_days_fba"] == 8
    assert got["safety_days_3pl"] == 6
    assert got["safety_days_local"] == 4

    demo = client.get(f"{API}/demo").json()
    assert "warehouse_plan" in demo["items"][0]
