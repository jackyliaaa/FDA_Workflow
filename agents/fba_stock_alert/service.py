"""编排离线分析、演示数据及飞书卡片预览。"""

import csv
from datetime import date, timedelta

from agents.fba_stock_alert.analysis import STATUS_LABELS, AlertReport, analyze
from agents.fba_stock_alert.reports import (
    DailySales,
    Inventory,
    parse_inventory,
    parse_sales,
)
from shared.domain_rules.marketplace import get_marketplace_config, site_today


def from_reports(
    inventory_file: tuple[str, bytes],
    sales_file: tuple[str, bytes],
    *,
    site: str,
    store: str,
    reference_date: date | None,
) -> AlertReport:
    cfg = get_marketplace_config(site)
    store = store.strip()
    if not store or len(store) > 100:
        raise ValueError("店铺 ID 不能为空且长度不能超过 100")
    today = site_today(cfg.site)
    ref = reference_date if reference_date is not None else today
    if ref > today or ref < date(2000, 2, 1):
        raise ValueError("快照日期必须是站点当天或之前的有效日期")
    try:
        inventory = parse_inventory(*inventory_file, cfg.site, store, cfg.eu_number_format)
    except (ValueError, csv.Error) as exc:
        raise ValueError(f"库存快照：{exc}") from exc
    try:
        sales = parse_sales(*sales_file, cfg.site, store, cfg.eu_number_format)
    except (ValueError, csv.Error) as exc:
        raise ValueError(f"日销量报表：{exc}") from exc
    return analyze(
        inventory,
        sales,
        site=cfg.site,
        store=store,
        timezone=cfg.timezone.key,
        reference_date=ref,
    )


def demo(site: str) -> AlertReport:
    cfg = get_marketplace_config(site)
    ref = site_today(cfg.site)
    inventory = {
        "DEMO-OUT": Inventory(0, 100),
        "DEMO-HIGH": Inventory(36, 80),
        "DEMO-WATCH": Inventory(60, 20),
        "DEMO-NORMAL": Inventory(180, 30),
        "DEMO-NO-SALES": Inventory(60, 0),
        "DEMO-INCOMPLETE": Inventory(30, 0),
    }
    sales = {
        msku: {
            ref - timedelta(days=i): DailySales(
                units=0 if msku == "DEMO-NO-SALES" else 2,
                ending_fulfillable=0 if i == 3 else 20,
                promotion=i == 10,
            )
            for i in range(1, 31)
            if msku != "DEMO-INCOMPLETE" or i != 4
        }
        for msku in inventory
    }
    return analyze(
        inventory,
        sales,
        site=cfg.site,
        store="demo",
        timezone=cfg.timezone.key,
        reference_date=ref,
    )


def build_card(report: AlertReport) -> dict:
    counts = "  |  ".join(f"{label} {report.counts[s]}" for s, label in STATUS_LABELS.items())
    flagged = [row for row in report.rows if row.status in {"stockout", "high", "review", "watch"}]
    lines = [
        f"{STATUS_LABELS[row.status]} · {row.msku} · 可售 "
        f"{row.fulfillable if row.fulfillable is not None else '—'} · "
        f"覆盖 {row.cover if row.cover is not None else '—'} 天"
        for row in flagged[:10]
    ]
    if len(flagged) > 10:
        lines.append(f"另有 {len(flagged) - 10} 条，请查看完整报告。")
    return {
        "header": {
            "title": {"tag": "plain_text", "content": f"FBA 断货预警 · {report.site}"},
            "template": "red" if report.counts["stockout"] or report.counts["high"] else "blue",
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "plain_text",
                    "content": (
                        f"{report.store} · {report.reference_date} · {report.timezone}\n{counts}"
                    ),
                },
            },
            {
                "tag": "div",
                "text": {
                    "tag": "plain_text",
                    "content": "\n".join(lines) or "暂无需要跟进的预警。",
                },
            },
        ],
    }
