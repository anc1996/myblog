"""
受控回收站与页面恢复服务 (RecycleService)。

落实核心契约：
1. 原树占位回收：单页或整棵子树保留在原树物理节点，标记 is_recycled=True，并建立 RecycleEntry 快照；
2. 下架与彻底终止排期：清空 approved_go_live_at 与工作流，防止定时任务误发；
3. 恢复冲突检视：原父节点被删/被回收、原 slug 冲突、树层级违规与深度溢出检测；
4. 精准原位还原：
   - Argon [B-01] 修复：若需移动树且改 slug，先在内存设新 slug (clean=False) 再执行 move，防止触发旧 slug 校验崩溃；
   - 显式调用 page.set_url_path(parent) 与 page.save(clean=False) 同步主表与子表；
   - 强制保持未发布草稿态 (live=False、has_unpublished_changes=True、live_revision=None)，绝不恢复即上线；
   - 生成全新的 myblog.restore_draft 修订版本，完整保留历史 Revision 与 Mongo 字段版本。
"""

import logging
from datetime import timedelta
from typing import Any
from uuid import UUID
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from wagtail.actions.unpublish_page import UnpublishPageAction
from wagtail.models import Page, Revision

from content_lifecycle.models import RecycleBatch, RecycleEntry, guard_draft_trial_action
from content_lifecycle.guard import content_mutation_guard
from content_lifecycle.permissions import (
    disable_recycled_snapshot_for_request,
    is_page_or_ancestor_recycled,
    user_is_restricted_author_for_page,
)
from external_content.models import OutboxEvent

logger = logging.getLogger(__name__)


