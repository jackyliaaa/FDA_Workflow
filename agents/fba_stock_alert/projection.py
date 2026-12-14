"""Deterministic FBA inventory projection and operator guidance."""

from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction
from math import ceil

from agents.fba_stock_alert.enterprise_engine import (
    assign_abc_tiers,
    build_air_sea_split,
    build_inventory_layers_and_alerts,
    build_sourcing_plan,
    build_warehouse_replenishment_plan,
    compute_financial_summary,
    compute_weighted_demand,
    expand_planned_promo_uplift,
    get_effective_policy,
    resolve_currency,
)
from shared.domain_rules.marketplace import currency_quantizer

DAY = timedelta(days=1)
RISK_LABELS = {
    "out": "当前可售库存耗尽",
    "shortage": "预计缺货",
    "same_day": "同日到货风险",
    "reorder": "计划补货",
    "review": "数据待核对",
    "no_demand": "无需求",
    "normal": "正常",
    "ignored": "已忽略（清仓/不补货）",
}
PRIORITY = {risk: i for i, risk in enumerate(RISK_LABELS)}


def forecast(workbook, sku, history, lifecycle_stage: str = "mature"):
    stage = (lifecycle_stage or "mature").strip().lower()
    first_seen_day = (
        min(
            (
                workbook["start"] + i * DAY
                for i in range(7)
                if workbook["sales"].get((sku, workbook["start"] + i * DAY)) is not None
            ),
            default=None,
        )
        if stage == "new"
        else None
    )
    values = {}
    missing = []
    excluded = []
    for i in range(7):
        day = workbook["start"] + i * DAY
        sold = workbook["sales"].get((sku, day))
        if sold is None:
            if stage == "new" and first_seen_day is not None and day < first_seen_day:
                continue
            missing.append(day.isoformat())
        elif sold == 0 and history.get((sku, day - DAY)) == 0 and history.get((sku, day)) == 0:
            excluded.append(day.isoformat())
        else:
            values[day] = sold
    if not values or (stage == "new" and len(values) < 3):
        mean = None
    else:
        mean = Fraction(sum(values.values()), len(values))
    latest = values.get(workbook["date"])
    spike = latest if mean and latest and latest >= Fraction(3, 2) * mean else None
    return mean, spike, missing, excluded, len(values)


def _simulate_horizon(
    start,
    opening,
    daily_demand,
    receipts,
    days,
    safety_stock,
    first_day_fraction=1,
    promo_uplifts=None,
):
    balance = Fraction(opening)
    first_gap = first_same_day = first_unsafe = None
    shortage = Fraction(0)
    balances = {}
    daily_gaps = {}
    uplifts = promo_uplifts or {}
    for i in range(days):
        day = start + i * DAY
        delivery = receipts[day]
        available = balance + delivery
        base_d = daily_demand + uplifts.get(day, Fraction(0))
        demand = base_d * first_day_fraction if not i else base_d
        if balance < demand <= available and first_same_day is None:
            first_same_day = day
        gap = max(Fraction(0), demand - available)
        daily_gaps[day] = gap
        if gap:
            first_gap = first_gap or day
            shortage += gap
        balance = max(Fraction(0), available - demand)
        if safety_stock is not None and balance < safety_stock and first_unsafe is None:
            first_unsafe = day
        balances[day] = balance
    return first_gap, first_same_day, first_unsafe, shortage, balances, daily_gaps


def project(
    start,
    opening,
    daily_demand,
    receipts,
    days,
    safety_stock,
    first_day_fraction=1,
    promo_uplifts=None,
):
    first_gap, first_same_day, first_unsafe, shortage, balances, _ = _simulate_horizon(
        start,
        opening,
        daily_demand,
        receipts,
        days,
        safety_stock,
        first_day_fraction=first_day_fraction,
        promo_uplifts=promo_uplifts,
    )
    return first_gap, first_same_day, first_unsafe, shortage, balances


def _frac_to_decimal_str(value: Fraction, places: str = "0.01") -> str:
    return str((Decimal(value.numerator) / Decimal(value.denominator)).quantize(Decimal(places)))


