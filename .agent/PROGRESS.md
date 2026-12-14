# PROGRESS.md — 已完成功能与当前开发状态

> 最后核对时间：2026-12-14 22:10

## 1. 已完成并通过单元测试/Mock 验证的功能

### 1.1 公共底座（`shared/`）
- [x] `shared/config.py`：统一读取 `.env`（含 `ERP_WRITE_ENABLED`、`ERP_ALLOWED_WRITE_STORES` 四层写保护配置、PPC 调度、飞书应用、FBA 等配置项）。
- [x] `shared/excel_parsers/search_term_parser.py`：多编码探测（`UTF-8-SIG` / `CP1252` / `CP932` / `GBK`）、欧站逗号小数清洗、空白花费/小数点击/负数金额拒收、损坏 `.xlsx` 转 HTTP 400、`.xls` 明确拒绝提示、美站 `10.123` 防误判。
- [x] `shared/domain_rules/`：扩展至 `US/UK/DE/FR/IT/ES/JP/CA/AU` 9 大站点时区、币种与归因截止日、全 `Decimal` 指标计算、UTF-8 字节长度校验、`to_simplified_chinese()` 简体化。
- [x] `shared/erp_clients/lingxing_client.py`：Mock/Live 双模式、AccessToken 内存缓存、`_safe_live_list` 多页防截断、全 `Decimal` 出价调整、辅助接口失败降级记录，以及 `_live_post()` / 写方法四层外部写入硬拦截（`mode=live` + `write_enabled` + 非本地仅 `production` + 店铺白名单）。
- [x] `shared/feishu_push/`：`FeishuAppBot`（Token 缓存、发送/更新卡片、群列表）、Card JSON 2.0 单站与全站点折叠卡片、Webhook 推送。
- [x] `shared/api_entry.py`：统一 FastAPI 入口（`/`、`/ppc`、`/ad-neg-keywords` 直达 PPC 搜索词巡检；`/fba-stock-alert`、`/fba-stock-alert/coverage` 服务 FBA 断货预警；`/api/v1/workspace/toolbox-summary` 返回双 Agent 摘要；`/api/v1/workspace/auth-context`），支持白色 / 黑色双背景色切换。
- [x] `shared/dify_sync/client.py` & 本地 Dify 1.20.0 编排：PPC 与 FBA 已接入本地 Dify（`http://localhost`）工作流并支持 `strip_think_tags`。
- [x] `shared/enterprise_auth.py`：统一服务端 RBAC / 飞书 SSO Session 鉴权与 `filter_by_allowed_stores` 店铺级隔离。
- [x] `shared/llm.py`：公共主备大模型客户端（统一 API Key 校验、OpenAI 兼容接口调用、故障秒切与 `<think>` 清洗），由 PPC 与 FBA 问答助手共用。
- [x] `shared/multi_agent_scheduler.py`：FBA 断货预警跨平台定时调度器（支持 `dry_run` 与状态去重）。

### 1.2 场景一：亚马逊 PPC 搜索词巡检（`agents/ad_neg_keywords/`）
- [x] 核心确定性计算内核（`engine.py`、`ngram_analyzer.py`、`erp_context.py`、`product_cards.py`）：支持真实亚马逊 `Advertised ASIN/SKU` 列名、`Match Type = "-"`（自动/定投）与德/日/中本地化匹配类型归一化、`Start Date/End Date` Summary 汇总表防误杀告警、德语变音字母（`äöüß`）与 `3.5mm` 词边界匹配、欧站整数逗号与 `€19,99` 售价解析、`JPY` 0 位精度与最低竞价 `2 JPY`、大小写规范化聚合与多 ASIN/多广告组按花费主选、同活动多广告组防漏否（`auto` 升级活动级/`ad_group` 全出血组覆盖）、动态 CPA 双因子止损、纯 `Decimal` RPC 阻尼调价（`[-30%, -5%]`）、跨活动 Exact 查重与可选原组 `Negative Exact` 隔离、严格 10 位 ASIN 商品定投否定（`Negative Product Targeting` / `Campaign Negative Product Targeting`）、严格连续 1/2/3-gram（跨商品品牌词作用域隔离、白名单活动过滤、高 ACOS 出单词根防误否）及 `amazon_bulk_v2`（剔除人工降价复核实体）/ `audit_draft` 双格式 CSV 导出（含公式注入转义）。
- [x] 主备大模型语义五分类与零误杀硬护栏（`semantic_classifier.py`）：`strip_think_tags` 剥离推理块、4 元组批次键与 `partial_fallback`、后置确定性护栏强拦截自有品牌词/出单词/归因保护词误否与 ASIN 词组否定、无属性卡新品保留 `asin`/`sku`。
- [x] 企业级全功能闭环：SQLite WAL + `contextlib.closing` 零句柄泄漏（`db.py`）、实盘/草稿双态回滚状态机（实盘 `dry_run=True` 仅预览不锁死、失败可重试、多活动 N-gram 逐活动回滚、同步恢复快照与清理驳回白名单）、每次巡检持久化快照 + 服务端快照强校验二次熔断器、`/actions/apply` 审计落库与熔断、全读/删接口按 `allowed_stores` 严格多店铺隔离、降价按幅度核算与 N-gram 覆盖去重真实 ROI、`/inspect/dify` 生产鉴权/`precomputed_json`/Top 50 裁剪与 `workflow.yml` 对齐 Dify 1.20.0 DeepSeek 插件。
- [x] 全中文企业级 Web 工作台（`agents/ad_neg_keywords/web/index.html`）：支持店铺选择与 `mock` 源、默认 `operator` 受熔断保护、修复 `#tabs .tab` 作用域与飞书免登 `redirect_uri`、日志表支持实盘预览/实盘撤销双按钮、AI 广告助手抽屉（`<think>` 剥离 + `[OFF_TOPIC]` 拒答）、多维复盘中心与设置中心（已彻底移除 PPC 飞书群推送 UI 与后端 `/feishu/push-card`、`/feishu/push-all-sites` 推群接口）。
- [x] 飞书 WebSocket 长连接回调服务（`feishu_callback_server.py`，动态 `dry_run` 徽标与实时执行）及跨平台每日定时调度器（`scheduler.py`）。

