"""
受控媒体删除视图与批量删除预检辅助模块。

目的（零修改 Wagtail 源码）：
1. 修复 MEDIA-REF-01 pre_delete 抛出 PermissionDenied 被 Wagtail 吞掉并误报“没有权限访问”的问题；
2. 区分“活动/最新草稿/排期/回收站快照引用”与“仅历史旧版本引用”；
3. 仅对启用态超级管理员开放受控强删：仅历史旧版本可直接放行并清理失效引用；
   仍被活动版本引用时展示明确二次确认页，确认后审计并清理 MediaReferenceRecord 后删除
   （底层存储文件仍由 storage.delete() 拦截保留待对账）。
"""

from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from wagtail.admin import messages
from wagtail.documents.views import documents as wagtail_doc_views
from wagtail.images.views import images as wagtail_img_views

from media_library.references import MediaReferenceTracker
from media_library.signals import allow_superuser_force_media_delete


def is_superuser_actor(user) -> bool:
    return bool(user and user.is_authenticated and user.is_active and user.is_superuser)


def classify_media_references(objects):
    """
    将待删除媒体对象按 MediaReferenceRecord 引用类别分为三组：
    - unreferenced: 无引用
    - history_only: 仅被已淘汰的非线上、非最新、非排期、非回收站历史旧版本引用
    - active_blocked: 至少存在一处活动/最新草稿/排期/回收站快照/已删遗留页引用
    """
    unreferenced = []
    history_only = []
    active_blocked = []
    for obj in objects:
        public_id = getattr(obj, "public_id", None)
        if not public_id:
            unreferenced.append({"obj": obj, "details": [], "message": ""})
            continue
        can_delete, _, details = MediaReferenceTracker.check_asset_references(public_id)
        if can_delete:
            unreferenced.append({"obj": obj, "details": [], "message": ""})
            continue
        entry = {
            "obj": obj,
            "details": details,
            "message": MediaReferenceTracker.format_reference_block_message(details),
        }
        if all(d.get("is_history_only") for d in details):
            history_only.append(entry)
        else:
            active_blocked.append(entry)
    return unreferenced, history_only, active_blocked


def render_force_delete_confirm(request, active_items, history_items, *, action_url: str, cancel_url: str):
    """渲染超级管理员强删受引用媒体的二次确认页面。"""
    return render(
        request,
        "media_library/admin/confirm_force_delete.html",
        {
            "active_items": active_items,
            "history_items": history_items,
            "action_url": action_url,
            "cancel_url": cancel_url,
            "page_title": "确认强制删除受引用媒体",
        },
    )


def _format_success_summary(deleted_count: int, cleared_refs: int, label: str = "媒体") -> str:
    if cleared_refs:
        return f"已强制删除 {deleted_count} 项{label}，并同步清理 {cleared_refs} 条关联引用记录（底层存储文件已保留待对账）。"
    return f"已删除 {deleted_count} 项{label}。"


def handle_media_bulk_delete(request, objects, bulk_action):
    """
    供 before_bulk_action 钩子调用的受控批量删除拦截器。
    返回 HttpResponse 表示已接管处理；返回 None 表示交由 Wagtail 原生流程继续执行。
    """
    items = list(objects)
    if not items:
        return None

    unreferenced, history_only, active_blocked = classify_media_references(items)
    if not history_only and not active_blocked:
        return None

    if not is_superuser_actor(request.user):
        first_msg = (active_blocked or history_only)[0]["message"]
        if len(active_blocked) + len(history_only) > 1:
            first_msg = f"批量删除已取消：共 {len(active_blocked) + len(history_only)} 项媒体仍被引用。首项原因：{first_msg}"
        messages.error(request, first_msg)
        return redirect(bulk_action.next_url)

    if active_blocked and request.POST.get("force_delete_confirm") != "1":
        return render_force_delete_confirm(
            request,
            active_items=active_blocked,
            history_items=history_only,
            action_url=request.get_full_path(),
            cancel_url=bulk_action.next_url,
        )

    reason = "admin_bulk_force_delete" if active_blocked else "admin_bulk_history_only_delete"
    cleared_refs = sum(len(x["details"]) for x in active_blocked + history_only)
    pks = [obj.pk for obj in items]
    model_cls = bulk_action.model
    with transaction.atomic(), allow_superuser_force_media_delete(request.user, reason=reason):
        model_cls.objects.filter(pk__in=pks).delete()

    label = model_cls._meta.verbose_name or "媒体"
    msg = _format_success_summary(len(items), cleared_refs, label=label)
    if active_blocked:
        messages.warning(request, msg)
    else:
        messages.success(request, msg)
    return redirect(bulk_action.next_url)


class _ControlledSingleMediaDeleteMixin:
    """单图/单文档删除视图通用保护与超管强删封装（零修改 Wagtail 源码）。"""

    def _redirect_blocked_url(self):
        return reverse(self.index_url_name)

    def form_valid(self, form):
        public_id = getattr(self.object, "public_id", None)
        if not public_id:
            return super().form_valid(form)

        can_delete, _, details = MediaReferenceTracker.check_asset_references(public_id)
        if can_delete:
            return super().form_valid(form)

        block_msg = MediaReferenceTracker.format_reference_block_message(details)
        if not is_superuser_actor(self.request.user):
            messages.error(self.request, block_msg)
            return redirect(self._redirect_blocked_url())

        is_history_only = all(d.get("is_history_only") for d in details)
        entry = {"obj": self.object, "details": details, "message": block_msg}
        if not is_history_only and self.request.POST.get("force_delete_confirm") != "1":
            return render_force_delete_confirm(
                self.request,
                active_items=[entry],
                history_items=[],
                action_url=self.request.get_full_path(),
                cancel_url=self._redirect_blocked_url(),
            )

        reason = "admin_single_history_only_delete" if is_history_only else "admin_single_force_delete"
        with transaction.atomic(), allow_superuser_force_media_delete(self.request.user, reason=reason):
            response = super().form_valid(form)

        # 提示已同步清理引用记录数量（保留 Wagtail 原生删除成功提示之外的补充说明）
        notice = f"已同步清理该{self.model._meta.verbose_name}的 {len(details)} 条引用记录（底层存储文件已保留待对账）。"
        if is_history_only:
            messages.info(self.request, notice)
        else:
            messages.warning(self.request, notice)
        return response


class ControlledImageDeleteView(_ControlledSingleMediaDeleteMixin, wagtail_img_views.DeleteView):
    """受控单张图片删除视图。"""


class ControlledDocumentDeleteView(_ControlledSingleMediaDeleteMixin, wagtail_doc_views.DeleteView):
    """受控单个文档删除视图。"""
