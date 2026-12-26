"""受控 Nginx proxy_cache 失效通知通道（Option A：严格一致）。

仅在 PostgreSQL 事务提交后（transaction.on_commit）向内网 purge 端点发出
短超时请求；未配置 MYBLOG_NGINX_PURGE_URL 时安全 no-op，失败仅记录告警日志，
绝不阻塞或回滚业务事务。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from urllib import request
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 1.5


def _send_purge_request(url: str, token: str, *, reason: str, paths: tuple[str, ...]) -> bool:
    payload = json.dumps({"reason": reason, "paths": list(paths)}, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if token:
        headers["X-Purge-Token"] = token
    req = request.Request(url, data=payload, headers=headers, method="POST")
    timeout = float(getattr(settings, "MYBLOG_NGINX_PURGE_TIMEOUT", _DEFAULT_TIMEOUT_SECONDS) or _DEFAULT_TIMEOUT_SECONDS)
    timeout = max(0.2, min(timeout, _DEFAULT_TIMEOUT_SECONDS))
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 0) < 300
    except Exception as exc:
        parsed = urlsplit(url)
        safe_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        logger.warning("Nginx cache purge failed (reason=%s, url=%s): %s", reason, safe_url, exc)
        return False


def schedule_nginx_cache_purge(*, reason: str = "content_mutation", paths: Iterable[str] | None = None) -> bool:
    """在事务提交后触发受控 Nginx 缓存清理；未配置时返回 False。"""
    purge_url = str(getattr(settings, "MYBLOG_NGINX_PURGE_URL", "") or "").strip()
    purge_token = str(getattr(settings, "MYBLOG_NGINX_PURGE_TOKEN", "") or "").strip()
    if not purge_url or not purge_token:
        return False
    if isinstance(paths, str):
        paths = (paths,)
    normalized_paths = tuple(str(p) for p in (paths or ()) if str(p).startswith("/"))

    def _dispatch() -> None:
        _send_purge_request(purge_url, purge_token, reason=reason, paths=normalized_paths)

    transaction.on_commit(_dispatch)
    return True