### 1.3 场景二：FBA 断货预警与智能补货中心（`agents/fba_stock_alert/`，企业级生产版）
- [x] 合规外部 ERP 动态分页同步（`erp_sync.py`，解除 20 页截断、超上限显式报错）、离线 5 表 `.xlsx` 工作簿（支持 7~30 天窗口、全欧陆小数逗号与可选企业列，`workbook.py`）与只读演示数据（`demo_data.py`）。
- [x] 核心确定性计算（`enterprise_engine.py`、`projection.py`）：30 天去噪与新品冷启动预测、补货计划逐日叠加促销、清仓白名单归类 `ignored` 且免算损失、`fc_transfer` 延迟入库、`shortage > same_day` 优先级、交期内不可避免断货损失拆分、多仓寻源（`raw_units` 扣减 `3PL/国内仓/open_po` 后仅余量套 MOQ/整箱）、精确空海联运窗口模拟、可配置汇率与跨店铺月度预算聚合（`/budget-summary`）。
- [x] 2 视图高效率中文工作台（`/fba-stock-alert`，`forecast.html`）、服务端 RBAC 与团队店铺级共享、配置化监控店铺与分店铺飞书 Card 2.0 路由推送（含 Top 3 一键认领与 24h 去重）、PO CSV 导出及单 SKU 证据锁定 AI 问答助手。

### 1.4 已下线移除模块
- 已按需求移除「工具箱总览」（`shared/web/toolbox.html`）及「买家售后助手」（`agents/buyer_support/`）、「Listing 优化」（`agents/listing_optimizer/`）、「单 SKU 毛利核算」（`agents/sku_profit_audit/`）三个 Agent 及其路由与测试，工作台聚焦 PPC 搜索词巡检与 FBA 断货预警。

## 2. 已真实联调验证（非 Mock）

- **Dify Workflow 联调**：私有化 Dify（`http://localhost`，工作流 `workflow.yml`）改用 `x-www-form-urlencoded` 后，三站带双引号金额 CSV（US `$1,099.80`、DE `19,99 €`、JP `￥1,999`）与 FastAPI 直传实现 100% 数值对齐。
- **飞书自建应用推卡**：真实群卡片推送成功（绿色顶栏、无黑灰底涂抹、交互按钮可用）。
- **40 条脱敏样本金标评测**（`agents/ad_neg_keywords/evals/last_eval_report.json`）：确定性数值 `40/40 (100.0%)`，决策 `39/40 (97.5%)`，德/日中文直译覆盖 `12/12`（注：本次全面修复后未重跑外部真实 LLM 评测）。
- **本地 8100 HTTP 接口实测**：`/`、`/health`、`/api/v1/ad-neg-keywords/enterprise/strategy`、`/decisions/recent`、`/enterprise/roi`、`/enterprise/routing` 实测返回 HTTP 200。

## 3. 当前待确认与未完成状态

- **Git 状态**：已按 `shared`、`ad_neg_keywords`、`fba_stock_alert`、`AGENTS.md + .agent` 拆分为 4 个干净提交，变基同步远端 `origin/main` 后推送至 GitHub（`.env`、`logs/`、`outputs/` 等敏感与运行产物均未入库）。
- **质量门禁状态（2026-12-14 22:10 最新实测）**：
  - `.\.venv\Scripts\ruff.exe check .` → `All checks passed!`（0 error）
  - `.\.venv\Scripts\mypy.exe shared agents` → `Success: no issues found in 44 source files`（0 issue）
- [x] `.\.venv\Scripts\pytest.exe -q` → **124 passed in 9.17s**（0 failed / 0 warning；已完成第 1 刀死代码瘦身，生产代码由 20,339 行减至 18,540 行）
