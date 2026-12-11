# HANDOFF.md — 最近一次开发交接上下文

> 交接时间：2026-12-11 13:33 (Asia/Shanghai) · 交接方：**Antigravity** · 接手方：**Codex / Antigravity**

## 1. 本次任务目标

将当前工作区全部已完成代码（`shared/`、`agents/ad_neg_keywords/`、`agents/fba_stock_alert/`）与跨 Agent 交接体系（`AGENTS.md`、`.agent/*.md`）按模块拆分为 4 个干净 Git 提交，变基同步 `origin/main` 后推送至 GitHub 主仓。

## 2. 本次修改 / 新增文件清单

- 更新交接状态：[`.agent/TASKS.md`](./TASKS.md)（标记 T-001 完成）、[`.agent/PROGRESS.md`](./PROGRESS.md)、[`.agent/HANDOFF.md`](./HANDOFF.md)
- 按模块拆分提交范围（4 个 commit）：
  1. `feat(shared): build cross-border FDE shared foundation and API entry`
  2. `feat(ad_neg_keywords): deliver enterprise PPC search term inspection agent`
  3. `feat(fba_stock_alert): add FBA stockout alert v1 with eval samples and mock ERP contract`
  4. `docs(agent): establish Codex/Antigravity persistent context and handoff protocol`

## 3. 当前项目核心实现状态（接手前必读）

1. **PPC 搜索词巡检 Agent（`agents/ad_neg_keywords/`）**：
   - 上一轮已完成全仓代码审核发现的 **P0(3) / P1(6) / P2(4) 全部修复**：包括修复 `web/index.html` `apiJson()` 路径前缀跳过导致 404 的回归、前端接管飞书 SSO 与传递 `X-Session-Token`、Web 与飞书回调均接入真实指标二次熔断器、全入口生效全局大促策略、多店铺 `routing_rules` 联合唯一约束、`idx_decisions_card_item_active` 允许回滚后重审、出价全链路 `Decimal`（移除 `float()`）及回滚透传 `old_bid`、ERP Token 缓存与分页防截断等。
2. **FBA 断货预警 Agent（`agents/fba_stock_alert/`，Codex 首版新增）**：
   - 已挂载至 `shared/api_entry.py`（页面 `/fba-stock-alert`，接口 `/api/v1/fba-stock-alert/*`），支持离线双表解析、有效日均销量与覆盖天数判级、Mock 演示、模板下载、飞书预览与 CLI 推送。
3. **当前工作区未提交现状**：
   - 工作区基于 `main (f239743)` 存在大量未提交代码（同时包含 Antigravity 与 Codex 的成果）。接手时请勿覆盖任何未提交改动。

## 4. 实际测试与验证结果

- **FBA 离线分析与 8100 线上接口实测**：
  - `POST http://127.0.0.1:8100/api/v1/fba-stock-alert/analyze`（CSV 与 XLSX 双格式，`site=US`、`store=ST-AMZ-US-01`、`reference_date=2026-12-10`）→ 均返回 HTTP 200，`counts={'stockout': 1, 'high': 1, 'review': 2, 'watch': 2, 'no_sales': 1, 'normal': 1}`，8 个 MSKU 覆盖天数与状态 100% 命中人工基准。
- **Mock ERP 新接口实测（端口 8000）**：
  - `GET /api/erp/v1/fba/inventory-snapshot`：US 分页返回 200 (`total=8`)，DE 对照店铺返回 200 (`total=1`)，店铺隔离生效；
  - `GET /api/erp/v1/fba/daily-sales`：返回 200 (`total=237`)；
  - `GET /api/erp/v1/fba/daily-inventory-history`：返回 200 (`total=237`)。
- **Git 与远端同步**：4 个拆分提交 + `git rebase origin/main` + `git push origin main` 已完成，零敏感文件入库。
- **代码质量与回归门禁**：`uv run ruff check .` 与 `uv run pytest tests/test_workspace_layout.py -q` 通过；全量 `uv run pytest -q` 已于上一轮通过 **52 passed**。

## 5. 当前运行环境与未解决问题

- **本地后台守护服务快照**（上一轮启动并保持运行）：
  - `127.0.0.1:8000`：本地 Mock ERP 测试服务
  - `127.0.0.1:8100`：统一 FastAPI 工具内核与工作台（`/health` 在线）
  - 飞书 WebSocket 长连接回调服务（`feishu_callback_server.py`）
  - PPC 每日定时调度器（`scheduler.py`，每日 `08:30 Asia/Shanghai`）
- **Windows 环境注意**：本机 `uv` 位于用户 Python Scripts 目录，在 PowerShell 5.1 中执行 `uv` 前需先将该目录加入 `$env:PATH`。
- **已知待解决问题**：
  1. 整个仓库改动均未提交 Git，需要尽快按模块拆分提交；
  2. PPC 工作台左侧菜单的「FBA 断货预警」仍显示 `规划中` 尚未链接跳转至 `/fba-stock-alert`；
  3. 领星 JP 站实盘 0 行问题、`APP_ENV=production` 真实飞书 SSO 与实盘写入误否率待生产联调验收；
  4. `agents/ad_neg_keywords/workflow.yml` 关闭 `file_upload` 后需同步至本地 Dify Studio 并重新发布。

## 6. 下一步交接行动建议

1. 运行 `git status` 检查当前未提交文件清单，与用户确认后按 `shared/`、`agents/ad_neg_keywords/`、`agents/fba_stock_alert/`、`.agent/` 分批提交至 GitHub。
2. 如继续开发前端联动，优先完成 [TASKS.md](./TASKS.md) 中的 **T-003**（打通 PPC 主工作台侧边栏跳转 `/fba-stock-alert`）。
3. 如推进 FBA 场景企业化，按 **T-004 / T-005** 接入合规 ERP 实时库存与日销量接口并补齐去重路由。
