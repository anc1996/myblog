"""
SSRF（服务端请求伪造）全链路防护与自定义 API 域名标准化器。

防护规则：
1. URL 标准化：剥离 base_url 尾部斜杠及与 api_path_prefix 重复的尾部路径（尤其是误填的 `/v1`），
   彻底杜绝拼出 `/v1/v1/models`；拒绝含 userinfo (`user:pass@host`)、query 或 fragment 的基础地址；
2. 协议收紧：默认仅允许 `https://`；仅当服务端显式开启 `CONTENT_AI_ALLOW_PRIVATE_ENDPOINTS=1`
   且解析后的全部目标 IP 均落在 `CONTENT_AI_ALLOWED_PRIVATE_CIDRS` 内时，才允许访问私有局域网或 `http://`；
3. 永久禁区：无论是否开启私网开关，一律永久封禁链路本地与云元数据地址
   (`169.254.0.0/16`、`fe80::/10`)、`0.0.0.0/8`、`::/128`、组播地址及非 http/https 协议；
   同时解包 IPv4-mapped IPv6 (`::ffff:...`) 防止编码绕过；
4. 防 DNS Rebinding：对 DNS 返回的全部 IP 地址逐一校验，只要任意一个 IP 违规即整次拦截。
"""

from contextvars import ContextVar
import ipaddress
import os
import socket
import time
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit, urlunsplit
import zlib

from django.conf import settings

try:
    import httpcore as _httpcore
    _HTTPCORE_SYNC_BACKEND_BASE: type = _httpcore.SyncBackend
except ImportError:  # pragma: no cover - 仅当环境未安装 httpcore 时回退
    _httpcore = None
    _HTTPCORE_SYNC_BACKEND_BASE = object

from .errors import LLMProviderError

_CURRENT_REQUEST_SCHEME: ContextVar[str | None] = ContextVar("content_ai_current_request_scheme", default=None)
DEFAULT_STREAM_CHUNK_SIZE = 16384

DEFAULT_ALLOWED_PRIVATE_CIDRS: tuple[str, ...] = (
    "127.0.0.0/8",
    "::1/128",
    "192.168.0.0/16",
    "10.0.0.0/8",
    "172.16.0.0/12",
)

_PERMANENTLY_BLOCKED_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),  # IPv4 链路本地 / 云主机元数据 (169.254.169.254)
    ipaddress.ip_network("0.0.0.0/8"),       # 本机未指定网段
    ipaddress.ip_network("fe80::/10"),       # IPv6 链路本地
    ipaddress.ip_network("::/128"),          # IPv6 未指定
)


def _parse_bool_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _resolve_allow_private_endpoints(override: bool | None) -> bool:
    if override is not None:
        return bool(override)
    if settings.configured and hasattr(settings, "CONTENT_AI_ALLOW_PRIVATE_ENDPOINTS"):
        return _parse_bool_flag(getattr(settings, "CONTENT_AI_ALLOW_PRIVATE_ENDPOINTS"))
    return _parse_bool_flag(os.environ.get("CONTENT_AI_ALLOW_PRIVATE_ENDPOINTS", ""))


def _resolve_allowed_private_networks(
    override: Sequence[str] | str | None,
) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw: Any = override
    if raw is None:
        if settings.configured and hasattr(settings, "CONTENT_AI_ALLOWED_PRIVATE_CIDRS"):
            raw = getattr(settings, "CONTENT_AI_ALLOWED_PRIVATE_CIDRS")
        else:
            raw = os.environ.get("CONTENT_AI_ALLOWED_PRIVATE_CIDRS", "")

    if isinstance(raw, str):
        items = [seg.strip() for seg in raw.split(",") if seg.strip()]
    elif raw:
        items = [str(seg).strip() for seg in raw if str(seg).strip()]
    else:
        items = []

    if not items:
        items = list(DEFAULT_ALLOWED_PRIVATE_CIDRS)

    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for cidr in items:
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            continue
    return networks


