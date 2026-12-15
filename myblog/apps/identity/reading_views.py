"""阅读中心和无需 JavaScript 的收藏表单。"""

from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import cache_control
from django.views.decorators.csrf import csrf_exempt, csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_POST, require_safe

from identity import reading_service
from identity.credentials import get_safe_next_url


def _bookmarks_url():
    return reverse("identity:reading", query={"tab": "bookmarks"})


def private_reading_post(*, on_anonymous=None):
    # 在鉴权之后、写操作之前执行视图内的 csrf_protect，使外层也能给 CSRF 拒绝响应加 no-store。
    # 全局 CSRF 中间件跳过的只是外壳；已通过鉴权的 POST 仍经 Django 的 CSRF 校验。
    def decorate(view):
        protected_view = csrf_protect(view)

        @csrf_exempt
        @cache_control(private=True, no_store=True)
        @require_POST
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if on_anonymous is not None and not request.user.is_authenticated:
                return on_anonymous()
            return protected_view(request, *args, **kwargs)

        return wrapped

    return decorate


@cache_control(private=True, no_store=True)
@require_safe
@ensure_csrf_cookie
def reading(request):
    authenticated = request.user.is_authenticated
    active_tab = request.GET.get("tab")
    if active_tab not in ("bookmarks", "continue", "review"):
        active_tab = "bookmarks" if authenticated else "continue"
    site = reading_service.resolve_reading_site(request)
    bookmarks_page = {"items": [], "next_cursor": None, "has_more": False}
    if authenticated and site is not None and active_tab == "bookmarks":
        try:
            bookmarks_page = reading_service.list_bookmarks(
                request=request, user=request.user, site=site, cursor=request.GET.get("cursor"),
            )
        except reading_service.InvalidBookmarkCursor:
            return HttpResponseBadRequest("无效的收藏分页游标。")

    return render(request, "identity/reading.html", {
        "active_tab": active_tab,
        "bookmarks_page": bookmarks_page,
        "is_authenticated": authenticated,
        "reading_site_id": site.pk if site is not None else None,
        "resolve_api_url": reverse("api_v1:reading:resolve"),
        "bookmark_clear_url": reverse("identity:reading_bookmark_clear"),
        "login_url": reverse("identity:login"),
        "login_next_url": reverse("identity:login", query={"next": _bookmarks_url()}),
    })


def _bookmark_login():
    return redirect_to_login(_bookmarks_url(), login_url=reverse("identity:login"))


@private_reading_post(on_anonymous=_bookmark_login)
def bookmark_set(request, page_id):
    state = request.POST.get("bookmarked")
    if state not in ("0", "1"):
        return HttpResponseBadRequest("bookmarked 必须为 0 或 1。")
    try:
        reading_service.set_bookmark(request=request, user=request.user, page_id=page_id, bookmarked=state == "1")
    except Http404:
        return HttpResponse(status=404)
    except PermissionDenied:
        return HttpResponseForbidden()
    return redirect(get_safe_next_url(request, default=_bookmarks_url()))


@private_reading_post(on_anonymous=_bookmark_login)
def bookmark_clear(request):
    site = reading_service.resolve_reading_site(request)
    if site is None:
        return HttpResponse(status=404)
    try:
        reading_service.clear_bookmarks(user=request.user, site=site)
    except PermissionDenied:
        return HttpResponseForbidden()
    return redirect(get_safe_next_url(request, default=_bookmarks_url()))
