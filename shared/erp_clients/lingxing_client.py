"""领星（Lingxing）合规 ERP 广告客户端：支持 Mock 离线样本与 Live HTTP 重试退避。"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from shared.domain_rules.guards import is_asin_term
from shared.domain_rules.marketplace import clamp_site_bid, currency_quantizer
from shared.erp_clients.base import BaseErpAdsClient, ErpClientError
from shared.excel_parsers.search_term_parser import (
    ParsedSearchTermReport,
    parse_search_term_report,
)

SAMPLES_DIR = (
    Path(__file__).resolve().parent.parent.parent
    / "agents"
    / "ad_neg_keywords"
    / "evals"
    / "samples"
)
DEFAULT_MOCK_SAMPLES: dict[str, Path] = {
    "US": SAMPLES_DIR / "01_US_Sponsored_Products_Search_Term_Report.csv",
    "DE": SAMPLES_DIR / "02_DE_Sponsored_Products_Search_Term_Report_EU.csv",
    "JP": SAMPLES_DIR / "03_JP_Sponsored_Products_Search_Term_Report_SJIS.csv",
}


class LingxingAdsClient(BaseErpAdsClient):
    """领星合规 ERP 广告客户端（支持 mock 与 live 双模式）。"""

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        app_id: str = "",
        app_secret: str = "",
        mode: str = "mock",
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        mock_sample_map: dict[str, Path] | None = None,
        write_enabled: bool = False,
        allowed_write_stores: str | list[str] | set[str] | None = None,
        app_env: str = "development",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.app_id = app_id
        self.app_secret = app_secret
        self.mode = mode.lower()
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.mock_sample_map = mock_sample_map or DEFAULT_MOCK_SAMPLES
        self.write_enabled = bool(write_enabled)
        self.app_env = app_env.strip().lower() or "development"
        if isinstance(allowed_write_stores, str):
            raw_stores = allowed_write_stores.split(",")
        elif allowed_write_stores is None:
            raw_stores = []
        else:
            raw_stores = list(allowed_write_stores)
        self.allowed_write_stores: set[str] = {
            str(item).strip() for item in raw_stores if str(item).strip()
        }
        self.last_aux_errors: list[str] = []
        self._cached_token: str = ""
        self._cached_token_header: str = "X-Access-Token"
        self._token_expires_at: float = 0.0

    def clear_aux_errors(self) -> None:
        """清空最近一次只读辅助接口降级告警记录。"""
        self.last_aux_errors.clear()

    @staticmethod
    def build_idempotency_key(actions: list[dict[str, Any]]) -> str:
        """为写操作批次生成确定性 SHA-256 幂等键。"""
        canonical = json.dumps(actions, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]

    def _fetch_access_token(self) -> tuple[str, str]:
        """调用合规 ERP 开放平台鉴权接口换取 AccessToken（含内存缓存）。"""
        now = time.monotonic()
        if self._cached_token and now < self._token_expires_at:
            return self._cached_token_header, self._cached_token
        resp = httpx.post(
            f"{self.base_url}/api/erp/v1/auth/token",
            json={"app_key": self.app_id, "app_secret": self.app_secret},
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        payload = resp.json()
        data = payload.get("data", payload)
        token = str(data.get("access_token") or "").strip()
        header_name = str(data.get("token_header_name") or "X-Access-Token").strip()
        if not token:
            raise ErpClientError(f"ERP 鉴权未返回有效 access_token: {payload}")
        ttl = int(data.get("expires_in") or 360)
        self._cached_token = token
        self._cached_token_header = header_name
        self._token_expires_at = now + max(ttl - 60, 30)
        return header_name, token

    def fetch_search_term_report(
        self,
        site: str,
        start_date: date | None = None,
        end_date: date | None = None,
        store_id: str = "default",
    ) -> tuple[ParsedSearchTermReport, str]:
        site_key = site.strip().upper()
        if self.mode == "mock":
            sample_path = self.mock_sample_map.get(site_key)
            if sample_path is None or not sample_path.exists():
                raise ErpClientError(
                    f"Mock ERP 未找到站点 {site_key} 的本地脱敏样例表：{sample_path}。"
                    "请改用离线表格上传入口。"
                )
            return (
                parse_search_term_report(sample_path, site=site_key, store_id=store_id),
                "erp_mock",
            )

        if self.mode != "live":
            raise ErpClientError(f"不支持的 ERP 模式: {self.mode}")

        params: dict[str, str] = {"country_code": site_key, "exclude_unsettled": "false"}
        if site_key == "DE":
            params["european_decimal_comma"] = "true"
        if start_date is not None:
            params["start_date"] = start_date.isoformat()
        if end_date is not None:
            params["end_date"] = end_date.isoformat()

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                header_name, token = self._fetch_access_token()
                resp = httpx.get(
                    f"{self.base_url}/api/erp/v1/ads/reports/search-terms/export",
                    params=params,
                    headers={header_name: token},
                    timeout=self.timeout_seconds,
                )
                resp.raise_for_status()
                if len([ln for ln in resp.text.splitlines() if ln.strip()]) <= 1:
                    raise ErpClientError(
                        f"Live ERP 站点 {site_key} 当前返回 0 条搜索词数据，"
                        "请先改用【离线 Excel/CSV 上传保底入口】继续作业。"
                    )
                report = parse_search_term_report(
                    resp.content,
                    site=site_key,
                    filename=f"erp_{site_key}_search_terms.csv",
                    store_id=store_id,
                )
                return report, "erp_live"
            except ErpClientError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(0.5 * (2**attempt))

        raise ErpClientError(
            f"连接合规 ERP 接口 ({self.base_url}) 失败: {last_exc}。"
            "请先使用【离线 Excel/CSV 上传保底入口】继续作业。"
        ) from last_exc

    def _is_local_base_url(self) -> bool:
        host = (urlparse(self.base_url).hostname or "").strip().lower()
        return host in {"localhost", "127.0.0.1", "::1"}

    def _check_write_guard(self, *, store_id: str | None = None) -> str | None:
        """四层外部写入硬门禁校验：通过返回 None，拦截返回中文原因。"""
        if self.mode != "live":
            return "当前为 ERP Mock 模式，已阻断真实外部写入，请在 Live ERP 联调通过后再执行。"
        if not self.write_enabled:
            return (
                "ERP 外部写总闸（ERP_WRITE_ENABLED=false）未开启："
                "已阻断真实外部写入，仅允许只读与 dry_run=True 演练。"
            )
        if not self._is_local_base_url() and self.app_env != "production":
            return (
                f"当前运行环境为 `{self.app_env}`（非 production），"
                f"禁止向外部域名 `{self.base_url}` 发送写请求。"
            )
        if not self.allowed_write_stores:
            return (
                "ERP 允许写入店铺白名单（ERP_ALLOWED_WRITE_STORES）为空："
                "默认禁止一切外部实盘写入。"
            )
        clean_store = (store_id or "").strip()
        if (
            clean_store
            and "*" not in self.allowed_write_stores
            and clean_store not in self.allowed_write_stores
        ):
            return (
                f"店铺 `{clean_store}` 不在 ERP 允许写入白名单"
                f"（{', '.join(sorted(self.allowed_write_stores))}）内，已阻断外部写入。"
            )
        return None

    def _live_post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        dry_run: bool,
        dry_msg: str,
        store_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if dry_run:
            return {
                "executed": False,
                "dry_run": True,
                "mode": self.mode,
                "payload": payload,
                "message": dry_msg,
                **(extra or {}),
            }
        guard_err = self._check_write_guard(store_id=store_id)
        if guard_err is not None:
            return {
                "executed": False,
                "dry_run": False,
                "blocked_by_guard": True,
                "mode": self.mode,
                "payload": payload,
                "message": guard_err,
                **(extra or {}),
            }
        header_name, token = self._fetch_access_token()
        resp = httpx.post(
            f"{self.base_url}{path}",
            json=payload,
            headers={header_name: token},
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        return {"executed": True, "dry_run": False, "erp_response": resp.json()}

    def submit_ad_actions(
        self,
        actions: list[dict[str, Any]],
        dry_run: bool = True,
        store_id: str | None = None,
    ) -> dict[str, Any]:
        idem = self.build_idempotency_key(actions)
        base_meta = {
            "idempotency_key": idem,
            "action_count": len(actions),
            "actions_preview": actions,
        }
        if dry_run:
            return {
                "executed": False,
                "dry_run": True,
                "mode": self.mode,
                "message": (
                    "dry_run=True 安全保护生效：仅生成可执行草稿，未向外部 ERP/亚马逊发送写请求。"
                ),
                **base_meta,
            }
        guard_err = self._check_write_guard(store_id=store_id)
        if guard_err is not None:
            return {
                "executed": False,
                "dry_run": False,
                "blocked_by_guard": True,
                "mode": self.mode,
                "message": guard_err,
                **base_meta,
            }
        try:
            responses: list[dict[str, Any]] = []
            for act in actions:
                dec_txt = str(act.get("decision") or act.get("action_category") or "negative")
                cat = (
                    "bid_down"
                    if ("降价" in dec_txt or dec_txt == "bid_down")
                    else ("harvest" if ("提词" in dec_txt or dec_txt == "harvest") else "negative")
                )
                act_store = str(act.get("store_id") or store_id or "").strip() or None
                if cat == "bid_down":
                    tgt_id = str(act.get("target_id") or "").strip()
                    raw_nb = act.get("new_bid")
                    if tgt_id and raw_nb is not None and str(raw_nb).strip():
                        responses.append(
                            self.adjust_target_bid(
                                target_id=tgt_id,
                                new_bid=Decimal(str(raw_nb)),
                                reason=str(act.get("reason") or "FDE Agent 审核降价"),
                                site=str(act.get("site") or "US"),
                                currency=str(act.get("currency") or ""),
                                store_id=act_store,
                                dry_run=False,
                            )
                        )
                    else:
                        responses.append(
                            {
                                "executed": False,
                                "skipped": True,
                                "action_category": "bid_down",
                                "message": "缺少 target_id 或 new_bid，已跳过直写（严禁误作否词）",
                            }
                        )
                    continue
                if cat == "harvest":
                    responses.append(
                        {
                            "executed": False,
                            "skipped": True,
                            "action_category": "harvest",
                            "message": "拓词请通过 Bulk 草稿或建组接口落地，已阻断否词接口误写",
                        }
                    )
                    continue

                kw_text = str(act.get("keyword_text") or act.get("term") or "").strip()
                explicit_mt = str(act.get("match_type") or "").strip()
                if is_asin_term(kw_text):
                    resolved_mt = "NEGATIVE_PRODUCT_TARGETING"
                elif explicit_mt:
                    resolved_mt = explicit_mt
                elif "词组" in dec_txt or "PHRASE" in dec_txt.upper():
                    resolved_mt = "NEGATIVE_PHRASE"
                else:
                    resolved_mt = "NEGATIVE_EXACT"
                res = self.submit_negative_keyword(
                    campaign_id=str(act.get("campaign_id") or act.get("campaign", "")),
                    ad_group_id=str(act.get("ad_group_id") or "") or None,
                    keyword_text=kw_text,
                    match_type=resolved_mt,
                    reason=str(act.get("reason") or "FDE Agent 审核确认"),
                    store_id=act_store,
                    dry_run=False,
                )
                responses.append(res.get("erp_response", res))
            executed_count = sum(1 for item in responses if not item.get("skipped"))
            return {
                "executed": executed_count > 0,
                "dry_run": False,
                "mode": "live",
                "idempotency_key": idem,
                "action_count": len(actions),
                "message": (
                    f"已向 Live ERP 提交 {executed_count}/{len(actions)} 条可执行广告动作。"
                    if executed_count > 0
                    else "当前批次无支持直写的广告动作（降价缺参数/拓词已跳过，未误作否词）。"
                ),
                "actions_preview": actions,
                "erp_response": {"items": responses},
            }
        except Exception as exc:
            raise ErpClientError(f"向 ERP 提交广告调整动作失败: {exc}") from exc

    def _safe_live_get(
        self, path: str, params: dict[str, Any] | None = None, *, label: str = ""
    ) -> dict[str, Any]:
        """在 live 模式下安全拉取只读 ERP 接口，异常时记录降级告警并返回空字典。"""
        if self.mode != "live":
            return {}
        try:
            header_name, token = self._fetch_access_token()
            resp = httpx.get(
                f"{self.base_url}{path}",
                params=params,
                headers={header_name: token},
                timeout=self.timeout_seconds,
            )
            resp.raise_for_status()
            payload = resp.json()
            return payload if isinstance(payload, dict) else {}
        except Exception as exc:
            self.last_aux_errors.append(
                f"ERP {label or path}接口拉取异常（已降级跳过联动校验）：{exc}"
            )
            return {}

    def _safe_live_list(
        self, path: str, params: dict[str, Any] | None = None, *, label: str = ""
    ) -> list[dict[str, Any]]:
        if self.mode != "live":
            return []
        base_params = dict(params or {})
        page_size = int(base_params.get("page_size") or 100)
        all_items: list[dict[str, Any]] = []
        prev_page_rows: list[dict[str, Any]] | None = None
        for page in range(1, 21):
            req_params = {**base_params, "page": page, "page_size": page_size}
            data = self._safe_live_get(path, req_params, label=label)
            items = [x for x in (data.get("data", {}).get("list", []) or []) if isinstance(x, dict)]
            if not items or items == prev_page_rows:
                break
            all_items.extend(items)
            if len(items) < page_size:
                break
            prev_page_rows = items
        return all_items

    def fetch_products(self) -> list[dict[str, Any]]:
        return self._safe_live_list("/api/erp/v1/products", {"page_size": 100}, label="商品档案")

    def fetch_fba_inventory(self) -> list[dict[str, Any]]:
        return self._safe_live_list(
            "/api/erp/v1/inventory", {"warehouse_type": "FBA", "page_size": 100}, label="FBA库存"
        )

    def fetch_profit_report(self) -> dict[str, Any]:
        inner = self._safe_live_get("/api/erp/v1/finance/profit-report", label="利润报表").get(
            "data", {}
        )
        return inner if isinstance(inner, dict) else {}

    def fetch_ad_targets(self) -> list[dict[str, Any]]:
        return self._safe_live_list(
            "/api/erp/v1/ads/targets", {"page_size": 100}, label="投放词出价"
        )

    def submit_negative_keyword(
        self,
        *,
        campaign_id: str,
        keyword_text: str,
        match_type: str = "NEGATIVE_EXACT",
        reason: str = "FDE Agent 审核确认",
        ad_group_id: str | None = None,
        store_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """提交单条否定关键词（默认 dry_run=True）。"""
        return self._live_post(
            "/api/erp/v1/ads/negative-keywords",
            {
                "campaign_id": campaign_id,
                "ad_group_id": ad_group_id or None,
                "keyword_text": keyword_text,
                "match_type": match_type,
                "reason": reason,
                "dry_run": dry_run,
            },
            dry_run=dry_run,
            dry_msg="DRY-RUN 安全保护生效：未向外部 ERP 写入否定词。",
            store_id=store_id,
        )

    def adjust_target_bid(
        self,
        *,
        target_id: str,
        new_bid: Decimal | str,
        reason: str = "高ACOS降价观察",
        site: str = "US",
        currency: str = "",
        store_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """提交投放词出价调整（默认 dry_run=True，全链路按站点/币种 Decimal 精度量化）。"""
        raw_bid = new_bid if isinstance(new_bid, Decimal) else Decimal(str(new_bid))
        if currency.strip():
            q = currency_quantizer(currency)
            min_bid = Decimal("2") if currency.strip().upper() == "JPY" else Decimal("0.02")
            bid_dec = max(raw_bid.quantize(q), min_bid)
        else:
            bid_dec = clamp_site_bid(raw_bid, site)
        return self._live_post(
            f"/api/erp/v1/ads/targets/{target_id}/bid",
            {"new_bid": str(bid_dec), "reason": reason, "dry_run": dry_run},
            dry_run=dry_run or not target_id,
            dry_msg="DRY-RUN 安全保护生效：未向外部 ERP 修改出价。",
            store_id=store_id,
            extra={"target_id": target_id},
        )

    def rollback_negative_keyword(
        self,
        *,
        campaign_id: str,
        keyword_text: str,
        match_type: str = "NEGATIVE_EXACT",
        reason: str = "运营撤销否词",
        ad_group_id: str | None = None,
        store_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """撤销已提交的否定关键词（默认 dry_run=True）。"""
        return self._live_post(
            "/api/erp/v1/ads/negative-keywords/remove",
            {
                "campaign_id": campaign_id,
                "ad_group_id": ad_group_id or None,
                "keyword_text": keyword_text,
                "match_type": match_type,
                "reason": reason,
                "dry_run": dry_run,
            },
            dry_run=dry_run,
            dry_msg="DRY-RUN 安全保护生效：未向外部 ERP 撤销否定词。",
            store_id=store_id,
        )
