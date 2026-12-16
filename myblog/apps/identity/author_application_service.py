"""作者申请的状态写入及有效创作权限检查。"""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from wagtail.models import Page
from wagtail.permissions import policy_registry

from content_lifecycle.permissions import (
    can_restricted_author_add_under_parent,
    is_page_or_ancestor_recycled,
    user_effective_page_actions,
)
from content_lifecycle.public_access import _get_nested_site_root_paths_strict
from identity.models import AccountAuditLog, AuthorApplication, User
from people.models import Person


Status = AuthorApplication.Status


class ApplicationNotFound(Exception):
    """申请不存在，或等待账号锁时已被受控删号级联删除。"""


def is_application_reviewer(user):
    return bool(user and user.is_authenticated and user.is_active and user.is_superuser)


def _require_reviewer(user):
    if not is_application_reviewer(user):
        raise PermissionDenied("仅启用的超级管理员可审核作者申请。")


def _has_site_creation_access(user, site):
    # 先按真实 add 授权和站点树在 SQL 缩小范围，不遍历站外页面或仅凭组名放行。
    root_path = site.root_page.path
    policy = policy_registry.get_by_type(Page)
    parents = policy.instances_user_has_any_permission_for(user, {"add"}).filter(path__startswith=root_path)
    for path in _get_nested_site_root_paths_strict(site):
        parents = parents.exclude(path__startswith=path)

    for parent in parents.iterator(chunk_size=128):
        actions = user_effective_page_actions(user, parent, policy=policy)
        if "add" not in actions or parent.specific_class is None:
            continue
        if "change" in actions:
            if is_page_or_ancestor_recycled(parent):
                continue
        elif not can_restricted_author_add_under_parent(user, parent):
            continue
        if any(
            getattr(model, "author_creatable", False) and model.can_create_at(parent)
            for model in parent.specific_class.creatable_subpage_models()
        ):
            return True
    return False


def has_active_author_access(user, site):
    return bool(
        site is not None
        and user.is_active
        and user.has_perm("wagtailadmin.access_admin")
        and _has_site_creation_access(user, site)
    )


def _text(value, field, *, required=False):
    value = (value or "").strip()
    model_field = AuthorApplication._meta.get_field(field)
    if required and not value:
        raise ValidationError(f"请填写{model_field.verbose_name}。")
    if len(value) > model_field.max_length:
        raise ValidationError(f"{model_field.verbose_name}不得超过 {model_field.max_length} 字。")
    return value


def submit_application(*, applicant, site, proposed_name, statement):
    if not applicant.is_authenticated:
        raise PermissionDenied("请先登录后再申请。")
    if site is None:
        raise ValidationError("当前站点不接受作者申请。")
    proposed_name = _text(proposed_name, "proposed_name", required=True)
    statement = _text(statement, "statement", required=True)

    try:
        with transaction.atomic():
            user = User.objects.select_for_update().filter(pk=applicant.pk).first()
            if user is None or not user.is_active:
                raise PermissionDenied("申请账号已停用或不存在。")
            if AuthorApplication.objects.filter(
                site=site, applicant=user, status__in=AuthorApplication.ACTIVE_STATUSES,
            ).exists():
                raise ValidationError("你在本站已有待审核或待开通的作者申请。")
            if has_active_author_access(user, site):
                raise ValidationError("你已具备本站的作者创作权限，无需重复申请。")
            return AuthorApplication.objects.create(
                site=site, applicant=user, proposed_name=proposed_name, statement=statement,
            )
    except IntegrityError as exc:
        # 仅翻译这条唯一约束，其他数据错误仍向上报告。
        if getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None) == "uniq_active_author_application":
            raise ValidationError("你在本站已有待审核或待开通的作者申请。") from exc
        raise


def _provision_check(application, applicant):
    linked_person = Person.objects.filter(
        linked_user_id=applicant.pk, is_system_anonymous=False,
    ).exclude(slug="anonymous").first()
    missing = []
    if application.status != Status.APPROVED:
        missing.append("申请须处于审核通过·待开通状态。")
    if not applicant.is_active:
        missing.append("申请人账号尚未启用。")
    if linked_person is None:
        missing.append("尚未人工绑定有效的非佚名作者名片。")
    if applicant.is_active:
        if not applicant.has_perm("wagtailadmin.access_admin"):
            missing.append("申请人没有 Wagtail 后台访问权限。")
        if not _has_site_creation_access(applicant, application.site):
            missing.append("申请人在此申请站点没有可用的创作权限。")
    return {"ready": not missing, "missing": missing, "linked_person": linked_person}


def provision_check(*, actor, application):
    _require_reviewer(actor)
    return _provision_check(application, application.applicant)


@transaction.atomic
def _transition(*, actor, application_id, target_status, result_message=""):
    _require_reviewer(actor)
    applicant_id = AuthorApplication.objects.filter(pk=application_id).values_list("applicant_id", flat=True).first()
    if applicant_id is None:
        raise ApplicationNotFound

    # 与受控删号一致：按主键升序锁账号，再锁申请。初次查询只读，用来确定锁集合。
    users = {
        user.pk: user
        for user in User.objects.select_for_update().filter(pk__in={actor.pk, applicant_id}).order_by("pk")
    }
    reviewer = users.get(actor.pk)
    _require_reviewer(reviewer)
    applicant = users.get(applicant_id)
    application = AuthorApplication.objects.select_for_update().filter(pk=application_id, applicant_id=applicant_id).first()
    if applicant is None or application is None:
        raise ApplicationNotFound

    allowed_statuses, action = {
        Status.APPROVED: ((Status.PENDING,), "author_app_approve"),
        Status.REJECTED: (AuthorApplication.ACTIVE_STATUSES, "author_app_reject"),
        Status.PROVISIONED: ((Status.APPROVED,), "author_app_provision"),
    }[target_status]
    previous_status = application.status
    if previous_status not in allowed_statuses:
        raise ValidationError("申请状态已变化，当前不能执行此操作。")

    if target_status == Status.PROVISIONED:
        check = _provision_check(application, applicant)
        if not check["ready"]:
            raise ValidationError(check["missing"])
        application.provisioned_by = reviewer
        application.provisioned_at = timezone.now()
        update_fields = ["provisioned_by", "provisioned_at"]
        message = _text(result_message, "result_message")
        if message:
            application.result_message = message
            update_fields.append("result_message")
    else:
        application.result_message = _text(result_message, "result_message", required=target_status == Status.REJECTED)
        application.reviewed_by = reviewer
        application.reviewed_at = timezone.now()
        update_fields = ["reviewed_by", "reviewed_at", "result_message"]

    application.status = target_status
    application.save(update_fields=["status", *update_fields])
    AccountAuditLog.objects.create(
        action=action,
        actor_id_snapshot=reviewer.pk,
        actor_username_snapshot=reviewer.username,
        target_user_id_snapshot=applicant.pk,
        target_username_snapshot=applicant.username,
        details={
            "application_id": application.pk,
            "site_id": application.site_id,
            "from_status": previous_status,
            "to_status": target_status,
        },
    )
    return application


def approve_application(*, actor, application_id, result_message=""):
    return _transition(
        actor=actor, application_id=application_id, target_status=Status.APPROVED, result_message=result_message,
    )


def reject_application(*, actor, application_id, result_message):
    return _transition(
        actor=actor, application_id=application_id, target_status=Status.REJECTED, result_message=result_message,
    )


def provision_application(*, actor, application_id, result_message=""):
    return _transition(
        actor=actor, application_id=application_id, target_status=Status.PROVISIONED, result_message=result_message,
    )
