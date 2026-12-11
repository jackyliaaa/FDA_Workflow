"""跨境业务领域规则护栏：站点时区绑定、Decimal 财务精度公式、UTF-8 字节硬校验与实体规范化。"""

from shared.domain_rules.guards import (
    is_asin_term,
    normalize_term,
    to_simplified_chinese,
    utf8_byte_length,
    validate_search_term_bytes,
)
from shared.domain_rules.marketplace import (
    MARKETPLACE_CONFIGS,
    MarketplaceConfig,
    attribution_cutoff_date,
    get_marketplace_config,
    site_today,
)
from shared.domain_rules.metrics import (
    calc_acos_pct,
    calc_cpc,
    calc_ctr_pct,
    calc_cvr_pct,
    calc_roas,
    calc_spend_share_pct,
)

__all__ = [
    "MARKETPLACE_CONFIGS",
    "MarketplaceConfig",
    "attribution_cutoff_date",
    "calc_acos_pct",
    "calc_cpc",
    "calc_ctr_pct",
    "calc_cvr_pct",
    "calc_roas",
    "calc_spend_share_pct",
    "get_marketplace_config",
    "is_asin_term",
    "normalize_term",
    "site_today",
    "to_simplified_chinese",
    "utf8_byte_length",
    "validate_search_term_bytes",
]
