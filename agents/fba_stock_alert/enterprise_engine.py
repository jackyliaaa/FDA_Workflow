"""FBA 断货预警企业级确定性计算核心（全程 Decimal/Fraction，零 float）。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from math import ceil, floor
from typing import Any

from shared.domain_rules.marketplace import currency_quantizer

DAY = timedelta(days=1)

FX_TO_CNY: dict[str, Decimal] = {
    "USD": Decimal("7.20"),
    "GBP": Decimal("9.10"),
    "EUR": Decimal("7.80"),
    "JPY": Decimal("0.048"),
    "CAD": Decimal("5.25"),
    "AUD": Decimal("4.70"),
    "CNY": Decimal("1.00"),
}

# 仅保留实际参与计算的生效策略参数
ENTERPRISE_3M_DEFAULTS: dict[str, Any] = {
    "monthly_po_budget_cny": "450000.00",
    "air_freight_min_roi_ratio": "1.50",
    "low_inventory_fee_dos_threshold": 28,
    "capacity_utilization_warn_pct": "85.00",
    "ipi_min_threshold": 450,
    "alert_dedup_hours": 24,
    "default_coverage_days": 21,
    "spike_ratio_pct": 150,
    "fc_transfer_delay_days": 5,
    "lead_3pl_to_fba": 10,
    "lead_local_to_3pl": 25,
    "lead_factory_to_local": 15,
    "safety_days_fba": 7,
    "safety_days_3pl": 7,
    "safety_days_local": 5,
    "fx_rates": {k: str(v) for k, v in FX_TO_CNY.items()},
}

LIFECYCLE_WEIGHTS: dict[str, tuple[Fraction, Fraction]] = {
    "new": (Fraction(4, 5), Fraction(1, 5)),
    "growth": (Fraction(7, 10), Fraction(3, 10)),
    "mature_hero": (Fraction(3, 5), Fraction(2, 5)),
    "mature": (Fraction(3, 5), Fraction(2, 5)),
    "seasonal": (Fraction(3, 5), Fraction(2, 5)),
    "clearance": (Fraction(0), Fraction(0)),
}

SITE_CURRENCY_MAP: dict[str, str] = {
    "Amazon.com": "USD",
    "Amazon.co.uk": "GBP",
    "Amazon.de": "EUR",
    "Amazon.fr": "EUR",
    "Amazon.it": "EUR",
    "Amazon.es": "EUR",
    "Amazon.co.jp": "JPY",
    "Amazon.ca": "CAD",
    "Amazon.com.au": "AUD",
    "US": "USD",
    "UK": "GBP",
    "DE": "EUR",
    "FR": "EUR",
    "IT": "EUR",
    "ES": "EUR",
    "JP": "JPY",
    "CA": "CAD",
    "AU": "AUD",
}


def _to_dec(val: Any, default: str = "0") -> Decimal:
    if val is None or val == "":
        return Decimal(default)
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def get_fx_rates(policy: dict[str, Any] | None = None) -> dict[str, Decimal]:
    """返回可配置的对人民币汇率映射（保持 Decimal 精度）。"""
    rates = dict(FX_TO_CNY)
    raw_rates = (policy or {}).get("fx_rates")
    if isinstance(raw_rates, Mapping):
        for cur, val in raw_rates.items():
            code = str(cur or "").strip().upper()
            if not code or val in (None, ""):
                continue
            try:
                dec = Decimal(str(val))
                if dec > 0 and dec.is_finite():
                    rates[code] = dec
            except (InvalidOperation, ValueError):
                continue
    rates["CNY"] = Decimal("1.00")
    return rates


def get_effective_policy(settings_dict: dict[str, Any] | None = None) -> dict[str, Any]:
    """合并企业级默认策略参数与持久化配置。"""
    merged = dict(ENTERPRISE_3M_DEFAULTS)
    merged["fx_rates"] = dict(ENTERPRISE_3M_DEFAULTS["fx_rates"])
    if settings_dict:
        for key, val in settings_dict.items():
            if key == "fx_rates" and isinstance(val, Mapping):
                fx_merged = dict(merged["fx_rates"])
                for cur, rate in val.items():
                    code = str(cur or "").strip().upper()
                    if code and rate not in (None, ""):
                        try:
                            dec = Decimal(str(rate))
                            if dec > 0 and dec.is_finite():
                                fx_merged[code] = str(dec)
                        except (InvalidOperation, ValueError):
                            continue
                merged["fx_rates"] = fx_merged
            elif key in merged and val is not None and val != "":
                merged[key] = val
    return merged


def resolve_currency(store_or_site: str, sku_currency: str = "") -> str:
    clean = sku_currency.strip().upper()
    if clean in FX_TO_CNY:
        return clean
    base = store_or_site.split("(", 1)[0].strip()
    return SITE_CURRENCY_MAP.get(base, "USD")


def compute_weighted_demand(
    *,
    sku: str,
    sales_30d: dict[tuple[str, date], int],
    history: dict[tuple[str, date], int],
    promo_dates: set[tuple[str, date]],
    snapshot_date: date,
    lifecycle_stage: str = "mature",
    spike_ratio_pct: int = 150,
) -> tuple[Fraction | None, Fraction | None, list[str], list[str], list[str], int]:
    """按 30 天自然日去噪（剔除期末为 0 断货日与大促日），按生命周期加权计算需求。"""
    stage = lifecycle_stage.strip().lower() or "mature"
    if stage == "clearance":
        return Fraction(0), None, [], [], [], 30

    w7, w30 = LIFECYCLE_WEIGHTS.get(stage, (Fraction(3, 5), Fraction(2, 5)))
    vals_30: dict[date, int] = {}
    vals_7: dict[date, int] = {}
    missing: list[str] = []
    stockout_excluded: list[str] = []
    promo_excluded: list[str] = []

    first_seen_day = (
        min(
            (
                d
                for (s_sku, d) in sales_30d
                if s_sku == sku and snapshot_date - timedelta(days=30) <= d <= snapshot_date - DAY
            ),
            default=None,
        )
        if stage == "new"
        else None
    )

    for offset in range(1, 31):
        day = snapshot_date - timedelta(days=offset)
        sold = sales_30d.get((sku, day))
        if sold is None:
            if stage == "new" and first_seen_day is not None and day < first_seen_day:
                continue
            missing.append(day.isoformat())
            continue
        if (sku, day) in promo_dates:
            promo_excluded.append(day.isoformat())
            continue
        if sold == 0 and history.get((sku, day - DAY)) == 0 and history.get((sku, day)) == 0:
            stockout_excluded.append(day.isoformat())
            continue
        vals_30[day] = sold
        if offset <= 7:
            vals_7[day] = sold

    if not vals_30 or (stage == "new" and len(vals_30) < 3):
        return None, None, missing, stockout_excluded, promo_excluded, len(vals_30)

    mean_30 = Fraction(sum(vals_30.values()), len(vals_30))
    mean_7 = Fraction(sum(vals_7.values()), len(vals_7)) if vals_7 else mean_30
    weighted = w7 * mean_7 + w30 * mean_30

    latest_day = snapshot_date - DAY
    latest = vals_7.get(latest_day)
    spike_factor = Fraction(spike_ratio_pct, 100)
    spike = (
        Fraction(latest)
        if weighted > 0 and latest is not None and Fraction(latest) >= spike_factor * weighted
        else None
    )
    return weighted, spike, missing, stockout_excluded, promo_excluded, len(vals_30)


def expand_planned_promo_uplift(
    sku: str,
    start: date,
    days: int,
    base_demand: Fraction,
    promo_plans: list[dict[str, Any]] | None,
) -> dict[date, Fraction]:
    """展开未来计划促销增量，供逐日推演叠加。"""
    if not promo_plans or days <= 0:
        return {}
    uplifts: dict[date, Fraction] = {}
    matched = [p for p in promo_plans if str(p.get("sku") or "").strip() == sku]
    if not matched:
        return {}
    for offset in range(days):
        day = start + offset * DAY
        day_iso = day.isoformat()
        extra = Fraction(0)
        for plan in matched:
            s_d = str(plan.get("start_date") or "")
            e_d = str(plan.get("end_date") or "")
            if s_d <= day_iso <= e_d:
                extra += Fraction(int(plan.get("extra_daily_units") or 0))
                pct = _to_dec(plan.get("uplift_pct"), "0")
                if pct > 0 and base_demand > 0:
                    extra += base_demand * Fraction(pct) / Fraction(100)
        if extra > 0:
            uplifts[day] = extra
    return uplifts


def assign_abc_tiers(items: list[dict[str, Any]]) -> None:
    """按单站本币 30 天预期毛利贡献划分为 A / B / C 纯分级标签。"""
    scored: list[tuple[int, Decimal]] = []
    total_profit = Decimal("0")
    for idx, item in enumerate(items):
        demand = _to_dec(item.get("daily_demand"), "0")
        unit_profit = _to_dec(item.get("unit_gross_profit"), "0")
        if unit_profit <= 0:
            unit_profit = _to_dec(item.get("sale_price"), "0") * Decimal("0.25")
        contrib = demand * Decimal("30") * unit_profit
        scored.append((idx, contrib))
        total_profit += contrib

    if total_profit <= 0:
        for item in items:
            item["abc_tier"] = "B"
        return

    scored.sort(key=lambda pair: pair[1], reverse=True)
    cum = Decimal("0")
    for idx, contrib in scored:
        prev_ratio = cum / total_profit
        cum += contrib
        if contrib <= 0:
            tier = "C"
        elif prev_ratio < Decimal("0.70"):
            tier = "A"
        elif prev_ratio < Decimal("0.90"):
            tier = "B"
        else:
            tier = "C"
        items[idx]["abc_tier"] = tier


def build_inventory_layers_and_alerts(
    *,
    available: int,
    inbound_total: int,
    daily_demand: Decimal | None,
    sku_meta: dict[str, Any],
    batches: list[dict[str, Any]],
    recommended_units: int,
    capacity_health: dict[str, Any] | None,
    policy: dict[str, Any],
) -> tuple[dict[str, int], dict[str, Decimal | None], list[dict[str, Any]], list[dict[str, Any]]]:
    """全链路分层库存、三口径覆盖天数、平台政策红线与货件异常。"""
    layers = {
        "fulfillable": int(available),
        "inbound": int(inbound_total),
        "fc_transfer": int(sku_meta.get("fc_transfer_qty") or 0),
        "fc_processing": int(sku_meta.get("fc_processing_qty") or 0),
        "unfulfillable": int(sku_meta.get("unfulfillable_qty") or 0),
        "overseas_3pl": int(sku_meta.get("overseas_3pl_qty") or 0),
        "local_warehouse": int(sku_meta.get("local_warehouse_qty") or 0),
        "open_po": int(sku_meta.get("open_po_qty") or 0),
    }
    layers["total_supply_chain"] = (
        layers["fulfillable"]
        + layers["inbound"]
        + layers["fc_transfer"]
        + layers["fc_processing"]
        + layers["overseas_3pl"]
        + layers["local_warehouse"]
        + layers["open_po"]
    )

    cover_metrics: dict[str, Decimal | None]
    if daily_demand is not None and daily_demand > 0:
        with_inb = Decimal(layers["fulfillable"] + layers["inbound"]) / daily_demand
        full_chain = Decimal(layers["total_supply_chain"]) / daily_demand
        cover_metrics = {
            "days_of_cover_with_inbound": with_inb.quantize(Decimal("0.1")),
            "days_of_cover_full_chain": full_chain.quantize(Decimal("0.1")),
        }
    else:
        cover_metrics = {
            "days_of_cover_with_inbound": None,
            "days_of_cover_full_chain": None,
        }

    policy_alerts: list[dict[str, Any]] = []
    dos_threshold = int(policy.get("low_inventory_fee_dos_threshold") or 28)
    hist_dos = sku_meta.get("historical_days_of_supply")
    if hist_dos is not None and int(hist_dos) < dos_threshold:
        policy_alerts.append(
            {
                "code": "low_inventory_fee_risk",
                "severity": "warning",
                "title": "低库存水平费风险",
                "detail": (
                    f"历史供货天数 {hist_dos} 天 (<{dos_threshold} 天红线)，"
                    "可能触发亚马逊单件低库存费。"
                ),
            }
        )

    aged_181 = int(sku_meta.get("aged_181_plus_qty") or 0)
    aged_365 = int(sku_meta.get("aged_365_plus_qty") or 0)
    if aged_365 > 0:
        policy_alerts.append(
            {
                "code": "aged_365_critical",
                "severity": "danger",
                "title": "365+ 天超龄积压红线",
                "detail": (
                    f"365 天以上超龄库存 {aged_365} 件（181+ 天共 {aged_181} 件），"
                    "建议拦截补货并清仓。"
                ),
            }
        )
    elif aged_181 > 0:
        policy_alerts.append(
            {
                "code": "aged_181_warn",
                "severity": "warning",
                "title": "181+ 天超龄附加费预警",
                "detail": f"181 天以上库龄 {aged_181} 件，请优先促销消化后再评估补货。",
            }
        )

    unit_vol = _to_dec(sku_meta.get("unit_volume_cuft"), "0")
    if capacity_health and recommended_units > 0 and unit_vol > 0:
        need_cuft = (unit_vol * Decimal(recommended_units)).quantize(Decimal("0.01"))
        rem_cuft = _to_dec(capacity_health.get("capacity_remaining_cuft"), "0")
        util_pct = _to_dec(capacity_health.get("capacity_utilization_pct"), "0")
        warn_pct = _to_dec(policy.get("capacity_utilization_warn_pct"), "85.00")
        ipi_score = int(capacity_health.get("ipi_score") or 500)
        ipi_min = int(policy.get("ipi_min_threshold") or 450)
        if need_cuft > rem_cuft or util_pct >= warn_pct or ipi_score < ipi_min:
            policy_alerts.append(
                {
                    "code": "capacity_risk",
                    "severity": "warning",
                    "title": "库容限额与 IPI 校验预警",
                    "detail": (
                        f"本次建议补货需体积 {need_cuft} cuft（站点剩余 {rem_cuft} cuft，"
                        f"利用率 {util_pct}%，IPI {ipi_score}），请分批发货。"
                    ),
                }
            )

    shipment_alerts: list[dict[str, Any]] = []
    for batch in batches:
        delay = int(batch.get("delay_days") or 0)
        disc = int(batch.get("discrepancy_qty") or 0)
        shp_id = str(batch.get("shipment_id") or "")
        if delay > 0:
            shipment_alerts.append(
                {
                    "code": "shipment_delayed",
                    "shipment_id": shp_id,
                    "delay_days": delay,
                    "detail": (
                        f"货件 {shp_id} 物流延误 {delay} 天"
                        f"（原定 {batch.get('planned_eta')} -> 最新 {batch.get('latest_eta')}）。"
                    ),
                }
            )
        if disc > 0:
            shipment_alerts.append(
                {
                    "code": "receiving_discrepancy",
                    "shipment_id": shp_id,
                    "discrepancy_qty": disc,
                    "detail": (
                        f"货件 {shp_id} 签收短少 {disc} 件，"
                        "建议核对货件差异并向亚马逊开 Case 索赔。"
                    ),
                }
            )

    return layers, cover_metrics, policy_alerts, shipment_alerts


def build_sourcing_plan(
    *,
    needed_units: int,
    layers: dict[str, int],
    carton_units: int,
    moq: int,
    deduct_open_po: bool = True,
) -> dict[str, Any]:
    """多仓优先寻源（3PL 移仓 → 国内仓直发 → 在制 open_po 抵扣 → 新下 PO 套 MOQ/整箱）。"""
    if needed_units <= 0:
        return {
            "needed_units": 0,
            "from_overseas_3pl": 0,
            "from_local_warehouse": 0,
            "from_open_po": 0,
            "new_po_units": 0,
            "summary": "暂无需补货或调拨。",
        }
    rem = needed_units
    from_3pl = min(rem, max(0, layers.get("overseas_3pl", 0)))
    rem -= from_3pl
    from_local = min(rem, max(0, layers.get("local_warehouse", 0)))
    rem -= from_local
    from_open_po = min(rem, max(0, layers.get("open_po", 0))) if deduct_open_po else 0
    rem -= from_open_po
    new_po = 0
    if rem > 0:
        c = max(1, carton_units)
        m = max(0, moq)
        new_po = ((max(rem, m) + c - 1) // c) * c
    parts: list[str] = []
    if from_3pl:
        parts.append(f"海外 3PL 移仓 {from_3pl} 件")
    if from_local:
        parts.append(f"国内仓直发 {from_local} 件")
    if from_open_po:
        parts.append(f"抵扣在制 PO {from_open_po} 件")
    if new_po:
        parts.append(f"新下供应商 PO {new_po} 件")
    return {
        "needed_units": needed_units,
        "from_overseas_3pl": from_3pl,
        "from_local_warehouse": from_local,
        "from_open_po": from_open_po,
        "new_po_units": new_po,
        "summary": " + ".join(parts) if parts else "暂无需补货。",
    }


def _resolve_freight_in_currency(
    sku_meta: dict[str, Any],
    *,
    local_key: str,
    cny_key: str,
    fx: Decimal,
    q: Decimal,
) -> Decimal:
    local_val = _to_dec(sku_meta.get(local_key), "0")
    if local_val > 0:
        return local_val
    cny_val = _to_dec(sku_meta.get(cny_key), "0")
    if cny_val > 0 and fx > 0:
        return (cny_val / fx).quantize(q)
    return Decimal("0")


def build_air_sea_split(
    *,
    sku_meta: dict[str, Any],
    daily_demand: Decimal | None,
    available: int,
    first_gap_date: date | None,
    snapshot_date: date,
    total_recommended_units: int,
    currency: str,
    policy: dict[str, Any],
    start_date: date | None = None,
    receipts: Mapping[date, int] | None = None,
    promo_uplifts: Mapping[date, Fraction] | None = None,
    first_day_fraction: Fraction | int = 1,
    carton_units: int = 1,
    layers: dict[str, int] | None = None,
) -> dict[str, Any]:
    """空海联运精确救火测算（逐日扣除中途在途货件，仅空派真实空窗缺口；缺真成本跳过）。"""
    q = currency_quantizer(currency)
    fx = get_fx_rates(policy).get(currency, Decimal("7.20"))
    air_freight = _resolve_freight_in_currency(
        sku_meta,
        local_key="air_freight_per_unit",
        cny_key="air_freight_cny",
        fx=fx,
        q=q,
    )
    sea_freight = _resolve_freight_in_currency(
        sku_meta,
        local_key="sea_freight_per_unit",
        cny_key="sea_freight_cny",
        fx=fx,
        q=q,
    )
    unit_profit = _to_dec(sku_meta.get("unit_gross_profit"), "0")
    if air_freight <= 0 or sea_freight <= 0 or unit_profit <= 0:
        return {
            "needed": False,
            "mode": "insufficient_cost_data",
            "air_units": 0,
            "sea_units": total_recommended_units,
            "rescued_units": 0,
            "extra_air_freight_local": "0",
            "extra_air_freight_cny": "0.00",
            "rescued_profit_local": "0",
            "air_roi_ratio": "0.00",
            "recommended": False,
            "requires_production_lead": False,
            "summary": "缺少真实空/海运费或单件毛利，已跳过空海联运测算。",
        }

    if daily_demand is None or daily_demand <= 0 or first_gap_date is None:
        return {
            "needed": False,
            "mode": "standard",
            "air_units": 0,
            "sea_units": total_recommended_units,
            "rescued_units": 0,
            "extra_air_freight_local": "0",
            "extra_air_freight_cny": "0.00",
            "rescued_profit_local": "0",
            "air_roi_ratio": "0.00",
            "recommended": False,
            "requires_production_lead": False,
            "summary": "当前无急缺空窗，走常规海运即可。",
        }

    air_lead = max(1, int(sku_meta.get("air_lead_days") or 6))
    sea_lead = max(air_lead + 1, int(sku_meta.get("sea_lead_days") or 24))
    sim_start = start_date or snapshot_date
    air_arrival = sim_start + air_lead * DAY
    sea_arrival = sim_start + sea_lead * DAY
    rcp = receipts or {}
    uplifts = promo_uplifts or {}
    demand_frac = Fraction(daily_demand)
    frac_day0 = Fraction(first_day_fraction)

    balance = Fraction(max(0, available))
    window_gap = Fraction(0)
    total_days = (sea_arrival - sim_start).days
    for idx in range(total_days):
        day = sim_start + idx * DAY
        avail_day = balance + Fraction(int(rcp.get(day, 0)))
        base_d = demand_frac + uplifts.get(day, Fraction(0))
        day_demand = base_d * frac_day0 if idx == 0 else base_d
        gap = max(Fraction(0), day_demand - avail_day)
        balance = max(Fraction(0), avail_day - day_demand)
        if day >= air_arrival:
            window_gap += gap

    raw_rescued = ceil(window_gap)
    if raw_rescued <= 0:
        return {
            "needed": False,
            "mode": "sea_only",
            "air_units": 0,
            "sea_units": total_recommended_units,
            "rescued_units": 0,
            "extra_air_freight_local": "0",
            "extra_air_freight_cny": "0.00",
            "rescued_profit_local": "0",
            "air_roi_ratio": "0.00",
            "recommended": False,
            "requires_production_lead": False,
            "summary": f"海运 ({sea_lead} 天) 前的空派窗口扣除在途后无真实缺口。",
        }

    c = max(1, carton_units)
    air_units = ((raw_rescued + c - 1) // c) * c
    rescued_units = raw_rescued
    sea_units = max(0, total_recommended_units - air_units)

    extra_per_unit = max(Decimal("0"), air_freight - sea_freight)
    extra_local = (extra_per_unit * Decimal(air_units)).quantize(q)
    extra_cny = (extra_local * fx).quantize(Decimal("0.01"))

    rescued_profit = (unit_profit * Decimal(rescued_units)).quantize(q)
    roi_ratio = (
        (rescued_profit / extra_local).quantize(Decimal("0.01"))
        if extra_local > 0
        else Decimal("9.99")
    )
    min_roi = _to_dec(policy.get("air_freight_min_roi_ratio"), "1.50")
    worth_air = roi_ratio >= min_roi

    has_spot_info = (
        layers is not None
        or "local_warehouse_qty" in sku_meta
        or "overseas_3pl_qty" in sku_meta
    )
    spot_stock = (
        int(layers.get("local_warehouse", 0)) + int(layers.get("overseas_3pl", 0))
        if layers is not None
        else int(sku_meta.get("local_warehouse_qty") or 0)
        + int(sku_meta.get("overseas_3pl_qty") or 0)
    )
    requires_prod_lead = bool(has_spot_info and spot_stock <= 0)
    prod_warn = (
        "（注意：国内仓与 3PL 均无现货，需工厂现产，实际空派时效须叠加生产交期）"
        if requires_prod_lead
        else ""
    )

    summary = (
        f"建议空派 {air_units} 件救火（可挽回 {rescued_units} 件真实缺口）"
        f" + 海运 {sea_units} 件补周期"
        f"（额外空运费 {extra_local} {currency}/约 ¥{extra_cny}，"
        f"挽回毛利 {rescued_profit} {currency}，"
        f"ROI {roi_ratio}x {'≥' if worth_air else '<'} {min_roi}x 门槛）{prod_warn}"
    )
    return {
        "needed": True,
        "mode": "air_sea_split" if worth_air else "air_unprofitable",
        "air_units": air_units,
        "sea_units": sea_units,
        "rescued_units": rescued_units,
        "extra_air_freight_local": str(extra_local),
        "extra_air_freight_cny": str(extra_cny),
        "rescued_profit_local": str(rescued_profit),
        "air_roi_ratio": str(roi_ratio),
        "recommended": worth_air,
        "requires_production_lead": requires_prod_lead,
        "summary": summary,
    }


def compute_financial_summary(
    *,
    items: list[dict[str, Any]],
    currency: str,
    policy: dict[str, Any],
) -> dict[str, Any]:
    """分币种断货损失与月度采购预算占比。"""
    q = currency_quantizer(currency)
    total_loss_gmv = Decimal("0")
    total_loss_profit = Decimal("0")
    total_po_cny = Decimal("0.00")
    total_air_extra_cny = Decimal("0.00")

    for it in items:
        total_loss_gmv += _to_dec(it.get("estimated_loss_gmv"), "0")
        total_loss_profit += _to_dec(it.get("estimated_loss_profit"), "0")
        total_po_cny += _to_dec(it.get("estimated_po_cost_cny"), "0.00")
        air_info = it.get("air_sea_split") or {}
        if air_info.get("recommended"):
            total_air_extra_cny += _to_dec(air_info.get("extra_air_freight_cny"), "0.00")

    monthly_budget = _to_dec(policy.get("monthly_po_budget_cny"), "450000.00")
    budget_pct = (
        (total_po_cny * Decimal("100") / monthly_budget).quantize(Decimal("0.01"))
        if monthly_budget > 0
        else Decimal("0.00")
    )
    return {
        "currency": currency,
        "estimated_stockout_loss_gmv": str(total_loss_gmv.quantize(q)),
        "estimated_stockout_loss_profit": str(total_loss_profit.quantize(q)),
        "total_po_amount_cny": str(total_po_cny.quantize(Decimal("0.01"))),
        "total_air_extra_freight_cny": str(total_air_extra_cny.quantize(Decimal("0.01"))),
        "monthly_po_budget_cny": str(monthly_budget.quantize(Decimal("0.01"))),
        "budget_utilization_pct": str(budget_pct),
        "over_budget": total_po_cny > monthly_budget,
        "currency_isolation_note": f"损失金额严格按单站币种 {currency} 独立核算，禁止跨币种直加。",
    }


def build_warehouse_replenishment_plan(
    *,
    snapshot_date: date,
    daily_demand: Fraction | None,
    layers: dict[str, int],
    known_inbound_units: int,
    coverage_days: int,
    carton_units: int,
    moq: int,
    sku_lead_days: int | None,
    sku_meta: dict[str, Any],
    policy: dict[str, Any],
    is_whitelisted: bool = False,
    has_review_blocker: bool = False,
) -> dict[str, Any]:
    """三段分仓独立水位触发与最晚补货日测算（全程 Fraction/Decimal）。"""
    if is_whitelisted or has_review_blocker or daily_demand is None or daily_demand <= 0:
        return {"uses_3pl": False, "uses_local": False, "stages": {}, "active_stages": []}

    inb_3pl = max(0, int(sku_meta.get("overseas_3pl_inbound_qty") or 0))
    qty_3pl = max(0, int(layers.get("overseas_3pl", 0)))
    qty_local = max(0, int(layers.get("local_warehouse", 0)))
    qty_open_po = max(0, int(layers.get("open_po", 0)))

    mode = str(sku_meta.get("fulfillment_mode") or "").strip().lower()
    if mode == "three_tier":
        uses_3pl, uses_local = True, True
    elif mode == "local_direct":
        uses_3pl, uses_local = False, True
    elif mode == "factory_direct":
        uses_3pl, uses_local = False, False
    elif mode == "factory_to_3pl":
        uses_3pl, uses_local = True, False
    else:
        uses_3pl = qty_3pl > 0 or inb_3pl > 0
        uses_local = qty_local > 0

    default_lead_fba = int(policy.get("lead_3pl_to_fba", 10))
    default_lead_3pl = int(policy.get("lead_local_to_3pl", 25))
    default_lead_local = int(policy.get("lead_factory_to_local", 15))

    lead_3pl = max(1, int(sku_meta.get("sea_lead_days") or default_lead_3pl))
    lead_local = max(1, int(sku_meta.get("factory_lead_days") or default_lead_local))

    if uses_3pl:
        lead_fba = max(1, int(sku_meta.get("transfer_lead_days") or default_lead_fba))
    elif uses_local:
        lead_fba = max(
            1,
            int(
                sku_lead_days
                or sku_meta.get("sea_lead_days")
                or (default_lead_3pl + default_lead_fba)
            ),
        )
    else:
        lead_fba = max(1, int(sku_lead_days or (lead_local + lead_3pl)))

    safety_days_fba = max(0, int(policy.get("safety_days_fba", 7)))
    safety_days_3pl = max(0, int(policy.get("safety_days_3pl", 7)))
    safety_days_local = max(0, int(policy.get("safety_days_local", 5)))
    cov = max(1, int(coverage_days))
    carton = max(1, int(carton_units))
    min_order = max(0, int(moq))

    def _eval_stage(
        stage: str,
        label: str,
        effective_qty: int,
        lead_days: int,
        safety_days: int,
        *,
        apply_moq: bool,
    ) -> dict[str, Any]:
        eff = max(0, effective_qty)
        cover_frac = Fraction(eff) / daily_demand
        cover_dec = (
            Decimal(cover_frac.numerator) / Decimal(cover_frac.denominator)
        ).quantize(Decimal("0.1"))
        trigger_days = lead_days + safety_days
        safety_units = ceil(daily_demand * safety_days)
        delta_days = floor(cover_frac - Fraction(trigger_days))
        latest_date = (snapshot_date + timedelta(days=delta_days)).isoformat()
        if cover_frac < Fraction(lead_days):
            status = "urgent"
        elif cover_frac < Fraction(trigger_days):
            status = "reorder"
        else:
            status = "normal"

        units = 0
        if status != "normal":
            target_units = ceil(daily_demand * (lead_days + cov + safety_days))
            raw = max(0, target_units - eff)
            if raw > 0:
                base_units = max(raw, min_order) if apply_moq else raw
                units = ((base_units + carton - 1) // carton) * carton
        return {
            "stage": stage,
            "label": label,
            "effective_qty": eff,
            "cover_days": str(cover_dec),
            "lead_days": lead_days,
            "safety_days": safety_days,
            "safety_units": safety_units,
            "trigger_days": trigger_days,
            "status": status,
            "triggered": status != "normal" and units > 0,
            "recommended_units": units,
            "latest_restock_date": latest_date,
        }

    stages: dict[str, dict[str, Any]] = {}
    base_fba = max(0, int(layers.get("fulfillable", 0))) + max(0, int(known_inbound_units))
    if not uses_3pl and not uses_local:
        stages["fba"] = _eval_stage(
            "fba",
            "工厂→FBA",
            base_fba + qty_open_po,
            lead_fba,
            safety_days_fba,
            apply_moq=True,
        )
    else:
        stages["fba"] = _eval_stage(
            "fba",
            "3PL→FBA" if uses_3pl else "国内→FBA",
            base_fba,
            lead_fba,
            safety_days_fba,
            apply_moq=False,
        )
    if uses_3pl:
        if uses_local:
            stages["overseas_3pl"] = _eval_stage(
                "overseas_3pl",
                "国内→3PL",
                qty_3pl + inb_3pl,
                lead_3pl,
                safety_days_3pl,
                apply_moq=False,
            )
        else:
            stages["overseas_3pl"] = _eval_stage(
                "overseas_3pl",
                "工厂→3PL",
                qty_3pl + inb_3pl + qty_open_po,
                lead_local + lead_3pl,
                safety_days_3pl,
                apply_moq=True,
            )
    if uses_local:
        stages["local"] = _eval_stage(
            "local",
            "工厂→国内仓",
            qty_local + qty_open_po,
            lead_local,
            safety_days_local,
            apply_moq=True,
        )
    order = ("fba", "overseas_3pl", "local")
    active_stages = [stages[k] for k in order if k in stages and stages[k]["triggered"]]
    return {
        "uses_3pl": uses_3pl,
        "uses_local": uses_local,
        "stages": stages,
        "active_stages": active_stages,
    }
