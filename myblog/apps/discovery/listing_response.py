"""Shared request-shape checks for listing endpoints."""

from __future__ import annotations


def is_fragment_request(request) -> bool:
    """Return whether a listing request asks for the partial response format."""
    return bool(
        request.headers.get("X-Listing-Response") == "fragment-v1"
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.GET.get("format") == "partial"
    )
