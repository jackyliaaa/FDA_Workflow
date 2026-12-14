"""Enterprise Parity Tests for the 2 active cross-border FDE agents (PPC & FBA).

Verifies:
1. Unified server-side RBAC, APP_ENV=production fail-closed, operator vs manager,
   store-level isolation (`allowed_stores`), and `/api/v1/workspace/auth-context`.
2. FBA Stock Alert `/schedule/run-now` (`dry_run=True`).
3. 2-agent portal routes (`/` & `/ppc` & `/fba-stock-alert` -> 200; removed routes -> 404),
   Dify passthrough & `<think>` stripping.
4. Frontend HTML inline JS syntax (`node --check`) & contract checks for PPC & FBA UIs.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agents.ad_neg_keywords.enterprise_service import RequestIdentity
from shared.api_entry import app
from shared.config import get_settings
from shared.enterprise_auth import filter_by_allowed_stores

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


def test_workspace_auth_context_and_production_fail_closed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    resp = client.get("/api/v1/workspace/auth-context")
    assert resp.status_code == 200
    data = resp.json()
    assert data["role"] == "manager"
    assert "allowed_stores" in data

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("FEISHU_SESSION_SECRET", "unit-test-secret-key")
    get_settings.cache_clear()
    try:
        prod_resp = client.put(
            "/api/v1/fba-stock-alert/forecast/settings",
            json={"default_coverage_days": 30},
        )
        assert prod_resp.status_code in (401, 403)
    finally:
        monkeypatch.delenv("APP_ENV", raising=False)
        monkeypatch.delenv("FEISHU_SESSION_SECRET", raising=False)
        get_settings.cache_clear()


def test_operator_blocked_from_manager_routes(client: TestClient) -> None:
    headers = {"X-Operator-Role": "operator"}
    r1 = client.put(
        "/api/v1/fba-stock-alert/forecast/settings",
        json={"default_coverage_days": 30},
        headers=headers,
    )
    assert r1.status_code == 403


def test_filter_by_allowed_stores() -> None:
    ident = RequestIdentity(
        user_name="Op1",
        role="operator",
        open_id="op_1",
        allowed_stores=["US-STORE-A"],
        auth_mode="test",
    )
    rows = [
        {"store_id": "US-STORE-A", "sku": "SKU-1"},
        {"store_id": "DE-STORE-B", "sku": "SKU-2"},
    ]
    scoped = filter_by_allowed_stores(rows, ident)
    assert [r["sku"] for r in scoped] == ["SKU-1"]


def test_fba_schedule_run_now_removed(client: TestClient) -> None:
    r_sch = client.post("/api/v1/fba-stock-alert/forecast/schedule/run-now?dry_run=true")
    assert r_sch.status_code == 404
    r_push = client.post("/api/v1/fba-stock-alert/forecast/feishu/push", json={})
    assert r_push.status_code == 404


def test_toolbox_summary_and_portal_routes(client: TestClient) -> None:
    for removed in (
        "/toolbox",
        "/buyer-support",
        "/listing-optimizer",
        "/sku-profit-audit",
        "/fba-stock-alert/coverage",
        "/api/v1/workspace/toolbox-summary",
    ):
        assert client.get(removed).status_code == 404

    for route, heading in (
        ("/", '<h1 class="page-title">PPC 搜索词巡检</h1>'),
        ("/ppc", '<h1 class="page-title">PPC 搜索词巡检</h1>'),
        ("/fba-stock-alert", '<h1 class="page-title">FBA 断货预警</h1>'),
    ):
        r_page = client.get(route)
        assert r_page.status_code == 200
        assert heading in r_page.text
        assert "更多智能助手" not in r_page.text
        assert "工具箱总览" not in r_page.text


def test_dify_passthrough_and_think_tag_stripping(client: TestClient) -> None:
    from shared.dify_sync.client import strip_think_tags

    assert strip_think_tags('<think>reasoning</think>{"ok": true}') == '{"ok": true}'

    r = client.post(
        "/api/v1/fba-stock-alert/forecast/dify",
        data={"precomputed_json": '{"echo": 123, "ok": true}'},
    )
    assert r.status_code == 200
    assert r.json() == {"echo": 123, "ok": True}


@pytest.mark.parametrize(
    ("rel_path", "required_tokens"),
    [
        (
            "agents/ad_neg_keywords/web/index.html",
            [
                "auth-identity-pill",
                "theme-toggle-btn",
                'href="/fba-stock-alert"',
                "view-inspect",
                "view-roi",
                "view-settings",
            ],
        ),
        (
            "agents/fba_stock_alert/web/forecast.html",
            [
                "theme-toggle-btn",
                "sku-pagination",
                "btn-export-po",
                "view-board",
                "view-settings",
                'href="/ppc"',
            ],
        ),
    ],
)
def test_upgraded_html_contracts_and_js_syntax(
    tmp_path: Path, rel_path: str, required_tokens: list[str]
) -> None:
    html = (ROOT / rel_path).read_text(encoding="utf-8")
    for token in required_tokens:
        assert token in html, f"Missing {token} in {rel_path}"

    for forbidden in (
        "更多智能助手",
        "btn-push-feishu",
        "工具箱总览",
        "/buyer-support",
        "/listing-optimizer",
        "/sku-profit-audit",
    ):
        assert forbidden not in html, f"Unexpected {forbidden} in {rel_path}"

    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.DOTALL | re.IGNORECASE)
    assert scripts, f"No inline script found in {rel_path}"
    node_bin = shutil.which("node")
    if node_bin and os.name != "nt" or node_bin:
        js_file = tmp_path / (Path(rel_path).stem + ".js")
        js_file.write_text("\n".join(scripts), encoding="utf-8")
        proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
        assert proc.returncode == 0, f"JS syntax error in {rel_path}: {proc.stderr}"
