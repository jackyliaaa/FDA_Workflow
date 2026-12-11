# HANDOFF.md — 最近一次开发交接上下文

> 交接时间：2026-12-12 04:46 (Asia/Shanghai) · 交接方：**Antigravity** · 接手方：**Codex / Antigravity**

## 1. 本次任务目标

精简工作区智能体结构，删除「工具箱总览」门户及「买家售后助手」「Listing 优化」「单 SKU 毛利核算」三个 Agent，仅保留 **PPC 搜索词巡检**（`agents/ad_neg_keywords/`）与 **FBA 断货预警**（`agents/fba_stock_alert/`）两个核心 Agent，并将 `GET /` 直接指向 PPC 搜索词巡检工作台。

## 2. 本次修改 / 新增文件清单

- **已删除目录与测试**：
  - `agents/buyer_support/`、`agents/listing_optimizer/`、`agents/sku_profit_audit/`、`shared/web/`（`toolbox.html`）
  - `tests/test_buyer_support.py`、`tests/test_listing_optimizer.py`、`tests/test_sku_profit_audit.py`
- **后端入口、调度器与配置**：
  - `shared/api_entry.py`：移除 3 个已删除 Agent 的路由/导入与 `/toolbox`、`GET /` 直接服务 PPC 搜索词巡检工作台，`/api/v1/workspace/toolbox-summary` 精简为双 Agent（`agent_count=2`）；
  - `shared/multi_agent_scheduler.py`：移除 `sku_profit_audit` 调度逻辑，仅保留 `run_fba_scheduled_job` 与 `--agent {all,fba}`；
  - `shared/config.py`、`.env.example`：移除已删除 3 个 Agent 的 Dify API Key / Dataset ID 配置项。
- **前端侧边栏（仅保留双 Agent 导航）**：
  - `agents/ad_neg_keywords/web/index.html`、`agents/fba_stock_alert/web/forecast.html`、`agents/fba_stock_alert/web/index.html`：移除「工具箱总览」「买家售后助手」「Listing 合规优化」「单 SKU 毛利核算」导航项。
- **测试与交接文档**：
  - `tests/test_ad_neg_keywords.py`、`tests/test_enterprise_modules.py`、`tests/test_enterprise_parity.py`：更新路由与双 Agent 契约校验；
  - `.agent/HANDOFF.md`、`.agent/PROGRESS.md`。

## 3. 核心实现内容

- `GET /`、`/ppc`、`/ad-neg-keywords` 统一返回 PPC 搜索词巡检工作台；`GET /fba-stock-alert` 与 `/fba-stock-alert/coverage` 保留 FBA 断货预警与双表覆盖巡检；
- `/toolbox`、`/buyer-support`、`/listing-optimizer`、`/sku-profit-audit` 全部下线并返回 HTTP 404；
- 保留 `shared/enterprise_auth.py`、`shared/dify_sync/client.py`、`shared/domain_rules/pii.py`、`shared/multimodal/` 与 FBA 定时调度器，确保 PPC 与 FBA 全部既定能力、护栏、黑/白底切换与 Bad Case 设置迁移完好无损。

## 4. 实际测试与验证结果

1. **静态门禁与全量自动化测试（全部真实本地执行通过）**：
   - `.\.venv\Scripts\ruff.exe check .` → `All checks passed!`（0 error）
   - `.\.venv\Scripts\mypy.exe shared agents` → `Success: no issues found in 53 source files`（0 issue）
   - `.\.venv\Scripts\pytest.exe -q` → **109 passed in 29.46s**（0 failed）
2. **本地 8100 服务重启与实时 HTTP 冒烟验证**：
   - `GET /`、`GET /ppc`、`GET /fba-stock-alert` 均返回 HTTP 200；
   - `GET /toolbox`、`/buyer-support`、`/listing-optimizer`、`/sku-profit-audit` 均返回 HTTP 404；
   - `GET /api/v1/workspace/toolbox-summary` 返回 `agent_count: 2`（`['ppc', 'fba']`）。
3. **待人工确认 / 未测项**：
   - 本次仅清理本地代码与服务路由；如本地 Dify Console 中不再需要对应工作流应用，可按需手动清理。

## 5. 未解决问题与风险

- 暂无阻塞问题；工作区当前包含近期未提交改动，待评审后分批提交 Git。

## 6. 下一步行动计划

1. 评审并分批提交当前工作区改动至 GitHub；
2. 继续围绕 PPC 搜索词巡检与 FBA 断货预警开展业务联调与迭代。
