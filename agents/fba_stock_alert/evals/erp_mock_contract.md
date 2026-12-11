# FBA 断货预警测试数据与 Mock ERP 接口契约

## 1. 同店铺同站点脱敏测试报表（离线保底验证）

- **站点 / 店铺 / 时区**：`US` / `ST-AMZ-US-01` / `America/Los_Angeles`
- **快照日期（`reference_date`）**：`2026-12-10`（与当前美西站点自然日对齐）
- **逐日销量与历史库存窗口**：`2026-11-10` 至 `2026-12-09`（快照日前完整 30 个自然日）
- **生成文件清单**（CSV 与 XLSX 数据完全一致）：
  - 库存快照 CSV：`agents/fba_stock_alert/evals/samples/us_store01_fba_inventory_2026-12-10.csv`
  - 库存快照 XLSX：`agents/fba_stock_alert/evals/samples/us_store01_fba_inventory_2026-12-10.xlsx`
  - 逐日销量与库存 CSV：`agents/fba_stock_alert/evals/samples/us_store01_fba_daily_sales_2026-11-10_to_2026-12-09.csv`
  - 逐日销量与库存 XLSX：`agents/fba_stock_alert/evals/samples/us_store01_fba_daily_sales_2026-11-10_to_2026-12-09.xlsx`

### 人工核实对照基准（8 个 MSKU）

| MSKU | ASIN | 可售 / 在途 | 有效天数 (7天 / 30天) | 加权日均 | 可售覆盖 / 含在途 | 人工预期判定 |
| --- | --- | --- | --- | --- | --- | --- |
| `US-EARBUD-PRO-BLK` | `B09X8899AA` | `0 / 300` | `5 / 23`（剔除 5 断货+2 大促） | `12` | `0.00 天 / 25.00 天` | **已断货** (`stockout`) |
| `US-MECHKB-75-WHT` | `B09K7755BB` | `180 / 400` | `5 / 25`（近7天日均10，30天日均8） | `9.2` | `19.56 天 / 63.04 天` | **高危** (`high`，<25天) |
| `US-MONITOR-ARM-BLK` | `B09M2233HH` | `60 / 0` | `0 / 23`（近7天刚补货期末可售为0） | `--` | `-- / --` | **待核对** (`review`) |
| `US-WEBCAM-4K-BLK` | `B09W9900GG` | `110 / 50` | `7 / 27`（缺失 `11-20`~`11-22` 共3天） | `--` | `-- / --` | **待核对** (`review`) |
| `US-USBHUB-7IN1-GRY` | `B09H1122CC` | `125 / 100` | `7 / 30`（日均 5 件） | `5` | `25.00 天 / 45.00 天` | **关注补货** (`watch`，下边界25天) |
| `US-DESKLAMP-LED-SLV` | `B09L3344DD` | `210 / 0` | `7 / 29`（1天大促35件已剔除，日均6） | `6` | `35.00 天 / 35.00 天` | **关注补货** (`watch`，上边界35天) |
| `US-CABLE-USBC-2M` | `B09C7788FF` | `95 / 0` | `7 / 30`（连续30天有货但销量为0） | `0` | `-- / --` | **无动销** (`no_sales`) |
| `US-LAPTOPSTD-ALU-SLV` | `B09S5566EE` | `420 / 120` | `5 / 25`（近7天日均8，30天日均10） | `8.8` | `47.72 天 / 61.36 天` | **正常** (`normal`，>35天) |

---

## 2. 模拟 ERP 接口说明（领星兼容 Mock ERP）

- **ERP 名称**：领星风格本地模拟 ERP（`Cross-Border Mock ERP`，运行地址由 `.env` 中 `ERP_BASE_URL` 指定，默认 `http://127.0.0.1:8000`）。
- **鉴权方式**：先通过 `POST /api/erp/v1/auth/token` 传入 `.env` 中的 `ERP_APP_ID` / `ERP_APP_SECRET` 换取临时 `access_token`，再通过 `X-Access-Token` 请求头调用以下 3 个只读接口（严禁在代码或文档中硬编码凭据）。
- **分页与店铺隔离规范**：
  - 统一返回外层格式 `{"code": 0, "msg": "ok", "total": <总条数>, "page": <当前页>, "page_size": <每页条数>, "data": {"list": [...]}}`；
  - 所有接口均强制要求 `site` 与 `store_id` 必传并按 `(site, store_id)` 严格隔离（已预置 `US / ST-AMZ-US-01` 8 个 MSKU 与 `DE / ST-AMZ-DE-02` 1 个对照 MSKU）。

### 2.1 库存快照接口：`GET /api/erp/v1/fba/inventory-snapshot`
- **入参**：`site`（必填）、`store_id`（必填）、`snapshot_date`（可选 `YYYY-MM-DD`）、`page`（默认 1）、`page_size`（默认 20，最大 100）。
- **脱敏响应样例（单条 `data.list[0]`）**：
```json
{
  "site": "US",
  "store_id": "ST-AMZ-US-01",
  "snapshot_date": "2026-12-10",
  "msku": "US-EARBUD-PRO-BLK",
  "asin": "B09X8899AA",
  "sku": "CB-EARBUD-PRO-BLK",
  "fulfillable_qty": 0,
  "inbound_qty": 300,
  "reserved_qty": 0,
  "warehouse_id": "WH-FBA-US-ONT8",
  "currency": "USD"
}
```

### 2.2 逐日销量接口：`GET /api/erp/v1/fba/daily-sales`
- **入参**：`site`（必填）、`store_id`（必填）、`start_date`、`end_date`、`msku`（可选）、`page`（默认 1）、`page_size`（默认 100，最大 500）。
- **脱敏响应样例（单条 `data.list[0]`）**：
```json
{
  "site": "US",
  "store_id": "ST-AMZ-US-01",
  "date": "2026-11-10",
  "msku": "US-EARBUD-PRO-BLK",
  "asin": "B09X8899AA",
  "units_sold": 12,
  "promotion_flag": 0,
  "order_count": 12
}
```

### 2.3 历史期末可售库存接口：`GET /api/erp/v1/fba/daily-inventory-history`
- **说明**：独立于销量接口，用于核对每日 `ending_fulfillable_qty` 以剔除断货日（`is_stockout_day=1`）。
- **入参**：`site`（必填）、`store_id`（必填）、`start_date`、`end_date`、`msku`（可选）、`page`（默认 1）、`page_size`（默认 100，最大 500）。
- **脱敏响应样例（单条 `data.list[0]`）**：
```json
{
  "site": "US",
  "store_id": "ST-AMZ-US-01",
  "date": "2026-11-10",
  "msku": "US-EARBUD-PRO-BLK",
  "asin": "B09X8899AA",
  "ending_fulfillable_qty": 240,
  "ending_inbound_qty": 300,
  "is_stockout_day": 0
}
```
