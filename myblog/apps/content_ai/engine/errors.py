"""
大模型调用与上游发现统一内部异常定义。

业务层仅捕获本模块异常，不直接依赖 openai / httpx 第三方异常树，
以便底层 SDK 随时独立升级，同时严格确保异常文本不包含 API Key 或文章正文。
"""

from dataclasses import dataclass

# 允许的标准错误类别集合（同时兼容 markdown_import 历史类别别名）
KNOWN_ERROR_CATEGORIES = frozenset(
    {
        "privacy_unsupported",
        "ssrf_blocked",
        "auth_failed",
        "model_not_found",
        "protocol_mismatch",
        "context_limit",
        "payload_limit",
        "payload_too_large",
        "rate_limit",
        "rate_limited",
        "timeout",
        "unavailable",
        "invalid_output",
    }
)


@dataclass
class LLMProviderError(Exception):
    """与具体第三方大模型 SDK 解耦的统一错误对象（不包含 API Key 或文章正文）。"""

    category: str
    message: str
    status_code: int | None = None
    retry_after: float | None = None
    is_retriable: bool = False

    def __str__(self) -> str:
        return f"[{self.category}] {self.message}"
