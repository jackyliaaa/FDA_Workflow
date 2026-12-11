# 亚马逊广告投放分析业务样例数据包（已脱敏）

本文件夹为**亚马逊广告否定词/调价分析 Agent** 的全套测试与评测输入包，所有店铺名、品牌名、Campaign 名及竞品 ASIN 均已完成脱敏。

## 文件清单与用途

| 文件名 | 编码格式 | 数据行数 | 核心用途与测试考察点 |
| :--- | :--- | :--- | :--- |
| `01_US_Sponsored_Products_Search_Term_Report.csv` | `UTF-8-SIG` | 374 行 | 美国站原始 SP 搜索词报表（美元 `$`、千位分隔符 `$1,099.80`、0 点击曝光行、近 48~72h 未归因陷阱） |
| `02_DE_Sponsored_Products_Search_Term_Report_EU.csv` | `CP1252` (西欧编码) | 138 行 | 德国站原始报表（含德语变音符 `ä/ö/ü/ß`、欧式逗号小数 `"26,40 €"` 与千位点 `"1.199,85 €"`，专测编码探测与欧站数字清洗） |
| `03_JP_Sponsored_Products_Search_Term_Report_SJIS.csv` | `CP932` (Shift-JIS) | 107 行 | 日本站原始报表（全角 `￥` 与日文 Shift-JIS 编码，专测多站点编码自适应） |
| `04_Product_Attribute_Cards.md` | `UTF-8` | 3 个 ASIN | 核心商品属性卡（物理规格、明确不兼容/排除点、自家品牌词与竞品词清单） |
| `05_Historical_Manual_Decisions_Eval.csv` | `UTF-8-SIG` | 40 条 | 运营历史人工判定标准答案集（与上述报表 `<= 2026-12-07` 已归因期汇总指标 100% 精确对齐） |

## 评测集判定分布（40 条）
- `精准否定`: 12 条
- `词组否定`: 5 条
- `降价观察`: 8 条
- `提词拓词`: 7 条
- `暂不处理`: 8 条（含近 48~72 小时归因延迟保护词、低点击样本不足词、自家品牌词）

## 后续放入工作区位置
确认可用后，可直接将本文件夹内容复制到你主工作区的评测目录：
`C:\Users\Crocodile\.gemini\antigravity\scratch\crossborder-fde-workspace\agents\ad_neg_keywords\evals\`
