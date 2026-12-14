# DECISIONS.md — 重要技术决策记录（ADR）

## ADR-001：薄壳厚核架构（Dify/飞书薄壳 + Python 确定性厚核）
- **决策**：所有时区对齐、归因剔除、金额/库存指标计算、字节校验、规则分桶与写保护全部由 Python 确定性代码完成；LLM 仅做语义判定与小语种直译，且最终数值由 Python 强制回填。
- **原因**：消除大模型算账幻觉与长表截断风险，同时将单次 Prompt 输入控制在小批量候选词内。

## ADR-002：全链路 `decimal.Decimal`、`zoneinfo.ZoneInfo` 与多币种 ROI 隔离
- **决策**：金额、出价、ACOS、花费占比全链路使用 `Decimal`（包括向 ERP 提交调价请求时不再使用 `float`）；时间计算显式绑定站点时区；ROI 看板按 `currency` 独立聚合展示，禁止跨币种（USD/EUR/JPY）直接累加。
- **原因**：符合跨境财务精度规范与业务口径准确性要求。

## ADR-003：PPC 飞书通道升级为企业自建应用 + Card JSON 2.0 + WS 长连接
- **决策**：PPC 场景由单向 Webhook 升级为 `FeishuAppBot`（`im/v1/messages` + `PATCH` 局部回刷）与 `lark-oapi` WebSocket 长连接回调。
- **原因**：无需公网域名即可在内网/本地实时响应「确认否词 / 驳回 / 跳过」按钮并同步更新卡片状态。

## ADR-004：Dify HTTP 请求节点改用 `x-www-form-urlencoded` 传参
- **决策**：`agents/ad_neg_keywords/workflow.yml` 中 `deterministic_tool_node` 采用 `body.type: x-www-form-urlencoded` 调用 `/api/v1/ad-neg-keywords/inspect/dify`（后端同时兼容 JSON 与 Form）。
- **原因**：已定位到私有化 `dify-api` 在 `body.type: json` 模式下会对插值 JSON 调用 `repair_json()`，导致包含双引号金额（如 `"$1,099.80"`、`"19,99 €"`）的多行 CSV 被静默截断丢行；改用表单编码后三站带引号 CSV 已实现 Dify 与 FastAPI 100% 数值对齐。

## ADR-005：采用代码内跨平台常驻调度器替代 Windows 计划任务
- **决策**：使用 `agents/ad_neg_keywords/scheduler.py` 配合按站点记录的当日幂等锁文件 `.scheduler_last_run.json`，随 Git 与 `compose.yaml` 迁移。
- **原因**：避免绑定 Windows 本地环境；修复了旧版到点后重算把目标推到次日导致漏跑的问题，并支持部分站点失败同日退避重试与异常告警。

## ADR-006：SQLite WAL 作为企业状态主库 + 部分唯一索引支持回滚重审
- **决策**：采用 `logs/ppc_enterprise.db`（WAL 模式）统一存储卡片快照、审批、白名单、策略、多店铺路由、Bulk 批次与鉴权会话，保留 JSONL 审计镜像；`idx_decisions_card_item_active` 限定 `rolled_back = 0`。
- **原因**：既防止同一卡片词条并发重复审批，又允许运营一键撤销回滚后重新审批同一词条，冲突时返回 HTTP 409 而非 500。

## ADR-007：写操作默认 `dry_run=True` + 二次安全熔断 + 服务端 Session 鉴权
- **决策**：所有外部写操作默认模拟执行；Web 与飞书回调在确认前均触发 `evaluate_circuit_breaker`（真实 `orders_7d`、`spend_share_pct`、`bid_change_pct`、`inventory_warning`）；服务端校验 `X-Session-Token` 并覆盖客户端传入的角色头，`APP_ENV=production` 强制要求认证。
- **原因**：满足企业级防误操作、防越权与多店铺隔离要求。

## ADR-008：全局强制大陆规范简体中文与清爽卡片视觉
- **决策**：通过 Prompt 约束 + `to_simplified_chinese()`（`zhconv` + 日文汉字映射表）强制所有中文翻译与原因输出规范简体；飞书卡片采用绿色顶栏、无灰黑背景块、无反引号涂抹。
- **原因**：保障国内运营直接可读，避免繁体与日文汉字混杂造成核对障碍。

## ADR-009：多 Agent 场景共享单一 FastAPI 入口与 `shared/` 底座
- **决策**：`shared/api_entry.py` 同时挂载 PPC（`/`、`/api/v1/ad-neg-keywords`）与 FBA 断货预警（`/fba-stock-alert`、`/api/v1/fba-stock-alert`），共享配置、站点时区与飞书发送能力。
- **原因**：统一端口与运维入口，后续新场景按相同模式接入即可。

## ADR-010：Codex 与 Antigravity 协同持久化上下文约定
- **决策**：通过根目录 `AGENTS.md` 约束流程，以 `.agent/` 下 6 份文档作为跨 Agent 共享记忆与任务交接契约。
- **原因**：避免模型切换时重复解释背景，同时防止后手 Agent 误覆前手未提交代码或丢失既定约束。

## ADR-011：ERP 外部写入四层硬锁与 pytest 测试物理锁
- **决策**：在 `shared/config.py` 新增 `ERP_WRITE_ENABLED`（默认 `false`）与 `ERP_ALLOWED_WRITE_STORES`（默认空），在 `LingxingAdsClient._live_post()` 及 4 个写方法入口实施「Mode + 写总闸 + 非本地仅 production + 店铺白名单」四层硬锁；`tools_api.py`、`execution_guard.py`、`decision_store.py` 全链路透传 `store_id` 并防 `ERP_PROVIDER=mock` 绕过；`tests/conftest.py` 自动锁定测试期间 `ERP_WRITE_ENABLED=false`、空白名单与无效域名 `http://mock-erp.invalid`。
- **原因**：确保接入真实 ERP 凭据后，开发、测试或误操作绝不会触发真实外部写入，且工作台只读与 `dry_run=True` 演练不受影响。
