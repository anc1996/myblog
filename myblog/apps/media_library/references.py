"""
MEDIA-REF-01 媒体引用索引追踪与删除保护服务。

落实删除保护原则：
1. 保存 Revision 时，自动登记所有 Block 提取出的 MediaReference；
2. 物理删除前执行 check_asset_references()，只要存在任一有效引用（包括草稿、历史、已发布、回收站），
   坚决返回 can_delete=False (fail closed)！
"""

from contextlib import contextmanager
from uuid import UUID
from typing import Any
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from wagtail.models import Page, Revision

from media_library.models import CustomImage, MediaReferenceRecord, VisibilityChoices
from media_library.storage import has_private_media_prefix, private_original_parts
from content_blocks.contracts import MediaReference


@contextmanager
def bind_private_import_images(page, job_id, images):
    """Authorize the first binding only for the validated import's in-memory page."""
    page._private_import_binding = (job_id.hex, {image.public_id for image in images})
    try:
        yield
    finally:
        del page._private_import_binding


def referenced_image_query(raw_ids):
    uuids, pks = set(), set()
    for raw in raw_ids:
        try:
            uuids.add(UUID(str(raw)))
        except ValueError:
            if str(raw).isascii() and str(raw).isdigit():
                pks.add(int(str(raw)))
    return Q(public_id__in=uuids) | Q(pk__in=pks)


def page_has_indexed_private_images(page):
    private_ids = CustomImage.objects.filter(file__startswith="p/").values("public_id")
    return MediaReferenceRecord.objects.filter(page_id=page.pk, asset_type="image", asset_id__in=private_ids).exists()


def revision_private_image_bindings(page, revision):
    content = getattr(revision, "content", None)
    if not isinstance(content, dict):
        return ()
    marker = content.get("_private_image_bindings")
    if not isinstance(marker, dict) or marker.get("page") != page.pk or marker.get("document") != str(page.document_uuid):
        return ()
    image_ids = marker.get("images")
    return image_ids if isinstance(image_ids, list) else ()


def validate_page_image_refs(page, references, *, protected=False, revision=None):
    """Prove that each private original belongs to this protected page, not to its upload account."""
    raw_ids = {ref.asset_id for ref in references if ref.asset_type == "image" and ref.asset_id}
    if not raw_ids:
        return set()
    # The production editor cannot attach a newly uploaded restricted asset in
    # the default bucket even when the HTML publication switch is enabled.
    block_new_default = protected and not settings.DEBUG
    scope = Q(file__startswith="p/")
    if block_new_default:
        scope |= Q(visibility=VisibilityChoices.RESTRICTED)
    images = list(CustomImage.objects.filter(referenced_image_query(raw_ids), scope).only("file", "public_id"))
    if not images:
        return set()

    private_ids = {img.public_id for img in images if has_private_media_prefix(img.file.name)}
    records = MediaReferenceRecord.objects.filter(asset_type="image")
    own = records.none()
    previous_ids = set()
    if page.pk:
        own = records.filter(page_id=page.pk, revision_id__in=Revision.objects.for_instance(page).values("pk"))
        if block_new_default:
            state = Page.objects.filter(pk=page.pk).values_list("latest_revision_id", "live_revision_id").first()
            prior_revisions = {rid for rid in (state or ()) if rid}
            if revision is not None:
                prior_revisions.add(revision.pk)
            previous_ids = set(own.filter(
                revision_id__in=prior_revisions, asset_id__in={img.public_id for img in images} - private_ids,
            ).values_list("asset_id", flat=True))
    foreign = set(records.filter(asset_id__in=private_ids).exclude(page_id=page.pk).values_list("asset_id", flat=True))
    bound = set(own.filter(asset_id__in=private_ids).values_list("asset_id", flat=True))
    bound |= {uid for uid in private_ids if str(uid) in revision_private_image_bindings(page, revision)}
    import_job, import_ids = getattr(page, "_private_import_binding", (None, set()))
    for image in images:
        if image.public_id in private_ids:
            parts = private_original_parts(image.file.name)
            if (
                not protected or page.alias_of_id or not parts or parts[1] != image.public_id.hex
                or image.public_id in foreign
                or not (image.public_id in bound or (parts[0] == import_job and image.public_id in import_ids))
            ):
                raise ValidationError("私有原图仅可用于受控导入时绑定的交互式 HTML 页面。")
        elif image.public_id not in previous_ids:
            raise ValidationError("受保护草稿新增受限配图须通过受控导入，不可关联默认桶图片。")
    return private_ids


