"""阅读中心 JSON 接口：公开资格批量解析、账号收藏设置和清空。"""

import json
from dataclasses import asdict

from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse, UnreadablePostError

from discovery.public_articles import MAX_PUBLIC_ARTICLE_IDS, resolve_public_articles
from identity import reading_service
from identity.reading_views import private_reading_post

_MAX_JSON_BYTES = 4096


def _json_object(request):
    if request.content_type != "application/json":
        raise ValueError
    # 不依赖 Content-Length 或先读取 request.body；最多读取上限外的一个字节。
    body = request.read(_MAX_JSON_BYTES + 1)
    if len(body) > _MAX_JSON_BYTES:
        raise ValueError
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError
    return data


def _error(code, status):
    return JsonResponse({"status": "error", "code": code}, status=status)


def _login_required():
    return _error("login_required", 401)


@private_reading_post()
def resolve_articles(request):
    try:
        page_ids = _json_object(request).get("page_ids")
    except (ValueError, UnreadablePostError, RecursionError):
        return _error("invalid_request", 400)
    if (
        not isinstance(page_ids, list)
        or len(page_ids) > MAX_PUBLIC_ARTICLE_IDS
        or any(type(page_id) is not int or not 0 < page_id <= 2**31 - 1 for page_id in page_ids)
    ):
        return _error("invalid_page_ids", 400)
    articles = resolve_public_articles(request=request, page_ids=page_ids)
    return JsonResponse({
        "status": "ok",
        "items": [asdict(articles[page_id]) for page_id in dict.fromkeys(page_ids) if page_id in articles],
    })


@private_reading_post(on_anonymous=_login_required)
def bookmark_set(request, page_id):
    try:
        bookmarked = _json_object(request).get("bookmarked")
    except (ValueError, UnreadablePostError, RecursionError):
        return _error("invalid_request", 400)
    if type(bookmarked) is not bool:
        return _error("invalid_bookmarked", 400)
    try:
        reading_service.set_bookmark(request=request, user=request.user, page_id=page_id, bookmarked=bookmarked)
    except Http404:
        return _error("not_found", 404)
    except PermissionDenied:
        return _login_required()
    return JsonResponse({"status": "ok", "page_id": page_id, "bookmarked": bookmarked})


@private_reading_post(on_anonymous=_login_required)
def bookmark_clear(request):
    site = reading_service.resolve_reading_site(request)
    if site is None:
        return _error("not_found", 404)
    try:
        deleted = reading_service.clear_bookmarks(user=request.user, site=site)
    except PermissionDenied:
        return _login_required()
    return JsonResponse({"status": "ok", "deleted": deleted})
