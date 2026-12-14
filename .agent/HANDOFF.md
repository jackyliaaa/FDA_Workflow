# HANDOFF.md — 最近一次开发交接上下文

> 交接时间：2026-12-14 22:10 (Asia/Shanghai) · 交接方：**Antigravity** · 接手方：**Codex / Antigravity**

## 1. 本次任务目标

按用户选择执行「第 1 刀」代码瘦身：彻底清理已从前端下线的 FBA 飞书推群、FBA 定时巡检、PPC 飞书群卡片构建与 WS 回调、PPC 群路由等后端死代码，保持 PPC/FBA 网页端全部核心功能、飞书 SSO 免登、主管私聊二级审批、RBAC 多店铺隔离与「ERP 外部写入四层硬锁」100% 不受影响。

## 2. 本次修改 / 新增文件清单

- **已删除死文件（4 个）**：
  - `agents/fba_stock_alert/feishu_cards.py`
  - `shared/multi_agent_scheduler.py`
  - `shared/feishu_push/webhook.py`
  - `agents/ad_neg_keywords/feishu_callback_server.py`
- **精简公共底座与配置**：
  - `shared/feishu_push/cards.py` & `__init__.py`：移除 `build_ppc_inspection_card()`、`build_multi_site_ppc_card()`、`count_card_components()` 及群卡片排版辅助函数，仅保留主管私聊二级审批 `build_escalation_feishu_card()`。
  - `shared/config.py` & `.env.example`：移除 `fba_feishu_webhook_url`、`fba_feishu_webhook_secret`、`fba_feishu_chat_id`（未改本地 `.env`）。
  - `compose.yaml`：移除 `fde-feishu-callback` 服务。
- **FBA 后端清理**：
  - `agents/fba_stock_alert/forecast_api.py` & `forecast_store.py`：移除 `GET /feishu/status`、`POST /feishu/push`、`GET /schedule/status`、`POST /schedule/run-now` 及 `record_push()`/`list_push_logs()`，完整保留预测、Excel 导出（含自适应列宽 + `确认状态`）、认领、促销、不补货名单与 AI 问答。
- **PPC 后端清理**：
  - `agents/ad_neg_keywords/tools_api.py`、`decision_store.py`、`enterprise_service.py`：移除 `GET/POST/DELETE /enterprise/routing`、`RoutingRuleRequest`、`resolve_feishu_route()`、`_rebuild_card_from_snapshot()`、`process_card_action()` 与 `bot.patch_card()` 群卡片回刷逻辑；保留 `save_card_snapshot()`、网页端审批/熔断/回滚、主管私聊二级审批与四层 ERP 写锁。
- **单测与交接**：
  - 同步更新 `tests/test_shared_parsers_and_rules.py`、`test_fba_enterprise.py`、`test_fba_8modules_enterprise.py`、`test_enterprise_parity.py`、`test_fba_logic_fixes.py`、`test_ppc_neg_keyword_logic.py`、`test_ad_neg_keywords.py`、`test_enterprise_modules.py`、`test_ppc_comprehensive.py`、`test_ppc_enterprise_fixes.py`。
  - 更新 `.agent/HANDOFF.md`、`.agent/PROGRESS.md`。

## 3. 核心实现内容

- `shared/` + `agents/`（`.py` + `.html`）由 **20,339 行（49 文件）** 精简至 **18,540 行（45 文件）**，净减 **-1,799 行** 生产死代码（不含测试精简）。
- 前期完成的 FBA `#view-ops` 排版统一、默认展开、`确认状态` 全量标记 `.xlsx` 导出，以及「ERP 外部写入四层硬锁」全部完整保留。

## 4. 实际测试与验证结果

- `.\.venv\Scripts\ruff.exe check .` → `All checks passed!`（0 error）
- `.\.venv\Scripts\mypy.exe shared agents` → `Success: no issues found in 44 source files`（0 issue）
- `.\.venv\Scripts\pytest.exe -q` → **124 passed in 9.17s**（0 failed / 0 warning，全部为本地 Mock / `TestClient` 验证）

## 5. 未解决问题与风险

- 真实商业 ERP 实盘写入尚未连接外部真实凭据联调，当前处于 `LIVE 只读演练` 安全档位（8000 本地 Mock ERP + 8100 工作台）。

## 6. 下一步行动计划

1. 如后续需要继续压缩体积，可按需开展「第 2 刀」（合并 `db.py`/`forecast_store.py` 公共 SQLite 封装与双端 HTML 公共模板，并消除 `async def` 阻塞与并发 DDL 锁库）；
2. 用户确认后分批提交当前工作区改动至 GitHub。
