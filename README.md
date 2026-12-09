# Cross-Border FDE Workspace（跨境电商 AI 落地主工作区）

跨境电商 AI 落地工程师（FDE）统一主仓库。采用 **“薄壳厚核 + Agent 驱动”** 分工架构：以私有化 **Dify / 飞书** 作为轻量交互与投放薄壳，以本地 **Python + FastAPI** 作为确定性业务计算与合规护栏厚核，支撑多业务场景快速复用与闭环交付。

## 核心特性

- **确定性内核**：金额精度（`Decimal`）、站点时区（`ZoneInfo`）、UTF-8 字节硬校验（如 Search Terms `<= 249 Bytes`）、违禁词过滤与买家 PII 脱敏均由 Python 代码与单元测试锁死。
- **公共底座复用**：跨场景沉淀合规 ERP 客户端、多站点脏表解析器（编码自适应、欧站小数逗号清洗）、飞书卡片推送与 Dify DSL 同步脚本。
- **全资产版本化**：统一纳管业务规格书（`SPEC.md`）、确定性工具接口（`tools_api.py`）、Dify 工作流 DSL（`workflow.yml`）、脱敏评测集（`evals/`）与运营操作手册（`USER_SOP.md`）。

## 目录结构

```text
crossborder-fde-workspace/
├── AGENTS.md                   # Coding Agent 自动读取的全局硬规则（<=150 行）
├── FDE_AGENT_WORKFLOW.md       # 跨境电商 FDE 标准工作流 SOP（v2.1 封版）
├── pyproject.toml              # 统一 Python 依赖与代码质量配置（uv 管理）
├── .env.example / .gitignore   # 环境变量模板与敏感信息隔离配置
├── compose.yaml                # 本地/内网 Tool API 容器编排配置
├── templates/                  # 标准模板库（SPEC、USER_SOP、Dify 标准 DSL 样板）
├── shared/                     # 公共可复用底座（ERP、表格解析、领域规则、飞书、Dify 同步）
├── agents/                     # 业务场景交付区（按 <scene_name>/ 独立建子目录）
└── tests/                      # shared/ 底座与各场景确定性逻辑的 pytest 单元测试
```

## 快速开始（基于 GitHub 主仓接入）

主仓托管于 GitHub，无需在本地手动 `git init` 或重复初始化依赖配置，直接克隆即可开箱开发：

1. **克隆 GitHub 主仓**
   ```bash
   git clone https://github.com/jackyliaaa/FDA_Workflow.git
   cd FDA_Workflow
   ```

2. **初始化本地环境变量**
   - PowerShell：`Copy-Item .env.example .env`
   - Bash / Zsh：`cp .env.example .env`
   > 按需在 `.env` 中填入 ERP、LLM、Dify 与飞书 Webhook 密钥（`.env` 已由 `.gitignore` 忽略，严禁提交至 GitHub）。

3. **一键同步依赖并验证测试**
   ```bash
   uv sync
   uv run ruff check .
   uv run pytest -q
   ```

4. **开发新业务场景并回流 GitHub 主仓**
   - 基于 `main` 创建场景分支：`git switch -c feat/<scene_name>`
   - 参照 [FDE_AGENT_WORKFLOW.md](./FDE_AGENT_WORKFLOW.md) 第 5 节六步交付生命周期，从 `templates/` 复制模板至 `agents/<scene_name>/`
   - 通过 G1~G4 质量门禁后推送至 GitHub 并合入 `main`，将可复用模块沉淀回 `shared/`