class RecycleService:
    """全站受控回收与恢复管理服务"""

    @classmethod
    def recycle_page_or_subtree(cls, page: Page, actor: Any = None, *, system_authorized: bool = False) -> RecycleBatch:
        """
        【核心算法 1】：回收单页或整棵子树（原树占位回收模型）。

        【教学点与设计哲学】：
        为什么不直接执行 DELETE FROM wagtailcore_page？
        因为 Wagtail 使用了 django-treebeard 维护页面树结构。一旦执行物理删除，节点以及子节点的
        path、depth、numchild 将被打乱重算，未来想“原位恢复”将极其复杂甚至引发树形错乱。

        【原树占位机制】：
        1. 保持节点在树形物理位置不动，仅将 is_recycled 置为 True；
        2. 自动撤销发布 (live=False)，清空定时排期 (approved_go_live_at=None)；
        3. 遍历整棵子树，为每一个被回收的页面建立 RecycleEntry 详尽快照；
        4. 发送 page.recycled 事务性 Outbox 事件，通知全站搜索与 RSS 立即下架。

        【参数与变量解析】：
        - page (Page): 触发删除的目标根页面对象；
        - actor (Any): 操作人实体（通常为 request.user），记录在审计批次中；
        - descendants: 递归获取目标页面的所有子孙后代节点；
        - all_nodes: 目标根节点 + 全部有效子孙节点的集合；
        - batch (RecycleBatch): 记录本次回收动作的批次主记录；
        - entry (RecycleEntry): 对应每个页面的元数据快照（包含原父节点、原 slug、原兄弟排序等）。
        """
        requested_page = page
        disable_recycled_snapshot_for_request()
        with content_mutation_guard(timeout_seconds=3):
            page = Page.objects.select_for_update().get(id=page.id).specific
            if is_page_or_ancestor_recycled(page):
                raise PermissionDenied(f"页面 '{page.title}' 或其祖先已经在回收站中，无需重复回收。")

            if not system_authorized:
                if not actor or not getattr(actor, "is_authenticated", False) or not getattr(actor, "is_active", False):
                    raise PermissionDenied("必须由已登录且有效的操作人执行页面回收操作。")

            # 先锁全局协调行，再按树顺序锁 Page 行；鉴权与快照用锁内读取的节点状态。
            descendants = page.get_descendants().order_by("path")
            locked_descendants = list(descendants.select_for_update())
            recycled_ids = set(RecycleEntry.objects.filter(
                page_id__in=descendants.order_by().values("pk"),
                status__in=("recycled", "restoring"),
            ).values_list("page_id", flat=True))
            all_nodes = [page]
            recycled_prefix = None
            for row in locked_descendants:
                if recycled_prefix and row.path.startswith(recycled_prefix):
                    continue
                node = row.specific
                if row.pk in recycled_ids or getattr(node, "is_recycled", False):
                    recycled_prefix = row.path
                else:
                    all_nodes.append(node)

            if not system_authorized and not actor.is_superuser:
                if not page.permissions_for_user(actor).can_delete(ignore_bulk=True):
                    raise PermissionDenied("当前用户无权回收此页面或子树。")
                if user_is_restricted_author_for_page(actor, page):
                    for node in all_nodes:
                        if not getattr(node, "author_creatable", False) or node.owner_id != actor.pk:
                            raise PermissionDenied("受限作者仅可回收本人名下且允许创作的页面。")

            # 别名没有自己的 Revision，现有恢复合同不能为其生成草稿快照。
            # 这不影响 Wagtail 在源页面下架时联动下架批次外的别名。
            if any(node.alias_of_id for node in all_nodes):
                raise PermissionDenied("暂不支持直接回收别名或含有别名的子树。")

            # 在写入 RecycleEntry 或标记父节点 is_recycled=True 之前，对所有待下架节点完成前置鉴权，
            # 避免循环内已落库的回收记录或祖先回收状态误拦截后续节点自身的 unpublish。
            if not system_authorized and actor is not None:
                for node in all_nodes:
                    if node.live and not node.permissions_for_user(actor).can_unpublish():
                        raise PermissionDenied(f"当前用户无权下架待回收页面 '{node.title}'。")

            for node in all_nodes:
                guard_draft_trial_action(node, "recycle", include_live=True)

            # 创建回收操作批次
            batch = RecycleBatch.objects.create(
                actor_id=getattr(actor, "id", None),
                actor_username=getattr(actor, "username", ""),
                root_page_id=page.id,
                root_page_title=page.title,
                total_pages=len(all_nodes),
                status="recycled",
            )

            for node in all_nodes:
                parent = node.get_parent()
                parent_id = parent.id if parent else 0

                # 计算原兄弟顺序
                sibling_order = 0
                if parent:
                    siblings = list(parent.get_children().order_by("path").values_list("id", flat=True))
                    if node.id in siblings:
                        sibling_order = siblings.index(node.id)

                latest_rev = node.get_latest_revision()
                # 若页面未曾生成 Revision，在回收前自动建立基线快照版本
                if not latest_rev:
                    latest_rev = node.save_revision(user=actor)
                was_live = bool(node.live)
                had_changes = bool(node.has_unpublished_changes)

                # 记录快照条目
                RecycleEntry.objects.create(
                    batch=batch,
                    page_id=node.id,
                    parent_id=parent_id,
                    original_slug=node.slug,
                    original_path=node.path,
                    original_depth=node.depth,
                    original_url_path=node.url_path,
                    sibling_order=sibling_order,
                    was_live=was_live,
                    had_unpublished_changes=had_changes,
                    snapshot_revision_id=latest_rev.id if latest_rev else None,
                    is_batch_root=(node.id == page.id),
                    status="recycled",
                )

                # 下架正式版本（整棵子树已在落库回收记录前完成前置鉴权）
                if node.live:
                    UnpublishPageAction(node, user=actor).execute(skip_permission_checks=True)

                # 显式清空排期发布与取消审批流 (防止 publish_scheduled 误发)
                Revision.objects.for_instance(node).update(approved_go_live_at=None)

                # 打上原树占位回收标记
                node.is_recycled = True
                node.save(update_fields=["is_recycled"], clean=False)
                try:
                    from discovery.projection import recycle_page_discovery
                    recycle_page_discovery(node.id)
                except Exception as exc:
                    logger.debug("Failed to sync recycle to discovery for %s: %s", node.id, exc)

                # 登记 Wagtail 官方专用回收操作审计日志
                try:
                    from wagtail.models import PageLogEntry
                    user = actor if getattr(actor, "is_authenticated", False) else None
                    PageLogEntry.objects.log_action(
                        instance=node,
                        action="myblog.recycle",
                        user=user,
                        data={"batch_id": str(batch.batch_id)},
                    )
                except Exception as log_exc:
                    logger.debug("Failed to log recycle action for %s: %s", node.id, log_exc)

            # 写入事务性 Outbox 任务事件
            OutboxEvent.objects.create(
                event_type="page.recycled",
                page_id=page.id,
                revision_id=page.live_revision_id,
                payload={"batch_id": str(batch.batch_id), "count": len(all_nodes)},
            )

            try:
                from content_lifecycle.public_access import bump_public_access_epoch
                bump_public_access_epoch()
                from discovery.models import ContentDiscoveryEpoch
                ContentDiscoveryEpoch.increment_epoch()
            except Exception:
                pass

        # 保持调用方实例与成功结果一致；异常时不要提前改变调用方的内存状态。
        if hasattr(requested_page, "is_recycled"):
            requested_page.is_recycled = True
        return batch

    @classmethod
    def plan_restore(cls, batch_id: UUID | str) -> dict[str, Any]:
        """
        【核心算法 2】：评估恢复冲突与推演预检（Plan Restore 演练机制）。

        【教学点】：
        当用户在几天甚至几周后点击“一键恢复”时，原来的树形环境可能已经发生了剧烈变化！
        在真正执行写库前，必须进行 Dry-Run 预检推演：
        - 冲突 1：父节点异常（parent_missing_or_recycled）。原父页面也被删了，子页面恢复到哪里去？
        - 冲突 2：URL 路径冲突（slug_collision）。在原位置下，别人后来新建了一篇同 slug 名字的文章，怎么恢复？

        【参数与变量解析】：
        - batch_id (UUID | str): 待恢复的回收批次 UUID；
        - entries (list[RecycleEntry]): 按“由浅入深 (original_depth ASC)”排序的快照列表（确保先恢复父级再恢复子级）；
        - conflicts (list[dict]): 扫描出的冲突列表。若为空说明可以零阻碍直接一键恢复；若不为空则引导用户改名或重选父节点；
        - suggested_slug: 当发生 slug 碰撞时，系统自动推导生成的候选安全别名（例如 "slug-restored"）。
        """
        batch = RecycleBatch.objects.get(batch_id=batch_id)
        entries = list(batch.entries.order_by("original_depth", "sibling_order"))
        conflicts = []
        entry_summaries = []

        for entry in entries:
            try:
                page = Page.objects.get(id=entry.page_id).specific
            except Page.DoesNotExist:
                conflicts.append({
                    "page_id": entry.page_id,
                    "type": "page_not_found",
                    "message": f"页面 ID={entry.page_id} 已在底层被意外物理删除，无法恢复。",
                })
                continue

            # 1. 检查父节点状态
            parent = None
            if entry.parent_id:
                try:
                    parent = Page.objects.get(id=entry.parent_id).specific
                    if getattr(parent, "is_recycled", False):
                        # 若父节点也在本批次中，不属于冲突（会随批次先恢复）
                        if not any(e.page_id == parent.id for e in entries):
                            conflicts.append({
                                "page_id": entry.page_id,
                                "type": "parent_missing_or_recycled",
                                "message": f"原父节点 '{parent.title}' 处于回收站中，必须先恢复父级页面或指定新父级。",
                            })
                except Page.DoesNotExist:
                    conflicts.append({
                        "page_id": entry.page_id,
                        "type": "parent_missing_or_recycled",
                        "message": f"原父节点 ID={entry.parent_id} 已不存在，必须为根页面指定新的父节点。",
                    })

            # 2. 检查 slug 占用冲突
            if parent and not getattr(parent, "is_recycled", False):
                recycled_ids = set(
                    RecycleEntry.objects.filter(status__in=["recycled", "restoring"]).values_list("page_id", flat=True)
                )
                sibling_slugs = parent.get_children().exclude(id=page.id).exclude(
                    id__in=recycled_ids
                ).values_list("slug", flat=True)
                if entry.original_slug in sibling_slugs:
                    conflicts.append({
                        "page_id": entry.page_id,
                        "type": "slug_collision",
                        "message": f"原父节点下已有同名页面 '{entry.original_slug}'，请提供 slug_overrides 改名恢复。",
                        "suggested_slug": f"{entry.original_slug}-restored",
                    })

            entry_summaries.append({
                "page_id": entry.page_id,
                "title": page.title,
                "slug": entry.original_slug,
                "parent_id": entry.parent_id,
                "is_batch_root": entry.is_batch_root,
                "original_depth": entry.original_depth,
            })

        return {
            "batch_id": str(batch.batch_id),
            "root_page_title": batch.root_page_title,
            "can_restore_directly": len(conflicts) == 0,
            "conflicts": conflicts,
            "entries": entry_summaries,
        }

    @classmethod
    def restore_page_or_subtree(
        cls,
        batch_id: UUID | str,
        actor: Any = None,
        slug_overrides: dict[Any, str] | None = None,
        target_parent_id: int | None = None,
        *,
        system_authorized: bool = False,
    ) -> dict[str, Any]:
        """
        【核心算法 3】：精准恢复单页或整棵子树到原树物理位置。

        【教学点与四大安全准则】：
        1. 零未解冲突容忍：若存在未解决的冲突，严格抛出 ValidationError 拒绝盲目恢复；
        2. 严格恢复为未发布草稿态（Draft-Only 铁律）：
           恢复后的页面强制保持 live=False、has_unpublished_changes=True、live_revision=None，
           绝不允许恢复瞬间直接自动发布到互联网，必须由编辑者人工核验后再手动点击发布；
        3. 历史链条完整性：不篡改历史 Revision 和 Mongo 版本，而是生成全新的 "myblog.restore_draft" 修订记录；
        4. Argon [B-01] 树形移动保护：若由于改名需要移动树节点，先在内存中更新 slug (clean=False) 再执行 move，
           防止触发 Wagtail 原生针对旧 slug 的误报冲突崩溃。

        【参数与变量解析】：
        - batch_id: 批次 UUID；
        - actor: 执行恢复的操作人实体；
        - slug_overrides: 冲突改名映射字典 {page_id: "new-safe-slug"}；
        - target_parent_id: 当原父节点遗失时指定的新父页面 ID；
        - restored_pages: 成功恢复的页面信息清单。
        """
        slug_overrides = slug_overrides or {}

        disable_recycled_snapshot_for_request()
        with content_mutation_guard(timeout_seconds=3):
            try:
                batch = RecycleBatch.objects.select_for_update().get(batch_id=batch_id)
            except RecycleBatch.DoesNotExist:
                raise ValidationError("目标回收批次不存在")

            if batch.status == "purged":
                raise ValidationError("该批次已被彻底销毁，不可恢复！")
            if batch.status != "recycled":
                raise ValidationError("该批次不处于已回收状态，禁止重复恢复！")
            if not batch.entries.exists():
                raise ValidationError("该批次无有效条目，不可恢复！")

            if not system_authorized:
                if not actor or not getattr(actor, "is_authenticated", False) or not getattr(actor, "is_active", False):
                    raise PermissionDenied("必须由已登录且有效的操作人执行页面恢复操作。")
                try:
                    root_p = Page.objects.get(id=batch.root_page_id).specific
                    from content_lifecycle.permissions import can_restore_recycled_page
                    if not can_restore_recycled_page(actor, root_p, batch):
                        raise PermissionDenied("当前用户无权恢复此回收批次（非本人批次或权限已被撤销）。")
                    if not getattr(actor, "is_superuser", False):
                        if target_parent_id:
                            dest_parent = Page.objects.get(id=target_parent_id).specific
                            if not dest_parent.permissions_for_user(actor).can_add_subpage():
                                raise PermissionDenied("当前用户无权将页面恢复到目标父栏目下。")
                except Page.DoesNotExist:
                    pass

            plan = cls.plan_restore(batch_id)
            # 若存在未解决的冲突，拒绝盲目执行
            unresolved_conflicts = []
            for c in plan["conflicts"]:
                pid = c["page_id"]
                if c["type"] == "slug_collision" and (pid in slug_overrides or str(pid) in slug_overrides):
                    continue
                if c["type"] == "parent_missing_or_recycled" and target_parent_id:
                    continue
                unresolved_conflicts.append(c)

            if unresolved_conflicts:
                raise ValidationError(f"存在未处置的恢复冲突: {unresolved_conflicts}")

            entries = list(batch.entries.order_by("original_depth", "sibling_order"))
            restored_pages = []

            for entry in entries:
                page = Page.objects.get(id=entry.page_id).specific
                resolved_slug = slug_overrides.get(entry.page_id) or slug_overrides.get(str(entry.page_id)) or entry.original_slug

                # 确定目标父节点
                if entry.is_batch_root and target_parent_id:
                    parent = Page.objects.get(id=target_parent_id).specific
                    requires_move = (parent.id != entry.parent_id)
                else:
                    parent = Page.objects.get(id=entry.parent_id).specific
                    requires_move = False

                # 深度防碰撞校验：校验 resolved_slug 是否被目标父节点下的其他非回收兄弟页面占用
                recycled_ids = set(
                    RecycleEntry.objects.filter(status__in=["recycled", "restoring"]).values_list("page_id", flat=True)
                )
                is_occupied = parent.get_children().exclude(id=page.id).exclude(
                    id__in=recycled_ids
                ).filter(slug=resolved_slug).exists()
                if is_occupied:
                    raise ValidationError(f"指定的替代路径名称 '{resolved_slug}' 已被其他页面占用，请重新指定！")

                # 回收快照存在性与完整性严格校验 (Fail-Closed)
                snapshot_obj = None
                if entry.snapshot_revision_id:
                    snapshot_rev = Revision.objects.filter(id=entry.snapshot_revision_id).first()
                    if not snapshot_rev:
                        raise ValidationError(f"页面 ID={entry.page_id} 核心回收快照已损坏或丢失，拒绝恢复！")
                    guard_draft_trial_action(page, "restore", revision=snapshot_rev)
                    try:
                        snapshot_obj = snapshot_rev.as_object()
                    except Exception as exc:
                        raise ValidationError(f"页面 ID={entry.page_id} 核心回收快照正文读取失败: {exc}")
                else:
                    from content_lifecycle.models import CustomBasePage
                    if entry.was_live or isinstance(page, CustomBasePage):
                        raise ValidationError(f"页面 ID={entry.page_id} 核心回收快照已损坏或丢失，拒绝恢复！")

                # 关键修复 [B-01]：若需要树移动且修改了 slug，先在当前节点赋新 slug (clean=False)，
                # 避免 move() 内部校验旧 slug 导致 ValidationError 崩溃！
                if requires_move:
                    if hasattr(page, "can_move_to") and not page.can_move_to(parent):
                        raise ValidationError(f"页面类型 '{page.__class__.__name__}' 不允许作为 '{parent.title}' 的子节点恢复！")
                    if page.slug != resolved_slug:
                        page.slug = resolved_slug
                        page.save(update_fields=["slug"], clean=False)
                    page.move(parent, pos="last-child")
                    page = Page.objects.get(id=entry.page_id).specific
                else:
                    page.slug = resolved_slug

                guard_draft_trial_action(page, "restore", include_live=True)

                # 恢复为绝对安全的未发布草稿态
                page.is_recycled = False
                page.live = False
                page.live_revision = None
                page.has_unpublished_changes = True
                page.go_live_at = None
                page.expire_at = None
                page.expired = False
                page.locked = False

                # 显式重算 URL path 并先将主表与所有子表落库
                old_url_path = page.url_path
                page.set_url_path(parent)
                page.save(clean=False)
                if old_url_path != page.url_path:
                    page._update_descendant_url_paths(old_url_path, page.url_path)

                from wagtail.log_actions import registry
                log_act = "myblog.restore_draft"
                if not registry.action_exists(log_act):
                    log_act = "wagtail.revert"

                # 方案 A 恢复关键闭环：从回收快照 Revision 完整同步标量字段与关系子表 (H-02)
                if snapshot_obj is not None:
                    for attr in [
                        "title", "draft_title", "seo_title", "search_description", "show_in_menus",
                        "intro", "body", "summary", "project_status", "featured_image_id",
                        "started_on", "completed_on", "authored_on", "demo_url", "repo_url",
                        "primary_language", "license_name", "star_count",
                        "topic_id", "difficulty", "estimated_minutes", "last_reviewed_at",
                    ]:
                        if hasattr(snapshot_obj, attr):
                            setattr(page, attr, getattr(snapshot_obj, attr))

                    if hasattr(snapshot_obj, "tags") and hasattr(page, "tags"):
                        try:
                            tag_names = [t.name for t in snapshot_obj.tags.all()]
                            page.tags.set(tag_names)
                        except Exception:
                            pass

                    if hasattr(snapshot_obj, "authors") and hasattr(page, "authors"):
                        try:
                            author_items = []
                            for a in snapshot_obj.authors.all():
                                person = getattr(a, "person", None)
                                role = getattr(a, "role", "")
                                sort_order = getattr(a, "sort_order", 0)
                                if person:
                                    rel_cls = a.__class__
                                    author_items.append(
                                        rel_cls(page=page, person=person, role=role, sort_order=sort_order, pk=None)
                                    )
                            page.authors.set(author_items)
                        except Exception:
                            pass

                    if hasattr(snapshot_obj, "gallery_images") and hasattr(page, "gallery_images"):
                        try:
                            gallery_items = []
                            for g in snapshot_obj.gallery_images.all():
                                img = getattr(g, "image", None)
                                if img:
                                    rel_cls = g.__class__
                                    gallery_items.append(
                                        rel_cls(
                                            page=page,
                                            image=img,
                                            caption=getattr(g, "caption", ""),
                                            sort_order=getattr(g, "sort_order", 0),
                                            pk=None,
                                        )
                                    )
                            page.gallery_images.set(gallery_items)
                        except Exception:
                            pass

                    if hasattr(snapshot_obj, "related_guides") and hasattr(page, "related_guides"):
                        try:
                            rel_items = []
                            for rg in snapshot_obj.related_guides.all():
                                rel_page = getattr(rg, "related_page", None)
                                if rel_page:
                                    rel_cls = rg.__class__
                                    rel_items.append(
                                        rel_cls(
                                            page=page,
                                            related_page=rel_page,
                                            sort_order=getattr(rg, "sort_order", 0),
                                            pk=None,
                                        )
                                    )
                            page.related_guides.set(rel_items)
                        except Exception:
                            pass

                    page.save(clean=False)

                # 生成全新的未发布草稿版本
                page.save_revision(
                    user=actor,
                    approved_go_live_at=None,
                    changed=True,
                    log_action=log_act,
                    clean=False,
                )

                # 更新条目状态
                entry.status = "active"
                entry.save(update_fields=["status"])

                restored_pages.append({
                    "page_id": page.id,
                    "title": page.title,
                    "slug": page.slug,
                    "url_path": page.url_path,
                    "live": page.live,
                    "has_unpublished_changes": page.has_unpublished_changes,
                })

            # 更新批次状态为已恢复
            batch.status = "restored"
            batch.save(update_fields=["status"])

            try:
                from content_lifecycle.public_access import bump_public_access_epoch
                bump_public_access_epoch()
                from discovery.models import ContentDiscoveryEpoch
                ContentDiscoveryEpoch.increment_epoch()
            except Exception:
                pass

            # 写入事务性 Outbox 事件
            OutboxEvent.objects.create(
                event_type="page.restored",
                page_id=batch.root_page_id,
                payload={"batch_id": str(batch.batch_id), "restored_count": len(restored_pages)},
            )

            return {
                "status": "success",
                "batch_id": str(batch.batch_id),
                "restored_pages": restored_pages,
            }

    @classmethod
    def purge_page_or_subtree(cls, page_id: int, actor: Any = None, batch_id: Any = None, *, system_authorized: bool = False) -> dict[str, Any]:
        """
        【核心算法 4】：受控永久销毁单页或整棵子树（Purge 彻底物理销毁）。

        【教学点与不可逆物理清理】：
        当页面在回收站中度过了 30 天保留期，或管理员明确授权“彻底销毁”时调用：
        1. 强互斥锁守护：在 content_mutation_guard(timeout_seconds=3) 内执行，排他锁定全局操作锁；
        2. 事务性 Outbox 保证：在同一个本地事务中将状态置为 purged，并写入 page.purged 事件（携带 document_uuid）；
        3. 跨存储异步抹除：稍后由 OutboxProcessor 负责调用 MongoContentStore.purge_document_versions()，
           物理清空外部 MongoDB 中的所有不可变正文快照，并级联清理媒体引用表；
        4. 本地数据库硬删除：调用 Wagtail 原生 node.delete(allow_physical_purge=True) 执行物理抹除。
        """
        disable_recycled_snapshot_for_request()
        with content_mutation_guard(timeout_seconds=3):
            if not system_authorized:
                if (
                    not actor
                    or not getattr(actor, "is_authenticated", False)
                    or not getattr(actor, "is_active", False)
                    or not getattr(actor, "is_superuser", False)
                ):
                    raise PermissionDenied("彻底物理销毁（Purge）仅限超级管理员执行。")

            if batch_id:
                batch = RecycleBatch.objects.select_for_update().filter(batch_id=batch_id).first()
                if not batch or batch.status != "recycled":
                    raise ValidationError("该批次不处于已回收状态，旧销毁链接已失效")

            try:
                page = Page.objects.get(id=page_id).specific
            except Page.DoesNotExist:
                return {"status": "not_found", "page_id": page_id}

            # 安全守卫：未回收的活动页面禁止直接永久销毁
            if not page.is_recycled:
                raise PermissionDenied("未移入回收站的活动页面禁止直接永久销毁，必须先移入回收站！")

            from discovery.models import PublishedSearchDocument

            descendants = list(page.get_descendants().select_related())
            all_nodes = [page] + [d.specific for d in descendants]
            for node in all_nodes:
                guard_draft_trial_action(node, "purge", include_history=True)
            purged_summaries = []

            from content_lifecycle.models import authorize_physical_purge

            with authorize_physical_purge():
                for node in reversed(all_nodes):
                    nid = node.id
                    doc_uuid = str(getattr(node, "document_uuid", ""))

                    # 1. 写入事务性 Outbox 事件，触发 MongoDB 异步全版本销毁
                    OutboxEvent.objects.create(
                        event_type="page.purged",
                        page_id=nid,
                        payload={"document_uuid": doc_uuid, "title": node.title},
                    )

                    # 2. 清理搜索副本、回收站快照条目与媒体引用记录
                    PublishedSearchDocument.objects.filter(page_id=nid).delete()
                    RecycleEntry.objects.filter(page_id=nid).delete()
                    try:
                        from media_library.models import MediaReferenceRecord
                        MediaReferenceRecord.objects.filter(page_id=nid).delete()
                    except Exception:
                        pass

                    # 3. 物理执行 Wagtail ORM 删除
                    node.delete(allow_physical_purge=True)
                    purged_summaries.append({"page_id": nid, "document_uuid": doc_uuid})

            purged_ids = [n["page_id"] for n in purged_summaries]
            RecycleBatch.objects.filter(root_page_id__in=purged_ids, status="recycled").update(status="purged")

            if purged_ids:
                try:
                    from content_lifecycle.public_access import bump_public_access_epoch
                    bump_public_access_epoch()
                    from discovery.models import ContentDiscoveryEpoch
                    ContentDiscoveryEpoch.increment_epoch()
                except Exception:
                    pass
                from analytics.settlement import on_pages_purged
                transaction.on_commit(lambda ids=list(purged_ids): on_pages_purged(ids))

            return {
                "status": "success",
                "purged_count": len(purged_summaries),
                "nodes": purged_summaries,
            }


