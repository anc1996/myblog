"""
纯 httpx 轻量大模型驱动 (HttpxProvider)。

安全与兼容特性：
1. 发包前强制经 network_guard.validate_outbound_url 拦截 SSRF / 云元数据 / 非法协议；
2. 强制关闭 HTTP 自动重定向 (follow_redirects=False)，防止 3xx 跳转到内网或窃取 Bearer 密钥；
3. 强制携带 `store=False`，上游或配置拒绝时直接抛出 privacy_unsupported，绝不去掉重试；
4. 惰性导入 `httpx`，支持 `transport` 与 `resolver` 注入以便 100% 离线契约回归测试。
"""

import base64
import binascii
import json
import re
import time
from typing import Any, Callable, Sequence

from .contracts import LLMRequest, LLMResult
from .errors import LLMProviderError
from .network_guard import (
    build_safe_httpx_client,
    is_mock_transport,
    read_bounded_response_bytes,
    validate_outbound_url,
)

_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*([\s\S]*?)\s*```\s*$", re.IGNORECASE)
MAX_GENERATE_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_ERROR_BODY_BYTES = 64 * 1024  # 64 KiB
_ALLOWED_IMAGE_DATA_URL_PREFIX = "data:image/jpeg;base64,"
MAX_IMAGE_DATA_URL_CHARS = 4 * 1024 * 1024  # 4 MiB 字符上限
_INVALID_IMAGE_DATA_URL_MESSAGE = "仅允许发送经服务端脱敏压缩的 JPEG 内存图片数据。"


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    """严格解析模型返回的 JSON 对象，兼容少量网关外层包裹 ```json 围栏的情况。"""
    text = str(raw_text or "").strip()
    if not text:
        raise LLMProviderError(category="invalid_output", message="模型返回空文本。")
    try:
        parsed = json.loads(text)
    except Exception:
        m = _JSON_FENCE_RE.match(text)
        if not m:
            raise LLMProviderError(category="invalid_output", message="模型未返回合法结构化 JSON。")
        try:
            parsed = json.loads(m.group(1).strip())
        except Exception as exc:
            raise LLMProviderError(category="invalid_output", message="模型未返回合法结构化 JSON。") from exc
    if not isinstance(parsed, dict):
        raise LLMProviderError(category="invalid_output", message="模型返回值不是 JSON 对象。")
    return parsed


def _extract_usage_dict(payload: dict[str, Any]) -> dict[str, Any]:
    raw_usage = payload.get("usage")
    if not isinstance(raw_usage, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens"):
        val = raw_usage.get(key)
        if isinstance(val, int):
            out[key] = val
    return out


def _normalize_image_data_urls(raw_urls: Sequence[str] | None) -> tuple[str, ...]:
    """
    严格校验可选的多模态图片载荷列表（供 HttpxProvider 与 OpenAISDKProvider 共同复用）：
    - None 或空序列返回空元组，保持纯文本请求格式不变；
    - 每一项必须为合法的 `data:image/jpeg;base64,<valid-base64>` 内存 JPEG Data URL 且总长 <= 4 MiB；
    - 严禁透传 http://、https:// 远程地址或非法前缀，违者立即抛出 invalid_input。
    """
    if raw_urls is None:
        return ()
    if isinstance(raw_urls, (str, bytes, bytearray)):
        raise LLMProviderError(category="invalid_input", message=_INVALID_IMAGE_DATA_URL_MESSAGE)
    if not raw_urls:
        return ()

    validated: list[str] = []
    for item in raw_urls:
        if not isinstance(item, str):
            raise LLMProviderError(category="invalid_input", message=_INVALID_IMAGE_DATA_URL_MESSAGE)
        cleaned = item.strip()
        if (
            not cleaned
            or len(cleaned) > MAX_IMAGE_DATA_URL_CHARS
            or not cleaned.startswith(_ALLOWED_IMAGE_DATA_URL_PREFIX)
        ):
            raise LLMProviderError(category="invalid_input", message=_INVALID_IMAGE_DATA_URL_MESSAGE)

        b64_payload = cleaned[len(_ALLOWED_IMAGE_DATA_URL_PREFIX) :]
        if not b64_payload:
            raise LLMProviderError(category="invalid_input", message=_INVALID_IMAGE_DATA_URL_MESSAGE)
        try:
            decoded = base64.b64decode(b64_payload.encode("ascii"), validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
            raise LLMProviderError(category="invalid_input", message=_INVALID_IMAGE_DATA_URL_MESSAGE) from exc
        if not decoded:
            raise LLMProviderError(category="invalid_input", message=_INVALID_IMAGE_DATA_URL_MESSAGE)
        validated.append(cleaned)

    return tuple(validated)


_clean_image_data_urls = _normalize_image_data_urls


def _build_responses_input(digest_text: str, image_data_urls: tuple[str, ...]) -> Any:
    if not image_data_urls:
        return digest_text
    return [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": digest_text},
                *[{"type": "input_image", "image_url": url} for url in image_data_urls],
            ],
        }
    ]


def _build_chat_user_content(digest_text: str, image_data_urls: tuple[str, ...]) -> Any:
    if not image_data_urls:
        return digest_text
    return [
        {"type": "text", "text": digest_text},
        *[{"type": "image_url", "image_url": {"url": url, "detail": "auto"}} for url in image_data_urls],
    ]


def _extract_chat_message_text(content: Any) -> str:
    """兼容字符串与多段 content 数组两种 OpenAI 兼容返回形态。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") in {"text", "output_text"} and item.get("text"):
                parts.append(str(item["text"]))
            elif hasattr(item, "text") and getattr(item, "text", None):
                parts.append(str(getattr(item, "text")))
        return "".join(parts)
    return str(content or "")


