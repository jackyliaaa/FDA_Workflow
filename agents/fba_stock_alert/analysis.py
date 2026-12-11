"""站点自然日上的 FBA 断货预警计算。"""

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal

from agents.fba_stock_alert.reports import DailySales, Inventory

STATUS_LABELS = {
    "stockout": "已断货",
    "high": "高危",
    "review": "待核对",
    "watch": "关注补货",
    "no_sales": "无动销",
    "normal": "正常",
}
STATUS_ORDER = {status: index for index, status in enumerate(STATUS_LABELS)}


@dataclass(frozen=True, slots=True)
class AlertRow:
    msku: str
    asin: str
    fulfillable: int | None
    inbound: int | None
    valid_days_7: int
    valid_days_30: int
    missing_days: int
    daily_sales: Decimal | None
    cover: Decimal | None
    cover_with_inbound: Decimal | None
    status: str
    reason: str


@dataclass(frozen=True, slots=True)
class AlertReport:
    site: str
    store: str
    timezone: str
    reference_date: date
    counts: dict[str, int]
    rows: list[AlertRow]


def _row(
    msku: str, snapshot: Inventory | None, history: dict[date, DailySales], days: list[date]
) -> AlertRow:
    recent: list[int] = []
    eligible: list[int] = []
    missing = 0
    for index, day in enumerate(days):
        sale = history.get(day)
        if sale is None:
            missing += 1
        elif sale.ending_fulfillable > 0 and not sale.promotion:
            eligible.append(sale.units)
            if index < 7:
                recent.append(sale.units)

    current = snapshot.fulfillable if snapshot else None
    inbound = snapshot.inbound if snapshot else None
    sales = cover = cover_with_inbound = None
    status = "review"
    if snapshot is None:
        reason = "未匹配到库存快照"
    elif missing:
        reason = f"缺少最近 30 天中的 {missing} 天销量记录"
    elif not recent or not eligible:
        reason = "近 7 天或近 30 天无有效销量日"
    else:
        numerator = 6 * sum(recent) * len(eligible) + 4 * sum(eligible) * len(recent)
        denominator = 10 * len(recent) * len(eligible)
        sales = Decimal(numerator) / denominator
        if numerator == 0:
            status, reason = "no_sales", "有效销量日均为 0"
        else:
            available_days = snapshot.fulfillable * denominator
            coverage = Decimal(available_days) / numerator
            cover = coverage.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            total_units = snapshot.fulfillable + snapshot.inbound
            cover_with_inbound = (Decimal(total_units * denominator) / numerator).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            if available_days < 25 * numerator:
                status, reason = "high", "当前可售覆盖不足 25 天"
            elif available_days <= 35 * numerator:
                status, reason = "watch", "当前可售覆盖为 25–35 天"
            else:
                status, reason = "normal", "当前可售覆盖超过 35 天"
    if current == 0:
        reason = "FBA 当前可售库存为 0" + (f"；{reason}" if status == "review" else "")
        status = "stockout"
    return AlertRow(
        msku,
        snapshot.asin if snapshot else "",
        current,
        inbound,
        len(recent),
        len(eligible),
        missing,
        sales,
        cover,
        cover_with_inbound,
        status,
        reason,
    )


def analyze(
    inventory: dict[str, Inventory],
    sales: dict[str, dict[date, DailySales]],
    *,
    site: str,
    store: str,
    timezone: str,
    reference_date: date,
) -> AlertReport:
    days = [reference_date - timedelta(days=i) for i in range(1, 31)]
    window = set(days)
    recent_skus = {msku for msku, history in sales.items() if window.intersection(history)}
    rows = [
        _row(msku, inventory.get(msku), sales.get(msku, {}), days)
        for msku in inventory.keys() | recent_skus
    ]
    rows.sort(
        key=lambda item: (
            STATUS_ORDER[item.status],
            item.cover if item.cover is not None else Decimal("Infinity"),
            item.msku,
        )
    )
    counts = Counter(row.status for row in rows)
    return AlertReport(
        site,
        store,
        timezone,
        reference_date,
        {s: counts[s] for s in STATUS_LABELS},
        rows,
    )
