"""Django/Redis 匿名整页微缓存中间件（Phase 3A）。

设计原则：
1. 只缓存严格无状态、无 Cookie、无 CSRF token 的匿名公开 200 text/html 响应；
2. 缓存键绑定 host、site_id、path、public_access_token、content_epoch、归一化 query_hash 与 renderer_version；
   绝不将原始搜索词写入缓存键或日志；
3. 通过 Redis SET NX PX 原子锁实现 single-flight 防雪崩，并在 finally 中安全校验令牌释放；
4. 所有 Redis 异常一律 fail-open（记 warning 并返回 X-Page-Cache: BYPASS），绝不影响正常浏览或放行受限内容。
"""

from __future__ import annotations

import hashlib
import logging
import random
import time
from threading import Lock
from urllib.parse import quote, urlencode
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse

logger = logging.getLogger(__name__)

_RENDERER_VERSION = "p3a-v1"
_PAGE_CACHE_NONCE_KEY = "myblog:html:v1:nonce"
_PAGE_CACHE_LOCK = Lock()
_PAGE_CACHE_LOCAL_GEN = 1
_PAGE_CACHE_CONTEXT_TTL_S = 10.0
# raw_host -> (local_gen, fetched_at_monotonic, site_id, access_token, content_epoch)
_PAGE_CACHE_CONTEXT: dict[str, tuple[int, float, int, str, int]] = {}
_LOCK_LEASE_MS = 5000
_LOCK_RETRY_COUNT = 3
_LOCK_RETRY_SLEEP_S = 0.04

_BYPASS_PATH_PREFIXES = (
    "/admin/",
    "/django-admin/",
    "/api/",
    "/account/",
    "/accounts/",
    "/media-gateway/",
    "/avatar-gateway/",
    "/code-runner/",
    "/documents/",
    "/reading/",
    "/comments/",
    "/_util/",
)
_BYPASS_COOKIE_NAMES = (
    "sessionid",
    "csrftoken",
    "messages",
    "wagtail_session",
    "myblog_captcha_bid",
)
_SENSITIVE_QUERY_KEYS = frozenset({
    "next",
    "token",
    "preview",
    "revision",
    "rev",
    "captcha",
    "edit",
    "draft",
    "auth",
})
_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""


def _get_raw_redis_client():
    backend = getattr(cache, "_cache", None)
    if backend is not None and hasattr(backend, "get_client"):
        return backend.get_client(write=True)
    return None