class HttpxProvider:
    """直接通过 httpx 调用 OpenAI 兼容接口的可切换驱动。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        mode: str = "responses",
        transport: Any = None,
        allow_store_false: bool = True,
        resolver: Callable[[str, int], Any] | None = None,
        allow_private_endpoints: bool | None = None,
        allowed_private_cidrs: Sequence[str] | str | None = None,
    ) -> None:
        if not allow_store_false:
            raise LLMProviderError(
                category="privacy_unsupported",
                message="当前配置未允许 store=False，已禁止外发。",
            )
        if not api_key or not base_url or not model:
            raise LLMProviderError(
                category="unavailable",
                message="AI 服务端配置不完整。",
            )
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.mode = mode
        self.transport = transport
        self.resolver = resolver
        self.allow_private_endpoints = allow_private_endpoints
        self.allowed_private_cidrs = allowed_private_cidrs

    def generate(self, request: LLMRequest) -> LLMResult:
        try:
            import httpx  # 惰性导入
        except ImportError as exc:
            raise LLMProviderError(
                category="unavailable",
                message="当前环境未安装 httpx，已自动切换本地兜底。",
            ) from exc

        target_model = request.model or self.model
        schema_name = request.schema_name or "content_ai_metadata"
        image_urls = _normalize_image_data_urls(request.image_data_urls)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip, deflate",
        }
        if self.mode == "responses":
            endpoint = f"{self.base_url}/responses"
            body: dict[str, Any] = {
                "model": target_model,
                "instructions": request.instructions,
                "input": _build_responses_input(request.digest_text, image_urls),
                "store": False,
                "max_output_tokens": request.max_output_tokens,
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": schema_name,
                        "strict": True,
                        "schema": request.json_schema,
                    }
                },
            }
        else:
            endpoint = f"{self.base_url}/chat/completions"
            if self.mode == "chat_completions":
                fmt: dict[str, Any] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema_name,
                        "strict": True,
                        "schema": request.json_schema,
                    },
                }
                sys_prompt = request.instructions
            else:
                fmt = {"type": "json_object"}
                sys_prompt = request.instructions + "\n请严格只输出合法 JSON 对象，不要包含任何额外解释。"
            body = {
                "model": target_model,
                "store": False,
                "max_tokens": request.max_output_tokens,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": _build_chat_user_content(request.digest_text, image_urls)},
                ],
                "response_format": fmt,
            }

        # 仅离线 httpx.MockTransport 允许跳过真实外网 DNS 解析；其余非 MockTransport 一律拒绝
        if self.transport is not None and not is_mock_transport(self.transport):
            raise LLMProviderError(
                category="ssrf_blocked",
                message="仅离线测试允许注入 httpx.MockTransport，已拒绝不安全的自定义传输层。",
            )

        # 出网前强制执行 SSRF 防护校验；真实网络建连瞬间还由 PinnedSSRFNetworkBackend 再次校验并钉死 IP
        validate_outbound_url(
            endpoint,
            allow_private_endpoints=self.allow_private_endpoints,
            allowed_private_cidrs=self.allowed_private_cidrs,
            resolver=self.resolver,
            skip_dns_for_mock=(is_mock_transport(self.transport) and self.resolver is None),
        )

        deadline = time.monotonic() + max(1.0, float(request.timeout_seconds))
        raw_bytes = b""

        try:
            with build_safe_httpx_client(
                timeout=request.timeout_seconds,
                transport=self.transport,
                resolver=self.resolver,
                allow_private_endpoints=self.allow_private_endpoints,
                allowed_private_cidrs=self.allowed_private_cidrs,
            ) as client:
                with client.stream("POST", endpoint, headers=headers, json=body) as resp:
                    status_code = resp.status_code
                    if 300 <= status_code < 400:
                        raise LLMProviderError(
                            category="ssrf_blocked",
                            message="上游返回 3xx 重定向响应，为防止密钥泄漏或内网跳转已拒绝跟随。",
                            status_code=status_code,
                        )
                    if status_code in (401, 403):
                        raise LLMProviderError(
                            category="auth_failed",
                            message="上游鉴权失败，请检查渠道 API 密钥或权限配置。",
                            status_code=status_code,
                        )
                    if status_code == 404:
                        raise LLMProviderError(
                            category="model_not_found",
                            message="上游接口或指定模型不存在（HTTP 404），请核对路径前缀、协议模式与模型名。",
                            status_code=404,
                        )
                    if status_code == 413:
                        raise LLMProviderError(
                            category="payload_limit",
                            message="请求体超过网关上限。",
                            status_code=413,
                            is_retriable=True,
                        )
                    if status_code == 429:
                        retry_after = None
                        raw_ra = resp.headers.get("Retry-After")
                        if raw_ra:
                            try:
                                retry_after = float(raw_ra)
                            except ValueError:
                                retry_after = None
                        raise LLMProviderError(
                            category="rate_limit",
                            message="模型限流，请稍后再试。",
                            status_code=429,
                            retry_after=retry_after,
                            is_retriable=False,
                        )
                    if status_code in (400, 422):
                        err_raw = read_bounded_response_bytes(
                            resp,
                            max_bytes=MAX_ERROR_BODY_BYTES,
                            deadline=deadline,
                            timeout_message="模型错误响应读取超时。",
                            truncate_on_limit=True,
                        )
                        err_text = err_raw.decode("utf-8", errors="replace").lower()
                        if "store" in err_text:
                            raise LLMProviderError(
                                category="privacy_unsupported",
                                message="上游拒绝 store=False 隐私参数，已停止外发。",
                                status_code=status_code,
                            )
                        if any(k in err_text for k in ("context", "token", "length", "too long")):
                            raise LLMProviderError(
                                category="context_limit",
                                message="超过模型上下文上限。",
                                status_code=status_code,
                                is_retriable=True,
                            )
                        if any(k in err_text for k in ("model_not_found", "does not exist", "unknown model")):
                            raise LLMProviderError(
                                category="model_not_found",
                                message="上游提示模型不存在或当前渠道无权访问该模型。",
                                status_code=status_code,
                            )
                        if any(
                            k in err_text
                            for k in ("response_format", "json_schema", "structured", "unsupported", "not supported")
                        ):
                            raise LLMProviderError(
                                category="protocol_mismatch",
                                message="上游不支持当前接口模式或 JSON Schema，建议切换为 chat_completions 或 chat_json_object。",
                                status_code=status_code,
                            )
                        raise LLMProviderError(
                            category="invalid_output",
                            message="上游参数校验未通过。",
                            status_code=status_code,
                        )
                    if status_code >= 400:
                        raise LLMProviderError(
                            category="unavailable",
                            message=f"上游 HTTP {status_code} 不可用。",
                            status_code=status_code,
                        )

                    raw_bytes = read_bounded_response_bytes(
                        resp,
                        max_bytes=MAX_GENERATE_RESPONSE_BYTES,
                        deadline=deadline,
                        timeout_message="模型响应读取超过总截止时间。",
                        oversize_message="模型响应体超过 2 MiB 上限，已安全中止读取。",
                    )
        except httpx.TimeoutException as exc:
            raise LLMProviderError(category="timeout", message="模型请求超时。", is_retriable=False) from exc
        except LLMProviderError:
            raise
        except Exception as exc:
            raise LLMProviderError(category="unavailable", message="模型网络请求失败。") from exc

        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            raise LLMProviderError(category="invalid_output", message="模型响应不是合法 JSON。") from exc
        if not isinstance(payload, dict):
            raise LLMProviderError(category="invalid_output", message="模型响应根节点不是 JSON 对象。")

        raw_text = ""
        if self.mode == "responses":
            raw_text = payload.get("output_text") or ""
            if not raw_text and isinstance(payload.get("output"), list):
                chunks: list[str] = []
                for item in payload["output"]:
                    if not isinstance(item, dict):
                        continue
                    for content in item.get("content", []):
                        if isinstance(content, dict) and content.get("type") in {"output_text", "text"} and content.get("text"):
                            chunks.append(str(content["text"]))
                raw_text = "".join(chunks)
        else:
            choices = payload.get("choices") or []
            if choices and isinstance(choices[0], dict):
                raw_text = _extract_chat_message_text((choices[0].get("message") or {}).get("content"))

        parsed = _parse_json_object(str(raw_text))
        return LLMResult(raw_text=str(raw_text), parsed_json=parsed, usage=_extract_usage_dict(payload))
