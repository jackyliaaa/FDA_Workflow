# HANDOFF.md — 最近一次开发交接上下文

> 交接时间：2026-12-12 14:27 (Asia/Shanghai) · 交接方：**Antigravity** · 接手方：**Codex / Antigravity**

## 1. 本次任务目标

1. 移除复盘页面的「每日审批与拦截趋势」与「动作构成」两块图表及对应前端 JS/CSS；
2. 在 100% 保留 PPC 与 FBA 全部现用功能与安全护栏的前提下，对 `shared/` 与 `agents/` 进行架构级去重精简并清理孤立模块；
3. 在 PPC 设置中心补齐「🏷️ 商品属性卡」在线维护（CRUD）、模板下载与 CSV/Excel/MD 批量导入能力；
4. 补齐「运营权限受限自动转交主管二级审批」全链路（低库存提词/高花费否词/大幅降价自动转交，关闭自动推群、仅私聊推送固定主管 `open_id`、飞书卡片点击后原地回刷状态）。

## 2. 本次修改 / 新增文件清单

- **清理孤立模块**：删除 `shared/multimodal/`、`shared/domain_rules/pii.py`、`shared/dify_sync/mcp_server.py`，同步精简 `tests/test_enterprise_parity.py`；
- **公共层抽取与去重（`shared/`）**：
  - 新增 `shared/llm.py`（统一主备大模型调用、`is_valid_llm_key`、`strip_think_tags` 与故障秒切）；
  - 重构 `shared/feishu_push/cards.py`（抽离 `_banner_md` / `_card_shell`）与 `shared/erp_clients/lingxing_client.py`（`submit_ad_actions` 复用 `submit_negative_keyword`）。
- **PPC 核心去重与前端精简（`agents/ad_neg_keywords/`）**：
  - `agents/ad_neg_keywords/qa_assistant.py`：复用 `shared.llm.chat_with_fallback`；
  - `agents/ad_neg_keywords/decision_store.py` & `agents/ad_neg_keywords/tools_api.py`：抽离 `extract_breaker_metrics`、`execute_live_approved_action`、`_parse_upload_or_400`，统一飞书回调、网页审批、批量提交与多活动回滚逻辑；
  - `agents/ad_neg_keywords/db.py`：抽离 `_norm_filter`、`_pct`、`_query_filtered_decisions` 消除 ROI 与复盘看板查询重复；新增 `product_cards` 表及 `upsert_product_card`/`list_product_cards`/`delete_product_card`；
  - `agents/ad_neg_keywords/product_cards.py` & `models.py`：新增 `ProductCardUpsertRequest`、`merge_product_cards`、`parse_product_cards_file`（支持 CSV/XLSX/MD 与欧站 `€19,99` 售价解析）、`build_product_cards_template_csv`；
  - `agents/ad_neg_keywords/tools_api.py`：巡检流水线自动合并数据库商品属性卡，并新增 `/enterprise/product-cards`、`/template`、`/import`、`DELETE /{asin}` 接口；
  - `agents/ad_neg_keywords/web/index.html`：移除复盘「每日审批与拦截趋势」与「动作构成」图表、移除死 CSS 选择器，并在设置中心新增「🏷️ 商品属性卡」在线维护与批量导入页签；
  - `shared/feishu_push/app_bot.py` & `cards.py` & `shared/config.py`：支持 `receive_id_type="open_id"` 私聊推卡；新增 `build_escalation_feishu_card`（支持 `pending` / `approved` / `rejected` 原地回刷状态）；新增 `PPC_DEFAULT_MANAGER_NAME` / `PPC_DEFAULT_MANAGER_OPEN_ID`；
  - `agents/ad_neg_keywords/execution_guard.py`、`db.py`、`decision_store.py`、`models.py`、`tools_api.py`、`web/index.html`：区分硬熔断（有单禁否）与可转交主管熔断，新增 `approval_escalations` 表、`/enterprise/escalations` 与 `/review` 接口、网页「📨 待主管二级审批转交单」队列；关闭自动推群，仅私聊固定主管 `open_id` 且屏蔽 `pytest` 真实发卡；
  - `tests/test_ppc_enterprise_fixes.py`：新增 `test_fix_19`、`test_fix_20`（XLSX/MD/巡检联动）与 `test_fix_21`（二级审批转交、多店铺隔离、无推群校验与卡片回刷）。
- **FBA 后端与前端去重（`agents/fba_stock_alert/`）**：
  - `agents/fba_stock_alert/qa_assistant.py`：复用 `shared.llm.chat_with_fallback`；
  - `agents/fba_stock_alert/forecast_store.py`：抽离 `_exec` 统一 SQLite 连接与游标生命周期；
  - `agents/fba_stock_alert/web/forecast.html`：清理已下线模块遗留的死 CSS 选择器。
- **交接文档**：`.agent/HANDOFF.md`、`.agent/PROGRESS.md`。

## 3. 核心实现内容

- 生产代码总行数从 `17,985` 行精简至 `17,575` 行（`shared/` `3,220 -> 2,886`，`agents/` `14,765 -> 14,689`），核心风控、熔断、多店铺隔离与大模型调用逻辑实现单点维护；
- 复盘页面聚焦 4 张核心 KPI 卡片与多维明细页签，去除了「周报摘要」「执行闭环率」「累计审批」「每日审批」「动作构成」。

## 4. 实际测试与验证结果

- `.\.venv\Scripts\ruff.exe check .` → `All checks passed!`（0 error）
- `.\.venv\Scripts\mypy.exe shared agents` → `Success: no issues found in 51 source files`（0 issue）
- `.\.venv\Scripts\pytest.exe -q` → **113 passed in 37.00s**（0 failed，含 `test_fix_19` / `test_fix_20` / `test_fix_21` 全量用例）
- 本地 `8100` 服务与 `feishu_callback_server.py` 均已重启并实测 `/`、`/enterprise/product-cards`、`/enterprise/escalations` 返回 HTTP 200。

## 5. 未解决问题与风险

- 暂无阻塞问题；若需进一步把代码量压缩 50% 左右，需进一步拆分/精简 `tools_api.py`（当前 1,968 行）、`db.py` 与前端单文件页面，或在业务确认后裁剪非核心功能。

## 6. 下一步行动计划

1. 在浏览器强刷新 `http://localhost:8100/` 确认复盘页布局；
2. 按需将本轮精简与复盘页更新提交至 GitHub `origin/main`。
