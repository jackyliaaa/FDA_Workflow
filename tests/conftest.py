"""全局测试物理锁：确保 pytest 期间永不读取真实 .env 的外部写入配置或访问外网 ERP。"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from shared.config import get_settings


@pytest.fixture(autouse=True)
def _lock_erp_write_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """在每条测试用例执行前强制锁定 ERP 外部写总闸与白名单，测试结束后清缓存。"""
    monkeypatch.setenv("ERP_WRITE_ENABLED", "false")
    monkeypatch.setenv("ERP_ALLOWED_WRITE_STORES", "")
    monkeypatch.setenv("ERP_BASE_URL", "http://mock-erp.invalid")
    get_settings.cache_clear()
    try:
        yield
    finally:
        get_settings.cache_clear()
