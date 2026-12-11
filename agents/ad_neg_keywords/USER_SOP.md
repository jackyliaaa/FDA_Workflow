# 【运营操作指南】亚马逊 PPC 搜索词巡检助手（3分钟上手）

## 1. 这个工具能帮你省什么苦力活？
原本每天早会前需要手工花 40 分钟做的事：删近 3 天未归因数据、清洗德站逗号小数/日站乱码、Excel 透视算 ACOS、对照产品属性挑否词，现在 **30 秒自动出诊断清单 + Bulk 草稿表**（德/日站自带中文直译对照），让你把精力留给核心投放策略。

## 2. 两种交付入口（零前端开发，按习惯选用）

### 方式 A：飞书群每日 08:30 自动推送（内置跨平台调度，随仓库移植）
调度规则已内置在仓库与 `compose.yaml` 中（通过 `.env` 配置 `PPC_DAILY_RUN_TIME=08:30`、`PPC_DAILY_SITES=US,DE`、`PPC_DAILY_TIMEZONE=Asia/Shanghai`），无需依赖 Windows 任务计划或 Linux crontab：
- **本地常驻启动**：
  ```powershell
  uv run python agents/ad_neg_keywords/scheduler.py
  ```
- **企业服务器一键部署**（同时拉起 `8100` API 服务与每日定时推送容器）：
  ```bash
  docker compose up -d
  ```
- **手动立即跑一次（不外发飞书预览 / 真实推送）**：
  ```powershell
  uv run python agents/ad_neg_keywords/daily_job.py --sites US DE --erp-mode live --use-llm --push-feishu --live-push
  ```
- 自动向飞书运营群推送企业标准诊断卡片，并在 `agents/ad_neg_keywords/outputs/<日期>/` 生成 `bulk_draft_<SITE>.csv`（UTF-8-SIG，Excel 打开不乱码）。

### 方式 B：企业级全中文前端工作台 & Dify WebApp 网页端（随时交互/传表即查）
1. **企业级全中文工作台（推荐）**：直接打开 `http://localhost:8100/`（局域网同事访问 `http://192.168.5.28:8100/`），支持一键拉数、拖拽上传离线报表、在线【确认否词/驳回/跳过】审批与导出 Bulk 草稿。详细图文步骤见 [FRONTEND_GUIDE.md](file:///c:/Users/Crocodile/Desktop/FDE/crossborder-fde-workspace/agents/ad_neg_keywords/FRONTEND_GUIDE.md)。
2. **Dify WebApp 备用表单**：打开 `http://localhost/workflow/lTbdFcrav11VZxbm`（或局域网 `http://192.168.5.28/workflow/lTbdFcrav11VZxbm`），或从飞书左侧【工作台】→「跨境 AI 工具箱」点击进入。

## 3. 运营必须人工把关的 3 件事（重要！）
- **核对德/日小语种直译**：凡德站/日站搜索词均附带中文直译对照，否词前请快速扫一眼词义，确认无误再否定。
- **确认安全护栏（Dry-Run）**：系统所有写操作默认处于 `dry_run=True` 草稿模式，**不会擅自修改线上出价或添加否词**，最终执行权始终在运营手中。
- **及时反馈 Bad Case**：若发现某类词判断不准，请反馈给 FDE 工程师补充到对应 ASIN 属性卡与 `evals/` 评测集中。
