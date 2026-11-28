"""兼容转发层：指向全站共享 content_ai.engine.contracts。"""

from content_ai.engine.contracts import (
    LLMClientProtocol,
    LLMRequest,
    LLMResult,
    MetadataSuggestion,
)

__all__ = [
    "LLMClientProtocol",
    "LLMRequest",
    "LLMResult",
    "MetadataSuggestion",
]
