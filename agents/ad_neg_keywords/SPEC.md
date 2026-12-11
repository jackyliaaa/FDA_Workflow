# 亚马逊 PPC 广告搜索词巡检与智能否词/调价 Agent 业务与技术规格书

> **门禁状态**：G1 已通过（业务口径按行业常用基准线预置，2026-12-10 确认）

## 1. 痛点基线与目标 ROI
- **使用角色与频次**：美/欧/日站亚马逊运营（每日早会前巡检 1 次 + 随时丢表即查）
- **现状手工流程与耗时**：从亚马逊后台/领星导出 SP 搜索词报告（百行至数千行） → Excel 手工删近 3 天未归因数据、清洗欧站逗号小数、透视聚合算 ACOS/花费占比 → 人工逐词对照产品属性判断否词/降价/加词 → 单次约 40 分钟
- **交付入口与降级保底**：
  - **主力入口**：私有化 Dify WebApp（薄壳） + FastAPI 确定性内核（`tools_api.py`） + 飞书群日报诊断卡片
  - **降级保底**：合规 ERP API 不可用或维护时，100% 支持运营手动上传亚马逊后台导出的离线 `.csv`/`.xlsx` 报表运行
- **人机安全边界**：
  - 严禁抓取亚马逊 Seller Central 多店铺后台
  - 所有写操作（ERP 调价/否词提交、飞书群外发）默认 `dry_run: bool = True`，仅生成可复核的 Bulk 草稿表与建议清单
- **成功衡量指标**：人工筛选耗时降至 5 分钟内（提效 >85%）；确定性数值准确率 100%；归因延迟误杀率 0%

---

## 2. 确定性业务规则（由 Python 实现，禁止 LLM 计算）

- **BR-001（站点时区与精度）**：
  - 显式绑定站点时区：`US -> America/Los_Angeles`（USD 保留 2 位）、`DE -> Europe/Berlin`（EUR 保留 2 位）、`JP -> Asia/Tokyo`（JPY 保留 0 位）。
  - 所有金额、ACOS、CTR、CVR、CPC、花费占比一律使用 `decimal.Decimal`（`ROUND_HALF_UP`），严禁使用 `float`。
- **BR-002（广告归因延迟窗口剔除）**：
  - 默认剔除基准日（`reference_date`）近 **3 天（72 小时）** 未归因稳定数据，即仅聚合 `report_date <= reference_date - 3 days` 的已归因（settled）数据。
  - 同时保留近 3 天（unsettled）统计；若某词在已归因期有稳定出单（`settled_orders_7d >= 3`）但近 3 天显示 0 单，必须标记 `attribution_trap_warning=True`，严禁误杀。
- **BR-003（多站点脏表清洗与显式报错）**：
  - CSV 读取自适应 `UTF-8-SIG`、`UTF-8`、`CP932`（日站 Shift-JIS）、`CP1252`（德/欧站，优先于 `ISO-8859-1` 以正确解码 `€`）、`GBK`。
  - 欧站金额清洗支持 `"1.199,85 €"` → `Decimal("1199.85")`；美/日站支持 `"$1,099.80"` / `"￥7,980"`。
  - 缺失核心计算列（日期、Campaign、搜索词、点击、花费、7天销售额、7天订单）时立即抛出人类可读中文错误，严禁静默填 `0`。
- **BR-004（大表预过滤分桶与小批量分批）**：
  - 按 `(site, campaign_name, customer_search_term)` 聚合后先执行确定性预过滤分桶，绝不将 >200 行原表直塞单次 Prompt：
    - `clicks < min_clicks (默认 10)` → `INSUFFICIENT_DATA`（直接确定性判 `暂不处理`）
    - 命中自家品牌词且转化健康 → `BRAND_PROTECTED`（直接确定性判 `暂不处理`）
    - `orders_7d == 0` 且 `clicks >= min_clicks` → `ZERO_ORDER_CANDIDATE`（送 LLM 结合属性卡判定 `精准否定` / `词组否定` / `降价观察`）
    - `orders_7d >= 1` 且 `acos_pct >= target_acos * 0.85` → `HIGH_ACOS_CANDIDATE`（默认建议 `降价观察`）
    - `orders_7d >= min_harvest_orders (默认 3)` 且 `acos_pct <= harvest_max_acos_pct (默认 15%)`（且非已在 EXACT 组或非纯品牌词）→ `HARVEST_CANDIDATE`（建议 `提词拓词`）
  - 送入 LLM 的候选词按每批 `<= 10` 条分批处理；支持主备模型秒切与无 LLM 时的规则兜底。
- **BR-005（小语种逐句中文直译与数值回填）**：
  - `DE` / `JP` 站点每条决策必须输出 `search_term_zh_translation` 中文直译。
  - Python 层强制使用确定性聚合数值回填最终结果，严禁采用 LLM 复述的任何数字。
- **BR-006（已确认行业基准阈值参数表，G1 锁定）**：
  - `attribution_delay_days`: `3` 天（72h）
  - `min_clicks`: `10` 次（低于此值样本不足，暂不处理）
  - `min_harvest_orders`: `3` 单
  - `harvest_max_acos_pct`: `15.00%`（`AUTO` 自动广告跑出的高转化低 ACOS 长尾词即使触发归因延迟提醒也允许正常提词拓词，不阻塞拓词）
  - `bid_down_warning_ratio`: `0.85`（达到目标 ACOS 的 85% 及以上触发高 ACOS 降价观察，覆盖接近目标线的高点击词）
  - `default_bid_down_pct`: `-15%`
