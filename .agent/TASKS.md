# TASKS.md — 待完成任务、优先级与验收标准

## P0 · 上线与联调前必做

### T-001：梳理并分批提交当前工作区未提交改动（✅ 已完成 2026-12-11）
- **完成情况**：已按 `shared` 底座、`ad_neg_keywords`、`fba_stock_alert`、`AGENTS.md + .agent` 交接文档拆分为 4 个提交并变基推送至远端 `origin/main`。

### T-002：真实生产凭据与实盘联调验收
- **背景**：此前领星真实只读拉数在 US/DE 成功、JP 站扩大范围仍返回 0 行；`APP_ENV=production` 飞书 SSO 仅在单测中模拟验证，尚未真实环境跑通；真实广告写入仍处于 `dry_run=True`。
- **验收标准**：
  1. 在真实领星环境确认 JP 站实盘 Search Term 报表返回非空且字段对齐；
  2. 在 `APP_ENV=production` 下用真实飞书扫码/免登走通 `/auth/feishu/sso-url` -> `/auth/feishu/callback` -> `X-Session-Token` 请求工作台全接口；
  3. 使用脱敏历史实盘数据回归评测误否率并由业务确认后，方可按店铺试点开启实盘写入。

### T-003：打通统一工具箱侧边栏与 FBA 断货预警看板联动
- **背景**：`shared/api_entry.py` 已挂载 `/fba-stock-alert`，但 `agents/ad_neg_keywords/web/index.html` 左侧菜单中的「📦 FBA 断货预警」仍标记为 `规划中` 不可点击。
- **验收标准**：
  1. PPC 工作台左侧菜单「FBA 断货预警」改为已上线可点击跳转 `/fba-stock-alert`；
  2. FBA 看板页面增加返回 PPC 主工作台 `/` 的导航链接，且前端路由测试继续全绿。

## P1 · FBA 断货预警企业化演进（承接 `agents/fba_stock_alert/SPEC.md`）

### T-004：FBA 断货预警核心算法修复与企业级协同升级（✅ 阶段一 P0 + 阶段二 P1 已完成，Mock 验证通过 2026-12-12）
- **完成情况**：完成 MOQ 寻源、促销叠加、不可避免断货损失、空海联运窗口、新品/白名单/`fc_transfer`/优先级、ERP 分页、欧站小数逗号修复，以及 9 站点、可配置汇率、团队共享 + RBAC 隔离、监控店铺表与跨店预算汇总。
- **待联调（阶段三 P2，可选）**：对接真实商业生产 ERP 适配器（领星 / 易仓 / 积加 / Amazon SP-API）、跨店工厂聚合请购与定金/尾款现金流排期。

### T-005：FBA 企业级推送路由、去重与调度闭环
- **要求**：补齐多店铺/站点通知路由、重复告警去重、定时巡检运行记录与补货认领状态沉淀。
- **验收标准**：调度与去重逻辑有可复现单测覆盖，默认 `dry_run=True` 护栏不破坏。

## P1 · PPC 线上细节与业务口径人工确认

### T-006：业务口径人工确认（负数冲销 & Dify 文件直传）
- **待确认项**：
  1. 广告花费或销售额出现负数时，是否作为合法冲销项入账（当前统一按脏数据拒绝并 HTTP 400）；
  2. Dify WebApp 是否需要直接解析上传的 `.xlsx` 文件（当前 `workflow.yml` 已关闭未接线的文件上传开关，仅走 `offline_csv_text` 或 ERP 拉数）。
- **验收标准**：业务确认后更新 `SPEC.md`、解析规则及对应单测。

### T-007：同步 `workflow.yml` 至本地 Dify Studio 并重新发布
- **背景**：本次代码审核修复时在 `agents/ad_neg_keywords/workflow.yml` 将未使用的 `file_upload.enabled` 设为 `false`。
- **验收标准**：重新导入或同步本地 Dify 工作流并发布，验证带引号 US/DE/JP CSV 仍 100% 对齐。

### T-008：容器化生产部署优化
- **要求**：为 `compose.yaml` 提供预构建 `Dockerfile`（预装 `uv` 与项目依赖），避免容器每次重启现场 `pip install uv`。
- **验收标准**：`docker compose build` 与 `docker compose up -d` 健康检查通过。

## P2 · 后续工具箱场景扩展

### T-009：规划中场景落地
- Listing 合规优化助手（`agents/listing_optimizer/`）
- 多语种买家售后 / 站内信助手（`agents/buyer_support/`，必须前置本地 PII 脱敏中间件）
