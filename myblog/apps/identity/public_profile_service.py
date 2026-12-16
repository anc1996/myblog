"""站点会员公开授权：写端核对本人会话及版本，读端仅返回公开白名单。"""

import re
from dataclasses import dataclass
from datetime import date

from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from wagtail.models import Site

from identity.credentials import SAFE_USERNAME_RE
from identity.models import MemberProfile, MemberPublicProfile, User
from identity.public_profile_forms import PUBLIC_OPTIONS
from people.models import Person
from people.services import get_recent_public_articles_for_person


UNSAFE_USERNAME = "此用户名不能公开。公开主页仅支持 3～32 位字母、数字或下划线。"
USERNAME_CONFIRMATION_REQUIRED = "请勾选确认：公开主页的地址会显示你的登录用户名。"
BIO_CONTAINS_EMAIL = "简介中包含邮箱地址，请先在个人资料中清理后再公开。"
NO_LINKED_PERSON = "当前账号没有绑定人物，不能展示署名文章。"
CONFLICT_ERROR = "公开设置或关联身份已变更，请刷新页面、重新确认后再提交。"
_EMAIL_IN_TEXT = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)+")


@dataclass(frozen=True, slots=True)
class PublicMemberArticleDTO:
    title: str
    url: str
    authored_on: date


@dataclass(frozen=True, slots=True)
class PublicMemberDTO:
    display_name: str
    avatar_url: str
    bio: str
    profile_url: str
    author_url: str
    articles: tuple[PublicMemberArticleDTO, ...]


class PublicProfileConflict(Exception):
    """表单自上次读取后已过时，不能覆盖更新后的授权。"""


def _linked_person(user_id, *, for_update=False):
    qs = Person.objects.filter(linked_user_id=user_id, is_system_anonymous=False).only("name", "slug")
    if for_update:
        qs = qs.select_for_update(no_key=True)
    return qs.first()


def _row_version(*, site, user, row):
    updated_at = row.updated_at.isoformat() if row else ""
    version = (site.pk, user.pk, updated_at)
    return salted_hmac("identity.public_profile.row", repr(version), algorithm="sha256").hexdigest()


def _consent_version(*, row_version, user, person):
    # 绑定本人看到的用户名和人物，但不向表单暴露人物 ID。
    snapshot = (row_version, user.username, getattr(person, "pk", None))
    return salted_hmac("identity.public_profile.consent", repr(snapshot), algorithm="sha256").hexdigest()


def _form_version(*, site, user, row, person):
    version = _row_version(site=site, user=user, row=row)
    return f"{version}.{_consent_version(row_version=version, user=user, person=person)}"


def _profile_url(username):
    return reverse("identity:public_profile", kwargs={"username": username})


def _public_bio(profile):
    return (profile.bio or "").strip() if profile else ""


def get_settings_state(*, site, user):
    row = MemberPublicProfile.objects.filter(site=site, user=user).first()
    profile = getattr(user, "member_profile", None)
    person = _linked_person(user.pk)
    eligible = bool(SAFE_USERNAME_RE.fullmatch(user.username))
    is_enabled = bool(row and row.is_enabled)
    stale_username = is_enabled and row.consented_username != user.username
    stale_person = bool(row and row.show_articles and row.consented_person_id != getattr(person, "pk", None))
    state = {
        "is_enabled": is_enabled,
        "public_url": _profile_url(user.username) if eligible else "",
        "username": user.username,
        "username_eligible": eligible,
        "username_ineligible_reason": "" if eligible else UNSAFE_USERNAME,
        "has_linked_person": person is not None,
        "person_name": person.name if person else "",
        "expected_updated_at": _form_version(site=site, user=user, row=row, person=person),
        "consent_stale_username": stale_username,
        "consent_stale_person": stale_person,
        "has_avatar": bool(profile and profile.avatar_url),
        "has_bio": bool(_public_bio(profile)),
    }
    initial = {name: bool(row and getattr(row, name)) for name in PUBLIC_OPTIONS}
    if stale_person:
        initial["show_articles"] = False
    initial["expected_updated_at"] = state["expected_updated_at"]
    return state, initial


def _validate_options(*, user, profile, person, options):
    errors = {}
    if not SAFE_USERNAME_RE.fullmatch(user.username):
        errors["confirm_username_public"] = UNSAFE_USERNAME
    if options["show_articles"] and person is None:
        errors["show_articles"] = NO_LINKED_PERSON
    if options["show_bio"] and _EMAIL_IN_TEXT.search(_public_bio(profile)):
        errors["show_bio"] = BIO_CONTAINS_EMAIL
    if errors:
        raise ValidationError(errors)


