"""
上游模型列表动态拉取 (`fetch_upstream_models`) 与单模型真实连通性探针 (`probe_channel_model`)。

安全原则：
1. 仅接收已保存入库的 AIChannel 对象，绝不接受外部随意传入未保存 URL+Key 作为 SSRF 跳板；
2. 发包前强制经 `validate_outbound_url` 校验且关闭 HTTP 自动重定向 (`follow_redirects=False`)；
3. 模型列表拉取采用流式读取并设 2 MiB 硬上限，防止恶意超大响应拖垮 WSGI 进程；
4. 连通性测试按渠道实际 `protocol_mode` 发起真实 `max_output_tokens=16`、`store=False` 最小请求，
   绝不以 `/models` 200 代替模型可用性结论。
"""

from dataclasses import dataclass, field
import json
import time
from typing import Any, Callable, Sequence

from django.utils import timezone

from .contracts import LLMRequest
from .errors import LLMProviderError
from .httpx_provider import HttpxProvider
from .network_guard import (
    build_safe_httpx_client,
    is_mock_transport,
    read_bounded_response_bytes,
    validate_outbound_url,
)
from .openai_provider import OpenAISDKProvider

MAX_MODELS_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_DISCOVERED_MODELS = 1000
MAX_MODEL_NAME_CHARS = 160


@dataclass(frozen=True)
class ModelFetchResult:
    models: list[str]
    total_raw: int
    truncated: bool
    message: str
    unsupported_endpoint: bool = False
    status_code: int | None = None


@dataclass(frozen=True)
class ModelProbeResult:
    ok: bool
    model: str
    protocol_mode: str
    latency_ms: int
    status: str  # "ok" | "error"
    category: str = ""
    message: str = ""
    usage: dict[str, Any] = field(default_factory=dict)


def _sanitize_model_id(raw_id: Any) -> str:
    if not isinstance(raw_id, str):
        return ""
    cleaned = "".join(ch for ch in raw_id if ord(ch) >= 32 and ord(ch) != 127).strip()
    if not cleaned or len(cleaned) > MAX_MODEL_NAME_CHARS:
        return ""
    return cleaned


def _parse_models_payload(payload: Any) -> list[str]:
    """兼容 OpenAI 标准 `{"data": [{"id": ...}]}` 及常见兼容结构 `{"models": [...]}`。"""
    raw_items: list[Any] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            raw_items = payload["data"]
        elif isinstance(payload.get("models"), list):
            raw_items = payload["models"]
    elif isinstance(payload, list):
        raw_items = payload

    cleaned_set: set[str] = set()
    for item in raw_items:
        candidate = ""
        if isinstance(item, str):
            candidate = item
        elif isinstance(item, dict):
            candidate = item.get("id") or item.get("name") or item.get("model") or ""
        safe_id = _sanitize_model_id(candidate)
        if safe_id:
            cleaned_set.add(safe_id)
    return sorted(cleaned_set, key=lambda s: (s.casefold(), s))