- **BR-007（2026-12-11 企业级 PPC 能力升级规则）**：
  - **真实后台表与 Summary 汇总表保护**：支持 `Advertised ASIN/SKU`（含德/日/中别名）、美站英文月份日期（`Dec 06, 2026`）与 ISO `T` 时间戳、欧站整数逗号清洗（`12,00` → `12`、`1,5` 报错）；无 `Date` 列但含 `Start Date`/`End Date` 的汇总表自动识别并在覆盖近 72h 未归因期时输出防误杀告警。
  - **动态 CPA 双因子止损 + RPC 阻尼调价**：有售价属性卡时计算 `target_cpa = selling_price * target_acos_pct / 100`，零单词须同时满足点击与 `spend >= target_cpa * spend_stop_multiplier`（高客单防误杀）；有出单高 ACOS 词按 `rpc = sales_7d / clicks`、`formula_target_bid = rpc * target_acos_pct / 100` 结合点击置信度阻尼计算确定性降幅（限幅 `[-30%, -5%]`），日元 `JPY` 竞价按整数且最低 `2 JPY` 量化；非精准组高 ACOS 词提示单提精准控价 + 原组隔离。
  - **自有品牌词/出单词/ASIN 零误杀硬护栏**：品牌词按词边界匹配且无论是否出单严禁否定；LLM 后置确定性护栏拦截对 `orders_7d > 0` 或归因保护词的否词幻觉；严格 10 位 ASIN 校验，ASIN 否定一律生成 `Negative Product Targeting` / `Campaign Negative Product Targeting`（`asin="B0XXXXXXXX"`），严禁词组否定与 `Campaign Negative Keyword`。
  - **严格连续 N-gram + 跨活动 Exact 查重 + 双格式 Bulk 导出 + 真实 ROI**：N-gram 在原始连续词序列上滑动窗口（杜绝伪连续 2-gram，保留 `usb c`/`for kids` 与日文切分，支持极高 ACOS 劣质词根）；拓词自动跨活动查重既有 `EXACT` 并支持可选原组 `Negative Exact` 隔离；支持 `amazon_bulk_v2` 官方 12 列与 `audit_draft` 中文复核双格式及 CSV 公式注入 `'` 转义；ROI 对降价按幅度核算且对同卡片已被 N-gram 覆盖的零单词去重防虚增。

---

## 3. 工具接口与 LLM 分工契约
- **Python 确定性层（`agents/ad_neg_keywords/tools_api.py`）**：
  - `POST /api/v1/ad-neg-keywords/inspect/upload`：离线 CSV/XLSX 上传保底巡检入口
  - `POST /api/v1/ad-neg-keywords/inspect/erp`：合规 ERP 拉数巡检入口（支持 `mock` / `live`）
  - `POST /api/v1/ad-neg-keywords/inspect/bulk-csv` & `POST /api/v1/ad-neg-keywords/bulk/export`：双格式（`amazon_bulk_v2` / `audit_draft`）导出亚马逊 Bulk 草稿 CSV（默认 `safe_or_approved` 熔断安全过滤 + CSV 公式注入转义）
  - `POST /api/v1/ad-neg-keywords/feishu/push-card`：基于已有 `card_id` 快照与当前已审状态直接推送飞书卡片（不重跑 LLM）
  - `POST /api/v1/ad-neg-keywords/decisions/action` & `POST /api/v1/ad-neg-keywords/actions/apply`：服务端快照强校验二次熔断 + 审计落库 + 默认 `dry_run=True`
  - `POST /api/v1/ad-neg-keywords/decisions/{id}/rollback`：实盘记录 `dry_run=True` 仅预览不锁死 `rolled_back=1`，实盘 ERP 撤销失败保持可重试，支持多活动 N-gram 逐活动回滚与快照/白名单状态同步恢复
  - `POST /api/v1/ad-neg-keywords/inspect/dify`：Dify 统一入口（生产鉴权、`precomputed_json` 防递归透传、Top 50 高优先级裁剪）
- **LLM 层职责（`semantic_classifier.py`）**：
  - 仅接收预过滤后的候选词 + 对应 ASIN 商品属性卡（材质、规格、明确不兼容点、自家品牌词、竞品词），输出分类决策（`精准否定`/`词组否定`/`降价观察`/`提词拓词`/`暂不处理`）、中文理由及小语种直译。

---

## 4. 可测试验收标准（Given / When / Then）
- **AC-001（三站报表清洗与 40 条基线 100% 数值对齐）**：Given 美(UTF-8-SIG)/德(CP1252 欧式逗号)/日(CP932 Shift-JIS)三份原始样本与 `reference_date=2026-12-10` → When 剔除近 3 天(`> 2026-12-07`) 并按词聚合 → Then 40 条评测样本的 `settled_clicks`、`settled_spend`、`settled_orders_7d`、`settled_acos_pct` 与人工真值 100% 一致。
- **AC-002（归因延迟陷阱防误杀）**：Given 词 `noise cancelling earbuds for airplane` 已归因期 31 单但近 3 天 0 单 → When 执行巡检 → Then 标记 `attribution_trap_warning=True` 且不判为否定词。
- **AC-003（低点击与零点击安全保护）**：Given 点击数为 0 或 2~3 次的搜索词 → When 执行预过滤 → Then 不报除零错误，直接归入 `INSUFFICIENT_DATA` / `暂不处理`。
- **AC-004（缺失核心列显式报错）**：Given 缺少花费或搜索词列的 CSV → When 解析 → Then 抛出 `MissingRequiredColumnsError` 中文提示，不静默填 `0`。
- **AC-005（写保护默认 dry_run=True）**：Given 调用 `/actions/apply` 或飞书发送未显式关闭 `dry_run` → When 执行 → Then 不向外部发送任何写请求，返回草稿预览与幂等键。
