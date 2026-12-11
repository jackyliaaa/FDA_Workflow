"""Deterministic FBA inventory projection and operator guidance."""

from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction
from math import ceil

DAY = timedelta(days=1)
RISK_LABELS = {
    "out": "当前可售库存耗尽",
    "shortage": "预计缺货",
    "same_day": "同日到货风险",
    "reorder": "计划补货",
    "review": "数据待核对",
    "no_demand": "无观测需求",
    "normal": "正常",
}
PRIORITY = {risk: i for i, risk in enumerate(RISK_LABELS)}


def forecast(workbook, sku, history):
    values = {}
    missing = []
    excluded = []
    for i in range(7):
        day = workbook["start"] + i * DAY
        sold = workbook["sales"].get((sku, day))
        if sold is None:
            missing.append(day.isoformat())
        elif sold == 0 and history.get((sku, day - DAY)) == 0 and history.get((sku, day)) == 0:
            excluded.append(day.isoformat())
        else:
            values[day] = sold
    mean = Fraction(sum(values.values()), len(values)) if values else None
    latest = values.get(workbook["date"])
    spike = latest if mean and latest and latest >= Fraction(3, 2) * mean else None
    return mean, spike, missing, excluded, len(values)


def project(start, opening, daily_demand, receipts, days, safety_stock, first_day_fraction=1):
    balance = Fraction(opening)
    first_gap = first_same_day = first_unsafe = None
    shortage = Fraction(0)
    balances = {}
    for i in range(days):
        day = start + i * DAY
        delivery = receipts[day]
        available = balance + delivery
        demand = daily_demand * first_day_fraction if not i else daily_demand
        if balance < demand <= available and first_same_day is None:
            first_same_day = day
        gap = max(Fraction(0), demand - available)
        if gap:
            first_gap = first_gap or day
            shortage += gap
        balance = max(Fraction(0), available - demand)
        if safety_stock is not None and balance < safety_stock and first_unsafe is None:
            first_unsafe = day
        balances[day] = balance
    return first_gap, first_same_day, first_unsafe, shortage, balances


def _frac_to_decimal_str(value: Fraction, places: str = "0.01") -> str:
    return str((Decimal(value.numerator) / Decimal(value.denominator)).quantize(Decimal(places)))


def _build_daily_curve(start, opening, daily_demand, receipts, first_day_fraction, days=30):
    balance = Fraction(opening)
    curve = []
    for i in range(days):
        day = start + i * DAY
        delivery = receipts[day]
        available = balance + delivery
        demand = daily_demand * first_day_fraction if not i else daily_demand
        gap = max(Fraction(0), demand - available)
        balance = max(Fraction(0), available - demand)
        curve.append(
            {
                "date": day.isoformat(),
                "balance": _frac_to_decimal_str(balance),
                "receipt": int(delivery),
                "gap": _frac_to_decimal_str(gap),
            }
        )
    return curve


