# ARCHITECTURE.md — 技术栈、系统架构、目录结构与数据流

## 1. 核心技术栈

| 层级 | 选型 | 说明 |
| --- | --- | --- |
| 运行与包管理 | Python 3.12+ · `uv` | 依赖锁死于 `pyproject.toml` / `uv.lock`；命令统一 `uv run ...` |
| Web 与接口层 | FastAPI · Uvicorn · Pydantic v2 | 统一挂载多场景路由与静态 HTML 工作台 |
| 确定性计算 | `decimal.Decimal` · `zoneinfo.ZoneInfo` | 零 `float` 算账、显式绑定站点时区 |
| 存储与审计 | SQLite（WAL 模式）+ JSONL 镜像 | 卡片快照、审批留痕、白名单、策略、路由、会话与权限 |
| 语义推理 | OpenAI SDK（兼容主备 LLM） | 分批推理、主备秒切、规则兜底 |
| 报表与中文处理 | `openpyxl` · `chardet` · `zhconv` | 多编码自适应、欧站小数清洗、强制转简体 |
| 协同与运维 | `lark-oapi`（WS 长连接）· `httpx` · Docker Compose · Dify 0.7.0 | 无需公网域名接收飞书按钮回调 |

## 2. 整体系统架构

```text
[薄壳交互入口]
  ├── 飞书工作台唯一入口「跨境AI工具箱」→ http://<host>:8100/ (shared/web/toolbox.html，聚合 5 大 Agent 选项 + 黑白双背景色主题)
  ├── 子工作台页面: /ppc · /fba-stock-alert · /buyer-support · /listing-optimizer · /sku-profit-audit
  ├── 飞书自建应用 (Card JSON 2.0 交互卡片 + WebSocket 长连接 + 飞书 SSO)
  └── 私有化 Dify 1.20.0 (http://localhost，全部 5 大 Agent 已编排发布，8100 后端通过 /v1/workflows/run 与 /v1/datasets/{id}/retrieve 双向协同)
           │
           ▼
[统一 FastAPI 入口: shared/api_entry.py (端口 8100, 含 /api/v1/workspace/auth-context)]
  ├── PPC 路由: /api/v1/ad-neg-keywords/*  (agents/ad_neg_keywords/tools_api.py)
  ├── FBA 路由: /api/v1/fba-stock-alert/*  (agents/fba_stock_alert/tools_api.py & forecast_api.py)
  ├── 售后路由: /api/v1/buyer-support/*    (agents/buyer_support/tools_api.py)
  ├── Listing:  /api/v1/listing-optimizer/* (agents/listing_optimizer/tools_api.py)
  └── 毛利核算: /api/v1/sku-profit-audit/*  (agents/sku_profit_audit/tools_api.py)
           │
           ├──▶ [场景确定性内核]
           │      ├── agents/ad_neg_keywords/ (engine, ngram, erp_context, semantic_classifier, execution_guard, decision_store, db, enterprise_service, scheduler)
           │      ├── agents/fba_stock_alert/ (reports, analysis, workbook, projection, erp_sync, qa_assistant, forecast_store)
           │      ├── agents/buyer_support/ (policy_engine, kb_rag, drafter, erp_tickets, store, feishu_cards)
           │      ├── agents/listing_optimizer/ (compliance_engine, generator, erp_products, store, feishu_cards)
           │      └── agents/sku_profit_audit/ (profit_engine, advisor, erp_finance, store, feishu_cards)
           │
           └──▶ [公共复用底座: shared/]
                  ├── config.py (WorkspaceSettings)
                  ├── enterprise_auth.py (统一 RBAC & allowed_stores 隔离)
                  ├── multi_agent_scheduler.py (FBA & 毛利审计跨平台定时调度)
                  ├── multimodal/vision.py (Pillow 图片压缩 & VLM 多模态看图)
                  ├── erp_clients/lingxing_client.py (Mock/Live ERP + Token缓存 + 分页)
                  ├── excel_parsers/search_term_parser.py (多编码/欧站逗号/脏数据拒收)
                  ├── domain_rules/ (marketplace, metrics, guards, pii)
                  ├── feishu_push/ (app_bot, cards, webhook)
                  └── dify_sync/ (client, mcp_server)
```

