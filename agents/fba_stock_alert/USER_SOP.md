# FBA 断货预警操作指南

从工作台左侧打开「FBA 断货预警」。选择站点后点击「加载演示数据」，即可查看已断货、高危、待核对和无动销等情况。

使用自己的报表时，下载库存模板和销量模板，删除示例行，再填入数据。每次选择一个站点和店铺，填写库存快照的站点日期。销量表应覆盖该日前的 30 个完整自然日，每个 MSKU 每天一行。无销售的日期填写 0，缺少日期会提示待核对。

点击「运行预警」后，优先处理已断货和高危商品，再补齐待核对的报表。点击状态卡片筛选，或按 MSKU、ASIN 搜索。可以导出当前筛选结果，也可以展开飞书卡片预览。

## 批处理和飞书

```powershell
uv run python -m agents.fba_stock_alert.cli --site US --store my-store --reference-date 2026-12-10 --inventory .\inventory.csv --sales .\sales.xlsx
```

命令默认输出 JSON 到标准输出。定时任务可在报表更新后按店铺执行。配置本地 `.env` 中的 `FBA_FEISHU_WEBHOOK_URL`，签名验证开启时同时配置 `FBA_FEISHU_WEBHOOK_SECRET`。先在测试群核对预览，真实发送时才加 `--send`。

使用现有飞书应用机器人时，配置 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FBA_FEISHU_CHAT_ID`，并传入 `--transport app --send`。当前命令每次显式发送一次，安排定时任务时应避免重复触发。
