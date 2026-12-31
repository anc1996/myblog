"""
media_library.signals
媒体资源删除保护信号监听器 (MEDIA-REF-01)。

在底层拦截所有 CustomImage, CustomDocument, Audio, Video 的物理删除。
只要存在任何有效引用（包括线上正式发布、历史草稿、受控回收站），坚决一票否决阻断！
"""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from django.db.models.signals import pre_delete
from django.core.exceptions import PermissionDenied
from wagtail.signals import page_published

from .models import CustomImage, CustomDocument, Audio, Video, MediaReferenceRecord, VisibilityChoices
from .references import MediaReferenceTracker

logger = logging.getLogger(__name__)

# 仅限当前请求/线程上下文的超级管理员强删放行令牌（绝不全局关闭 MEDIA-REF-01）
_superuser_force_delete_var: ContextVar[tuple[int, str, str] | None] = ContextVar(
    "media_library_superuser_force_delete",
    default=None,
)
_PROTECTED_MEDIA_MODELS = (CustomImage, CustomDocument, Audio, Video)


@contextmanager
def allow_superuser_force_media_delete(actor, reason: str = "admin_force_delete"):
    """
    允许已认证、启用态的超级管理员在受控后台流程中删除仍存在引用记录的媒体。
    底层存储文件仍由 storage.delete() 拦截保留待对账；同步清理对应 MediaReferenceRecord。
    """
    if not (actor and getattr(actor, "is_authenticated", False) and getattr(actor, "is_active", False) and getattr(actor, "is_superuser", False)):
        raise PermissionDenied("仅超级管理员允许执行强制删除受引用媒体操作。")
    token = _superuser_force_delete_var.set((actor.pk, getattr(actor, "username", str(actor.pk)), reason))
    try:
        yield
    finally:
        _superuser_force_delete_var.reset(token)


def check_and_protect_media_delete(sender, instance, **kwargs):
    """pre_delete 拦截：只要被任何页面（含回收站页面）引用，默认一票否决；超管显式强删通道则审计后放行。"""
    public_id = getattr(instance, "public_id", None)
    if not public_id:
        return

    can_delete, reason, details = MediaReferenceTracker.check_asset_references(public_id)
    if not can_delete:
        bypass = _superuser_force_delete_var.get()
        if bypass is not None and issubclass(sender, _PROTECTED_MEDIA_MODELS):
            actor_id, actor_name, bypass_reason = bypass
            detail_msg = MediaReferenceTracker.format_reference_block_message(details)
            deleted_refs, _ = MediaReferenceRecord.objects.filter(asset_id=public_id).delete()
            logger.warning(
                "MEDIA-REF-01 BYPASS (superuser force delete): actor=%s(id=%s) reason=%s "
                "model=%s id=%s public_id=%s title=%r cleared_refs=%s details=%s",
                actor_name,
                actor_id,
                bypass_reason,
                sender.__name__,
                getattr(instance, "pk", None),
                public_id,
                getattr(instance, "title", ""),
                deleted_refs,
                detail_msg,
            )
            return

        block_msg = MediaReferenceTracker.format_reference_block_message(details)
        logger.warning(
            "MEDIA-REF-01: Intercepted physical deletion of %s (public_id=%s). Reason: %s",
            sender.__name__, public_id, block_msg
        )
        raise PermissionDenied(block_msg)