class MediaReferenceTracker:
    """全站媒体引用管理器"""

    @classmethod
    def register_revision_references(
        cls,
        page_id: int,
        revision_id: int,
        references: list[MediaReference],
    ):
        """
        在 Revision 生成时，批量登记该版本提取出的全部媒体引用。
        幂等清空原版本残留记录，重新注册。
        """
        with transaction.atomic():
            MediaReferenceRecord.objects.filter(page_id=page_id, revision_id=revision_id).delete()
            records = []
            seen = set()
            for ref in references:
                if not ref.asset_id:
                    continue
                try:
                    asset_uuid = UUID(str(ref.asset_id))
                except Exception:
                    asset_uuid = None
                    if str(ref.asset_id).isdigit():
                        pk_val = int(str(ref.asset_id))
                        from media_library.models import CustomImage, CustomDocument, Audio, Video
                        model_map = {"image": CustomImage, "document": CustomDocument, "audio": Audio, "video": Video}
                        m = model_map.get(ref.asset_type, CustomImage)
                        try:
                            res = m.objects.filter(pk=pk_val).values_list("public_id", flat=True).first()
                            if res:
                                asset_uuid = res
                        except Exception:
                            pass
                    if not asset_uuid:
                        raise ValidationError(f"无效的媒体资产引用标识: '{ref.asset_id}' (类型: {ref.asset_type})")
                field_name = ref.extra.get("field_name", "body") if getattr(ref, "extra", None) else "body"
                identity = (asset_uuid, ref.asset_type, field_name, ref.block_path)
                if identity in seen:
                    continue
                seen.add(identity)
                records.append(
                    MediaReferenceRecord(
                        asset_id=asset_uuid,
                        asset_type=ref.asset_type,
                        page_id=page_id,
                        revision_id=revision_id,
                        field_name=field_name,
                        block_path=ref.block_path,
                    )
                )
            if records:
                MediaReferenceRecord.objects.bulk_create(records)

    @classmethod
    def check_asset_references(cls, asset_id: UUID | str) -> tuple[bool, str, list[dict[str, Any]]]:
        """
        核心防御检查：判定某项媒体资源是否允许物理删除。
        返回: (can_delete: bool, reason: str, details: list[dict])
        只要仍被任何页面版本引用，一票否决阻断物理删除！
        """
        try:
            asset_uuid = UUID(str(asset_id))
        except Exception:
            return False, "非法资产 UUID 格式", []

        refs = list(MediaReferenceRecord.objects.filter(asset_id=asset_uuid))
        if not refs:
            return True, "全站零引用，允许执行受控物理删除", []

        # 批量读取关联页面、版本与回收站快照，避免逐条引用 N+1 查询
        page_ids = {r.page_id for r in refs}
        rev_ids = {r.revision_id for r in refs if r.revision_id}

        pages_by_id = {
            p.id: p
            for p in Page.objects.filter(id__in=page_ids).only(
                "id", "title", "live", "live_revision_id", "latest_revision_id"
            )
        }
        # 动态检查是否定义 is_recycled（避免共享层硬编码特定页面子类）
        recycled_page_ids: set[int] = set()
        from django.apps import apps as django_apps

        for model_cls in django_apps.get_models():
            if issubclass(model_cls, Page) and any(f.name == "is_recycled" for f in model_cls._meta.fields):
                recycled_page_ids.update(
                    model_cls.objects.filter(id__in=page_ids, is_recycled=True).values_list("id", flat=True)
                )

        scheduled_rev_ids: set[int] = set()
        recycle_snapshot_rev_ids: set[int] = set()
        if rev_ids:
            from wagtail.models import Revision
            from content_lifecycle.models import RecycleEntry

            scheduled_rev_ids = set(
                Revision.objects.filter(id__in=rev_ids, approved_go_live_at__isnull=False).values_list("id", flat=True)
            )
            recycle_snapshot_rev_ids = set(
                RecycleEntry.objects.filter(snapshot_revision_id__in=rev_ids).values_list(
                    "snapshot_revision_id", flat=True
                )
            )

        details = []
        for r in refs:
            page = pages_by_id.get(r.page_id)
            if page is not None:
                is_live = bool(page.live and page.live_revision_id == r.revision_id)
                is_latest = bool(page.latest_revision_id == r.revision_id)
                is_scheduled = r.revision_id in scheduled_rev_ids
                is_recycle_snapshot = r.revision_id in recycle_snapshot_rev_ids
                is_recycled = page.id in recycled_page_ids
                is_history_only = not (is_live or is_latest or is_scheduled or is_recycle_snapshot or is_recycled)
                if is_recycled or is_recycle_snapshot:
                    ref_kind_label = "回收站快照" if is_recycle_snapshot else "回收站页面"
                elif is_live:
                    ref_kind_label = "当前线上版本"
                elif is_scheduled:
                    ref_kind_label = "排期发布版本"
                elif is_latest:
                    ref_kind_label = "最新草稿"
                else:
                    ref_kind_label = "历史旧版本"
                details.append({
                    "page_id": r.page_id,
                    "page_title": page.title,
                    "revision_id": r.revision_id,
                    "is_live_ref": is_live,
                    "is_latest_ref": is_latest,
                    "is_scheduled_ref": is_scheduled,
                    "is_recycle_snapshot": is_recycle_snapshot,
                    "is_recycled": is_recycled,
                    "is_history_only": is_history_only,
                    "ref_kind_label": ref_kind_label,
                    "block_path": r.block_path,
                })
            else:
                details.append({
                    "page_id": r.page_id,
                    "page_title": "已物理删除的历史遗留页面",
                    "revision_id": r.revision_id,
                    "is_live_ref": False,
                    "is_latest_ref": False,
                    "is_scheduled_ref": False,
                    "is_recycle_snapshot": False,
                    "is_recycled": False,
                    "is_history_only": False,
                    "ref_kind_label": "已物理删除的历史页面",
                    "block_path": r.block_path,
                })

        return False, f"资源正被 {len(details)} 处页面版本引用，禁止物理删除！", details

    @classmethod
    def format_reference_block_message(cls, details: list[dict[str, Any]], max_items: int = 3) -> str:
        """生成统一的中文拦截说明，明确区分线上现行版、草稿、回收站与历史旧版本。"""
        pages_summary = []
        for d in details[:max_items]:
            title = d.get("page_title", "未知页面")
            label = d.get("ref_kind_label") or ("回收站中" if d.get("is_recycled") else "活动页面")
            rev_id = d.get("revision_id")
            rev_text = f" Rev {rev_id}" if rev_id else ""
            pages_summary.append(f"【{label}{rev_text}】《{title}》(ID:{d.get('page_id')})")

        detail_msg = "、".join(pages_summary)
        if len(details) > max_items:
            detail_msg += f" 等共 {len(details)} 处页面引用"
        return f"该媒体资源正被 {detail_msg} 引用，在解除引用或相关页面彻底销毁前严禁删除！"
