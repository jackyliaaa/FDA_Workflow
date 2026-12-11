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
    "DE": "Amazon.de",
    "JP": "Amazon.co.jp",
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
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    prev_page: list[dict[str, Any]] | None = None
    for page in range(1, 21):
        resp = client.get(
            f"{base_url}{path}",
            params={**params, "page": page, "page_size": page_size},
            headers=headers,
        )
        resp.raise_for_status()
        payload = resp.json()
        items = [x for x in (payload.get("data", {}).get("list", []) or []) if isinstance(x, dict)]
        if not items or items == prev_page:
            break
        rows.extend(items)
        if len(items) < page_size:
            break
        prev_page = items
    return rows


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


def fetch_erp_fba_workbook(
    site: str,
    store_id: str,
    settings: WorkspaceSettings | None = None,
    *,
    client: httpx.Client | None = None,
) -> tuple[dict[str, Any], dict[tuple[str, date], int]]:
    """从合规 ERP 拉取 FBA 库存快照、近 7 日销量与历史断货日记录。"""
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

        sales_rows = _paginate_list(
            http_client,
            base_url,
            "/api/erp/v1/fba/daily-sales",
            headers,
            {
                "site": cfg.site,
                "store_id": clean_store,
                "start_date": sales_start.isoformat(),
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
                "start_date": (sales_start - timedelta(days=1)).isoformat(),
                "end_date": sales_end.isoformat(),
            },
            page_size=200,
        )

        # 辅助增强：拉取商品档案与补货建议（非致命，失败降级）
        products = _safe_optional_list(http_client, base_url, "/api/erp/v1/products", headers)
        alerts = _safe_optional_list(
            http_client, base_url, "/api/erp/v1/procurement/replenish-alerts", headers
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

    product_by_key: dict[str, dict[str, Any]] = {}
    for p in products:
        for key_name in ("asin", "sku", "msku"):
            val = str(p.get(key_name) or "").strip()
            if val:
                product_by_key[val] = p

    alert_by_key: dict[str, dict[str, Any]] = {}
    for a in alerts:
        for key_name in ("asin", "sku", "msku"):
            val = str(a.get(key_name) or "").strip()
            if val and val not in alert_by_key:
                alert_by_key[val] = a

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
            product_by_key.get(asin)
            or product_by_key.get(erp_sku)
            or product_by_key.get(msku)
            or {}
        )
        alert = alert_by_key.get(asin) or alert_by_key.get(erp_sku) or alert_by_key.get(msku) or {}
        name = str(
            row.get("title_cn")
            or prod.get("title_cn")
            or prod.get("title")
            or alert.get("title_cn")
            or msku
        ).strip()

        inventory[msku] = (name, fulfillable)
        if inbound > 0:
            shipments[msku, f"ERP-INB-{msku}"] = {
                "open_units": inbound,
                "received_units": 0,
                "eta": None,
                "status": "ERP在途(日期待确认)",
            }

        lead_days = max(1, min(365, int(alert.get("lead_time_days") or 14)))
        safety_stock = max(0, int(alert.get("safety_stock") or 30))
        sku_settings[msku] = {
            "lead_days": lead_days,
            "safety_stock": safety_stock,
            "carton_units": 12,
            "minimum_units": 24,
        }
        meta_by_sku[msku] = {
            "asin": asin,
            "supplier_name": str(alert.get("supplier_name") or ""),
            "unit_cost_cny": str(alert.get("purchase_cost_cny") or prod.get("cost_cny") or ""),
        }

    sales: dict[tuple[str, date], int] = {}
    for row in sales_rows:
        msku = str(row.get("msku") or row.get("sku") or "").strip()
        raw_day = str(row.get("date") or row.get("sales_date") or "").strip()
        if not msku or not raw_day or msku not in inventory:
            continue
        day = date.fromisoformat(raw_day)
        if sales_start <= day <= sales_end:
            sales[msku, day] = max(0, int(row.get("units_sold") or 0))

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

    zone = ZoneInfo(cfg.timezone.key)
    now_utc = datetime.now(UTC)
    today_start = datetime.combine(snapshot_date, time.min, zone).astimezone(UTC)
    tomorrow_start = datetime.combine(snapshot_date + timedelta(days=1), time.min, zone).astimezone(
        UTC
    )
    day_seconds = max(1, int((tomorrow_start - today_start).total_seconds()))
    raw_remaining = int((tomorrow_start - now_utc).total_seconds())
    remaining_seconds = max(1, min(day_seconds, raw_remaining))

    workbook: dict[str, Any] = {
        "store": _MARKETPLACE_BY_SITE.get(cfg.site, f"Amazon.{cfg.site.lower()}"),
        "timezone": cfg.timezone.key,
        "date": snapshot_date,
        "start": sales_start,
        "end": sales_end,
        "source": "erp",
        "captured_at": now_utc.isoformat(timespec="milliseconds"),
        "remaining_seconds": remaining_seconds,
        "day_seconds": day_seconds,
        "inventory": inventory,
        "sales": sales,
        "shipments": shipments,
        "settings": sku_settings,
        "meta_by_sku": meta_by_sku,
    }
    return workbook, history
