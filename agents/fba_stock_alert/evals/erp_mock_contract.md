# FBA 断货预警外部 ERP 接口契约与演示数据说明

> 注：本地工作区已摘除 `/api/mock-erp/v1/*` 伪 ERP HTTP 服务，演示模式（`/api/v1/fba-stock-alert/forecast/demo`）由 `agents/fba_stock_alert/demo_data.py` 直接提供只读演示工作簿；外部合规 ERP 对接继续使用以下接口契约。

## 1. 鉴权与分页规范

- **鉴权**：`POST /api/erp/v1/auth/token` 传入 `.env` 中 `ERP_APP_ID` / `ERP_APP_SECRET` 换取 `access_token`，通过 `X-Access-Token` 请求头调用只读接口。
- **分页与店铺隔离**：统一返回 `{"code": 0, "msg": "ok", "total": <总条数>, "page": <当前页>, "page_size": <每页条数>, "data": {"list": [...]}}`，按 `(site, store_id)` 严格隔离。

## 2. 外部 ERP 只读接口清单

- **必选核心接口**：
  - `GET /api/erp/v1/fba/inventory-snapshot`：库存快照（含 `fulfillable_qty`、`inbound_qty` 及可选分层库存/超龄/供货天数）。
  - `GET /api/erp/v1/fba/daily-sales`：30 天逐日销量（含 `units_sold`、`promotion_flag`）。
  - `GET /api/erp/v1/fba/daily-inventory-history`：历史期末可售库存（含 `ending_fulfillable_qty`、`is_stockout_day`）。
- **可选增强接口（失败自动降级）**：
  - `GET /api/erp/v1/fba/inbound-shipments`：单票货件明细（`planned_eta`、`latest_eta`、`delay_days`、`discrepancy_qty`）。
  - `GET /api/erp/v1/fba/sku-supply-profiles` / `GET /api/erp/v1/products` / `GET /api/erp/v1/procurement/replenish-alerts`：供应商、装箱数、MOQ、真实空/海运费与单件毛利。
  - `GET /api/erp/v1/fba/capacity-health`：IPI 分数与站点库容余量。