def maybe_trigger_expired_recycle_purge(*, force: bool = False, days: int = 30, limit: int = 3) -> int:
    """
    非 24 小时开机环境保底清理器：
    带 6 小时冷却锁（cache.add NX），每次最多受控物理销毁 limit 个超过 30 天的回收批次并推进 Outbox。
    """
    from django.core.cache import cache
    from external_content.outbox import OutboxProcessor

    if not force:
        try:
            if not cache.add("recycle:auto_purge_cooldown", "1", timeout=6 * 3600):
                return 0
        except Exception:
            return 0

    cutoff = timezone.now() - timedelta(days=days)
    expired_batches = list(
        RecycleBatch.objects.filter(status="recycled", recycled_at__lte=cutoff)
        .order_by("recycled_at")[:limit]
    )
    if not expired_batches:
        return 0

    purged = 0
    for batch in expired_batches:
        try:
            RecycleService.purge_page_or_subtree(
                page_id=batch.root_page_id,
                actor=None,
                batch_id=batch.batch_id,
                system_authorized=True,
            )
            purged += 1
        except Exception as exc:
            logger.warning("Auto purge expired batch %s failed: %s", batch.batch_id, exc)

    try:
        OutboxProcessor.process_pending_events(batch_size=50)
    except Exception as exc:
        logger.warning("Auto purge outbox processing warning: %s", exc)
    return purged
