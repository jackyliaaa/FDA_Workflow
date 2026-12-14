"""轻量只读 FBA 演示数据构造器（供 /demo 与本地单测使用，无外部写操作）。"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from shared.domain_rules.marketplace import get_marketplace_config, site_today


def build_demo_workbook(
    site: str = "US", store_id: str = "ST-AMZ-US-01"
) -> tuple[dict[str, Any], dict[tuple[str, date], int]]:
    """按站点时区生成包含 30 天销量、分层库存、货件延误/短少与库容健康的演示工作簿。"""
    cfg = get_marketplace_config(site)
    snap = site_today(cfg.site)
    sales_end = snap - timedelta(days=1)
    sales_start = snap - timedelta(days=7)

    specs: list[dict[str, Any]] = [
        {
            "sku": "DEMO-POUCH",
            "name": "旅行数码收纳袋",
            "asin": "B0DEMO0001",
            "supplier_name": "深圳精工箱包厂",
            "available": 0,
            "base_sales": 6,
            "stockout_offsets": [1, 2, 3, 4],
            "promo_offsets": [10, 11],
            "spike": False,
            "missing_offsets": set(),
            "lifecycle_stage": "mature_hero",
            "unit_cost_cny": "24.00",
            "sale_price": "29.99",
            "unit_gross_profit": "9.50",
            "air_lead_days": 5,
            "air_freight_per_unit": "4.20",
            "sea_lead_days": 24,
            "sea_freight_per_unit": "1.20",
            "unit_volume_cuft": "0.060",
            "overseas_3pl_qty": 60,
            "local_warehouse_qty": 120,
            "open_po_qty": 200,
            "historical_days_of_supply": 12,
            "aged_181_plus_qty": 0,
            "aged_365_plus_qty": 0,
            "lead_days": 7,
            "safety_stock": 20,
            "carton_units": 12,
            "minimum_units": 24,
        },
        {
            "sku": "DEMO-CLIP",
            "name": "桌面磁吸理线夹",
            "asin": "B0DEMO0002",
            "supplier_name": "东莞硅胶制品厂",
            "available": 10,
            "base_sales": 4,
            "stockout_offsets": [],
            "promo_offsets": [14],
            "spike": True,
            "missing_offsets": set(),
            "lifecycle_stage": "mature",
            "unit_cost_cny": "6.50",
            "sale_price": "14.99",
            "unit_gross_profit": "4.20",
            "air_lead_days": 6,
            "air_freight_per_unit": "2.80",
            "sea_lead_days": 24,
            "sea_freight_per_unit": "0.75",
            "unit_volume_cuft": "0.025",
            "overseas_3pl_qty": 20,
            "local_warehouse_qty": 80,
            "open_po_qty": 100,
            "historical_days_of_supply": 18,
            "aged_181_plus_qty": 0,
            "aged_365_plus_qty": 0,
            "lead_days": 7,
            "safety_stock": 20,
            "carton_units": 12,
            "minimum_units": 24,
        },
        {
            "sku": "DEMO-HOOK",
            "name": "重型免打孔挂钩",
            "asin": "B0DEMO0003",
            "supplier_name": "宁波五金智造",
            "available": 6,
            "base_sales": 4,
            "stockout_offsets": [],
            "promo_offsets": [],
            "spike": False,
            "missing_offsets": set(),
            "lifecycle_stage": "growth",
            "unit_cost_cny": "9.00",
            "sale_price": "19.99",
            "unit_gross_profit": "5.80",
            "air_lead_days": 6,
            "air_freight_per_unit": "3.60",
            "sea_lead_days": 25,
            "sea_freight_per_unit": "1.10",
            "unit_volume_cuft": "0.040",
            "overseas_3pl_qty": 0,
            "local_warehouse_qty": 50,
            "open_po_qty": 0,
            "historical_days_of_supply": 26,
            "aged_181_plus_qty": 0,
            "aged_365_plus_qty": 0,
            "lead_days": 7,
            "safety_stock": 20,
            "carton_units": 12,
            "minimum_units": 24,
        },
        {
            "sku": "DEMO-STAND",
            "name": "铝合金折叠支架",
            "asin": "B0DEMO0004",
            "supplier_name": "深圳铝合金加工厂",
            "available": 140,
            "base_sales": 3,
            "stockout_offsets": [],
            "promo_offsets": [],
            "spike": False,
            "missing_offsets": set(),
            "lifecycle_stage": "mature",
            "unit_cost_cny": "38.00",
            "sale_price": "36.99",
            "unit_gross_profit": "11.00",
            "air_lead_days": 6,
            "air_freight_per_unit": "6.50",
            "sea_lead_days": 24,
            "sea_freight_per_unit": "2.00",
            "unit_volume_cuft": "0.090",
            "overseas_3pl_qty": 40,
            "local_warehouse_qty": 100,
            "open_po_qty": 0,
            "historical_days_of_supply": 45,
            "aged_181_plus_qty": 0,
            "aged_365_plus_qty": 0,
            "lead_days": 7,
            "safety_stock": 20,
            "carton_units": 12,
            "minimum_units": 24,
        },
        {
            "sku": "DEMO-WEBCAM",
            "name": "4K 自动对焦摄像头",
            "asin": "B0DEMO0005",
            "supplier_name": "深圳光学电子厂",
            "available": 28,
            "base_sales": 4,
            "stockout_offsets": [],
            "promo_offsets": [],
            "spike": False,
            "missing_offsets": {2, 3},
            "lifecycle_stage": "growth",
            "unit_cost_cny": "85.00",
            "sale_price": "69.99",
            "unit_gross_profit": "21.00",
            "air_lead_days": 5,
            "air_freight_per_unit": "6.20",
            "sea_lead_days": 22,
            "sea_freight_per_unit": "1.95",
            "unit_volume_cuft": "0.075",
            "overseas_3pl_qty": 0,
            "local_warehouse_qty": 60,
            "open_po_qty": 100,
            "historical_days_of_supply": 30,
            "aged_181_plus_qty": 0,
            "aged_365_plus_qty": 0,
            "lead_days": 7,
            "safety_stock": 20,
            "carton_units": 12,
            "minimum_units": 24,
        },
        {
            "sku": "DEMO-MAT",
            "name": "加厚防滑硅胶垫",
            "asin": "B0DEMO0006",
            "supplier_name": "东莞硅胶制品厂",
            "available": 220,
            "base_sales": 0,
            "stockout_offsets": [],
            "promo_offsets": [],
            "spike": False,
            "missing_offsets": set(),
            "lifecycle_stage": "clearance",
            "unit_cost_cny": "11.00",
            "sale_price": "15.99",
            "unit_gross_profit": "3.20",
            "air_lead_days": None,
            "air_freight_per_unit": "",
            "sea_lead_days": None,
            "sea_freight_per_unit": "",
            "unit_volume_cuft": "0.050",
            "overseas_3pl_qty": 0,
            "local_warehouse_qty": 0,
            "open_po_qty": 0,
            "historical_days_of_supply": 90,
            "aged_181_plus_qty": 80,
            "aged_365_plus_qty": 30,
            "lead_days": 7,
            "safety_stock": 20,
            "carton_units": 12,
            "minimum_units": 24,
        },
    ]

    inventory: dict[str, tuple[str, int]] = {}
    sales: dict[tuple[str, date], int] = {}
    sales_30d: dict[tuple[str, date], int] = {}
    promo_days: set[tuple[str, date]] = set()
    history: dict[tuple[str, date], int] = {}
    sku_settings: dict[str, dict[str, int]] = {}
    meta_by_sku: dict[str, dict[str, Any]] = {}

    for sp in specs:
        sku = sp["sku"]
        inventory[sku] = (sp["name"], sp["available"])
        sku_settings[sku] = {
            "lead_days": sp["lead_days"],
            "safety_stock": sp["safety_stock"],
            "carton_units": sp["carton_units"],
            "minimum_units": sp["minimum_units"],
        }
        meta_by_sku[sku] = {
            "asin": sp["asin"],
            "supplier_name": sp["supplier_name"],
            "unit_cost_cny": sp["unit_cost_cny"],
            "currency": "USD",
            "sale_price": sp["sale_price"],
            "unit_gross_profit": sp["unit_gross_profit"],
            "air_lead_days": sp["air_lead_days"],
            "air_freight_per_unit": sp["air_freight_per_unit"],
            "sea_lead_days": sp["sea_lead_days"],
            "sea_freight_per_unit": sp["sea_freight_per_unit"],
            "unit_volume_cuft": sp["unit_volume_cuft"],
            "lifecycle_stage": sp["lifecycle_stage"],
            "fc_transfer_qty": 10 if sku == "DEMO-STAND" else 0,
            "fc_processing_qty": 0,
            "unfulfillable_qty": 2 if sku == "DEMO-MAT" else 0,
            "overseas_3pl_qty": sp["overseas_3pl_qty"],
            "local_warehouse_qty": sp["local_warehouse_qty"],
            "open_po_qty": sp["open_po_qty"],
            "historical_days_of_supply": sp["historical_days_of_supply"],
            "aged_181_plus_qty": sp["aged_181_plus_qty"],
            "aged_365_plus_qty": sp["aged_365_plus_qty"],
        }
        for offset in range(1, 32):
            d = snap - timedelta(days=offset)
            is_out = offset in sp["stockout_offsets"]
            history[sku, d] = 0 if is_out else max(15, sp["available"] + offset * sp["base_sales"])
            if offset > 30 or offset in sp["missing_offsets"]:
                continue
            if sp["base_sales"] == 0 or is_out:
                units = 0
            elif offset in sp["promo_offsets"]:
                units = sp["base_sales"] * 3
                promo_days.add((sku, d))
            elif sp["spike"] and offset == 1:
                units = sp["base_sales"] * 2 + 2
            else:
                units = sp["base_sales"]
            sales_30d[sku, d] = units
            if offset <= 7:
                sales[sku, d] = units

    shipments: dict[tuple[str, str], dict[str, Any]] = {
        ("DEMO-POUCH", "DEMO-IN-101"): {
            "eta": snap + timedelta(days=4),
            "open_units": 80,
            "received_units": 20,
            "status": "SHIPPED",
            "shipping_method": "air",
            "planned_eta": (snap + timedelta(days=2)).isoformat(),
            "latest_eta": (snap + timedelta(days=4)).isoformat(),
            "delay_days": 2,
            "discrepancy_qty": 0,
        },
        ("DEMO-HOOK", "DEMO-IN-102"): {
            "eta": snap + timedelta(days=2),
            "open_units": 48,
            "received_units": 12,
            "status": "RECEIVING",
            "shipping_method": "fast_sea",
            "planned_eta": (snap + timedelta(days=2)).isoformat(),
            "latest_eta": (snap + timedelta(days=2)).isoformat(),
            "delay_days": 0,
            "discrepancy_qty": 6,
        },
        ("DEMO-WEBCAM", "DEMO-IN-103"): {
            "eta": None,
            "open_units": 30,
            "received_units": 0,
            "status": "WORKING",
            "shipping_method": "fast_sea",
            "planned_eta": "",
            "latest_eta": "",
            "delay_days": 0,
            "discrepancy_qty": 0,
        },
    }

    zone = ZoneInfo(cfg.timezone.key)
    now_utc = datetime.now(UTC)
    today_start = datetime.combine(snap, time.min, zone).astimezone(UTC)
    tomorrow_start = datetime.combine(snap + timedelta(days=1), time.min, zone).astimezone(UTC)
    day_seconds = max(1, int((tomorrow_start - today_start).total_seconds()))
    remaining_seconds = max(1, min(day_seconds, int((tomorrow_start - now_utc).total_seconds())))

    workbook: dict[str, Any] = {
        "store": f"Amazon.com ({store_id})",
        "timezone": cfg.timezone.key,
        "date": snap,
        "start": sales_start,
        "end": sales_end,
        "source": "mock",
        "captured_at": now_utc.isoformat(timespec="milliseconds"),
        "remaining_seconds": remaining_seconds,
        "day_seconds": day_seconds,
        "inventory": inventory,
        "sales": sales,
        "sales_30d": sales_30d,
        "promo_days": promo_days,
        "shipments": shipments,
        "settings": sku_settings,
        "meta_by_sku": meta_by_sku,
        "capacity_health": {
            "site": cfg.site,
            "store_id": store_id,
            "ipi_score": 568,
            "capacity_limit_cuft": "1200.00",
            "capacity_used_cuft": "894.50",
            "capacity_remaining_cuft": "305.50",
            "capacity_utilization_pct": "74.54",
            "status": "healthy",
        },
    }
    return workbook, history