def fetch_upstream_models(
    channel,
    *,
    transport: Any = None,
    resolver: Callable[[str, int], Any] | None = None,
    allow_private_endpoints: bool | None = None,
    allowed_private_cidrs: Sequence[str] | str | None = None,
    save: bool = True,
) -> ModelFetchResult:
    """从已保存 AIChannel 的 `{effective_api_base}/models` 安全拉取并清洗可用模型列表。"""
    if channel is None or not getattr(channel, "pk", None):
        raise LLMProviderError(
            category="unavailable",
            message="请先保存渠道配置后再从上游拉取模型列表。",
        )
    api_key = channel.get_api_key()
    if not api_key:
        raise LLMProviderError(
            category="auth_failed",
            message="该渠道尚未保存 API 密钥，无法请求上游模型列表。",
        )

    try:
        import httpx  # 惰性导入
    except ImportError as exc:
        raise LLMProviderError(category="unavailable", message="当前环境未安装 httpx。") from exc

    try:
        effective_base = channel.effective_api_base()
    except ValueError as exc:
        raise LLMProviderError(category="ssrf_blocked", message=str(exc)) from exc

    endpoint = f"{effective_base}/models"
    if transport is not None and not is_mock_transport(transport):
        raise LLMProviderError(
            category="ssrf_blocked",
            message="仅离线测试允许注入 httpx.MockTransport，已拒绝不安全的自定义传输层。",
        )
    validate_outbound_url(
        endpoint,
        allow_private_endpoints=allow_private_endpoints,
        allowed_private_cidrs=allowed_private_cidrs,
        resolver=resolver,
        skip_dns_for_mock=(is_mock_transport(transport) and resolver is None),
    )

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
    }
    timeout = httpx.Timeout(10.0, connect=5.0)
    deadline = time.monotonic() + 10.0

    try:
        with build_safe_httpx_client(
            timeout=timeout,
            transport=transport,
            resolver=resolver,
            allow_private_endpoints=allow_private_endpoints,
            allowed_private_cidrs=allowed_private_cidrs,
        ) as client:
            with client.stream("GET", endpoint, headers=headers) as resp:
                status_code = resp.status_code
                if 300 <= status_code < 400:
                    raise LLMProviderError(
                        category="ssrf_blocked",
                        message="上游模型列表接口返回 3xx 重定向，为防凭据泄漏已拒绝跟随。",
                        status_code=status_code,
                    )
                if status_code in (401, 403):
                    raise LLMProviderError(
                        category="auth_failed",
                        message="上游鉴权失败（HTTP 401/403），请核对渠道 API 密钥。",
                        status_code=status_code,
                    )
                if status_code in (404, 405, 501):
                    return ModelFetchResult(
                        models=[],
                        total_raw=0,
                        truncated=False,
                        message="该上游未开放模型列表接口，请手动输入模型名。",
                        unsupported_endpoint=True,
                        status_code=status_code,
                    )
                if status_code == 429:
                    raise LLMProviderError(
                        category="rate_limit",
                        message="上游模型列表接口触发限流，请稍后再试。",
                        status_code=429,
                    )
                if status_code >= 400:
                    raise LLMProviderError(
                        category="unavailable",
                        message=f"上游模型列表接口返回 HTTP {status_code}。",
                        status_code=status_code,
                    )

                # 流式有界读取并校验总截止时间，严格拦截超过 2 MiB 或压缩炸弹响应
                raw_bytes = read_bounded_response_bytes(
                    resp,
                    max_bytes=MAX_MODELS_RESPONSE_BYTES,
                    deadline=deadline,
                    timeout_message="拉取上游模型列表超过总截止时间（10 秒）。",
                    oversize_message="上游模型列表响应体超过 2 MiB 上限，已安全中止读取。",
                )
    except httpx.TimeoutException as exc:
        raise LLMProviderError(category="timeout", message="拉取上游模型列表超时（10 秒）。") from exc
    except LLMProviderError:
        raise
    except Exception as exc:
        raise LLMProviderError(category="unavailable", message="请求上游模型列表失败，请检查域名与网络。") from exc

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise LLMProviderError(category="invalid_output", message="上游模型列表返回内容不是合法 UTF-8 JSON。") from exc

    all_models = _parse_models_payload(payload)
    truncated = len(all_models) > MAX_DISCOVERED_MODELS
    final_models = all_models[:MAX_DISCOVERED_MODELS]

    if save:
        channel.discovered_models = final_models
        channel.models_synced_at = timezone.now()
        channel.save(update_fields=["discovered_models", "models_synced_at", "updated_at"])

    msg = f"已从上游拉取 {len(final_models)} 个模型。"
    if truncated:
        msg += f"（上游共 {len(all_models)} 个，已按上限截断至 {MAX_DISCOVERED_MODELS} 个）"
    return ModelFetchResult(
        models=final_models,
        total_raw=len(all_models),
        truncated=truncated,
        message=msg,
        unsupported_endpoint=False,
        status_code=200,
    )


_PROBE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "ok": {"type": "boolean"},
    },
    "required": ["ok"],
}


def _friendly_probe_error_message(err: LLMProviderError) -> str:
    mapping = {
        "auth_failed": "鉴权失败（401/403），请检查渠道 API 密钥是否正确。",
        "model_not_found": "模型不存在或路径不匹配（404），请确认模型名与路径前缀。",
        "protocol_mismatch": "协议模式不兼容，建议将接口模式切换为 chat_completions 或 chat_json_object 后重试。",
        "privacy_unsupported": "上游不支持 store=False 隐私保护参数，按站点安全策略已拒绝使用。",
        "ssrf_blocked": err.message,
        "rate_limit": "上游触发限流（429），请稍后再测。",
        "timeout": "单模型连通性测试超时，请检查上游响应速度或适当增大超时秒数。",
    }
    return (mapping.get(err.category) or err.message or "连通性测试失败。")[:300]


