"""会员公开主页、本人设置与无 JavaScript 的 POST 预览。"""

from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import DisallowedHost, PermissionDenied, ValidationError
from django.http import HttpRequest, HttpResponseForbidden, HttpResponseNotFound
from django.middleware.csrf import get_token
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from content_lifecycle.public_access import resolve_public_site_for_request
from identity import public_profile_service as service
from identity.models import User
from identity.public_profile_forms import MemberPublicProfileForm, PUBLIC_OPTIONS


def _private_noindex(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        response = view(*args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        response["X-Robots-Tag"] = "noindex, nofollow"
        return response

    return wrapped


def _site_for_request(request):
    try:
        request.get_host()
    except DisallowedHost:
        return None
    return resolve_public_site_for_request(request, exact_port=True)


def _render_profile(request, site, template, context, *, preview=False):
    # 公共壳层需要站点和路径；不能把已登录的目标账号经 request.user / auth 处理器带进模板。
    render_request = HttpRequest()
    render_request.path = request.path
    render_request.path_info = request.path_info
    render_request.method = request.method
    render_request.META.update(HTTP_HOST=request.get_host(), SERVER_PORT=request.get_port())
    render_request._wagtail_site = site
    if preview:
        # 原请求负责写 CSRF Cookie，模板仅用同一个 CSRF 密钥生成确认表单的隐藏字段。
        get_token(request)
        render_request.META["CSRF_COOKIE"] = request.META["CSRF_COOKIE"]
    return TemplateResponse(render_request, template, context)


def _render_settings(request, site, *, form=None, status=200):
    user = User.objects.filter(pk=request.user.pk, is_active=True).first()
    if user is None:
        return HttpResponseForbidden()
    state, initial = service.get_settings_state(site=site, user=user)
    if form is None:
        form = MemberPublicProfileForm(initial=initial)
    return TemplateResponse(request, "identity/public_profile_settings.html", {
        "form": form,
        "state": state,
        "preview_url": reverse("identity:public_profile_preview"),
        "settings_url": reverse("identity:public_profile_settings"),
        "site": site,
        "conflict_error": service.CONFLICT_ERROR if status == 409 else "",
    }, status=status)


def _show_validation_errors(request, site, form, error):
    for field, messages in error.error_dict.items():
        for message in messages:
            form.add_error(field, message)
    return _render_settings(request, site, form=form, status=400)


# 在标头包装内进行 CSRF 检查，CSRF 失败也不允许缓存。
@csrf_exempt
@_private_noindex
@require_http_methods(["GET", "HEAD", "POST"])
@login_required(login_url="identity:login")
@csrf_protect
def public_profile_settings(request):
    site = _site_for_request(request)
    if site is None:
        return HttpResponseNotFound()
    if request.method != "POST":
        return _render_settings(request, site)

    form = MemberPublicProfileForm(request.POST)
    action = request.POST.get("action", "save")
    if action not in ("save", "enable", "disable"):
        form.add_error(None, "不支持的公开设置操作。")
    if not form.is_valid():
        if "expected_updated_at" in form.errors:
            return _render_settings(request, site, status=409)
        return _render_settings(request, site, form=form, status=400)

    try:
        service.save_public_profile(request=request, site=site, options=form.cleaned_data, disable=action == "disable")
    except service.PublicProfileConflict:
        return _render_settings(request, site, status=409)
    except PermissionDenied:
        return HttpResponseForbidden()
    except ValidationError as error:
        return _show_validation_errors(request, site, form, error)
    return redirect("identity:public_profile_settings")


@csrf_exempt
@_private_noindex
@require_POST
@login_required(login_url="identity:login")
@csrf_protect
def public_profile_preview(request):
    site = _site_for_request(request)
    if site is None:
        return HttpResponseNotFound()
    form = MemberPublicProfileForm(request.POST)
    if not form.is_valid():
        if "expected_updated_at" in form.errors:
            return _render_settings(request, site, status=409)
        return _render_settings(request, site, form=form, status=400)
    options = form.cleaned_data
    try:
        dto, can_enable = service.preview_public_profile(request=request, site=site, options=options)
    except service.PublicProfileConflict:
        return _render_settings(request, site, status=409)
    except ValidationError as error:
        return _show_validation_errors(request, site, form, error)

    confirm_payload = {
        name: "on" if options[name] else "" for name in (*PUBLIC_OPTIONS, "confirm_username_public")
    }
    confirm_payload["expected_updated_at"] = options["expected_updated_at"]
    return _render_profile(request, site, "identity/public_profile_preview.html", {
        "public_member": dto,
        "confirm_payload": confirm_payload,
        "settings_url": reverse("identity:public_profile_settings"),
        "public_url": dto.profile_url,
        "can_enable": can_enable,
    }, preview=True)


@_private_noindex
@require_safe
def public_profile(request, username):
    site = _site_for_request(request)
    dto = service.get_public_member(request=request, site=site, username=username) if site else None
    if dto is None:
        return HttpResponseNotFound()
    return _render_profile(request, site, "identity/public_profile.html", {"public_member": dto})
