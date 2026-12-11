"""Dify 自动化协同客户端：封装 Dataset 管理与 Workflow 调用。"""

from __future__ import annotations

from typing import Any

import httpx


class DifySyncClient:
    """Dify Service API 轻量封装客户端。"""

    def __init__(
        self,
        base_url: str = "http://localhost/v1",
        app_api_key: str = "",
        dataset_api_key: str = "",
        timeout_seconds: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.app_api_key = app_api_key
        self.dataset_api_key = dataset_api_key
        self.timeout_seconds = timeout_seconds

    def list_datasets(self, page: int = 1, limit: int = 20) -> dict[str, Any]:
        """查询 Dify 知识库列表。"""
        resp = httpx.get(
            f"{self.base_url}/datasets",
            params={"page": page, "limit": limit},
            headers={"Authorization": f"Bearer {self.dataset_api_key}"},
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        result: dict[str, Any] = resp.json()
        return result

    def create_document_by_text(
        self,
        dataset_id: str,
        name: str,
        text: str,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """向指定 Dify 知识库写入文本文档（默认 dry_run=True）。"""
        if dry_run:
            return {
                "created": False,
                "dry_run": True,
                "dataset_id": dataset_id,
                "name": name,
                "text_bytes": len(text.encode("utf-8")),
            }
        resp = httpx.post(
            f"{self.base_url}/datasets/{dataset_id}/document/create_by_text",
            headers={"Authorization": f"Bearer {self.dataset_api_key}"},
            json={
                "name": name,
                "text": text,
                "indexing_technique": "high_quality",
                "process_rule": {"mode": "automatic"},
            },
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        result: dict[str, Any] = resp.json()
        return result

    def run_workflow(
        self,
        inputs: dict[str, Any],
        user: str = "fde-eval",
        response_mode: str = "blocking",
    ) -> dict[str, Any]:
        """调用已发布的 Dify Workflow 应用。"""
        if not self.app_api_key or self.app_api_key.startswith("#"):
            raise ValueError("DIFY_APP_API_KEY 尚未配置有效应用密钥，无法调用 Dify Workflow。")
        resp = httpx.post(
            f"{self.base_url}/workflows/run",
            headers={"Authorization": f"Bearer {self.app_api_key}"},
            json={"inputs": inputs, "response_mode": response_mode, "user": user},
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        result: dict[str, Any] = resp.json()
        return result