def probe_channel_model(
    channel,
    model_name: str,
    *,
    transport: Any = None,
    resolver: Callable[[str, int], Any] | None = None,
    allow_private_endpoints: bool | None = None,
    allowed_private_cidrs: Sequence[str] | str | None = None,
    save: bool = True,
) -> ModelProbeResult:
    """
    按渠道实际协议模式向指定模型发起真实最小调用（max_output_tokens=16, store=False），
    实测耗时并返回脱敏诊断结果，同时回写渠道最近测试状态。
    """
    if channel is None or not getattr(channel, "pk", None):
        raise LLMProviderError(category="unavailable", message="请先保存渠道后再执行模型连通性测试。")

    clean_model = _sanitize_model_id(model_name)
    if not clean_model:
        raise LLMProviderError(category="invalid_output", message="请先指定或选择一个有效的模型名称再测试。")

    started = time.monotonic()
    probe_req = LLMRequest(
        digest_text="连通性探测：请仅返回 JSON {\"ok\": true}",
        instructions="你是接口连通性探针。严格返回 JSON 对象 {\"ok\": true}。",
        json_schema=_PROBE_SCHEMA,
        max_output_tokens=16,
        timeout_seconds=float(min(max(int(getattr(channel, "timeout_seconds", 15)), 3), 15)),
        model=clean_model,
        channel_name=str(getattr(channel, "name", "")),
        schema_name="content_ai_probe",
    )

    try:
        api_key = channel.get_api_key()
        if not api_key:
            raise LLMProviderError(category="auth_failed", message="渠道尚未保存 API 密钥。")
        try:
            effective_base = channel.effective_api_base()
        except ValueError as exc:
            raise LLMProviderError(category="ssrf_blocked", message=str(exc)) from exc

        if transport is not None or channel.driver == "httpx":
            provider: Any = HttpxProvider(
                api_key=api_key,
                base_url=effective_base,
                model=clean_model,
                mode=channel.protocol_mode,
                transport=transport,
                allow_store_false=bool(channel.allow_store_false),
                resolver=resolver,
                allow_private_endpoints=allow_private_endpoints,
                allowed_private_cidrs=allowed_private_cidrs,
            )
        else:
            provider = OpenAISDKProvider(
                api_key=api_key,
                base_url=effective_base,
                model=clean_model,
                mode=channel.protocol_mode,
                allow_store_false=bool(channel.allow_store_false),
                resolver=resolver,
                allow_private_endpoints=allow_private_endpoints,
                allowed_private_cidrs=allowed_private_cidrs,
            )

        res = provider.generate(probe_req)
        latency_ms = max(1, int((time.monotonic() - started) * 1000))
        ok_msg = f"模型 {clean_model}（{channel.protocol_mode}）连通正常，耗时 {latency_ms} ms。"
        if save:
            channel.last_tested_at = timezone.now()
            channel.last_test_status = "ok"
            channel.last_test_message = ok_msg[:300]
            channel.save(update_fields=["last_tested_at", "last_test_status", "last_test_message", "updated_at"])
        return ModelProbeResult(
            ok=True,
            model=clean_model,
            protocol_mode=channel.protocol_mode,
            latency_ms=latency_ms,
            status="ok",
            category="",
            message=ok_msg,
            usage=dict(res.usage or {}),
        )
    except LLMProviderError as err:
        latency_ms = max(1, int((time.monotonic() - started) * 1000))
        diag = _friendly_probe_error_message(err)
        if save:
            channel.last_tested_at = timezone.now()
            channel.last_test_status = "error"
            channel.last_test_message = diag[:300]
            channel.save(update_fields=["last_tested_at", "last_test_status", "last_test_message", "updated_at"])
        return ModelProbeResult(
            ok=False,
            model=clean_model,
            protocol_mode=channel.protocol_mode,
            latency_ms=latency_ms,
            status="error",
            category=err.category,
            message=diag,
        )