def _build_daily_curve(
    start, opening, daily_demand, receipts, first_day_fraction, days=30, promo_uplifts=None
):
    balance = Fraction(opening)
    curve = []
    uplifts = promo_uplifts or {}
    for i in range(days):
        day = start + i * DAY
        delivery = receipts[day]
        available = balance + delivery
        base_d = daily_demand + uplifts.get(day, Fraction(0))
        demand = base_d * first_day_fraction if not i else base_d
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
    promo_uplifts=None,
    first_day_fraction=1,
):
    if settings is None or demand is None:
        return {
            "state": "review",
            "units": None,
            "raw_units": 0,
            "basis": "采购参数或有效销量样本不足。",
        }
    if unknown or missing:
        return {
            "state": "review",
            "units": None,
            "raw_units": 0,
            "basis": "请先确认待核对的在途日期或缺失销量。",
        }
    if not demand or (first_gap is None and first_unsafe is None):
        return {
            "state": "none",
            "units": 0,
            "raw_units": 0,
            "basis": "当前预测未触发采购建议。",
        }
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
    uplifts = promo_uplifts or {}
    running = balances.get(arrival - DAY, Fraction(opening))
    largest_gap = Fraction(0)
    for i in range(coverage):
        day = arrival + i * DAY
        base_d = demand + uplifts.get(day, Fraction(0))
        day_demand = (
            base_d * first_day_fraction if (day == start and first_day_fraction < 1) else base_d
        )
        running += receipts[day] - day_demand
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
    if row.get("whitelisted_no_restock"):
        return {
            "summary": (
                f"{label}。日终可履约 {row['available']} 件，"
                "已标记清仓/不补货，跳过补货与断货损失核算。"
            ),
            "action": "已标记清仓/不补货，跳过补货。",
        }
    evidence = [f"日终可履约 {row['available']} 件，待入库 {row['inbound_total']} 件。"]
    if row.get("fc_transfer_injected"):
        evidence.append(f"含仓间调拨预计到货 {row['fc_transfer_injected']} 件。")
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
    elif "新品样本偏少" in str(row["purchase"].get("basis") or ""):
        evidence.append("新品有效销量样本少于 14 天，建议小单快反核对。")
    return {"summary": label + "。" + "".join(evidence), "action": action}


