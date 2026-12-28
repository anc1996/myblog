"""后台编辑器只读内容建议快照接口。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from django.core.exceptions import DisallowedHost, PermissionDenied
from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST
from wagtail.admin.auth import require_admin_access
from wagtail.models import Site

from content_lifecycle.public_access import _match_site_strict_for_request
from discovery.detail_navigation import _get_nested_site_root_paths
from discovery.registry import get_suggestion_capabilities, list_type_adapters
from discovery.related_candidates import get_related_candidates
from discovery.suggestion_contracts import (
    ADMIN_RELATED_LIMIT,
    MAX_SEGMENT_CHARS,
    MAX_SNAPSHOT_SEGMENTS,
    MAX_SUGGESTED_TAGS,
    MAX_TOTAL_SNAPSHOT_CHARS,
    SelectedTagRef,
    SuggestionSourceSnapshot,
    SuggestionTextSegment,
)
from discovery.tag_suggestions import suggest_tags_from_vocabulary

from .registry import get_ai_page_adapter_for_model
from .services import authorize_page_ai_action


MAX_REQUEST_BODY_BYTES = 512 * 1024
MAX_SESSION_NONCE_CHARS = 128
MAX_SELECTED_TAGS = 64
MAX_SELECTED_TAG_VALUE_CHARS = 160
_ALLOWED_INCLUDES = frozenset({"tags", "related"})


def _error(message: str, *, status: int = 400) -> JsonResponse:
    return JsonResponse({"ok": False, "error": message}, status=status)


def _parse_positive_int(raw: Any, *, field_name: str, optional: bool = True) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if optional:
            return None
        raise ValueError(f"缺少有效的 {field_name}。")
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} 必须是正整数。")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        try:
            value = int(raw.strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field_name} 必须是正整数。") from exc
    else:
        raise ValueError(f"{field_name} 必须是正整数。")
    if value <= 0:
        raise ValueError(f"{field_name} 必须是正整数。")
    return value


def _safe_non_negative_int(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return max(0, value)


def _bounded_text(raw: Any, limit: int) -> str:
    return str(raw or "")[:limit]


def _parse_selected_tags(raw: Any) -> tuple[SelectedTagRef, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("snapshot.selected_tags 必须是数组。")

    selected: list[SelectedTagRef] = []
    for item in raw[:MAX_SELECTED_TAGS]:
        if isinstance(item, str):
            selected.append(
                SelectedTagRef(
                    name=_bounded_text(item, MAX_SELECTED_TAG_VALUE_CHARS),
                )
            )
            continue
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get("id", item.get("tag_id"))
        tag_id = None
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            tag_id = raw_id if raw_id > 0 else None
        elif isinstance(raw_id, str) and raw_id.strip():
            try:
                parsed_id = int(raw_id.strip())
                tag_id = parsed_id if parsed_id > 0 else None
            except (TypeError, ValueError):
                tag_id = None
        selected.append(
            SelectedTagRef(
                tag_id=tag_id,
                name=_bounded_text(item.get("name"), MAX_SELECTED_TAG_VALUE_CHARS),
                slug=_bounded_text(item.get("slug"), MAX_SELECTED_TAG_VALUE_CHARS),
            )
        )
    return tuple(selected)


def _parse_snapshot(
    raw: Any,
    *,
    type_key: str,
    page_id: int | None,
    site_id: int | None,
    session_nonce: Any = None,
) -> SuggestionSourceSnapshot:
    if not isinstance(raw, Mapping):
        raise ValueError("snapshot 必须是 JSON 对象。")

    raw_segments = raw.get("text_segments", [])
    if raw_segments is None:
        raw_segments = []
    if not isinstance(raw_segments, list):
        raise ValueError("snapshot.text_segments 必须是数组。")

    segments: list[SuggestionTextSegment] = []
    total_chars = 0
    for item in raw_segments[:MAX_SNAPSHOT_SEGMENTS]:
        if not isinstance(item, Mapping):
            continue
        remaining = MAX_TOTAL_SNAPSHOT_CHARS - total_chars
        if remaining <= 0:
            break
        text = _bounded_text(item.get("text"), min(MAX_SEGMENT_CHARS, remaining))
        total_chars += len(text)
        segments.append(
            SuggestionTextSegment(
                field_name=_bounded_text(item.get("field_name"), MAX_SEGMENT_CHARS),
                block_type=_bounded_text(item.get("block_type"), MAX_SEGMENT_CHARS) or "text",
                text=text,
                char_offset=_safe_non_negative_int(item.get("char_offset", 0)),
            )
        )

    if session_nonce in (None, ""):
        session_nonce = raw.get("session_nonce")

    return SuggestionSourceSnapshot(
        type_key=type_key,
        page_id=page_id,
        title=_bounded_text(raw.get("title"), MAX_SEGMENT_CHARS),
        summary=_bounded_text(raw.get("summary"), MAX_SEGMENT_CHARS),
        text_segments=tuple(segments),
        selected_tags=_parse_selected_tags(raw.get("selected_tags")),
        site_id=site_id,
        session_nonce=_bounded_text(session_nonce, MAX_SESSION_NONCE_CHARS),
    )


def _parse_includes(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ("tags", "related")
    if not isinstance(raw, list):
        raise ValueError("include 必须是数组。")
    includes: list[str] = []
    for item in raw:
        if item not in _ALLOWED_INCLUDES:
            raise ValueError("include 仅支持 tags 和 related。")
        if item not in includes:
            includes.append(item)
    return tuple(includes)


def _discovery_type_key(adapter: Any) -> str:
    model_label = str(getattr(adapter, "model_label", "") or "").strip().casefold()
    for discovery_adapter in list_type_adapters():
        if str(getattr(discovery_adapter, "model_label", "") or "").strip().casefold() != model_label:
            continue
        type_key = str(getattr(discovery_adapter, "type_key", "") or "").strip()
        if type_key and get_suggestion_capabilities(type_key) is not None:
            return type_key
    return str(getattr(adapter, "type_key", "") or "").strip()


def _serialise_date(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


@require_admin_access
@require_POST
@csrf_protect
def content_suggestions_editor_preview(request: HttpRequest) -> JsonResponse:
    """返回当前编辑器文本快照的只读标签建议与相关文章候选。"""
    try:
        # 先显式校验 Host，避免未知 Host 在后续站点解析中被误当成默认站点。
        request.get_host()
    except DisallowedHost as exc:
        return _error("请求 Host 不合法。", status=400)

    declared_length = request.headers.get("Content-Length")
    if declared_length is not None and declared_length.isascii() and declared_length.isdigit():
        if int(declared_length, 10) > MAX_REQUEST_BODY_BYTES:
            return _error("请求体体积超过 512 KiB 安全上限。", status=413)
    if len(request.body or b"") > MAX_REQUEST_BODY_BYTES:
        return _error("请求体体积超过 512 KiB 安全上限。", status=413)
    try:
        payload = json.loads((request.body or b"").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _error("请求体必须是合法 UTF-8 JSON 对象。")
    if not isinstance(payload, dict):
        return _error("请求体 JSON 顶层必须是对象。")

    try:
        page_id = _parse_positive_int(payload.get("page_id"), field_name="page_id")
        parent_id = _parse_positive_int(payload.get("parent_id"), field_name="parent_id")
        explicit_site_id = _parse_positive_int(payload.get("site_id"), field_name="site_id")
    except ValueError as exc:
        return _error(str(exc))

    site = _match_site_strict_for_request(request)
    if site is None:
        return _error("当前请求 Host 未匹配到有效站点。", status=403)
    if explicit_site_id is not None and explicit_site_id != int(site.pk):
        return _error("请求站点与 Host 不一致。", status=403)

    type_key = str(payload.get("type_key") or "").strip()
    app_label = str(payload.get("app_label") or "").strip()
    model_name = str(payload.get("model") or "").strip()
    if not type_key and parent_id is not None and app_label and model_name:
        adapter = get_ai_page_adapter_for_model(f"{app_label}.{model_name}")
        if adapter is not None:
            type_key = adapter.type_key

    try:
        auth_ctx = authorize_page_ai_action(
            request.user,
            site=site,
            page_id=page_id,
            parent_id=parent_id,
            type_key=type_key,
        )
    except PermissionDenied as exc:
        return _error(str(exc), status=403)

    nested_site_roots = _get_nested_site_root_paths(site, request=request)
    for target_page in (auth_ctx.page, auth_ctx.parent_page):
        target_path = str(getattr(target_page, "path", "") or "")
        if target_path and any(target_path.startswith(root) for root in nested_site_roots):
            return _error("目标页面属于嵌套子站，禁止使用当前站点的内容建议。", status=403)

    server_parent_path = auth_ctx.parent_page.path if auth_ctx.parent_page is not None else None
    discovery_type_key = _discovery_type_key(auth_ctx.adapter)
    try:
        includes = _parse_includes(payload.get("include"))
        snapshot = _parse_snapshot(
            payload.get("snapshot"),
            type_key=discovery_type_key,
            page_id=page_id,
            site_id=int(site.pk),
            session_nonce=payload.get("session_nonce"),
        )
    except ValueError as exc:
        return _error(str(exc))

    caps = get_suggestion_capabilities(discovery_type_key)
    tag_result = suggest_tags_from_vocabulary(snapshot, limit=MAX_SUGGESTED_TAGS) if (
        "tags" in includes and caps is not None and caps.tag_suggestions_enabled
    ) else None
    suggested_tag_ids = tuple(item.tag_id for item in tag_result.suggestions) if tag_result else ()
    related_result = get_related_candidates(
        snapshot,
        mode="editor_draft",
        limit=ADMIN_RELATED_LIMIT,
        site=site,
        parent_path=server_parent_path,
        suggested_tag_ids=suggested_tag_ids,
        request=request,
    ) if "related" in includes and caps is not None and caps.auto_related_enabled else None

    warnings: list[str] = []
    for result in (tag_result, related_result):
        if result is None:
            continue
        for warning in result.warnings:
            if warning not in warnings:
                warnings.append(warning)

    tags = [
        {
            "id": item.tag_id,
            "name": item.name,
            "slug": item.slug,
            "score": item.score,
            "evidence": item.evidence,
            "exact_count": item.exact_count,
            "source": item.source,
        }
        for item in (tag_result.suggestions if tag_result else ())
    ]
    related = [
        {
            "page_id": item.page_id,
            "title": item.title,
            "url": item.url,
            "type_key": item.type_key,
            "source": item.source,
            "reason_label": item.reason_label,
            "authored_on": _serialise_date(item.authored_on),
        }
        for item in (related_result.candidates if related_result else ())
    ]
    return JsonResponse(
        {
            "ok": True,
            "snapshot_fingerprint": snapshot.snapshot_fingerprint,
            "session_nonce": snapshot.session_nonce,
            "type_key": auth_ctx.adapter.type_key,
            "capabilities": {
                "tag_suggestions_enabled": bool(caps and caps.tag_suggestions_enabled),
                "auto_related_enabled": bool(caps and caps.auto_related_enabled),
                "manual_related_supported": bool(caps and caps.manual_related_supported),
            },
            "tags": tags,
            "related": related,
            "limits": {"tags": MAX_SUGGESTED_TAGS, "related": ADMIN_RELATED_LIMIT},
            "degraded": bool(
                (tag_result and tag_result.degraded)
                or (related_result and related_result.degraded)
            ),
            "warnings": warnings,
        }
    )
