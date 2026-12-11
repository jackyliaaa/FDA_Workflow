"""合规 ERP 广告接口抽象基类与统一异常定义。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date
from typing import Any

from shared.excel_parsers.search_term_parser import ParsedSearchTermReport


class ErpClientError(RuntimeError):
    """合规 ERP 接口调用失败异常（用于引导切换离线表上传保底）。"""


class BaseErpAdsClient(ABC):
    """合规 ERP 广告数据客户端基类（严禁直连爬取亚马逊 Seller Central）。"""

    @abstractmethod
    def fetch_search_term_report(
        self,
        site: str,
        start_date: date | None = None,
        end_date: date | None = None,
        store_id: str = "default",
    ) -> tuple[ParsedSearchTermReport, str]:
        """拉取指定站点广告搜索词报告，返回 (ParsedSearchTermReport, data_source)。"""

    @abstractmethod
    def submit_ad_actions(
        self,
        actions: list[dict[str, Any]],
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """提交广告否定/调价动作，必须默认 dry_run=True 并支持幂等控制。"""
