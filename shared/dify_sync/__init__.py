"""Dify 自动化协同脚本：同步 workflow.yml DSL、维护知识库与批量运行 evals 回归评测。"""

from shared.dify_sync.client import DifySyncClient

__all__ = ["DifySyncClient"]