def purchase_plan(
    start,
    opening,
    demand,
    receipts,
    settings,
    coverage,
    unknown,
    missing,
    first_gap,
    first_unsafe,
    balances,
):
    if settings is None or demand is None:
        return {"state": "review", "units": None, "basis": "采购参数或有效销量样本不足。"}
    if unknown or missing:
        return {"state": "review", "units": None, "basis": "请先确认待核对的在途日期或缺失销量。"}
    if not demand or (first_gap is None and first_unsafe is None):
        return {"state": "none", "units": 0, "basis": "当前预测未触发采购建议。"}
    lead = settings["lead_days"] * DAY
    trigger = min(d for d in (first_gap, first_unsafe) if d is not None)
    arrival = max(start + (settings["lead_days"] - 1) * DAY, trigger)
    deadline = trigger - lead
    ordering_day = arrival - lead
    dates = {
        "latest_order_date": deadline,
        "order_date": ordering_day,
        "available_date": arrival,
        "gap_before_arrival": first_gap is not None and first_gap < arrival,
    }
    running = balances.get(arrival - DAY, Fraction(opening))
    largest_gap = Fraction(0)
    for i in range(coverage):
        running += receipts[arrival + i * DAY] - demand
        largest_gap = max(largest_gap, -running)
    raw = ceil(max(largest_gap, settings["safety_stock"] - running, 0))
    carton = settings["carton_units"]
    minimum = settings["minimum_units"]
    units = ((max(raw, minimum) + carton - 1) // carton) * carton if raw else 0
    return {
        **dates,
        "state": "recommended" if units else "none",
        "units": units,
        "raw_units": raw,
        "coverage_days": coverage,
        "minimum_units": minimum,
        "carton_units": carton,
        "basis": f"覆盖到货日起 {coverage} 天，并保留 {settings['safety_stock']} 件安全库存。",
    }


def explain(row):
    label = row["risk_label"]
    evidence = [f"日终可履约 {row['available']} 件，待入库 {row['inbound_total']} 件。"]
    if row["daily_demand"] is not None:
        evidence.append(
            f"以 {row['sample_days']} 个有效销量日估算，每天约 {row['daily_demand']:.2f} 件。"
        )
    if row["first_gap_date"]:
        evidence.append(f"按已知供给，预计首次缺口为 {row['first_gap_date']}。")
    if row["same_day_date"]:
        evidence.append(
            f"{row['same_day_date']} 需要当天入库转可售；若按期可售，当天预计缺口为 0 件。"
        )
    if row["unknown_units"]:
        evidence.append(f"{row['unknown_units']} 件在途的可售日期待确认，当前推演未计入。")
    if row["spike_gap_date"]:
        evidence.append(
            f"若延续最新一个有效日的销量，可能提前至 {row['spike_gap_date']} 出现缺口。"
        )
    if row["purchase"].get("gap_before_arrival") or row["risk"] == "out":
        action = "优先核实在途可售时间，确认能否加急补足缺口。"
    elif row["same_day_date"]:
        action = "在预计可售日前跟进接收状态，并核实当天可售数量。"
    elif row["risk"] == "shortage":
        action = "核对采购最迟日期和可提前转可售的货件。"
    elif row["risk"] == "review" or row["unknown_units"]:
        action = "补齐缺失数据后重新上传。"
    elif row["purchase"]["units"]:
        action = f"按整箱规格准备采购 {row['purchase']['units']} 件。"
    elif row["spike_gap_date"]:
        action = "核实销量突增是否持续，并提前与供应链确认补货时效。"
    else:
        action = "继续观察库存和销量变化。"
    if row["purchase"]["state"] == "review":
        evidence.append("采购量待确认。" + row["purchase"]["basis"])
    return {"summary": label + "。" + "".join(evidence), "action": action}


def analyze(workbook, history=None, coverage=14):
    if not 1 <= coverage <= 90:
        raise ValueError("目标覆盖天数应为 1–90。")
    snapshot = workbook["date"]
    intraday = "captured_at" in workbook
    start = snapshot if intraday else snapshot + DAY
    first_day_fraction = (
        Fraction(workbook["remaining_seconds"], workbook["day_seconds"]) if intraday else 1
    )
    history = dict(history or {})
    if not intraday:
        history.update(
            {(sku, snapshot): quantity for sku, (_, quantity) in workbook["inventory"].items()}
        )
    meta_by_sku = workbook.get("meta_by_sku") or {}
    grouped = defaultdict(list)
    for (sku, identifier), shipment in workbook["shipments"].items():
        grouped[sku].append({"shipment_id": identifier, **shipment})
    results = []
    for sku, (name, available) in workbook["inventory"].items():
        settings = workbook["settings"].get(sku)
        safety = settings["safety_stock"] if settings else None
        horizon = max(90, (settings["lead_days"] if settings else 1) + coverage)
        demand, spike, missing, excluded, count = forecast(workbook, sku, history)
        batches = grouped[sku]
        receipts = Counter()
        unknown = 0
        for batch in batches:
            eta, remaining = batch["eta"], batch["open_units"]
            if remaining and (eta is None or eta <= snapshot):
                unknown += remaining
            elif remaining:
                receipts[eta] += remaining
        risk_days = horizon if demand else 0
        gap, same, low, shortage, balances = project(
            start, available, demand or 0, receipts, risk_days, safety, first_day_fraction
        )
        spike_gap = (
            project(start, available, spike, receipts, horizon, safety, first_day_fraction)[0]
            if spike
            else None
        )
        if spike_gap and gap and spike_gap >= gap:
            spike_gap = None
        if available == 0:
            risk = "out"
        elif same and (gap is None or same < gap):
            risk = "same_day"
        elif gap and (settings is None or gap <= snapshot + settings["lead_days"] * DAY):
            risk = "shortage"
        elif demand is None or missing or unknown or settings is None:
            risk = "review"
        elif not demand:
            risk = "no_demand"
        elif low or gap:
            risk = "reorder"
        else:
            risk = "normal"
        purchase = purchase_plan(
            start,
            available,
            demand,
            receipts,
            settings,
            coverage,
            unknown,
            missing,
            gap,
            low,
            balances,
        )
        days_of_cover = (
            (Decimal(available) * Decimal(demand.denominator) / Decimal(demand.numerator)).quantize(
                Decimal("0.1")
            )
            if demand and demand > 0
            else None
        )
        sku_meta = meta_by_sku.get(sku, {})
        row = {
            "sku": sku,
            "name": name,
            "asin": sku_meta.get("asin", ""),
            "supplier_name": sku_meta.get("supplier_name", ""),
            "unit_cost_cny": sku_meta.get("unit_cost_cny"),
            "risk": risk,
            "risk_label": RISK_LABELS[risk],
            "available": available,
            "daily_demand": round(Decimal(demand.numerator) / demand.denominator, 4)
            if demand is not None
            else None,
            "days_of_cover": days_of_cover,
            "safety_stock": safety,
            "lead_days": settings["lead_days"] if settings else None,
            "carton_units": settings["carton_units"] if settings else None,
            "minimum_units": settings["minimum_units"] if settings else None,
            "sample_days": count,
            "excluded_days": excluded,
            "missing_sales_days": missing,
            "inbound_total": sum(b["open_units"] for b in batches),
            "unknown_units": unknown,
            "batches": batches,
            "first_gap_date": gap,
            "same_day_date": same,
            "same_day_gap_units": 0 if same else None,
            "below_safety_date": low,
            "forecast_days": risk_days,
            "gap_units": ceil(shortage) if demand is not None else None,
            "spike_gap_date": spike_gap,
            "purchase": purchase,
            "daily_curve": _build_daily_curve(
                start, available, demand or 0, receipts, first_day_fraction, days=30
            ),
        }
        row["guidance"] = explain(row)
        if intraday:
            row["guidance"]["summary"] = row["guidance"]["summary"].replace(
                "日终可履约", "采集时可履约", 1
            )
        results.append(row)
    results.sort(
        key=lambda row: (
            PRIORITY[row["risk"]],
            row["first_gap_date"] or row["same_day_date"] or snapshot + 1000 * DAY,
            row["sku"],
        )
    )
    risk_counts = {risk: sum(1 for row in results if row["risk"] == risk) for risk in RISK_LABELS}
    total_recommended_units = sum(
        int(row["purchase"]["units"] or 0) for row in results if row["purchase"].get("units")
    )
    result = {
        "store": workbook["store"],
        "timezone": workbook["timezone"],
        "snapshot_date": snapshot,
        "coverage_days": coverage,
        "risk_counts": risk_counts,
        "total_recommended_units": total_recommended_units,
        "items": results,
    }
    if intraday:
        result.update(
            source=workbook["source"],
            captured_at=workbook["captured_at"],
            sales_through=workbook["end"],
        )
    return result
