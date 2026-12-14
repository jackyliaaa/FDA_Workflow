"""亚马逊多站点配置与显式站点时区对齐规则。"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class MarketplaceConfig:
    """单个亚马逊站点的确定性配置。"""

    site: str
    timezone: ZoneInfo
    currency: str
    decimal_places: int
    eu_number_format: bool
    requires_zh_translation: bool
    min_bid: Decimal = Decimal("0.02")


MARKETPLACE_CONFIGS: dict[str, MarketplaceConfig] = {
    "US": MarketplaceConfig(
        site="US",
        timezone=ZoneInfo("America/Los_Angeles"),
        currency="USD",
        decimal_places=2,
        eu_number_format=False,
        requires_zh_translation=False,
        min_bid=Decimal("0.02"),
    ),
    "UK": MarketplaceConfig(
        site="UK",
        timezone=ZoneInfo("Europe/London"),
        currency="GBP",
        decimal_places=2,
        eu_number_format=False,
        requires_zh_translation=False,
        min_bid=Decimal("0.02"),
    ),
    "DE": MarketplaceConfig(
        site="DE",
        timezone=ZoneInfo("Europe/Berlin"),
        currency="EUR",
        decimal_places=2,
        eu_number_format=True,
        requires_zh_translation=True,
        min_bid=Decimal("0.02"),
    ),
    "FR": MarketplaceConfig(
        site="FR",
        timezone=ZoneInfo("Europe/Paris"),
        currency="EUR",
        decimal_places=2,
        eu_number_format=True,
        requires_zh_translation=True,
        min_bid=Decimal("0.02"),
    ),
    "IT": MarketplaceConfig(
        site="IT",
        timezone=ZoneInfo("Europe/Rome"),
        currency="EUR",
        decimal_places=2,
        eu_number_format=True,
        requires_zh_translation=True,
        min_bid=Decimal("0.02"),
    ),
    "ES": MarketplaceConfig(
        site="ES",
        timezone=ZoneInfo("Europe/Madrid"),
        currency="EUR",
        decimal_places=2,
        eu_number_format=True,
        requires_zh_translation=True,
        min_bid=Decimal("0.02"),
    ),
    "JP": MarketplaceConfig(
        site="JP",
        timezone=ZoneInfo("Asia/Tokyo"),
        currency="JPY",
        decimal_places=0,
        eu_number_format=False,
        requires_zh_translation=True,
        min_bid=Decimal("2"),
    ),
    "CA": MarketplaceConfig(
        site="CA",
        timezone=ZoneInfo("America/Toronto"),
        currency="CAD",
        decimal_places=2,
        eu_number_format=False,
        requires_zh_translation=False,
        min_bid=Decimal("0.02"),
    ),
    "AU": MarketplaceConfig(
        site="AU",
        timezone=ZoneInfo("Australia/Sydney"),
        currency="AUD",
        decimal_places=2,
        eu_number_format=False,
        requires_zh_translation=False,
        min_bid=Decimal("0.02"),
    ),
}


def quantizer_for_places(decimal_places: int) -> Decimal:
    """返回指定小数位数的 Decimal 量化单位（0 -> 1，2 -> 0.01）。"""
    return Decimal("1") if decimal_places <= 0 else Decimal("1").scaleb(-decimal_places)


def currency_quantizer(currency: str) -> Decimal:
    """按币种返回标准精度量化单位（JPY 为 0 位整数，其余为 2 位小数）。"""
    return Decimal("1") if currency.strip().upper() == "JPY" else Decimal("0.01")


def quantize_site_amount(amount: Decimal, site: str) -> Decimal:
    """按站点精度（ROUND_HALF_UP）量化金额。"""
    cfg = get_marketplace_config(site)
    return amount.quantize(quantizer_for_places(cfg.decimal_places), rounding=ROUND_HALF_UP)


def quantize_currency_amount(amount: Decimal, currency: str) -> Decimal:
    """按币种精度（ROUND_HALF_UP）量化金额。"""
    return amount.quantize(currency_quantizer(currency), rounding=ROUND_HALF_UP)


def clamp_site_bid(bid: Decimal, site: str) -> Decimal:
    """按站点精度量化竞价并守住站点最低竞价下限（US/DE >= 0.02，JP >= 2）。"""
    cfg = get_marketplace_config(site)
    quantized = bid.quantize(quantizer_for_places(cfg.decimal_places), rounding=ROUND_HALF_UP)
    return max(quantized, cfg.min_bid)


def get_marketplace_config(site: str) -> MarketplaceConfig:
    """根据站点代码获取配置，不区分大小写。"""
    key = site.strip().upper()
    if key not in MARKETPLACE_CONFIGS:
        supported = ", ".join(sorted(MARKETPLACE_CONFIGS))
        raise ValueError(f"不支持的站点 '{site}'，当前仅支持: {supported}")
    return MARKETPLACE_CONFIGS[key]


def site_today(site: str, now_utc: datetime | None = None) -> date:
    """显式按站点时区计算当前自然日（严禁使用服务器隐式本地时间）。"""
    cfg = get_marketplace_config(site)
    current = now_utc if now_utc is not None else datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return current.astimezone(cfg.timezone).date()


def attribution_cutoff_date(
    site: str,
    reference_date: date | None = None,
    attribution_delay_days: int = 3,
) -> date:
    """计算广告已归因数据的截止日期（含该日）。

    例如 reference_date=2026-12-10, attribution_delay_days=3 -> cutoff=2026-12-07，
    即剔除 12-08、12-09、12-10 近 3 天（72 小时）未归因稳定数据。
    """
    if attribution_delay_days < 0:
        raise ValueError("attribution_delay_days 不能为负数")
    ref = reference_date if reference_date is not None else site_today(site)
    return ref - timedelta(days=attribution_delay_days)
