"""合规 ERP 接口客户端模块：封装官方接口签名、限流退避与分页拉取（严禁直连爬取亚马逊后台）。"""

from shared.erp_clients.base import BaseErpAdsClient, ErpClientError
from shared.erp_clients.lingxing_client import LingxingAdsClient

__all__ = [
    "BaseErpAdsClient",
    "ErpClientError",
    "LingxingAdsClient",
]