def analyze(
    workbook,
    history=None,
    coverage=14,
    *,
    policy=None,
    promo_plans=None,
    ignored_skus=None,
):
    if not 1 <= coverage <= 90:
        raise ValueError("目标覆盖天数应为 1–90。")
    effective_policy = get_effective_policy(policy)
    spike_ratio_pct = int(effective_policy.get("spike_ratio_pct") or 150)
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
    sales_30d = workbook.get("sales_30d") or {}
    promo_dates = workbook.get("promo_days") or set()
    capacity_health = workbook.get("capacity_health")
    ignored_set = set(ignored_skus or ())

    grouped = defaultdict(list)
    for (sku, identifier), shipment in workbook["shipments"].items():
        grouped[sku].append({"shipment_id": identifier, **shipment})
    results = []
    for sku, (name, available) in workbook["inventory"].items():
        sku_meta = meta_by_sku.get(sku, {})
        lifecycle_stage = str(sku_meta.get("lifecycle_stage") or "mature")
        settings = workbook["settings"].get(sku)
        safety = settings["safety_stock"] if settings else None
        horizon = max(90, (settings["lead_days"] if settings else 1) + coverage)
        sku_30d_count = sum(1 for (s_sku, _) in sales_30d if s_sku == sku)
        has_30d = sku_30d_count > 7 or (lifecycle_stage.lower() == "new" and sku_30d_count >= 3)
        if has_30d:
            demand, spike, missing, excluded, promo_excluded, count = compute_weighted_demand(
                sku=sku,
                sales_30d=sales_30d,
                history=history,
                promo_dates=promo_dates,
                snapshot_date=snapshot,
                lifecycle_stage=lifecycle_stage,
                spike_ratio_pct=spike_ratio_pct,
            )
        else:
            demand, spike, missing, excluded, count = forecast(
                workbook, sku, history, lifecycle_stage=lifecycle_stage
            )
            promo_excluded = []

        promo_uplifts = expand_planned_promo_uplift(
            sku, start, max(horizon + coverage, 30), demand or Fraction(0), promo_plans
        )
        batches = grouped[sku]
        receipts = Counter()
        unknown = 0
        for batch in batches:
            eta, remaining = batch["eta"], batch["open_units"]
            if remaining and (eta is None or eta <= snapshot):
                unknown += remaining
            elif remaining:
                receipts[eta] += remaining
        fc_transfer = int(sku_meta.get("fc_transfer_qty") or 0)
        fc_delay = int(effective_policy.get("fc_transfer_delay_days", 5))
        fc_transfer_injected = 0
        if fc_transfer > 0 and fc_delay > 0:
            receipts[snapshot + fc_delay * DAY] += fc_transfer
            fc_transfer_injected = fc_transfer

        risk_days = horizon if demand else 0
        gap, same, low, shortage, balances, daily_gaps = _simulate_horizon(
            start,
            available,
            demand or 0,
            receipts,
            risk_days,
            safety,
            first_day_fraction,
            promo_uplifts=promo_uplifts,
        )
        spike_gap = (
            project(start, available, spike, receipts, horizon, safety, first_day_fraction)[0]
            if spike
            else None
        )
        if spike_gap and gap and spike_gap >= gap:
            spike_gap = None

        is_whitelisted = (sku in ignored_set) or (lifecycle_stage.lower() == "clearance")
        if is_whitelisted:
            risk = "ignored"
        elif available == 0 and fc_transfer_injected == 0:
            risk = "out"
        elif gap and (settings is None or gap <= snapshot + settings["lead_days"] * DAY):
            risk = "shortage"
        elif same and (gap is None or same < gap):
            risk = "same_day"
        elif demand is None or missing or unknown or settings is None:
            risk = "review"
        elif not demand:
            risk = "no_demand"
        elif low or gap:
            risk = "reorder"
        else:
            risk = "normal"

        if is_whitelisted:
            purchase = {
                "state": "none",
                "units": 0,
                "raw_units": 0,
                "basis": "已标记清仓/不补货，跳过补货。",
            }
        else:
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
                promo_uplifts=promo_uplifts,
                first_day_fraction=first_day_fraction,
            )
            if (
                lifecycle_stage.lower() == "new"
                and count < 14
                and purchase.get("state") == "recommended"
            ):
                purchase["basis"] = (
                    str(purchase.get("basis") or "") + "（新品样本偏少，建议小单快反核对）"
                )

        demand_dec = (
            round(Decimal(demand.numerator) / demand.denominator, 4)
            if demand is not None
            else None
        )
        days_of_cover = (
            (Decimal(available) * Decimal(demand.denominator) / Decimal(demand.numerator)).quantize(
                Decimal("0.1")
            )
            if demand and demand > 0
            else None
        )
        inbound_total = sum(b["open_units"] for b in batches)
        rec_units = int(purchase.get("units") or 0)
        raw_needed_units = int(purchase.get("raw_units") or 0)
        layers, cover_metrics, policy_alerts, shipment_alerts = build_inventory_layers_and_alerts(
            available=available,
            inbound_total=inbound_total,
            daily_demand=demand_dec,
            sku_meta=sku_meta,
            batches=batches,
            recommended_units=rec_units,
            capacity_health=capacity_health,
            policy=effective_policy,
        )
        sourcing_plan = build_sourcing_plan(
            needed_units=raw_needed_units,
            layers=layers,
            carton_units=settings["carton_units"] if settings else 12,
            moq=settings["minimum_units"] if settings else 0,
            deduct_open_po=True,
        )
        warehouse_plan = build_warehouse_replenishment_plan(
            snapshot_date=snapshot,
            daily_demand=demand,
            layers=layers,
            known_inbound_units=sum(receipts.values()),
            coverage_days=coverage,
            carton_units=settings["carton_units"] if settings else 12,
            moq=settings["minimum_units"] if settings else 0,
            sku_lead_days=settings["lead_days"] if settings else None,
            sku_meta=sku_meta,
            policy=effective_policy,
            is_whitelisted=is_whitelisted,
            has_review_blocker=bool(unknown or missing),
        )
        currency = resolve_currency(workbook["store"], str(sku_meta.get("currency") or ""))
        q_cur = currency_quantizer(currency)
        if is_whitelisted:
            air_sea_split = {
                "needed": False,
                "mode": "ignored",
                "air_units": 0,
                "sea_units": 0,
                "rescued_units": 0,
                "extra_air_freight_local": "0",
                "extra_air_freight_cny": "0.00",
                "rescued_profit_local": "0",
                "air_roi_ratio": "0.00",
                "recommended": False,
                "requires_production_lead": False,
                "summary": "已标记清仓/不补货，跳过空海联运测算。",
            }
        else:
            air_sea_split = build_air_sea_split(
                sku_meta=sku_meta,
                daily_demand=demand_dec,
                available=available,
                first_gap_date=gap,
                snapshot_date=snapshot,
                total_recommended_units=rec_units,
                currency=currency,
                policy=effective_policy,
                start_date=start,
                receipts=receipts,
                promo_uplifts=promo_uplifts,
                first_day_fraction=first_day_fraction,
                carton_units=settings["carton_units"] if settings else 1,
                layers=layers,
            )

        earliest_arrival = (
            start + (settings["lead_days"] - 1) * DAY
            if settings
            else (start + DAY if available == 0 else start)
        )
        if is_whitelisted:
            unavoidable_gap_units = 0
            horizon_gap_units = 0
        else:
            unavoidable_shortage = sum(
                (g for d, g in daily_gaps.items() if d < earliest_arrival), Fraction(0)
            )
            unavoidable_gap_units = ceil(unavoidable_shortage) if demand is not None else 0
            horizon_gap_units = ceil(shortage) if demand is not None else 0
        sale_price_dec = (
            Decimal(str(sku_meta["sale_price"])) if sku_meta.get("sale_price") else Decimal("0")
        )
        unit_profit_dec = (
            Decimal(str(sku_meta["unit_gross_profit"]))
            if sku_meta.get("unit_gross_profit")
            else Decimal("0")
        )
        unit_cost_cny_dec = (
            Decimal(str(sku_meta["unit_cost_cny"]))
            if sku_meta.get("unit_cost_cny")
            else Decimal("0")
        )
        loss_gmv = (Decimal(unavoidable_gap_units) * sale_price_dec).quantize(q_cur)
        loss_profit = (Decimal(unavoidable_gap_units) * unit_profit_dec).quantize(q_cur)
        po_units_for_cost = int(sourcing_plan.get("new_po_units") or 0)
        po_cost_cny = (Decimal(po_units_for_cost) * unit_cost_cny_dec).quantize(Decimal("0.01"))

        row = {
            "sku": sku,
            "name": name,
            "asin": sku_meta.get("asin", ""),
            "supplier_name": sku_meta.get("supplier_name", ""),
            "unit_cost_cny": sku_meta.get("unit_cost_cny"),
            "currency": currency,
            "sale_price": str(sale_price_dec.quantize(q_cur)) if sale_price_dec > 0 else "",
            "unit_gross_profit": (
                str(unit_profit_dec.quantize(q_cur)) if unit_profit_dec > 0 else ""
            ),
            "lifecycle_stage": lifecycle_stage,
            "whitelisted_no_restock": is_whitelisted,
            "risk": risk,
            "risk_label": RISK_LABELS[risk],
            "available": available,
            "daily_demand": demand_dec,
            "days_of_cover": days_of_cover,
            "days_of_cover_with_inbound": cover_metrics["days_of_cover_with_inbound"],
            "days_of_cover_full_chain": cover_metrics["days_of_cover_full_chain"],
            "safety_stock": safety,
            "lead_days": settings["lead_days"] if settings else None,
            "carton_units": settings["carton_units"] if settings else None,
            "minimum_units": settings["minimum_units"] if settings else None,
            "sample_days": count,
            "excluded_days": excluded,
            "promo_excluded_days": promo_excluded,
            "missing_sales_days": missing,
            "inbound_total": inbound_total,
            "unknown_units": unknown,
            "batches": batches,
            "inventory_layers": layers,
            "policy_alerts": policy_alerts,
            "shipment_alerts": shipment_alerts,
            "sourcing_plan": sourcing_plan,
            "warehouse_plan": warehouse_plan,
            "air_sea_split": air_sea_split,
            "estimated_loss_gmv": str(loss_gmv),
            "estimated_loss_profit": str(loss_profit),
            "estimated_po_cost_cny": str(po_cost_cny),
            "first_gap_date": gap,
            "same_day_date": same,
            "same_day_gap_units": 0 if same else None,
            "below_safety_date": low,
            "forecast_days": risk_days,
            "gap_units": (unavoidable_gap_units if demand is not None else None)
            if not is_whitelisted
            else 0,
            "unavoidable_gap_units": unavoidable_gap_units,
            "horizon_gap_units": horizon_gap_units,
            "fc_transfer_injected": fc_transfer_injected,
            "spike_gap_date": spike_gap,
            "purchase": purchase,
            "daily_curve": _build_daily_curve(
                start,
                available,
                demand or 0,
                receipts,
                first_day_fraction,
                days=30,
                promo_uplifts=promo_uplifts,
            ),
        }
        row["guidance"] = explain(row)
        if intraday:
            row["guidance"]["summary"] = row["guidance"]["summary"].replace(
                "日终可履约", "采集时可履约", 1
            )
        results.append(row)

    assign_abc_tiers(results)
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
    site_currency = resolve_currency(workbook["store"])
    financial_summary = compute_financial_summary(
        items=results, currency=site_currency, policy=effective_policy
    )
    enterprise_alerts_summary = {
        "low_inventory_fee_count": sum(
            1
            for r in results
            if any(a["code"] == "low_inventory_fee_risk" for a in r["policy_alerts"])
        ),
        "aged_inventory_count": sum(
            1
            for r in results
            if any(a["code"] in {"aged_181_warn", "aged_365_critical"} for a in r["policy_alerts"])
        ),
        "delayed_shipment_count": sum(
            sum(1 for a in r["shipment_alerts"] if a["code"] == "shipment_delayed")
            for r in results
        ),
        "discrepancy_shipment_count": sum(
            sum(1 for a in r["shipment_alerts"] if a["code"] == "receiving_discrepancy")
            for r in results
        ),
        "air_sea_recommended_count": sum(1 for r in results if r["air_sea_split"]["recommended"]),
        "whitelisted_count": sum(1 for r in results if r["whitelisted_no_restock"]),
    }

    result: dict[str, object] = {
        "store": workbook["store"],
        "timezone": workbook["timezone"],
        "snapshot_date": snapshot,
        "coverage_days": coverage,
        "risk_counts": risk_counts,
        "total_recommended_units": total_recommended_units,
        "policy_profile": {
            "monthly_po_budget_cny": effective_policy["monthly_po_budget_cny"],
            "air_freight_min_roi_ratio": effective_policy["air_freight_min_roi_ratio"],
            "low_inventory_fee_dos_threshold": effective_policy["low_inventory_fee_dos_threshold"],
            "capacity_utilization_warn_pct": effective_policy["capacity_utilization_warn_pct"],
            "ipi_min_threshold": effective_policy["ipi_min_threshold"],
            "alert_dedup_hours": effective_policy["alert_dedup_hours"],
            "fc_transfer_delay_days": effective_policy["fc_transfer_delay_days"],
            "fx_rates": effective_policy["fx_rates"],
        },
        "capacity_health": capacity_health,
        "financial_summary": financial_summary,
        "enterprise_alerts_summary": enterprise_alerts_summary,
        "items": results,
    }
    if intraday:
        result.update(
            source=workbook["source"],
            captured_at=workbook["captured_at"],
            sales_through=workbook["end"],
        )
    return result
