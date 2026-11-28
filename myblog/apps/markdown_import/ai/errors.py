"""兼容转发层：指向全站共享 content_ai.engine.errors。"""

from content_ai.engine.errors import KNOWN_ERROR_CATEGORIES, LLMProviderError

__all__ = [
    "KNOWN_ERROR_CATEGORIES",
    "LLMProviderError",
]
