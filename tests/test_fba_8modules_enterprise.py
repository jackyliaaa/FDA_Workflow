"""FBA 断货预警精简重构后核心能力全覆盖测试。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agents.fba_stock_alert import forecast_store
from agents.fba_stock_alert.enterprise_engine import build_air_sea_split, get_effective_policy
from shared.api_entry import app
from shared.domain_rules.marketplace import site_today

API = "/api/v1/fba-stock-alert/forecast"


def _client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(forecast_store, "DATABASE", tmp_path / "fba_core.sqlite3")
    client = TestClient(app)
    client.cookies.set("fba_history", str(uuid4()))
    return client


def test_effective_settings_and_reset_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client(monkeypatch, tmp_path)

    s0 = client.get(f"{API}/settings").json()
    assert Decimal(s0["monthly_po_budget_cny"]) == Decimal("450000.00")
    assert Decimal(s0["air_freight_min_roi_ratio"]) == Decimal("1.50")
    assert s0["low_inventory_fee_dos_threshold"] == 28
    assert s0["default_coverage_days"] == 21
    assert "registered_capital_cny" not in s0

    upd = client.put(
        f"{API}/settings",
        json={
            "monthly_po_budget_cny": "600000.00",
            "default_coverage_days": 30,
        },
        headers={"X-Operator-Role": "manager"},
    )
    assert upd.status_code == 200
    assert Decimal(upd.json()["monthly_po_budget_cny"]) == Decimal("600000.00")
    assert upd.json()["default_coverage_days"] == 30

    reset_res = client.post(
        f"{API}/settings/reset-defaults", headers={"X-Operator-Role": "manager"}
    )
    assert reset_res.status_code == 200
    assert Decimal(reset_res.json()["monthly_po_budget_cny"]) == Decimal("450000.00")
    assert reset_res.json()["default_coverage_days"] == 21


def test_demo_30d_promo_whitelist_layers_sourcing_and_air_sea(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client(monkeypatch, tmp_path)
    us_today = site_today("US")

    # 1. 添加未来促销计划与清仓白名单
    p_resp = client.post(
        f"{API}/promo-plans",
        json={
            "site": "US",
            "store_id": "ST-AMZ-US-01",
            "sku": "DEMO-CLIP",
            "event_name": "冬季大促",
            "start_date": (us_today + timedelta(days=1)).isoformat(),
            "end_date": (us_today + timedelta(days=5)).isoformat(),
            "extra_daily_units": 8,
        },
    )
    assert p_resp.status_code == 200

    w_resp = client.post(
        f"{API}/whitelist",
        json={
            "site": "US",
            "store_id": "ST-AMZ-US-01",
            "sku": "DEMO-STAND",
            "reason": "迭代淘汰暂停补货",
        },
    )
    assert w_resp.status_code == 200

    run = client.get(f"{API}/demo").json()
    by_sku = {it["sku"]: it for it in run["items"]}

    # 2. 30天大促去噪 + ABC分级（无装饰字段）
    pouch = by_sku["DEMO-POUCH"]
    assert len(pouch["promo_excluded_days"]) == 2
    assert pouch["abc_tier"] in {"A", "B", "C"}
    assert "abc_safety_multiplier" not in pouch
    assert "ppc_linkage" not in pouch

    # 3. 白名单与清仓 SKU 采购置 0
    assert by_sku["DEMO-STAND"]["whitelisted_no_restock"] is True
    assert by_sku["DEMO-STAND"]["purchase"]["units"] == 0
    assert by_sku["DEMO-MAT"]["whitelisted_no_restock"] is True

    # 4. 分层库存、三口径覆盖、低库存费(<28天)、超龄(365+)、延误/短少
    assert pouch["inventory_layers"]["overseas_3pl"] == 60
    assert pouch["inventory_layers"]["local_warehouse"] == 120
    assert pouch["inventory_layers"]["open_po"] == 200
    assert any(a["code"] == "low_inventory_fee_risk" for a in pouch["policy_alerts"])
    assert any(a["code"] == "shipment_delayed" for a in pouch["shipment_alerts"])
    assert any(a["code"] == "aged_365_critical" for a in by_sku["DEMO-MAT"]["policy_alerts"])
    assert any(
        a["code"] == "receiving_discrepancy" for a in by_sku["DEMO-HOOK"]["shipment_alerts"]
    )

    # 5. 多仓优先寻源（先3PL -> 国内仓 -> 新PO，不触发 MOQ 双重放大）与分币种财务摘要
    src = pouch["sourcing_plan"]
    assert src["needed_units"] == pouch["purchase"]["raw_units"]
    assert src["from_overseas_3pl"] == 56
    assert src["new_po_units"] == 0
    assert run["financial_summary"]["currency"] == "USD"

    # 6. 空海联运：缺真实运费或毛利时跳过，禁止伪精确估算
    pol = get_effective_policy()
    missing_cost = build_air_sea_split(
        sku_meta={"air_lead_days": 5, "sea_lead_days": 24},
        daily_demand=Decimal("10"),
        available=0,
        first_gap_date=us_today + timedelta(days=2),
        snapshot_date=us_today,
        total_recommended_units=300,
        currency="USD",
        policy=pol,
    )
    assert missing_cost["needed"] is False
    assert missing_cost["mode"] == "insufficient_cost_data"

    profitable_air = build_air_sea_split(
        sku_meta={
            "air_lead_days": 5,
            "sea_lead_days": 24,
            "air_freight_per_unit": "6.00",
            "sea_freight_per_unit": "2.00",
            "unit_gross_profit": "15.00",
        },
        daily_demand=Decimal("10"),
        available=0,
        first_gap_date=us_today + timedelta(days=2),
        snapshot_date=us_today,
        total_recommended_units=300,
        currency="USD",
        policy=pol,
    )
    assert profitable_air["recommended"] is True
    assert Decimal(profitable_air["air_roi_ratio"]) >= Decimal("1.50")


def test_dedup_feishu_claim_visibility_and_dify_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client(monkeypatch, tmp_path)

    # 1. 24h 去重 + 风险升级穿透
    d1 = forecast_store.check_and_record_alert_dedup(
        site="US", store_id="ST-AMZ-US-01", sku="SKU-X", risk_level="reorder", max_delay_days=0
    )
    assert d1["should_send"] is True
    d2 = forecast_store.check_and_record_alert_dedup(
        site="US", store_id="ST-AMZ-US-01", sku="SKU-X", risk_level="reorder", max_delay_days=0
    )
    assert d2["should_send"] is False and d2["reason"] == "dedup_suppressed"
    d3 = forecast_store.check_and_record_alert_dedup(
        site="US", store_id="ST-AMZ-US-01", sku="SKU-X", risk_level="shortage", max_delay_days=0
    )
    assert d3["should_send"] is True and d3["reason"] == "risk_escalated"

    # 2. 网页端确认补货与撤销留痕闭环
    act_res = client.post(
        f"{API}/actions",
        json={
            "sku": "DEMO-POUCH",
            "sku_name": "旅行数码收纳袋",
            "risk": "out",
            "action_type": "confirm_po",
            "recommended_units": 120,
            "operator": "运营",
        },
    )
    assert act_res.status_code == 200

    actions = client.get(f"{API}/actions").json()["items"]
    assert len(actions) == 1
    assert actions[0]["sku"] == "DEMO-POUCH"
    rev = client.post(f"{API}/actions/{actions[0]['id']}/revoke")
    assert rev.status_code == 200 and rev.json()["status"] == "revoked"

    # 3. /dify 返回非空确定性 summary
    dify_res = client.post(f"{API}/dify", data={"marketplace": "US", "store_id": "ST-AMZ-US-01"})
    assert dify_res.status_code == 200
    body = dify_res.json()
    assert isinstance(body["summary"], str) and "建议采购总件数" in body["summary"]

    # 4. 已删除接口确认返回 404
    for removed in (
        f"{API}/what-if",
        f"{API}/submit-po",
        f"{API}/ppc-linkage/sync",
        f"{API}/feishu/push",
        f"{API}/schedule/run-now",
    ):
        assert client.post(removed, json={}).status_code == 404
    for removed_get in (
        f"{API}/review-metrics",
        f"{API}/executive-brief",
        f"{API}/approvals",
        f"{API}/alert-routes",
        f"{API}/erp-drafts",
        f"{API}/feishu/status",
        f"{API}/schedule/status",
    ):
        assert client.get(removed_get).status_code == 404
    assert client.get(f"{API}/runs/as-of?at=2026-12-10").status_code == 422
