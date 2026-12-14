"""合规 ERP FBA 库存与销量同步适配器（只读，异常时引导离线工作簿保底）。"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from shared.config import WorkspaceSettings, get_settings
from shared.domain_rules.marketplace import get_marketplace_config, site_today


class ErpSyncError(RuntimeError):
    """ERP FBA 数据同步失败异常。"""


DEFAULT_ERP_STORES: list[dict[str, str]] = [
    {
        "site": "US",
        "store_id": "ST-AMZ-US-01",
        "label": "美国站 · ST-AMZ-US-01",
        "marketplace": "Amazon.com",
    },
    {
        "site": "DE",
        "store_id": "ST-AMZ-DE-02",
        "label": "德国站 · ST-AMZ-DE-02",
        "marketplace": "Amazon.de",
    },
    {
        "site": "JP",
        "store_id": "ST-AMZ-JP-01",
        "label": "日本站 · ST-AMZ-JP-01",
        "marketplace": "Amazon.co.jp",
    },
]

_MARKETPLACE_BY_SITE = {
    "US": "Amazon.com",
    "UK": "Amazon.co.uk",
    "DE": "Amazon.de",
    "FR": "Amazon.fr",
    "IT": "Amazon.it",
    "ES": "Amazon.es",
    "JP": "Amazon.co.jp",
    "CA": "Amazon.ca",
    "AU": "Amazon.com.au",
}


def _normalize_base_url(url: str) -> str:
    clean = url.strip().rstrip("/")
    if clean.startswith("http://localhost:"):
        return clean.replace("http://localhost:", "http://127.0.0.1:", 1)
    if clean == "http://localhost":
        return "http://127.0.0.1"
    return clean


def _paginate_list(
    client: httpx.Client,
    base_url: str,
    path: str,
    headers: dict[str, str],
    params: dict[str, Any],
    *,
    page_size: int = 100,
    max_pages: int = 500,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    prev_page: list[dict[str, Any]] | None = None
    total_expected: int | None = None
    for page in range(1, max_pages + 1):
        resp = client.get(
            f"{base_url}{path}",
            params={**params, "page": page, "page_size": page_size},
            headers=headers,
        )
        resp.raise_for_status()
        payload = resp.json()
        data_obj = payload.get("data") if isinstance(payload, dict) else {}
        if not isinstance(data_obj, dict):
            data_obj = {}
        raw_total = data_obj.get("total")
        if raw_total is not None and total_expected is None:
            try:
                total_expected = int(raw_total)
            except (TypeError, ValueError):
                total_expected = None
        items = [x for x in (data_obj.get("list", []) or []) if isinstance(x, dict)]
        if not items or items == prev_page:
            return rows
        rows.extend(items)
        if total_expected is not None and len(rows) >= total_expected:
            return rows
        if len(items) < page_size:
            return rows
        prev_page = items

    raise ErpSyncError(
        f"ERP 分页接口 {path} 超过最大页数限制 ({max_pages} 页，已拉取 {len(rows)} 条)，"
        "数据可能被截断，请缩小查询范围或改用离线工作簿。"
    )


def _safe_optional_list(
    client: httpx.Client,
    base_url: str,
    path: str,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    try:
        return _paginate_list(client, base_url, path, headers, params or {}, page_size=100)
    except Exception:
        return []


def _safe_optional_dict(
    client: httpx.Client,
    base_url: str,
    path: str,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        resp = client.get(f"{base_url}{path}", params=params or {}, headers=headers)
        resp.raise_for_status()
        data = resp.json().get("data")
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _parse_optional_date(raw: Any) -> date | None:
    text = str(raw or "").strip()
    return date.fromisoformat(text) if text else None


def _index_by_sku_keys(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        for key_name in ("msku", "sku", "asin"):
            val = str(row.get(key_name) or "").strip()
            if val and val not in indexed:
                indexed[val] = row
    return indexed


def _assemble_erp_workbook(
    *,
    site: str,
    tz_key: str,
    snapshot_date: date,
    sales_start: date,
    sales_end: date,
    source: str,
    inv_rows: list[dict[str, Any]],
    sales_rows: list[dict[str, Any]],
    hist_rows: list[dict[str, Any]],
    inbound_rows: list[dict[str, Any]],
    products: list[dict[str, Any]],
    alerts: list[dict[str, Any]],
    profiles: list[dict[str, Any]],
    capacity_health: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[tuple[str, date], int]]:
    product_by_key = _index_by_sku_keys(products)
    alert_by_key = _index_by_sku_keys(alerts)
    profile_by_key = _index_by_sku_keys(profiles)

    shipments_by_msku: dict[str, list[dict[str, Any]]] = {}
    for shp in inbound_rows:
        shp_msku = str(shp.get("msku") or shp.get("sku") or "").strip()
        if shp_msku:
            shipments_by_msku.setdefault(shp_msku, []).append(shp)

    inventory: dict[str, tuple[str, int]] = {}
    shipments: dict[tuple[str, str], dict[str, Any]] = {}
    sku_settings: dict[str, dict[str, int]] = {}
    meta_by_sku: dict[str, dict[str, Any]] = {}

    for row in inv_rows:
        msku = str(row.get("msku") or row.get("sku") or "").strip()
        if not msku:
            continue
        asin = str(row.get("asin") or "").strip()
        erp_sku = str(row.get("sku") or "").strip()
        fulfillable = max(0, int(row.get("fulfillable_qty") or 0))
        inbound = max(0, int(row.get("inbound_qty") or 0))

        prod = (
            product_by_key.get(msku)
            or product_by_key.get(asin)
            or product_by_key.get(erp_sku)
            or {}
        )
        alert = (
            alert_by_key.get(msku)
            or alert_by_key.get(asin)
            or alert_by_key.get(erp_sku)
            or {}
        )
        prof = (
            profile_by_key.get(msku)
            or profile_by_key.get(asin)
            or profile_by_key.get(erp_sku)
            or {}
        )
        name = str(
            row.get("title_cn")
            or prof.get("title_cn")
            or prod.get("title_cn")
            or prod.get("title")
            or alert.get("title_cn")
            or msku
        ).strip()

        inventory[msku] = (name, fulfillable)
        detailed_shipments = shipments_by_msku.get(msku, [])
        if detailed_shipments:
            for idx, shp in enumerate(detailed_shipments, start=1):
                shp_id = str(shp.get("shipment_id") or f"ERP-INB-{msku}-{idx}").strip()
                open_units = max(0, int(shp.get("open_qty") or shp.get("open_units") or 0))
                received_units = max(0, int(shp.get("received_qty") or 0))
                eta = _parse_optional_date(shp.get("latest_eta")) or _parse_optional_date(
                    shp.get("planned_eta")
                )
                shipments[msku, shp_id] = {
                    "open_units": open_units,
                    "received_units": received_units,
                    "eta": eta,
                    "status": str(shp.get("status") or "IN_TRANSIT"),
                    "shipping_method": str(shp.get("shipping_method") or ""),
                    "planned_eta": str(shp.get("planned_eta") or ""),
                    "latest_eta": str(shp.get("latest_eta") or ""),
                    "delay_days": int(shp.get("delay_days") or 0),
                    "discrepancy_qty": int(shp.get("discrepancy_qty") or 0),
                }
        elif inbound > 0:
            shipments[msku, f"ERP-INB-{msku}"] = {
                "open_units": inbound,
                "received_units": 0,
                "eta": None,
                "status": "ERP在途(日期待确认)",
            }

        lead_days = max(
            1, min(365, int(prof.get("lead_time_days") or alert.get("lead_time_days") or 14))
        )
        safety_stock = max(0, int(prof.get("safety_stock") or alert.get("safety_stock") or 30))
        carton_units = max(1, int(prof.get("carton_units") or alert.get("carton_units") or 12))
        minimum_units = max(0, int(prof.get("moq") or alert.get("moq") or 24))
        sku_settings[msku] = {
            "lead_days": lead_days,
            "safety_stock": safety_stock,
            "carton_units": carton_units,
            "minimum_units": minimum_units,
        }
        meta_by_sku[msku] = {
            "asin": asin,
            "supplier_name": str(prof.get("supplier_name") or alert.get("supplier_name") or ""),
            "unit_cost_cny": str(
                prof.get("purchase_cost_cny")
                or alert.get("purchase_cost_cny")
                or prod.get("cost_cny")
                or ""
            ),
            "currency": str(prof.get("currency") or row.get("currency") or ""),
            "sale_price": str(prof.get("sale_price") or ""),
            "unit_gross_profit": str(prof.get("unit_gross_profit") or ""),
            "air_lead_days": prof.get("air_lead_days"),
            "air_freight_per_unit": str(prof.get("air_freight_per_unit") or ""),
            "air_freight_cny": str(prof.get("air_freight_cny") or ""),
            "sea_lead_days": prof.get("sea_lead_days"),
            "sea_freight_per_unit": str(prof.get("sea_freight_per_unit") or ""),
            "sea_freight_cny": str(prof.get("sea_freight_cny") or ""),
            "unit_volume_cuft": str(prof.get("unit_volume_cuft") or ""),
            "lifecycle_stage": str(prof.get("lifecycle_stage") or ""),
            "fc_transfer_qty": int(row.get("fc_transfer_qty") or 0),
            "fc_processing_qty": int(row.get("fc_processing_qty") or 0),
            "unfulfillable_qty": int(row.get("unfulfillable_qty") or 0),
            "overseas_3pl_qty": int(row.get("overseas_3pl_qty") or 0),
            "local_warehouse_qty": int(row.get("local_warehouse_qty") or 0),
            "open_po_qty": int(row.get("open_po_qty") or 0),
            "historical_days_of_supply": row.get("historical_days_of_supply"),
            "aged_181_plus_qty": int(row.get("aged_181_plus_qty") or 0),
            "aged_365_plus_qty": int(row.get("aged_365_plus_qty") or 0),
        }

    sales: dict[tuple[str, date], int] = {}
    sales_30d: dict[tuple[str, date], int] = {}
    promo_days: set[tuple[str, date]] = set()
    sales_start_30d = snapshot_date - timedelta(days=30)
    for row in sales_rows:
        msku = str(row.get("msku") or row.get("sku") or "").strip()
        raw_day = str(row.get("date") or row.get("sales_date") or "").strip()
        if not msku or not raw_day or msku not in inventory:
            continue
        day = date.fromisoformat(raw_day)
        units = max(0, int(row.get("units_sold") or 0))
        if sales_start_30d <= day <= sales_end:
            sales_30d[msku, day] = units
            if int(row.get("promotion_flag") or 0) == 1:
                promo_days.add((msku, day))
        if sales_start <= day <= sales_end:
            sales[msku, day] = units

    history: dict[tuple[str, date], int] = {}
    for row in hist_rows:
        msku = str(row.get("msku") or row.get("sku") or "").strip()
        raw_day = str(row.get("date") or "").strip()
        if not msku or not raw_day or msku not in inventory:
            continue
        day = date.fromisoformat(raw_day)
        is_out = int(row.get("is_stockout_day") or 0) == 1
        qty = 0 if is_out else max(0, int(row.get("ending_fulfillable_qty") or 0))
        history[msku, day] = qty

    zone = ZoneInfo(tz_key)
    now_utc = datetime.now(UTC)
    today_start = datetime.combine(snapshot_date, time.min, zone).astimezone(UTC)
    tomorrow_start = datetime.combine(snapshot_date + timedelta(days=1), time.min, zone).astimezone(
        UTC
    )
    day_seconds = max(1, int((tomorrow_start - today_start).total_seconds()))
    raw_remaining = int((tomorrow_start - now_utc).total_seconds())
    remaining_seconds = max(1, min(day_seconds, raw_remaining))

    workbook: dict[str, Any] = {
        "store": _MARKETPLACE_BY_SITE.get(site, f"Amazon.{site.lower()}"),
        "timezone": tz_key,
        "date": snapshot_date,
        "start": sales_start,
        "end": sales_end,
        "source": source,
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
    }
    if capacity_health is not None:
        workbook["capacity_health"] = capacity_health
    return workbook, history


def fetch_erp_fba_workbook(
    site: str,
    store_id: str,
    settings: WorkspaceSettings | None = None,
    *,
    client: httpx.Client | None = None,
) -> tuple[dict[str, Any], dict[tuple[str, date], int]]:
    """从合规 ERP 拉取 FBA 库存快照、30 日销量与历史断货日记录。"""
    cfg = get_marketplace_config(site)
    clean_store = store_id.strip()
    if not clean_store:
        raise ErpSyncError("店铺 ID 不能为空。")

    ws = settings or get_settings()
    base_url = _normalize_base_url(ws.erp_base_url or "http://127.0.0.1:8000")

    owns_client = client is None
    http_client = client or httpx.Client(timeout=10.0)
    try:
        auth_resp = http_client.post(
            f"{base_url}/api/erp/v1/auth/token",
            json={"app_key": ws.erp_app_id, "app_secret": ws.erp_app_secret},
        )
        auth_resp.raise_for_status()
        auth_payload = auth_resp.json()
        auth_data = auth_payload.get("data", auth_payload)
        token = str(auth_data.get("access_token") or "").strip()
        header_name = str(auth_data.get("token_header_name") or "X-Access-Token").strip()
        if not token:
            raise ErpSyncError("ERP 鉴权未返回有效 access_token。")
        headers = {header_name: token}

        inv_rows = _paginate_list(
            http_client,
            base_url,
            "/api/erp/v1/fba/inventory-snapshot",
            headers,
            {"site": cfg.site, "store_id": clean_store},
            page_size=50,
        )
        if not inv_rows:
            raise ErpSyncError(
                f"ERP 站点 {cfg.site} 店铺 {clean_store} 返回 0 条库存快照，"
                "请先改用【上传 5 表工作簿 (.xlsx)】保底入口。"
            )

        raw_snap = str(inv_rows[0].get("snapshot_date") or "").strip()
        snapshot_date = date.fromisoformat(raw_snap) if raw_snap else site_today(cfg.site)
        sales_end = snapshot_date - timedelta(days=1)
        sales_start = snapshot_date - timedelta(days=7)
        sales_start_30d = snapshot_date - timedelta(days=30)

        sales_rows = _paginate_list(
            http_client,
            base_url,
            "/api/erp/v1/fba/daily-sales",
            headers,
            {
                "site": cfg.site,
                "store_id": clean_store,
                "start_date": sales_start_30d.isoformat(),
                "end_date": sales_end.isoformat(),
            },
            page_size=200,
        )
        hist_rows = _paginate_list(
            http_client,
            base_url,
            "/api/erp/v1/fba/daily-inventory-history",
            headers,
            {
                "site": cfg.site,
                "store_id": clean_store,
                "start_date": (sales_start_30d - timedelta(days=1)).isoformat(),
                "end_date": sales_end.isoformat(),
            },
            page_size=200,
        )

        # 辅助增强：拉取货件明细、供应链主档、商品档案、补货建议与库容健康（非致命，失败降级）
        scope_params = {"site": cfg.site, "store_id": clean_store}
        inbound_rows = _safe_optional_list(
            http_client, base_url, "/api/erp/v1/fba/inbound-shipments", headers, scope_params
        )
        profiles = _safe_optional_list(
            http_client, base_url, "/api/erp/v1/fba/sku-supply-profiles", headers, scope_params
        )
        products = _safe_optional_list(http_client, base_url, "/api/erp/v1/products", headers)
        alerts = _safe_optional_list(
            http_client, base_url, "/api/erp/v1/procurement/replenish-alerts", headers
        )
        capacity_health = _safe_optional_dict(
            http_client, base_url, "/api/erp/v1/fba/capacity-health", headers, scope_params
        )
    except ErpSyncError:
        raise
    except Exception as exc:
        raise ErpSyncError(
            f"连接 ERP 服务 ({base_url}) 失败：{exc}。请改用【上传 5 表工作簿 (.xlsx)】保底入口。"
        ) from exc
    finally:
        if owns_client:
            http_client.close()

    return _assemble_erp_workbook(
        site=cfg.site,
        tz_key=cfg.timezone.key,
        snapshot_date=snapshot_date,
        sales_start=sales_start,
        sales_end=sales_end,
        source="erp",
        inv_rows=inv_rows,
        sales_rows=sales_rows,
        hist_rows=hist_rows,
        inbound_rows=inbound_rows,
        products=products,
        alerts=alerts,
        profiles=profiles,
        capacity_health=capacity_health,
    )