@transaction.atomic
def save_public_profile(*, request, site, options, disable=False):
    # 即使尚未建公开设置行也能串行化；NO KEY UPDATE 不阻断正常的 User 外键引用。
    user = User.objects.select_for_update(no_key=True).filter(pk=request.user.pk).first()
    if not user or not user.is_active:
        raise PermissionDenied
    profile = MemberProfile.objects.select_for_update().filter(user_id=user.pk).first()
    if (
        profile is None or profile.must_change_password
        or request.session.get(SESSION_KEY) != str(user.pk)
        or request.session.get("session_epoch") != profile.session_epoch
        or not constant_time_compare(request.session.get(HASH_SESSION_KEY, ""), user.get_session_auth_hash())
    ):
        raise PermissionDenied

    row = MemberPublicProfile.objects.select_for_update().filter(site=site, user_id=user.pk).first()
    expected_version, _, expected_consent = options["expected_updated_at"].partition(".")
    version = _row_version(site=site, user=user, row=row)
    if not constant_time_compare(expected_version, version):
        raise PublicProfileConflict
    if row is None:
        # 首次关闭也记录版本，否则已打开的空白表单可在关闭之后创建公开授权。
        row = MemberPublicProfile(site=site, user=user)

    if disable:
        # 撤销只取决于当前记录版本：用户名或人物消失不应阻止撤销授权。
        row.is_enabled = False
        for name in PUBLIC_OPTIONS:
            setattr(row, name, False)
        row.consented_username = ""
        row.consented_person_id = None
        row.enabled_at = None
    else:
        person = _linked_person(user.pk, for_update=True)
        if not constant_time_compare(expected_consent, _consent_version(row_version=version, user=user, person=person)):
            raise PublicProfileConflict
        _validate_options(user=user, profile=profile, person=person, options=options)
        if not options["confirm_username_public"]:
            raise ValidationError({"confirm_username_public": USERNAME_CONFIRMATION_REQUIRED})
        if not row.is_enabled or row.consented_username != user.username:
            row.enabled_at = timezone.now()
        row.is_enabled = True
        for name in PUBLIC_OPTIONS:
            setattr(row, name, options[name])
        row.consented_username = user.username
        row.consented_person_id = person.pk if row.show_articles else None
    row.save()


def _build_public_member(*, request, site, username, profile, person, options):
    nickname = (profile.nickname or "").strip() if profile and options["show_nickname"] else ""
    bio = _public_bio(profile) if options["show_bio"] else ""
    articles = ()
    author_url = ""
    if person and options["show_articles"]:
        articles = tuple(
            PublicMemberArticleDTO(title=a.title, url=a.url, authored_on=a.authored_on)
            for a in get_recent_public_articles_for_person(request=request, site=site, person_id=person.pk)
        )
        if articles and getattr(settings, "AUTHOR_DISCOVERY_ENABLED", True) and Site.find_for_request(request) == site:
            author_url = reverse("people:author_detail", kwargs={"slug": person.slug})
    return PublicMemberDTO(
        display_name=nickname if nickname and not _EMAIL_IN_TEXT.search(nickname) else username,
        avatar_url=profile.avatar_url if profile and options["show_avatar"] else "",
        # 会员可从独立资料页修改简介；已授权的简介改成邮箱后也不能被公开。
        bio="" if _EMAIL_IN_TEXT.search(bio) else bio,
        profile_url=_profile_url(username),
        author_url=author_url,
        articles=articles,
    )


def preview_public_profile(*, request, site, options):
    user = request.user
    profile = getattr(user, "member_profile", None)
    row = MemberPublicProfile.objects.filter(site=site, user_id=user.pk).first()
    person = _linked_person(user.pk)
    if not constant_time_compare(options["expected_updated_at"], _form_version(site=site, user=user, row=row, person=person)):
        raise PublicProfileConflict
    _validate_options(user=user, profile=profile, person=person, options=options)
    dto = _build_public_member(
        request=request, site=site, username=user.username, profile=profile, person=person, options=options,
    )
    return dto, options["confirm_username_public"]


def get_public_member(*, request, site, username):
    if not SAFE_USERNAME_RE.fullmatch(username):
        return None
    row = MemberPublicProfile.objects.select_related("user__member_profile", "user__person_profile").filter(
        site=site, is_enabled=True, consented_username=username, user__username=username, user__is_active=True,
    ).first()
    if row is None or row.user.username != username or row.consented_username != username:
        return None
    person = getattr(row.user, "person_profile", None)
    if person is not None and (person.is_system_anonymous or person.pk != row.consented_person_id):
        person = None
    return _build_public_member(
        request=request, site=site, username=username, profile=getattr(row.user, "member_profile", None),
        person=person, options={name: getattr(row, name) for name in PUBLIC_OPTIONS},
    )
