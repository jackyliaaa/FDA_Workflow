# PROGRESS.md — 已完成功能与当前开发状态

> 最后核对时间：2026-12-11

## 1. 已完成并通过单元测试/Mock 验证的功能

### 1.1 公共底座（`shared/`）
- [x] `shared/config.py`：统一读取 `.env`（含 PPC 调度、飞书应用、FBA 独立通知等配置项）。
- [x] `shared/excel_parsers/search_term_parser.py`：多编码探测（`UTF-8-SIG` / `CP1252` / `CP932` / `GBK`）、欧站逗号小数清洗、空白花费/小数点击/负数金额拒收、损坏 `.xlsx` 转 HTTP 400、`.xls` 明确拒绝提示、美站 `10.123` 防误判。
- [x] `shared/domain_rules/`：站点时区与归因截止日、全 `Decimal` 指标计算、UTF-8 字节长度校验、`to_simplified_chinese()` 简体化。
- [x] `shared/erp_clients/lingxing_client.py`：Mock/Live 双模式、AccessToken 内存缓存、`_safe_live_list` 多页防截断、全 `Decimal` 出价调整、辅助接口失败降级记录。
- [x] `shared/feishu_push/`：`FeishuAppBot`（Token 缓存、发送/更新卡片、群列表）、Card JSON 2.0 单站与全站点折叠卡片、Webhook 推送。
- [x] `shared/api_entry.py`：统一 FastAPI 入口，已同时挂载 PPC 工作台（`/`）与 FBA 断货预警看板（`/fba-stock-alert`）。

### 1.2 场景一：亚马逊 PPC 搜索词巡检（`agents/ad_neg_keywords/`）
- [x] 核心确定性计算内核（`engine.py`、`ngram_analyzer.py`、`erp_context.py`、`product_cards.py`）。
- [x] 主备大模型语义五分类与规则兜底（`semantic_classifier.py`，客户端连接池复用、降价幅度 `[-50, -1]` 硬约束）。
- [x] 企业级全功能闭环：SQLite WAL 存储（`db.py`）、策略与大促保护模式（`enterprise_service.py`）、二次安全熔断器（`execution_guard.py`）、飞书 SSO 回调与服务端 Session 鉴权、多店铺 `store_id` 路由隔离、多币种独立 ROI、审批过滤 Bulk 导出与批次追溯、一键撤销回滚（含 `old_bid` 恢复）。
- [x] 全中文企业级 Web 工作台（`agents/ad_neg_keywords/web/index.html`）与近期全面代码审核 P0(3)/P1(6)/P2(4) 全部修复。
- [x] 飞书 WebSocket 长连接回调服务（`feishu_callback_server.py`，含回调熔断与权限校验）及跨平台每日定时调度器（`scheduler.py`）。

### 1.3 场景二：FBA 断货预警 Agent 首版（`agents/fba_stock_alert/`，Codex 搭建）
- [x] 双表接入解析与数据质量校验（`reports.py`）。
- [x] 有效日均销量（剔除断货日与大促日，7 天 60% + 30 天 40%）与可售/含在途覆盖天数分级（`analysis.py`）。
- [x] 独立看板 `/fba-stock-alert`、Mock 演示、CSV 模板下载、飞书卡片预览与 CLI 批处理（`tools_api.py`、`service.py`、`cli.py`）。
- [x] 8 个完整场景脱敏测试报表（CSV/XLSX，`agents/fba_stock_alert/evals/samples/`）及 Mock ERP 三接口（`inventory-snapshot`、`daily-sales`、`daily-inventory-history`）已实测通过。

## 2. 已真实联调验证（非 Mock）

- **Dify Workflow 联调**：私有化 Dify（`http://localhost`，工作流 `workflow.yml`）改用 `x-www-form-urlencoded` 后，三站带双引号金额 CSV（US `$1,099.80`、DE `19,99 €`、JP `￥1,999`）与 FastAPI 直传实现 100% 数值对齐。
- **飞书自建应用推卡**：真实群卡片推送成功（绿色顶栏、无黑灰底涂抹、交互按钮可用）。
- **40 条脱敏样本金标评测**（`agents/ad_neg_keywords/evals/last_eval_report.json`）：确定性数值 `40/40 (100.0%)`，决策 `39/40 (97.5%)`，德/日中文直译覆盖 `12/12`（注：本次全面修复后未重跑外部真实 LLM 评测）。
- **本地 8100 HTTP 接口实测**：`/`、`/health`、`/api/v1/ad-neg-keywords/enterprise/strategy`、`/decisions/recent`、`/enterprise/roi`、`/enterprise/routing` 实测返回 HTTP 200。

## 3. 当前待确认与未完成状态

- **Git 状态**：已按 `shared`、`ad_neg_keywords`、`fba_stock_alert`、`AGENTS.md + .agent` 拆分为 4 个干净提交，变基同步远端 `origin/main` 后推送至 GitHub（`.env`、`logs/`、`outputs/` 等敏感与运行产物均未入库）。
- **质量门禁状态（2026-12-11 实测）**：
  - `uv run ruff check .` → `All checks passed!`
  - `uv run ruff format --check .` → 66 files already formatted，1 个未动业务文件待格式化（`shared/excel_parsers/search_term_parser.py`，本轮严格未触碰）
  - `uv run mypy shared agents` → `Success: no issues found in 41 source files`
  - `uv run pytest -q` → **52 passed**（含 PPC 24 + 企业级 10 + FBA 5 + 底座 11 + 骨架 2）
