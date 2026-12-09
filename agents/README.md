# 业务场景交付区（`agents/`）

每承接一个新的跨境运营 AI 场景，在此目录下新建独立英文子目录 `agents/<scene_name>/`（例如 `listing_optimizer`、`inventory_alert`、`ad_neg_keywords`）。

## 单场景标准目录契约

```text
agents/<scene_name>/
├── SPEC.md          # 【对内唯一设计文档】痛点基线 + 确定性业务规则 BR + 接口契约 + 验收标准 AC（从 templates/SPEC_TEMPLATE.md 复制）
├── tools_api.py     # 该场景专属确定性计算逻辑与 FastAPI 路由（必须包含离线表格上传保底入口；写操作默认 dry_run=True）
├── workflow.yml     # 该场景对应的 Dify 工作流 DSL（基于 templates/dify_base_workflow.yml 修改，纳入 Git 版本控制）
├── prompts/         # 核心系统提示词备份与版本迭代说明
├── evals/           # 运营提供的 20~50 条真实脱敏历史样本 + 自动化评测结果（严禁提交未脱敏买家 PII）
└── USER_SOP.md      # 【对外交付文档】给运营团队的一页纸傻瓜式操作规范（从 templates/USER_SOP_TEMPLATE.md 复制）
```
