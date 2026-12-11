"""Dify 自动化协同客户端：封装 Dataset 管理与 Workflow 调用。"""

from __future__ import annotations

import re
from typing import Any

import httpx

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def strip_think_tags(text: str) -> str:
    """清理推理模型输出的 <think>...</think> 思考块，仅保留最终正文/JSON。"""
    return _THINK_TAG_RE.sub("", text or "").strip()


def is_valid_dify_key(key: str) -> bool:
    """判断 Dify API Key 是否为已配置的真实密钥（排除空值、注释与模板占位符）。"""
    clean = (key or "").strip()
    return bool(clean and not clean.startswith("#") and "replace" not in clean.lower())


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

    def create_dataset(
        self,
        name: str,
        description: str = "",
        indexing_technique: str = "economy",
    ) -> dict[str, Any]:
        """在本地 Dify 创建知识库（默认 economy 关键词索引，零外部 Embedding 依赖）。"""
        resp = httpx.post(
            f"{self.base_url}/datasets",
            headers={"Authorization": f"Bearer {self.dataset_api_key}"},
            json={
                "name": name,
                "description": description,
                "indexing_technique": indexing_technique,
                "permission": "only_me",
            },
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
        indexing_technique: str = "economy",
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
                "indexing_technique": indexing_technique,
                "process_rule": {"mode": "automatic"},
            },
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        result: dict[str, Any] = resp.json()
        return result

    def retrieve_dataset(
        self,
        dataset_id: str,
        query: str,
        top_k: int = 4,
    ) -> list[dict[str, Any]]:
        """从指定 Dify 知识库检索相关分段。"""
        if not self.dataset_api_key or self.dataset_api_key.startswith("#"):
            return []
        resp = httpx.post(
            f"{self.base_url}/datasets/{dataset_id}/retrieve",
            headers={"Authorization": f"Bearer {self.dataset_api_key}"},
            json={
                "query": query,
                "retrieval_model": {
                    "search_method": "keyword_search",
                    "reranking_enable": False,
                    "top_k": top_k,
                    "score_threshold_enabled": False,
                },
            },
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        records = resp.json().get("records") or []
        results: list[dict[str, Any]] = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            seg = rec.get("segment") or {}
            doc = seg.get("document") or {}
            content = str(seg.get("content") or "").strip()
            if not content:
                continue
            results.append(
                {
                    "document_name": str(doc.get("name") or "Dify 知识库文档"),
                    "content": content,
                    "score": str(rec.get("score") or "0"),
                }
            )
        return results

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
