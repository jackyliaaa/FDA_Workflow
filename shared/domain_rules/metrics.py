"""跨境广告与财务指标纯 Decimal 确定性计算公式（严禁使用 float）。"""

from decimal import ROUND_HALF_UP, Decimal

_HUNDRED = Decimal("100")
_PCT_QUANT = Decimal("0.01")


def _quantize(value: Decimal, decimal_places: int = 2) -> Decimal:
    """按指定小数位数四舍五入（ROUND_HALF_UP）。"""
    exp = Decimal("1") if decimal_places <= 0 else Decimal(f"1e-{decimal_places}")
    return value.quantize(exp, rounding=ROUND_HALF_UP)


def calc_ctr_pct(clicks: int, impressions: int) -> Decimal | None:
    """计算点击率百分比（CTR % = clicks / impressions * 100）。"""
    if impressions <= 0:
        return None
    return _quantize((Decimal(clicks) / Decimal(impressions)) * _HUNDRED, 2)


def calc_cpc(spend: Decimal, clicks: int, decimal_places: int = 2) -> Decimal | None:
    """计算单次点击成本（CPC = spend / clicks）。"""
    if clicks <= 0:
        return None
    return _quantize(spend / Decimal(clicks), decimal_places)


def calc_cvr_pct(orders: int, clicks: int) -> Decimal | None:
    """计算转化率百分比（CVR % = orders / clicks * 100）。"""
    if clicks <= 0:
        return None
    return _quantize((Decimal(orders) / Decimal(clicks)) * _HUNDRED, 2)


def calc_acos_pct(spend: Decimal, sales: Decimal) -> Decimal | None:
    """计算广告销售成本比百分比（ACOS % = spend / sales * 100）。"""
    if sales <= Decimal("0"):
        return None
    return _quantize((spend / sales) * _HUNDRED, 2)


def calc_roas(sales: Decimal, spend: Decimal) -> Decimal | None:
    """计算广告投入产出比（ROAS = sales / spend）。"""
    if spend <= Decimal("0"):
        return None
    return _quantize(sales / spend, 2)


def calc_spend_share_pct(term_spend: Decimal, total_spend: Decimal) -> Decimal:
    """计算单个搜索词花费占总花费百分比。"""
    if total_spend <= Decimal("0"):
        return Decimal("0.00")
    return _quantize((term_spend / total_spend) * _HUNDRED, 2)