def normalize_api_path_prefix(api_path_prefix: str | None) -> str:
    """将 API 路径前缀规范化为空串或形如 `/v1`、`/coding/v1`（无尾部斜杠）。"""
    raw = str(api_path_prefix or "").strip()
    if not raw or raw == "/":
        return ""
    segments = [seg for seg in raw.split("/") if seg]
    if not segments:
        return ""
    return "/" + "/".join(segments)


def normalize_base_url(base_url: str, api_path_prefix: str = "/v1") -> tuple[str, str, str]:
    """
    标准化渠道基础地址与路径前缀，返回 `(clean_base_url, clean_prefix, effective_api_base)`。

    示例：
    - `("https://api.example.com/v1/", "/v1")` -> `("https://api.example.com", "/v1", "https://api.example.com/v1")`
    - `("https://api.example.com/", "/coding/v1")` -> `("https://api.example.com", "/coding/v1", "https://api.example.com/coding/v1")`
    - `("https://api.example.com/coding/v1/", "/coding/v1")` -> `("https://api.example.com", "/coding/v1", "https://api.example.com/coding/v1")`
    """
    raw_url = str(base_url or "").strip()
    if not raw_url:
        raise ValueError("API 基础地址不能为空。")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_url):
        raise ValueError("API 基础地址不能包含控制字符。")

    parts = urlsplit(raw_url)
    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ValueError("API 基础地址必须使用 https://（或受控内网 http://）协议。")
    if parts.username is not None or parts.password is not None:
        raise ValueError("API 基础地址不允许内嵌用户名或密码凭据。")
    if not parts.hostname:
        raise ValueError("API 基础地址缺少有效主机名。")
    if parts.query or parts.fragment:
        raise ValueError("API 基础地址不允许包含查询参数或锚点片段。")

    clean_prefix = normalize_api_path_prefix(api_path_prefix)
    clean_path = (parts.path or "").rstrip("/")

    # 自动剥离手误重复填写在 base_url 尾部的路径前缀（例如 /v1）
    if clean_prefix and clean_path.lower().endswith(clean_prefix.lower()):
        prefix_start = len(clean_path) - len(clean_prefix)
        if prefix_start == 0 or clean_path[prefix_start - 1] == "/":
            clean_path = clean_path[:prefix_start].rstrip("/")

    # 验证端口合法性
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("API 基础地址包含非法端口号。") from exc

    host = parts.hostname
    if ":" in host and not host.startswith("["):
        netloc = f"[{host}]"
    else:
        netloc = host
    if port is not None:
        netloc = f"{netloc}:{port}"

    clean_base = urlunsplit((scheme, netloc, clean_path, "", "")).rstrip("/")
    effective_api_base = f"{clean_base}{clean_prefix}" if clean_prefix else clean_base
    return clean_base, clean_prefix, effective_api_base


def compute_effective_api_base(base_url: str, api_path_prefix: str = "/v1") -> str:
    """便捷推导最终 OpenAI 兼容接口根路径（不含尾部斜杠）。"""
    return normalize_base_url(base_url, api_path_prefix)[2]


def _unwrap_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _is_permanently_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = _unwrap_ip(ip_obj)
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return True
    return any(ip in net for net in _PERMANENTLY_BLOCKED_NETS if ip.version == net.version)


