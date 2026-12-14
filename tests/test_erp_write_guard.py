"""ERP 外部写入四层硬锁与测试物理锁回归验证。"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agents.ad_neg_keywords import decision_store as ds_mod
from shared.api_entry import app
from shared.config import get_settings
from shared.erp_clients.lingxing_client import LingxingAdsClient


def test_conftest_locks_erp_write_settings_by_default() -> None:
    """tests/conftest.py 自动物理锁在每条单测中默认关闭写入、清空白名单并屏蔽外网地址。"""
    s = get_settings()
    assert s.erp_write_enabled is False
    assert s.allowed_write_store_list() == []
    assert s.erp_base_url == "http://mock-erp.invalid"


def test_lingxing_client_blocks_when_write_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """总闸关闭时，4 个写接口在 dry_run=False 下全部拦截，且绝不触发 HTTP POST。"""
    called = False

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("禁止发送 HTTP 请求")

    monkeypatch.setattr(httpx, "post", _forbid)
    cli = LingxingAdsClient(
        base_url="http://127.0.0.1:8000",
        mode="live",
        write_enabled=False,
        allowed_write_stores="store_a",
        app_env="production",
    )

    r1 = cli.submit_negative_keyword(
        campaign_id="C1", keyword_text="bad", store_id="store_a", dry_run=False
    )
    r2 = cli.adjust_target_bid(
        target_id="T1", new_bid=Decimal("0.55"), store_id="store_a", dry_run=False
    )
    r3 = cli.rollback_negative_keyword(
        campaign_id="C1", keyword_text="bad", store_id="store_a", dry_run=False
    )
    r4 = cli.submit_ad_actions(
        [{"campaign": "C1", "term": "bad"}], dry_run=False, store_id="store_a"
    )
    for res in (r1, r2, r3, r4):
        assert res["executed"] is False
        assert res["blocked_by_guard"] is True
        assert "总闸" in res["message"]
    assert called is False


def test_lingxing_client_blocks_non_production_external_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非 production 环境禁止向非本地/非回环外部域名发送写请求。"""
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("禁止外发")),
    )
    cli = LingxingAdsClient(
        base_url="https://erp.example.com",
        mode="live",
        write_enabled=True,
        allowed_write_stores="store_a",
        app_env="development",
    )
    res = cli.submit_negative_keyword(
        campaign_id="C1", keyword_text="bad", store_id="store_a", dry_run=False
    )
    assert res["executed"] is False
    assert res["blocked_by_guard"] is True
    assert "production" in res["message"]


def test_lingxing_client_blocks_empty_or_unlisted_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """白名单为空或目标店铺不在白名单内一律拦截；四重条件全满足才放行。"""
    posts: list[str] = []

    class _OkResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"access_token": "tok", "expires_in": 3600, "ok": True}

    def _cap(url: str, **kwargs: Any) -> _OkResp:
        posts.append(url)
        return _OkResp()

    monkeypatch.setattr(httpx, "post", _cap)

    cli_empty = LingxingAdsClient(
        base_url="https://erp.example.com",
        mode="live",
        write_enabled=True,
        allowed_write_stores="",
        app_env="production",
    )
    res_empty = cli_empty.submit_negative_keyword(
        campaign_id="C1", keyword_text="bad", store_id="store_a", dry_run=False
    )
    assert res_empty["executed"] is False
    assert res_empty["blocked_by_guard"] is True
    assert posts == []

    cli_prod = LingxingAdsClient(
        base_url="https://erp.example.com",
        mode="live",
        write_enabled=True,
        allowed_write_stores="store_a,store_b",
        app_env="production",
    )
    res_other = cli_prod.submit_negative_keyword(
        campaign_id="C1", keyword_text="bad", store_id="store_c", dry_run=False
    )
    assert res_other["executed"] is False
    assert res_other["blocked_by_guard"] is True
    assert "store_c" in res_other["message"]
    assert posts == []

    res_ok = cli_prod.submit_negative_keyword(
        campaign_id="C1", keyword_text="bad", store_id="store_a", dry_run=False
    )
    assert res_ok["executed"] is True
    assert any(u.endswith("/api/erp/v1/ads/negative-keywords") for u in posts)


def test_mock_provider_cannot_be_bypassed_via_api_and_diagnostics_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ERP_PROVIDER=mock 时传 erp_mode='live', dry_run=False 仍被阻断；diagnostics 正确透出三档。"""
    monkeypatch.setattr(ds_mod, "DEFAULT_LOGS_DIR", tmp_path)
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Mock 模式下禁止外网 POST")),
    )
    monkeypatch.setenv("ERP_PROVIDER", "mock")
    monkeypatch.setenv("ERP_BASE_URL", "https://erp.example.com")
    monkeypatch.setenv("ERP_WRITE_ENABLED", "true")
    monkeypatch.setenv("ERP_ALLOWED_WRITE_STORES", "store_a")
    monkeypatch.setenv("ERP_APP_SECRET", "super-secret-value")
    get_settings.cache_clear()

    client = TestClient(app)
    r_apply = client.post(
        "/api/v1/ad-neg-keywords/actions/apply",
        headers={"X-Operator-Role": "manager"},
        json={
            "site": "US",
            "store_id": "store_a",
            "erp_mode": "live",
            "dry_run": False,
            "actions": [{"campaign": "CMP-1", "term": "bad word"}],
        },
    )
    assert r_apply.status_code == 200
    body = r_apply.json()
    assert body["executed"] is False
    assert body["blocked_by_guard"] is True
    assert body["mode"] == "mock"

    d1 = client.get("/api/v1/ad-neg-keywords/enterprise/system-status")
    assert d1.status_code == 200
    assert d1.json()["erp"]["mode_tier"] == "MOCK 模拟"
    assert "super-secret-value" not in d1.text

    monkeypatch.setenv("ERP_PROVIDER", "lingxing")
    monkeypatch.setenv("ERP_WRITE_ENABLED", "false")
    get_settings.cache_clear()
    d2 = client.get("/api/v1/ad-neg-keywords/enterprise/system-status").json()
    assert d2["erp"]["mode_tier"] == "LIVE 只读演练"
    assert d2["erp"]["write_enabled"] is False

    tok = ds_mod.DecisionStore().db.create_auth_session(
        open_id="ou_mgr",
        user_name="测试主管",
        role="manager",
        allowed_stores=["store_a"],
    )
    monkeypatch.setenv("ERP_WRITE_ENABLED", "true")
    monkeypatch.setenv("APP_ENV", "production")
    get_settings.cache_clear()
    d3 = client.get(
        "/api/v1/ad-neg-keywords/enterprise/system-status",
        headers={"X-Session-Token": tok},
    ).json()
    assert d3["erp"]["mode_tier"] == "LIVE 实盘已解锁"
    assert d3["erp"]["allowed_write_stores"] == ["store_a"]
