"""读者只可查看及提交自己在当前站点的作者申请。"""

from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import cache_control
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_http_methods

from content_lifecycle.public_access import resolve_public_site_for_request
from identity import author_application_service as service
from identity.author_application_forms import AuthorApplicationForm
from identity.models import AuthorApplication


# CSRF 在视图内部执行，让 no-store 也覆盖 CSRF 拒绝响应。
@csrf_exempt
@cache_control(private=True, no_store=True)
@require_http_methods(["GET", "HEAD", "POST"])
@csrf_protect
def author_application(request):
    if not request.user.is_authenticated:
        return redirect_to_login(reverse("identity:author_application"), login_url=reverse("identity:login"))
    if not request.user.is_active:
        return HttpResponseForbidden()

    site = resolve_public_site_for_request(request, exact_port=True)
    if site is None:
        return HttpResponse("当前地址未配置作者申请站点。", status=404)

    form = AuthorApplicationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            service.submit_application(applicant=request.user, site=site, **form.cleaned_data)
        except PermissionDenied:
            return HttpResponseForbidden()
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, "作者申请已提交，等待超级管理员审核。")
        return redirect("identity:author_application")

    applications = AuthorApplication.objects.filter(site=site, applicant=request.user)
    active_application = applications.filter(status__in=AuthorApplication.ACTIVE_STATUSES).first()
    history_applications = list(applications[:10])
    has_access = service.has_active_author_access(request.user, site)
    return render(request, "identity/author_application.html", {
        "form": form,
        "active_application": active_application,
        "latest_application": history_applications[0] if history_applications else None,
        "history_applications": history_applications,
        "has_active_author_access": has_access,
        "can_submit": active_application is None and not has_access,
        "site": site,
    })
