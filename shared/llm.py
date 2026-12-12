"""公共主备大模型调用工具：统一 API Key 校验、OpenAI 兼容接口调用、故障秒切与 <think> 清洗。"""

from __future__ import annotations

from typing import Any

from openai import OpenAI

from shared.config import WorkspaceSettings, get_settings
from shared.dify_sync.client import strip_think_tags

_PLACEHOLDER_PREFIXES = ("sk-replace", "replace-with")


def is_valid_llm_key(api_key: str) -> bool:
    """判断大模型 API Key 是否已配置且非模板占位符。"""
    key = (api_key or "").strip()
    return bool(key) and not any(key.startswith(p) for p in _PLACEHOLDER_PREFIXES)


def chat_with_fallback(
    *,
    messages: list[dict[str, str]],
    temperature: float = 0.2,
    max_tokens: int = 800,
    timeout_seconds: float = 25.0,
    settings: WorkspaceSettings | None = None,
    client_cls: type[Any] = OpenAI,
) -> tuple[str | None, str, list[str]]:
    """按主 -> 备大模型顺序执行对话补全，返回 (剥离think后的文本, 模式标签, 告警列表)。"""
    cfg = settings or get_settings()
    warnings: list[str] = []
    providers: list[tuple[str, str, str, str]] = [
        (mode, url, key, model)
        for mode, url, key, model in [
            (
                "primary_llm",
                cfg.primary_llm_base_url,
                cfg.primary_llm_api_key,
                cfg.primary_llm_model,
            ),
            (
                "fallback_llm",
                cfg.fallback_llm_base_url,
                cfg.fallback_llm_api_key,
                cfg.fallback_llm_model,
            ),
        ]
        if is_valid_llm_key(key) and url and model
    ]
    for idx, (mode_name, base_url, api_key, model) in enumerate(providers):
        try:
            client = client_cls(base_url=base_url, api_key=api_key, timeout=timeout_seconds)
            resp: Any = client.chat.completions.create(
                model=model,
                messages=messages,  # type: ignore[arg-type]
                temperature=temperature,
                max_tokens=max_tokens,
            )
            content = strip_think_tags(resp.choices[0].message.content or "").strip()
            if content:
                return content, mode_name, warnings
        except Exception as exc:
            warnings.append(f"{mode_name}({model}) 调用失败: {exc}")
            if idx == 0 and len(providers) > 1:
                warnings.append("已自动切换至备用大模型")
    return None, "none", warnings
