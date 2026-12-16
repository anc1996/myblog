"""启用超管专属的 Wagtail 作者申请工作台。"""

from functools import wraps

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import HttpResponseBadRequest, HttpResponseForbidden, HttpResponseNotFound
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import cache_control
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_POST, require_safe
from wagtail.admin import messages
from wagtail.models import Site

from identity import author_application_service as service
from identity.author_application_forms import ApproveAuthorApplicationForm, RejectAuthorApplicationForm
from identity.models import AuthorApplication


def _reviewer_view(view):
    @cache_control(private=True, no_store=True)
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not service.is_application_reviewer(request.user):
            return HttpResponseForbidden("仅启用的超级管理员可访问作者申请工作台。")
        return view(request, *args, **kwargs)

    return wrapped


@_reviewer_view
@require_safe
def application_list(request):
    status_filter = request.GET.get("status", "")
    site_filter = request.GET.get("site_id", "")
    sites = list(Site.objects.order_by("hostname", "port"))
    if (
        (status_filter and status_filter not in AuthorApplication.Status.values)
        or (site_filter and not any(str(site.pk) == site_filter for site in sites))
    ):
        return HttpResponseBadRequest("无效的作者申请筛选条件。")

    applications = AuthorApplication.objects.all()
    if site_filter:
        applications = applications.filter(site_id=site_filter)
    status_counts = applications.aggregate(
        all=Count("pk"),
        **{status: Count("pk", filter=Q(status=status)) for status in AuthorApplication.Status.values},
    )
    if status_filter:
        applications = applications.filter(status=status_filter)
    page_obj = Paginator(applications.select_related("site", "applicant"), 25).get_page(request.GET.get("page"))
    return render(request, "identity/admin/author_application_list.html", {
        "applications": page_obj.object_list,
        "status_filter": status_filter,
        "site_filter": site_filter,
        "selected_site_id": site_filter,
        "sites": sites,
        "status_counts": status_counts,
        "page_obj": page_obj,
    })


@_reviewer_view
@require_safe
def application_detail(request, application_id):
    application = AuthorApplication.objects.select_related(
        "site__root_page", "applicant", "reviewed_by", "provisioned_by",
    ).filter(pk=application_id).first()
    if application is None:
        return HttpResponseNotFound()

    return render(request, "identity/admin/author_application_detail.html", {
        "application": application,
        "approve_form": ApproveAuthorApplicationForm(),
        "reject_form": RejectAuthorApplicationForm(),
        "provision_check": service.provision_check(actor=request.user, application=application),
        "people_admin_url": reverse("wagtailsnippets_people_person:list"),
        "users_admin_url": reverse("wagtailusers_users:edit", args=[application.applicant_id]),
    })


def _run_action(request, application_id, action, success_message, form_class=None):
    data = {}
    if form_class is not None:
        form = form_class(request.POST)
        if not form.is_valid():
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, error)
            return redirect("identity_author_application_detail", application_id=application_id)
        data = form.cleaned_data

    try:
        action(actor=request.user, application_id=application_id, **data)
    except service.ApplicationNotFound:
        return HttpResponseNotFound()
    except PermissionDenied:
        return HttpResponseForbidden()
    except ValidationError as exc:
        for error in exc.messages:
            messages.error(request, error)
    else:
        messages.success(request, success_message)
    return redirect("identity_author_application_detail", application_id=application_id)


@csrf_exempt
@_reviewer_view
@require_POST
@csrf_protect
def application_approve(request, application_id):
    return _run_action(
        request, application_id, service.approve_application,
        "已通过申请，仍需人工核验署名并配置创作权限。", ApproveAuthorApplicationForm,
    )


@csrf_exempt
@_reviewer_view
@require_POST
@csrf_protect
def application_reject(request, application_id):
    return _run_action(
        request, application_id, service.reject_application,
        "已驳回申请。申请人可查看说明并立即重新提交。", RejectAuthorApplicationForm,
    )


@csrf_exempt
@_reviewer_view
@require_POST
@csrf_protect
def application_provision(request, application_id):
    return _run_action(
        request, application_id, service.provision_application, "已标记作者权限开通。", ApproveAuthorApplicationForm,
    )