def promote_owner_restricted_media_on_publish(sender, instance, revision=None, **kwargs):
    """
    通用页面发布媒体自动公开监听器 (P0-2)：
    当任意 CustomBasePage 子类正式发布且具备 live_revision_id 时（排除未来排期未上线情况），
    且页面及其祖先节点均未设置访问限制（view_restrictions）时，
    将本发布版本引用到的、属于该页面 owner 本人上传的 RESTRICTED 图片/文档自动提升为 PUBLIC。
    绝不越权公开非本页面作者上传的他人受限资产。
    """
    from content_lifecycle.models import CustomBasePage

    if not isinstance(instance, CustomBasePage):
        return
    if not getattr(instance, "live", False):
        return
    rev_id = getattr(instance, "live_revision_id", None) or getattr(revision, "id", None)
    owner_id = getattr(instance, "owner_id", None)
    if not rev_id or not owner_id:
        return
    try:
        if instance.get_view_restrictions().exists():
            return
    except Exception:
        return

    refs = list(
        MediaReferenceRecord.objects.filter(page_id=instance.id, revision_id=rev_id)
        .values_list("asset_type", "asset_id")
    )
    # 若发布的是尚未补录 MediaReferenceRecord 的历史 Revision（或表内遗漏），
    # 同步采集目标 Revision / 页面引用并补齐登记，确保与 validate_for_publish 门禁口径 100% 一致。
    ref_set = {(atype, aid) for atype, aid in refs if aid}
    target_rev = revision
    if target_rev is None and rev_id:
        from wagtail.models import Revision
        target_rev = Revision.objects.filter(id=rev_id).first()
    scan_obj = instance
    if target_rev is not None:
        try:
            scan_obj = target_rev.as_object()
        except Exception:
            scan_obj = instance
    try:
        collected = scan_obj.collect_media_references()
    except Exception:
        collected = []
    if collected:
        missing_refs = []
        from uuid import UUID
        for ref in collected:
            if not ref.asset_id:
                continue
            try:
                uid = UUID(str(ref.asset_id))
            except Exception:
                continue
            pair = (ref.asset_type, uid)
            if pair not in ref_set:
                ref_set.add(pair)
                missing_refs.append(ref)
        if missing_refs and not refs:
            MediaReferenceTracker.register_revision_references(
                page_id=instance.id,
                revision_id=rev_id,
                references=collected,
            )
        elif missing_refs:
            # 部分漏记的 Revision 仅做增量补插，既保留既有记录又消除删图保护缺口
            MediaReferenceRecord.objects.bulk_create(
                [
                    MediaReferenceRecord(
                        asset_id=UUID(str(r.asset_id)),
                        asset_type=r.asset_type,
                        page_id=instance.id,
                        revision_id=rev_id,
                        field_name=r.extra.get("field_name", "body") if getattr(r, "extra", None) else "body",
                        block_path=r.block_path,
                    )
                    for r in missing_refs
                ]
            )
    refs = list(ref_set)
    if not refs:
        return

    image_ids = [aid for atype, aid in refs if atype == "image"]
    doc_ids = [aid for atype, aid in refs if atype == "document"]
    audio_ids = [aid for atype, aid in refs if atype == "audio"]
    video_ids = [aid for atype, aid in refs if atype == "video"]

    if image_ids:
        CustomImage.objects.filter(
            public_id__in=image_ids,
            uploaded_by_user_id=owner_id,
            visibility=VisibilityChoices.RESTRICTED,
        ).exclude(file__startswith="p/").update(visibility=VisibilityChoices.PUBLIC)

    if doc_ids:
        CustomDocument.objects.filter(
            public_id__in=doc_ids,
            uploaded_by_user_id=owner_id,
            visibility=VisibilityChoices.RESTRICTED,
        ).update(visibility=VisibilityChoices.PUBLIC)

    if audio_ids or video_ids:
        from django.contrib.auth import get_user_model
        is_super = get_user_model().objects.filter(pk=owner_id, is_superuser=True).exists()
        if audio_ids:
            qs = Audio.objects.filter(public_id__in=audio_ids, visibility=VisibilityChoices.RESTRICTED)
            if not is_super:
                qs = qs.filter(uploaded_by_user_id=owner_id)
            qs.update(visibility=VisibilityChoices.PUBLIC)
        if video_ids:
            qs = Video.objects.filter(public_id__in=video_ids, visibility=VisibilityChoices.RESTRICTED)
            if not is_super:
                qs = qs.filter(uploaded_by_user_id=owner_id)
            qs.update(visibility=VisibilityChoices.PUBLIC)


def register_media_signals():
    """在 App ready 时注册信号"""
    pre_delete.connect(check_and_protect_media_delete, sender=CustomImage, dispatch_uid="protect_custom_image_delete")
    pre_delete.connect(check_and_protect_media_delete, sender=CustomDocument, dispatch_uid="protect_custom_doc_delete")
    pre_delete.connect(check_and_protect_media_delete, sender=Audio, dispatch_uid="protect_audio_delete")
    pre_delete.connect(check_and_protect_media_delete, sender=Video, dispatch_uid="protect_video_delete")
    page_published.connect(
        promote_owner_restricted_media_on_publish,
        dispatch_uid="promote_owner_restricted_media_on_publish",
    )