def _is_ip_in_networks(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    networks: Sequence[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> bool:
    ip = _unwrap_ip(ip_obj)
    return any(ip in net for net in networks if ip.version == net.version)


def _extract_resolved_ips(
    host: str,
    port: int,
    resolver: Callable[[str, int], Any] | None,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    # 若主机名本身即为 IP 字面量，直接校验无需 DNS 解析
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass

    try:
        raw_results = resolver(host, port) if resolver is not None else socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
    except Exception as exc:
        raise LLMProviderError(
            category="ssrf_blocked",
            message="无法解析目标上游主机地址，已拒绝出网请求。",
        ) from exc

    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    seen: set[str] = set()
    for item in raw_results or []:
        ip_str = ""
        if isinstance(item, str):
            ip_str = item.strip()
        elif isinstance(item, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            ip_str = str(item)
        elif isinstance(item, (tuple, list)) and len(item) >= 5 and isinstance(item[4], (tuple, list)):
            ip_str = str(item[4][0]).strip()
        if not ip_str:
            continue
        # 剥离可能带有的 IPv6 zone index（如 fe80::1%eth0）
        if "%" in ip_str:
            ip_str = ip_str.split("%", 1)[0]
        try:
            parsed_ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        norm_str = str(_unwrap_ip(parsed_ip))
        if norm_str not in seen:
            seen.add(norm_str)
            ips.append(parsed_ip)

    if not ips:
        raise LLMProviderError(
            category="ssrf_blocked",
            message="目标上游域名未解析出有效 IP 地址，已拒绝出网请求。",
        )
    return ips


def validate_outbound_url(
    url: str,
    *,
    allow_private_endpoints: bool | None = None,
    allowed_private_cidrs: Sequence[str] | str | None = None,
    resolver: Callable[[str, int], Any] | None = None,
    skip_dns_for_mock: bool = False,
) -> list[str]:
    """
    对外发请求的完整目标 URL 执行 SSRF 校验，返回全部放行 IP 列表。

    说明：
    - 真实网络出网时 `skip_dns_for_mock` 始终为 False，必须解析并校验目标域名对应的全部 IP；
    - 仅在使用离线 `httpx.MockTransport` 且未提供自定义 `resolver` 时可传 `skip_dns_for_mock=True`，
      此时依然严格执行协议、userinfo 与 IP 字面量拦截，仅跳过对 `.invalid` 占位域名的真实外网 DNS 查询。
    """
    raw_url = str(url or "").strip()
    if not raw_url or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_url):
        raise LLMProviderError(category="ssrf_blocked", message="目标请求地址非法，已拦截。")

    parts = urlsplit(raw_url)
    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise LLMProviderError(
            category="ssrf_blocked",
            message=f"不允许使用协议 `{scheme or 'unknown'}`，仅支持受控 HTTP/HTTPS 上游。",
        )
    if parts.username is not None or parts.password is not None:
        raise LLMProviderError(
            category="ssrf_blocked",
            message="请求地址不允许包含内嵌认证凭据。",
        )

    host = parts.hostname
    if not host:
        raise LLMProviderError(category="ssrf_blocked", message="请求地址缺少合法主机名。")

    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise LLMProviderError(category="ssrf_blocked", message="请求地址端口号非法。") from exc

    allow_private = _resolve_allow_private_endpoints(allow_private_endpoints)
    if scheme == "http" and not allow_private:
        raise LLMProviderError(
            category="ssrf_blocked",
            message="默认仅允许 https:// 上游接口；若需连接局域网 HTTP 网关请在服务端开启 CONTENT_AI_ALLOW_PRIVATE_ENDPOINTS=1。",
        )

    # 判断 host 是否为 IP 字面量；若是则无论 skip_dns_for_mock 如何都必须校验
    is_ip_literal = False
    try:
        ipaddress.ip_address(host)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if skip_dns_for_mock and not is_ip_literal and resolver is None:
        return []

    allowed_nets = _resolve_allowed_private_networks(allowed_private_cidrs)
    resolved_ips = _extract_resolved_ips(host, port, resolver)

    approved: list[str] = []
    for raw_ip in resolved_ips:
        ip = _unwrap_ip(raw_ip)
        # 1. 永久封禁段（云元数据 169.254.169.254、链路本地、0.0.0.0/8、组播等）
        if _is_permanently_blocked_ip(ip):
            raise LLMProviderError(
                category="ssrf_blocked",
                message="目标地址命中链路本地/云元数据/组播等永久禁区，已拦截。",
            )

        # 2. 非全局公网地址校验
        if not ip.is_global:
            if not allow_private:
                raise LLMProviderError(
                    category="ssrf_blocked",
                    message="禁止访问内网或环回地址；如需对接自建内网服务，请由管理员在服务端显式开启私网白名单。",
                )
            if not _is_ip_in_networks(ip, allowed_nets):
                raise LLMProviderError(
                    category="ssrf_blocked",
                    message="目标内网地址不在服务端允许的 CONTENT_AI_ALLOWED_PRIVATE_CIDRS 白名单范围内。",
                )
        else:
            # 公网地址即使开启了私网开关，也强制使用 https:// 防止明文传输 API 密钥
            if scheme == "http":
                raise LLMProviderError(
                    category="ssrf_blocked",
                    message="公网上游接口必须使用 https:// 加密传输，禁止明文 http://。",
                )

        approved.append(str(ip))

    return approved


def is_mock_transport(transport: Any) -> bool:
    """仅当传输层明确为 httpx.MockTransport 时返回 True，严禁放行其他自定义传输层。"""
    if transport is None:
        return False
    try:
        import httpx
    except ImportError:
        return False
    return isinstance(transport, httpx.MockTransport)


class PinnedSSRFNetworkBackend(_HTTPCORE_SYNC_BACKEND_BASE):
    """
    防 DNS Rebinding 的安全 TCP 网络后端：
    每次真实 TCP 建连瞬间执行 DNS 解析与全量 IP SSRF 校验，并将 socket 连接直接钉死到
    刚通过校验的首个合法 IP，彻底消除“校验时 DNS”与“建连时 DNS”之间的竞态窗口；
    上层 httpcore.HTTPConnection 仍保留原始主机名作为 HTTP Host 头与 TLS SNI/证书校验名。
    """

    def __init__(
        self,
        *,
        resolver: Callable[[str, int], Any] | None = None,
        allow_private_endpoints: bool | None = None,
        allowed_private_cidrs: Sequence[str] | str | None = None,
        scheme: str | None = None,
    ) -> None:
        self.resolver = resolver
        self.allow_private_endpoints = allow_private_endpoints
        self.allowed_private_cidrs = allowed_private_cidrs
        self.scheme = scheme

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ):
        check_scheme = self.scheme or _CURRENT_REQUEST_SCHEME.get() or ("http" if int(port) == 80 else "https")
        host_part = f"[{host}]" if (":" in str(host) and not str(host).startswith("[")) else str(host)
        approved_ips = validate_outbound_url(
            f"{check_scheme}://{host_part}:{int(port)}",
            allow_private_endpoints=self.allow_private_endpoints,
            allowed_private_cidrs=self.allowed_private_cidrs,
            resolver=self.resolver,
            skip_dns_for_mock=False,
        )
        if not approved_ips:
            raise LLMProviderError(
                category="ssrf_blocked",
                message="目标上游域名未解析出可用公网或白名单 IP，已拒绝建立连接。",
            )
        pinned_ip = approved_ips[0]
        return super().connect_tcp(
            host=pinned_ip,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ):
        raise LLMProviderError(
            category="ssrf_blocked",
            message="禁止通过 Unix Domain Socket 发起 AI 出网请求。",
        )


def build_safe_httpx_client(
    *,
    timeout: Any,
    transport: Any = None,
    resolver: Callable[[str, int], Any] | None = None,
    allow_private_endpoints: bool | None = None,
    allowed_private_cidrs: Sequence[str] | str | None = None,
):
    """
    构造统一的防 SSRF / 防 DNS Rebinding / 禁重定向 httpx.Client：
    - 仅当 `isinstance(transport, httpx.MockTransport)` 时放行离线测试模式（仍强制 follow_redirects=False）；
    - 传入任何非 MockTransport（包括真实 HTTPTransport 或自定义 Transport / Client）一律拒绝；
    - 真实网络模式下注入 PinnedSSRFNetworkBackend，钉死建连 IP 并保留原 Host 与 TLS sni_hostname。
    """
    try:
        import httpcore
        import httpx
    except ImportError as exc:
        raise LLMProviderError(
            category="unavailable",
            message="当前环境未安装 httpx/httpcore，已自动切换本地兜底。",
        ) from exc

    if transport is not None:
        if isinstance(transport, httpx.MockTransport):
            return httpx.Client(
                transport=transport,
                follow_redirects=False,
                timeout=timeout,
                trust_env=False,
            )
        raise LLMProviderError(
            category="ssrf_blocked",
            message="仅离线测试允许注入 httpx.MockTransport，已拒绝跳过 SSRF 校验的自定义传输层。",
        )

    class _PinnedSSRFHTTPTransport(httpx.HTTPTransport):
        def __init__(self) -> None:
            super().__init__(verify=True, trust_env=False, http1=True, http2=False, retries=0)
            ssl_context = getattr(self._pool, "_ssl_context", None)
            old_pool = self._pool
            self._ssrf_backend = PinnedSSRFNetworkBackend(
                resolver=resolver,
                allow_private_endpoints=allow_private_endpoints,
                allowed_private_cidrs=allowed_private_cidrs,
            )
            self._pool = httpcore.ConnectionPool(
                ssl_context=ssl_context,
                max_connections=10,
                max_keepalive_connections=0,
                http1=True,
                http2=False,
                retries=0,
                network_backend=self._ssrf_backend,
            )
            try:
                old_pool.close()
            except Exception:
                pass

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            scheme = (request.url.scheme or "").lower()
            if scheme not in {"http", "https"}:
                raise LLMProviderError(
                    category="ssrf_blocked",
                    message=f"不允许使用协议 `{scheme or 'unknown'}`，已拦截出网请求。",
                )
            if request.url.username or request.url.password:
                raise LLMProviderError(
                    category="ssrf_blocked",
                    message="请求地址不允许包含内嵌认证凭据。",
                )
            host = request.url.host or ""
            if scheme == "https" and host and "sni_hostname" not in request.extensions:
                # 显式传递原始主机名作为 TLS SNI 与证书校验目标，配合钉死 IP 建连
                request.extensions = {**request.extensions, "sni_hostname": host}
            token = _CURRENT_REQUEST_SCHEME.set(scheme)
            try:
                return super().handle_request(request)
            finally:
                _CURRENT_REQUEST_SCHEME.reset(token)

    return httpx.Client(
        transport=_PinnedSSRFHTTPTransport(),
        follow_redirects=False,
        timeout=timeout,
        trust_env=False,
    )


def read_bounded_response_bytes(
    resp: Any,
    *,
    max_bytes: int,
    deadline: float,
    timeout_message: str = "上游响应读取超过总截止时间。",
    oversize_message: str = "上游响应体超过大小上限，已安全中止读取。",
    truncate_on_limit: bool = False,
    chunk_size: int = DEFAULT_STREAM_CHUNK_SIZE,
) -> bytes:
    """
    流式有界读取 HTTP 响应体并在每个分块校验总截止时间：
    - 真实网络流优先使用 `iter_raw(chunk_size=16384)`，对 gzip/deflate 使用带 C 层 `max_length` 上限的
      流式解压器防止压缩炸弹；
    - 离线 `MockTransport` 已预载响应自动兼容 `iter_bytes(chunk_size=16384)`；
    - 任一时刻超过字节上限或 `time.monotonic() > deadline` 立即关闭连接并抛出 `LLMProviderError`。
    """
    status_code = getattr(resp, "status_code", None)

    def _abort_timeout() -> None:
        try:
            resp.close()
        except Exception:
            pass
        raise LLMProviderError(
            category="timeout",
            message=timeout_message,
            status_code=status_code,
            is_retriable=False,
        )

    def _abort_oversize() -> None:
        try:
            resp.close()
        except Exception:
            pass
        raise LLMProviderError(
            category="payload_too_large",
            message=oversize_message,
            status_code=status_code,
        )

    if time.monotonic() > deadline:
        _abort_timeout()

    if not truncate_on_limit:
        raw_cl = resp.headers.get("Content-Length") if hasattr(resp, "headers") else None
        if raw_cl:
            try:
                if int(str(raw_cl).strip()) > max_bytes:
                    _abort_oversize()
            except ValueError:
                pass

    buf = bytearray()

    # MockTransport 或已完整预载到 _content 的响应（调用 iter_raw 会触发 StreamConsumed）
    if hasattr(resp, "_content"):
        for chunk in resp.iter_bytes(chunk_size=chunk_size):
            if time.monotonic() > deadline:
                _abort_timeout()
            if not chunk:
                continue
            if len(buf) + len(chunk) > max_bytes:
                if truncate_on_limit:
                    buf.extend(chunk[: max(0, max_bytes - len(buf))])
                    break
                _abort_oversize()
            buf.extend(chunk)
        return bytes(buf)

    encoding = (resp.headers.get("Content-Encoding") or "").strip().lower() if hasattr(resp, "headers") else ""

    if encoding in {"", "identity"}:
        for chunk in resp.iter_raw(chunk_size=chunk_size):
            if time.monotonic() > deadline:
                _abort_timeout()
            if not chunk:
                continue
            if len(buf) + len(chunk) > max_bytes:
                if truncate_on_limit:
                    buf.extend(chunk[: max(0, max_bytes - len(buf))])
                    try:
                        resp.close()
                    except Exception:
                        pass
                    break
                _abort_oversize()
            buf.extend(chunk)
        return bytes(buf)

    if encoding in {"gzip", "x-gzip", "deflate"}:
        # 使用 C 层 max_length 严格封顶解压输出，防御 gzip/deflate 压缩炸弹
        wbits = (16 + zlib.MAX_WBITS) if "gzip" in encoding else zlib.MAX_WBITS
        decomp = zlib.decompressobj(wbits)
        raw_deflate_retried = False
        raw_total = 0
        for raw_chunk in resp.iter_raw(chunk_size=chunk_size):
            if time.monotonic() > deadline:
                _abort_timeout()
            if not raw_chunk:
                continue
            raw_total += len(raw_chunk)
            if raw_total > max_bytes and not truncate_on_limit:
                _abort_oversize()
            remaining = max_bytes - len(buf)
            if remaining <= 0:
                if truncate_on_limit:
                    try:
                        resp.close()
                    except Exception:
                        pass
                    break
                _abort_oversize()
            try:
                decoded = decomp.decompress(raw_chunk, remaining + 1)
            except zlib.error as exc:
                if encoding == "deflate" and not raw_deflate_retried and len(buf) == 0:
                    raw_deflate_retried = True
                    decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                    try:
                        decoded = decomp.decompress(raw_chunk, remaining + 1)
                    except zlib.error as inner_exc:
                        try:
                            resp.close()
                        except Exception:
                            pass
                        raise LLMProviderError(
                            category="invalid_output",
                            message="上游压缩响应解压失败。",
                            status_code=status_code,
                        ) from inner_exc
                else:
                    try:
                        resp.close()
                    except Exception:
                        pass
                    raise LLMProviderError(
                        category="invalid_output",
                        message="上游压缩响应解压失败。",
                        status_code=status_code,
                    ) from exc
            if len(buf) + len(decoded) > max_bytes or decomp.unconsumed_tail:
                if truncate_on_limit:
                    buf.extend(decoded[: max(0, max_bytes - len(buf))])
                    try:
                        resp.close()
                    except Exception:
                        pass
                    return bytes(buf)
                _abort_oversize()
            buf.extend(decoded)

        if time.monotonic() > deadline:
            _abort_timeout()
        remaining = max_bytes - len(buf)
        tail = decomp.flush(max(1, remaining + 1))
        if len(buf) + len(tail) > max_bytes:
            if truncate_on_limit:
                buf.extend(tail[: max(0, max_bytes - len(buf))])
                return bytes(buf)
            _abort_oversize()
        buf.extend(tail)
        return bytes(buf)

    # 其他编码（如 br/zstd）：按分块上限与截止时间流式消费
    for chunk in resp.iter_bytes(chunk_size=chunk_size):
        if time.monotonic() > deadline:
            _abort_timeout()
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            if truncate_on_limit:
                buf.extend(chunk[: max(0, max_bytes - len(buf))])
                try:
                    resp.close()
                except Exception:
                    pass
                break
            _abort_oversize()
        buf.extend(chunk)
    return bytes(buf)
