"""
markdown_import AI 薄转发兼容层。

底层已升格为全站共享的 `content_ai.engine`，本包保留全部历史导出路径以确保
桌面导入工具与既有单元测试 100% 兼容。
"""

from content_ai.engine.contracts import LLMClientProtocol, LLMRequest, LLMResult, MetadataSuggestion
from content_ai.engine.digest import DigestOutput, StratifiedDigestBuilder, redact_sensitive_tokens
from content_ai.engine.errors import LLMProviderError
from content_ai.engine.service import generate_metadata_with_fallback

__all__ = [
    "DigestOutput",
    "LLMClientProtocol",
    "LLMProviderError",
    "LLMRequest",
    "LLMResult",
    "MetadataSuggestion",
    "StratifiedDigestBuilder",
    "generate_metadata_with_fallback",
    "redact_sensitive_tokens",
]
