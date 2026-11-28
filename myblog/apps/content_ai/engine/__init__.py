"""
全站共享大模型底层引擎 (content_ai.engine)。

涵盖统一请求/返回契约、解耦错误类型、SSRF 与 URL 防护、10 万字分层摘要采样器、
OpenAI SDK / HTTPX 双驱动、上游模型动态拉取与连通性探针，以及三级降级元数据生成服务。
"""

from .contracts import LLMClientProtocol, LLMRequest, LLMResult, MetadataSuggestion
from .digest import DigestOutput, StratifiedDigestBuilder, redact_sensitive_tokens
from .discovery import ModelFetchResult, ModelProbeResult, fetch_upstream_models, probe_channel_model
from .errors import LLMProviderError
from .httpx_provider import HttpxProvider
from .network_guard import compute_effective_api_base, normalize_base_url, validate_outbound_url
from .openai_provider import OpenAISDKProvider
from .service import generate_metadata_with_fallback

__all__ = [
    "DigestOutput",
    "HttpxProvider",
    "LLMClientProtocol",
    "LLMProviderError",
    "LLMRequest",
    "LLMResult",
    "MetadataSuggestion",
    "ModelFetchResult",
    "ModelProbeResult",
    "OpenAISDKProvider",
    "StratifiedDigestBuilder",
    "compute_effective_api_base",
    "fetch_upstream_models",
    "generate_metadata_with_fallback",
    "normalize_base_url",
    "probe_channel_model",
    "redact_sensitive_tokens",
    "validate_outbound_url",
]