## 3. 关键目录与运行时端口

- **工作区根目录**：
  - `AGENTS.md`：Codex 与 Antigravity 共用全局铁律与交接规范（必须 `<= 150` 行）
  - `.agent/`：跨 Agent 持久化上下文目录（6 份共享文档）
  - `shared/`：跨场景复用的确定性底座与统一 API 入口 `shared/api_entry.py`
  - `agents/ad_neg_keywords/`：PPC 搜索词巡检全套代码、Prompt、40 条样本评测 `evals/`、前端 `web/index.html` 与 `workflow.yml`
  - `agents/fba_stock_alert/`：FBA 断货预警核心分析、CLI 与独立前端 `web/index.html`
  - `tests/`：全量自动化单测与接口/门禁测试
  - `logs/`（已 gitignore）：SQLite 主库 `ppc_enterprise.db` 与 JSONL 审计日志
- **常用进程与端口**：
  - `8100`：`uvicorn shared.api_entry:app`（统一工具 API + PPC/FBA 双工作台）
  - `8000`：本地 Mock ERP 测试服务（外部测试环境）
  - `80`：本地私有化 Dify Web / API
  - 常驻守护：`agents/ad_neg_keywords/feishu_callback_server.py`（飞书 WS 长连接）、`agents/ad_neg_keywords/scheduler.py`（每日定时调度）
- **环境变量契约**：所有凭据与开关统一定义在 `.env.example`（包含 `APP_ENV`、`PRIMARY_LLM_*`、`FALLBACK_LLM_*`、`DIFY_*`、`ERP_*`、`FEISHU_*`、`FBA_FEISHU_*`、`PPC_DAILY_*`），`.env` 已被 `.gitignore` 忽略。

## 4. 核心数据流

### 4.1 PPC 搜索词巡检与审批闭环

1. **取数与解析**：ERP Live/Mock 拉数或离线 CSV/XLSX 上传 → `parse_search_term_report` 清洗（按站点编码/欧站小数、拒收脏表）。
2. **确定性内核**：`run_inspection_pipeline` 读取全局策略/大促配置 → 绑定站点时区剔除近 N 天未归因数据 → 按 `(store_id, site, campaign, term)` `Decimal` 聚合 → 过滤白名单与品牌/低点击桶 → N-gram 词根聚合 → FBA 低库存联动。
3. **语义分类**：候选词分批送主备 LLM（`SearchTermSemanticClassifier`）输出五分类、15~20 字大白话原因与简体直译，数值由 Python 强制回填。
4. **审批与执行**：推送飞书卡片或返回 Web 工作台 → 运营点击确认/驳回/跳过 → 服务端身份与店铺鉴权 + `evaluate_circuit_breaker` 二次熔断 → SQLite 落库并双向回刷飞书卡片 → 驳回写入冷却白名单与 Bad Case → Bulk 导出自动剔除驳回/跳过并生成批次号，支持一键撤销回滚（含出价 `old_bid` 恢复）。

### 4.2 FBA 断货预警数据流

1. **多源接入**：合规外部 ERP 实时拉数（30 天销量 + 31 天历史库存 + 可选货件/主档/库容）、离线 5 表 `.xlsx` 工作簿上传保底、或只读演示模式（`demo_data.py`）。
2. **去噪推演与红线**：`enterprise_engine.py` + `projection.py` 绑定站点时区对齐自然日 → 剔除断货日与大促日并按生命周期加权 → 叠加未来促销计划与白名单跳过 → 输出三口径覆盖天数、低库存费/超龄/库容/延误短少红线、多仓优先寻源及真实成本空海联运测算。
3. **交付输出**：3 视图工作台 `/fba-stock-alert`（每页 5 条分页）、PO 建议 CSV 导出、飞书 Card JSON 2.0 预览/推送与 24h 去重、轻量认领/撤销留痕（含飞书卡片认领）、以及单 SKU 证据锁定的 AI 问答助手。
