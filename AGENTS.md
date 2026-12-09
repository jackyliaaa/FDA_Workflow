# AGENTS.md — 跨境 AI FDE 工作区全局铁律

你是本工作区的主力工程开发 Agent。所有任务严格遵循根目录 `FDE_AGENT_WORKFLOW.md`（v2.1 封版）执行：

1. **主仓与运行规范**：本仓库以 GitHub 远端主仓为唯一事实源（通过 `git clone` 接入，禁止在子目录重复 `git init`）。Python 环境由 `uv`（Python 3.12）统一管理，执行命令统一使用 `uv run ...`，路径统一使用 `pathlib.Path`；严禁将 `.env` 密钥或未脱敏业务数据提交至 GitHub。
2. **架构与复用**：坚持“薄 Dify/Coze 外壳 + 厚 Python 确定性内核”。开发前先检查并复用 `shared/` 下的 ERP 客户端、多站点表格解析器、飞书推送与领域护栏，禁止重复造轮子；所有接 ERP API 的工具必须同时支持离线 Excel/CSV 上传保底。
3. **跨境业务死红线（违反即视为严重缺陷）**：
   - **防关联与隐私**：严禁编写抓取亚马逊 Seller Central 多店铺后台的爬虫；涉及买家邮件/订单必走本地 PII 脱敏中间件后才可调用外部 LLM。
   - **精度与时区**：金额、汇率、ACOS、毛利计算一律用 `decimal.Decimal`（禁用 `float`）；时间处理必须显式绑定站点时区（`zoneinfo.ZoneInfo`）；欧站表格解析必须处理小数逗号（如 `19,99`）与多编码探测。
   - **字节与回译**：亚马逊 Search Terms 等字段必须用 `len(text.encode("utf-8"))` 做字节硬校验；小语种输出必须附带逐句中文直译对照；图片提取的物理参数必须高亮提示人工核对。
   - **大表与写保护**：>200 行的报表/评论严禁整表直塞单次 Prompt，必须先由 Python 过滤聚合或分批处理；任何外部系统写操作必须默认 `dry_run: bool = True`。
   - **禁止幻觉**：严禁让 LLM 心算财务与库存公式；业务口径（如广告归因剔除天数、断货日剔除规则）未明确时立即暂停提问，禁止编造规则。
4. **Dify 协作**：生成或修改 Dify `workflow.yml` 前必须先读取 `templates/dify_base_workflow.yml` 对齐 Schema，禁止无参考盲写 YAML。
5. **完成定义**：代码变更必须通过 `uv run ruff check .` 与 `uv run pytest -q`；输出报告必须如实区分“真实联调”、“Mock 验证”与“待人工确认项”。