def _acquire_lock(lock_key: str, token: str) -> bool:
    raw = _get_raw_redis_client()
    if raw is not None:
        return bool(raw.set(lock_key, token, nx=True, px=_LOCK_LEASE_MS))
    return bool(cache.add(lock_key, token, timeout=max(1, _LOCK_LEASE_MS // 1000)))


def _release_lock(lock_key: str, token: str) -> None:
    try:
        raw = _get_raw_redis_client()
        if raw is not None:
            raw.eval(_RELEASE_LOCK_LUA, 1, lock_key, token)
            return
        if cache.get(lock_key) == token:
            cache.delete(lock_key)
    except Exception:
        logger.warning("Failed to release page cache lock", exc_info=True)


def _is_request_cacheable(request) -> bool:
    if not getattr(settings, "MYBLOG_ANON_PAGE_CACHE_ENABLED", False):
        return False
    if request.method not in ("GET", "HEAD"):
        return False
    path = request.path or "/"
    if path.startswith(_BYPASS_PATH_PREFIXES) or "/preview" in path or "/revision" in path:
        return False
    # 请求头检查：AJAX/局部刷新/Authorization 一律绕过
    if request.headers.get("Authorization") or request.headers.get("X-Requested-With") or request.headers.get("X-Listing-Response"):
        return False
    # Cookie 检查：任何会话/CSRF/身份 Cookie 一律绕过
    cookies = request.COOKIES or {}
    for name in _BYPASS_COOKIE_NAMES:
        if name in cookies:
            return False
    if getattr(request, "user", None) is not None and getattr(request.user, "is_authenticated", False):
        return False
    # 查询参数检查：敏感或局部格式参数一律绕过
    if request.GET:
        if request.GET.get("format") == "partial":
            return False
        lower_keys = {k.strip().lower() for k in request.GET.keys()}
        if lower_keys & _SENSITIVE_QUERY_KEYS:
            return False
    return True


def _render_response_if_needed(response):
    """TemplateResponse 必须先渲染，才能执行 CSRF/Content-Type 纵深检查。"""
    render = getattr(response, "render", None)
    if callable(render) and not getattr(response, "is_rendered", True):
        response = render()
    return response


def _normalized_query_hash(request) -> str:
    if not request.GET:
        return "empty"
    pairs = sorted((k, v) for k in request.GET.keys() for v in request.GET.getlist(k))
    canonical = urlencode(pairs, doseq=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def _rotate_page_cache_redis_nonce() -> None:
    try:
        cache.set(_PAGE_CACHE_NONCE_KEY, uuid4().hex, timeout=None)
    except Exception:
        logger.warning("Failed to rotate anonymous page cache Redis nonce", exc_info=True)


def bump_page_cache_nonce() -> None:
    """递增匿名整页缓存代次：同进程立即可见，跨进程于 transaction.on_commit 轮换 Redis nonce。"""
    global _PAGE_CACHE_LOCAL_GEN
    with _PAGE_CACHE_LOCK:
        _PAGE_CACHE_LOCAL_GEN += 1
        _PAGE_CACHE_CONTEXT.clear()
    transaction.on_commit(_rotate_page_cache_redis_nonce)


def _get_page_cache_nonce() -> str | None:
    nonce = cache.get(_PAGE_CACHE_NONCE_KEY)
    if nonce:
        return str(nonce)
    candidate = uuid4().hex
    if cache.add(_PAGE_CACHE_NONCE_KEY, candidate, timeout=None):
        return candidate
    existing = cache.get(_PAGE_CACHE_NONCE_KEY)
    return str(existing) if existing else None


def _build_cache_key(request) -> str | None:
    from content_lifecycle.public_access import (
        get_public_access_cache_token,
        resolve_public_site_for_request,
    )
    from discovery.models import ContentDiscoveryEpoch

    redis_nonce = _get_page_cache_nonce()
    if not redis_nonce:
        return None
    raw_host = (request.get_host() or "").strip().lower()
    now_mono = time.monotonic()
    with _PAGE_CACHE_LOCK:
        local_gen = _PAGE_CACHE_LOCAL_GEN
        cached_ctx = _PAGE_CACHE_CONTEXT.get(raw_host)
        if (
            cached_ctx is not None
            and cached_ctx[0] == local_gen
            and (now_mono - cached_ctx[1]) < _PAGE_CACHE_CONTEXT_TTL_S
        ):
            site_id, access_token, content_epoch = cached_ctx[2], cached_ctx[3], cached_ctx[4]
        else:
            site_id = None
    if site_id is None:
        site = resolve_public_site_for_request(request)
        if site is None:
            return None
        access_token = get_public_access_cache_token(request=request)
        if not access_token:
            return None
        content_epoch = ContentDiscoveryEpoch.get_current_epoch_readonly()
        site_id = int(site.id)
        access_token = str(access_token)
        content_epoch = int(content_epoch)
        fetched_at = time.monotonic()
        with _PAGE_CACHE_LOCK:
            # 仅在代次未变化时写回，避免并发失效后回填陈旧上下文
            if _PAGE_CACHE_LOCAL_GEN == local_gen:
                _PAGE_CACHE_CONTEXT[raw_host] = (local_gen, fetched_at, site_id, access_token, content_epoch)
    host_key = quote(raw_host, safe="")
    # 对路径做定长哈希，避免超长中文百分号编码路径触发 Django CacheKeyWarning (>250 字节)
    path_key = hashlib.sha256((request.path or "/").encode("utf-8")).hexdigest()[:32]
    scheme = (getattr(request, "scheme", "http") or "http").strip().lower()
    query_hash = _normalized_query_hash(request)
    return (
        f"myblog:html:v1:sc{scheme}:h{host_key}:s{site_id}:p{path_key}:"
        f"a{access_token}:e{content_epoch}:n{redis_nonce}:g{local_gen}:"
        f"q{query_hash}:r{_RENDERER_VERSION}"
    )


def _is_response_cacheable(response) -> bool:
    if getattr(response, "status_code", 0) != 200:
        return False
    if getattr(response, "streaming", False):
        return False
    if response.cookies:
        return False
    if response.has_header("Set-Cookie"):
        return False
    ctype = str(response.get("Content-Type", "")).lower()
    if "text/html" not in ctype:
        return False
    cache_control = str(response.get("Cache-Control", "")).lower()
    if any(tok in cache_control for tok in ("private", "no-store", "no-cache")):
        return False
    vary = str(response.get("Vary", "")).lower()
    if any(tok in vary for tok in ("cookie", "authorization", "origin")):
        return False
    body = getattr(response, "content", b"") or b""
    # 纵深防御：绝不缓存任何携带 CSRF token 的 HTML 正文
    if b"csrfmiddlewaretoken" in body:
        return False
    return True


def _mark_bypass(response):
    response["X-Page-Cache"] = "BYPASS"
    response["X-Accel-Expires"] = "0"
    return response


def _response_from_cached(payload: dict, *, method: str) -> HttpResponse:
    body = b"" if method == "HEAD" else payload["body"]
    resp = HttpResponse(body, status=200, content_type=payload["content_type"])
    for header_name, header_val in payload.get("headers", ()):
        resp[header_name] = header_val
    resp["X-Page-Cache"] = "HIT"
    resp["X-Anon-Cacheable"] = "1"
    expires_at = payload.get("expires_at")
    if isinstance(expires_at, (int, float)):
        remaining = max(0, int(expires_at - time.time()))
        resp["X-Accel-Expires"] = str(remaining)
    return resp


class AnonymousPageCacheMiddleware:
    """严格受控的匿名 HTML 整页微缓存中间件（命中时 SQL=0、Mongo=0）。"""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not _is_request_cacheable(request):
            response = self.get_response(request)
            return _mark_bypass(response)

        try:
            cache_key = _build_cache_key(request)
        except Exception:
            logger.warning("Failed to build anonymous page cache key; bypassing", exc_info=True)
            return _mark_bypass(self.get_response(request))
        if not cache_key:
            return _mark_bypass(self.get_response(request))

        try:
            cached = cache.get(cache_key)
        except Exception:
            logger.warning("Redis read failed in AnonymousPageCacheMiddleware; bypassing", exc_info=True)
            return _mark_bypass(self.get_response(request))
        if cached is not None:
            return _response_from_cached(cached, method=request.method)

        lock_key = f"lock:{cache_key}"
        lock_token = uuid4().hex
        has_lock = False
        try:
            has_lock = _acquire_lock(lock_key, lock_token)
            if not has_lock:
                for _ in range(_LOCK_RETRY_COUNT):
                    time.sleep(_LOCK_RETRY_SLEEP_S)
                    cached = cache.get(cache_key)
                    if cached is not None:
                        return _response_from_cached(cached, method=request.method)
        except Exception:
            logger.warning("Single-flight lock unavailable in AnonymousPageCacheMiddleware", exc_info=True)
            has_lock = False

        try:
            response = self.get_response(request)
            response = _render_response_if_needed(response)
            if not _is_response_cacheable(response):
                return _mark_bypass(response)

            # HEAD 响应不写入空正文，避免污染后续 GET
            if request.method == "GET":
                base_ttl = max(5, int(getattr(settings, "MYBLOG_ANON_PAGE_CACHE_TTL", 60) or 60))
                jitter = random.uniform(0.9, 1.1)
                ttl = max(5, int(round(base_ttl * jitter)))
                keep_headers = []
                for hdr in ("Content-Language", "X-Frame-Options", "X-Content-Type-Options", "Referrer-Policy"):
                    if response.has_header(hdr):
                        keep_headers.append((hdr, response[hdr]))
                payload = {
                    "body": response.content,
                    "content_type": response.get("Content-Type", "text/html; charset=utf-8"),
                    "headers": keep_headers,
                    "expires_at": time.time() + ttl,
                }
                try:
                    cache.set(cache_key, payload, timeout=ttl)
                except Exception:
                    logger.warning("Redis write failed in AnonymousPageCacheMiddleware", exc_info=True)
                    return _mark_bypass(response)
                response["X-Page-Cache"] = "MISS"
                response["X-Anon-Cacheable"] = "1"
                response["X-Accel-Expires"] = str(ttl)
                return response
            return _mark_bypass(response)
        finally:
            if has_lock:
                _release_lock(lock_key, lock_token)
