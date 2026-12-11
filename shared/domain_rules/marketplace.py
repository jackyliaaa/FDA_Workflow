"""亚马逊多站点配置与显式站点时区对齐规则。"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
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


MARKETPLACE_CONFIGS: dict[str, MarketplaceConfig] = {
    "US": MarketplaceConfig(
        site="US",
        timezone=ZoneInfo("America/Los_Angeles"),
        currency="USD",
        decimal_places=2,
        eu_number_format=False,
        requires_zh_translation=False,
    ),
    "DE": MarketplaceConfig(
        site="DE",
        timezone=ZoneInfo("Europe/Berlin"),
        currency="EUR",
        decimal_places=2,
        eu_number_format=True,
        requires_zh_translation=True,
    ),
    "JP": MarketplaceConfig(
        site="JP",
        timezone=ZoneInfo("Asia/Tokyo"),
        currency="JPY",
        decimal_places=0,
        eu_number_format=False,
        requires_zh_translation=True,
    ),
}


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
