"""Small HTTP helpers shared by multiple applications."""

from __future__ import annotations

import ipaddress
from typing import Any, Mapping

from django.conf import settings
from django.http import JsonResponse


def no_store_json(
    data: Any,
    status: int = 200,
    *,
    extra_headers: Mapping[str, str] | None = None,
    ensure_ascii: bool = False,
) -> JsonResponse:
    """Build a JSON response without changing the caller's cache policy."""
    response = JsonResponse(
        data,
        status=status,
        json_dumps_params={"ensure_ascii": ensure_ascii},
    )
    response["Cache-Control"] = "no-store"
    for name, value in (extra_headers or {}).items():
        response[name] = value
    return response


def get_client_ip(request) -> str:
    """Resolve an address only when the direct peer is a trusted proxy."""
    trusted_proxies = set(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1", "192.168.20.5"]))
    remote_addr = (request.META.get("REMOTE_ADDR") or "127.0.0.1").strip()
    if remote_addr in trusted_proxies:
        x_forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
        if x_forwarded:
            candidates = [part.strip() for part in x_forwarded.split(",") if part.strip()]
            for candidate in reversed(candidates):
                if candidate in trusted_proxies:
                    continue
                try:
                    return str(ipaddress.ip_address(candidate))
                except ValueError:
                    continue
    return remote_addr


def parse_bool_flag(raw: Any, *, default: bool = False) -> bool:
    """Parse the shared explicit boolean spellings while preserving defaults."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        if raw == 1:
            return True
        if raw == 0:
            return False
        return default
    text = str(raw).strip().lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default
