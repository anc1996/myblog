"""
OpenAI 官方 SDK 驱动封装 (OpenAISDKProvider)。

隔离与安全要点：
- 惰性导入 `openai` 与 `httpx`（未安装 SDK 的环境下绝不影响 Django 启动）；
- 底层显式注入 `httpx.Client(follow_redirects=False)` 并先经 SSRF 守卫校验，防止 3xx 重定向窃密；
- 强制关闭 SDK 内置重试 (`max_retries=0`)，防止多级降级叠加超时卡死 WSGI worker；
- 强制所有请求携带 `store=False`，若上游或配置拒绝则直接返回 `privacy_unsupported`；
- 未来升级 `openai` 主版本只需修改本文件，业务层零改动。
"""

from typing import Any, Callable, Sequence

from .contracts import LLMRequest, LLMResult
from .errors import LLMProviderError
from .httpx_provider import (
    _build_chat_user_content,
    _build_responses_input,
    _extract_chat_message_text,
    _normalize_image_data_urls,
    _parse_json_object,
)
from .network_guard import build_safe_httpx_client, is_mock_transport, validate_outbound_url


class OpenAISDKProvider:
    """基于 openai>=2.x 官方 SDK 的驱动实现，支持 Responses API 与 Chat Completions。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        mode: str = "responses",
        allow_store_false: bool = True,
        resolver: Callable[[str, int], Any] | None = None,
        allow_private_endpoints: bool | None = None,
        allowed_private_cidrs: Sequence[str] | str | None = None,
        transport: Any = None,
        http_client: Any = None,
    ) -> None:
        if not allow_store_false:
            raise LLMProviderError(
                category="privacy_unsupported",
                message="当前渠道未确认支持 store=False 隐私策略，已禁止外发。",
            )
        if not api_key or not base_url or not model:
            raise LLMProviderError(
                category="unavailable",
                message="AI 服务端渠道配置不完整。",
            )
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.mode = mode  # "responses" | "chat_completions" | "chat_json_object"
        self.resolver = resolver
        self.allow_private_endpoints = allow_private_endpoints
        self.allowed_private_cidrs = allowed_private_cidrs
        self.transport = transport
        self._custom_http_client = http_client
        self._client = None

    def _get_client(self, timeout_seconds: float):
        try:
            import httpx  # 惰性导入
            import openai  # 惰性导入
        except ImportError as exc:
            raise LLMProviderError(
                category="unavailable",
                message="当前环境未安装 openai/httpx SDK，已自动切换本地兜底。",
            ) from exc

        if self._client is None:
            # 仅当显式注入离线 httpx.MockTransport 时放行测试模式；真实 httpx.Client 或非 MockTransport 一律不得跳过 SSRF 校验
            mock_transport = None
            if self.transport is not None:
                if is_mock_transport(self.transport):
                    mock_transport = self.transport
                else:
                    raise LLMProviderError(
                        category="ssrf_blocked",
                        message="仅离线测试允许注入 httpx.MockTransport，已拒绝不安全的自定义传输层。",
                    )
            elif self._custom_http_client is not None:
                inner_transport = getattr(self._custom_http_client, "_transport", None)
                if isinstance(self._custom_http_client, httpx.Client) and is_mock_transport(inner_transport):
                    mock_transport = inner_transport
                else:
                    # 传入真实 httpx.Client 或其他非 MockTransport 对象：禁止跳过 DNS 校验，统一改由安全客户端出网并强制禁重定向
                    mock_transport = None

            endpoint_suffix = "/responses" if self.mode == "responses" else "/chat/completions"
            validate_outbound_url(
                f"{self.base_url}{endpoint_suffix}",
                allow_private_endpoints=self.allow_private_endpoints,
                allowed_private_cidrs=self.allowed_private_cidrs,
                resolver=self.resolver,
                skip_dns_for_mock=(mock_transport is not None and self.resolver is None),
            )
            http_client = build_safe_httpx_client(
                timeout=timeout_seconds,
                transport=mock_transport,
                resolver=self.resolver,
                allow_private_endpoints=self.allow_private_endpoints,
                allowed_private_cidrs=self.allowed_private_cidrs,
            )

            kwargs: dict[str, Any] = {
                "api_key": self.api_key,
                "base_url": self.base_url,
                "max_retries": 0,
                "timeout": timeout_seconds,
                "http_client": http_client,
            }
            self._client = openai.OpenAI(**kwargs)
        return openai, self._client

    def generate(self, request: LLMRequest) -> LLMResult:
        openai, client = self._get_client(request.timeout_seconds)
        target_model = request.model or self.model
        schema_name = request.schema_name or "content_ai_metadata"
        image_urls = _normalize_image_data_urls(request.image_data_urls)

        try:
            if self.mode == "responses":
                resp = client.responses.create(
                    model=target_model,
                    instructions=request.instructions,
                    input=_build_responses_input(request.digest_text, image_urls),
                    store=False,
                    max_output_tokens=request.max_output_tokens,
                    timeout=request.timeout_seconds,
                    text={
                        "format": {
                            "type": "json_schema",
                            "name": schema_name,
                            "strict": True,
                            "schema": request.json_schema,
                        }
                    },
                )
                raw_text = getattr(resp, "output_text", "") or ""
            elif self.mode == "chat_completions":
                resp = client.chat.completions.create(
                    model=target_model,
                    store=False,
                    max_tokens=request.max_output_tokens,
                    timeout=request.timeout_seconds,
                    messages=[
                        {"role": "system", "content": request.instructions},
                        {"role": "user", "content": _build_chat_user_content(request.digest_text, image_urls)},
                    ],
                    response_format={
                        "type": "json_schema",
                        "json_schema": {
                            "name": schema_name,
                            "strict": True,
                            "schema": request.json_schema,
                        },
                    },
                )
                raw_text = _extract_chat_message_text(resp.choices[0].message.content) if resp.choices else ""
            else:
                resp = client.chat.completions.create(
                    model=target_model,
                    store=False,
                    max_tokens=request.max_output_tokens,
                    timeout=request.timeout_seconds,
                    messages=[
                        {"role": "system", "content": request.instructions + "\n请严格只输出 JSON 对象。"},
                        {"role": "user", "content": _build_chat_user_content(request.digest_text, image_urls)},
                    ],
                    response_format={"type": "json_object"},
                )
                raw_text = _extract_chat_message_text(resp.choices[0].message.content) if resp.choices else ""
        except openai.APITimeoutError as exc:
            raise LLMProviderError(category="timeout", message="模型请求超时。", is_retriable=False) from exc
        except openai.APIConnectionError as exc:
            # OpenAI SDK 会把传输层抛出的 LLMProviderError（如建连瞬间 SSRF 拦截）包装进 APIConnectionError
            cause = exc.__cause__ or exc.__context__
            if isinstance(cause, LLMProviderError):
                raise cause from exc
            raise LLMProviderError(category="unavailable", message="模型连接失败。") from exc
        except openai.RateLimitError as exc:
            raise LLMProviderError(category="rate_limit", message="模型触发限流。", status_code=429, is_retriable=False) from exc
        except (openai.AuthenticationError, openai.PermissionDeniedError) as exc:
            raise LLMProviderError(
                category="auth_failed",
                message="上游鉴权失败，请检查渠道 API 密钥。",
                status_code=getattr(exc, "status_code", 401),
            ) from exc
        except openai.NotFoundError as exc:
            raise LLMProviderError(
                category="model_not_found",
                message="上游模型或接口路径不存在（404）。",
                status_code=404,
            ) from exc
        except openai.BadRequestError as exc:
            msg = str(exc).lower()
            if "store" in msg and ("unsupported" in msg or "unknown" in msg or "not allowed" in msg):
                raise LLMProviderError(
                    category="privacy_unsupported",
                    message="上游拒绝 store=False 参数，已停止外发。",
                    status_code=400,
                ) from exc
            if any(k in msg for k in ("context", "token", "length", "too long")):
                raise LLMProviderError(
                    category="context_limit",
                    message="输入摘要超过模型上下文上限。",
                    status_code=400,
                    is_retriable=True,
                ) from exc
            if any(k in msg for k in ("response_format", "json_schema", "structured", "unsupported", "not supported")):
                raise LLMProviderError(
                    category="protocol_mismatch",
                    message="上游不支持当前协议模式或 JSON Schema，建议改用 chat_completions 或 chat_json_object。",
                    status_code=400,
                ) from exc
            raise LLMProviderError(category="invalid_output", message="模型参数校验未通过。", status_code=400) from exc
        except openai.APIStatusError as exc:
            code = getattr(exc, "status_code", None)
            if code is not None and 300 <= code < 400:
                raise LLMProviderError(
                    category="ssrf_blocked",
                    message="上游返回重定向响应，已拒绝跟随。",
                    status_code=code,
                ) from exc
            if code == 413:
                raise LLMProviderError(
                    category="payload_limit",
                    message="请求体大小超过网关上限。",
                    status_code=413,
                    is_retriable=True,
                ) from exc
            raise LLMProviderError(category="unavailable", message="模型网关暂时不可用。", status_code=code) from exc
        except LLMProviderError:
            raise
        except Exception as exc:
            raise LLMProviderError(category="unavailable", message="模型连接失败。") from exc

        parsed = _parse_json_object(str(raw_text))
        usage_out: dict[str, Any] = {}
        raw_usage = getattr(resp, "usage", None)
        if raw_usage is not None:
            for key in ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens"):
                val = getattr(raw_usage, key, None)
                if isinstance(val, int):
                    usage_out[key] = val
        return LLMResult(raw_text=str(raw_text), parsed_json=parsed, usage=usage_out)
