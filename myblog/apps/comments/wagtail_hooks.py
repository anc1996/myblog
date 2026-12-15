"""
comments.wagtail_hooks
Wagtail 8.1 评论审核控制台钩子 (C-06 契约)。

落实后台安全隔离：
1. 剪除原生 add/edit/delete/copy 路由，杜绝后台直接修改用户原文或物理硬删；
2. 标题点击平滑导向只读 inspect 详情页；
3. 挂载受控的 approve、reject、hide 与批量审核 bulk_moderate 动作；
4. 注册独立权限 comments.moderate_comment。
"""

import html
import logging
from django.contrib.admin.utils import quote
from django.db.models import Count, Q
from django.http import HttpResponseNotAllowed, JsonResponse
from django.urls import path, reverse
from django.shortcuts import get_object_or_404, redirect
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone
from django.utils.html import format_html
from django.utils.functional import cached_property
from django.utils.safestring import mark_safe
from wagtail import hooks
from wagtail.admin import messages
from wagtail.admin.admin_url_finder import ModelAdminURLFinder
from wagtail.admin.menu import MenuItem
from wagtail.admin.ui.tables import Column
from wagtail.admin.utils import get_valid_next_url_from_request
from wagtail.admin.viewsets.model import ModelViewSet
from wagtail.admin.views import generic
from wagtail.admin.views.generic import history as generic_history
from wagtail.admin.widgets import Button
from wagtail.models import Page

from analytics.permissions import can_view_page_analytics
from myblog.admin_page_links import page_content_links, page_listing_return_url, safe_admin_next_url

from .access import (
    can_user_access_page_comment_settings,
    can_user_manage_guest_comments,
)
from .models import Comment, CommentVersion, CommentReviewAction, PageCommentSettings
from .services import CommentService


def _get_comment_page_type_entries() -> list[dict[str, str]]:
    """从 TypeAdapter 注册表动态收集支持评论的页面类型，零具体 Page 类硬编码。"""
    from discovery.facets import get_type_display_label
    from discovery.registry import list_type_adapters, resolve_adapter_model

    preferred_order = {"blog_page": 0, "guide": 1, "project": 2}
    entries: list[tuple[int, str, dict[str, str]]] = []
    for adapter in list_type_adapters():
        model_cls = resolve_adapter_model(adapter)
        if model_cls is None or not getattr(model_cls, "supports_comments", False):
            continue
        tk = adapter.type_key
        label = get_type_display_label(tk)
        if label == tk:
            label = str(getattr(model_cls._meta, "verbose_name", tk))
        entries.append((
            preferred_order.get(tk, 50),
            tk,
            {
                "key": tk,
                "label": label,
                "app_label": model_cls._meta.app_label,
                "model_name": model_cls._meta.model_name,
            },
        ))
    entries.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in entries]

logger = logging.getLogger(__name__)


def format_current_safe_html(obj: Comment):
    """格式化当前公开生效版本正文"""
    if obj.approved_version_id:
        ver = CommentVersion.objects.filter(id=obj.approved_version_id).first()
        if ver:
            return mark_safe(
                f"<div class='comment-inspect-card comment-inspect-card--approved'>"
                f"<div class='comment-inspect-meta'>当前已公开生效版本 V{ver.version_number}</div>"
                f"<div class='comment-body-html' data-code-highlight>{ver.safe_html}</div>"
                f"</div>"
            )
    return "（当前尚无已生效公开版本）"


def format_pending_raw_content(obj: Comment):
    """格式化待审新版本正文（SEC-01：强制 html.escape 转义防 XSS）"""
    if obj.pending_version_id:
        ver = CommentVersion.objects.filter(id=obj.pending_version_id).first()
        if ver:
            escaped_raw = html.escape(ver.raw_content, quote=True)
            risk_html = ""
            if ver.risk_reasons:
                reasons_text = html.escape(", ".join(str(r) for r in ver.risk_reasons), quote=True)
                risk_html = f"<p class='comment-inspect-risk'>风控触发标记：{reasons_text}</p>"
            return mark_safe(
                f"<div class='comment-inspect-card comment-inspect-card--pending'>"
                f"<div class='comment-inspect-meta'><strong>待审版本 V{ver.version_number} 渲染预览</strong>（批准后前台将展示此安全效果）</div>"
                f"<div class='comment-body-html' data-code-highlight>{ver.safe_html}</div>"
                f"<details class='comment-inspect-raw-details' open>"
                f"<summary>待审版本 V{ver.version_number} 原始文本（已严格转义防 XSS）</summary>"
                f"<pre class='comment-inspect-raw-pre'>{escaped_raw}</pre>"
                f"</details>"
                f"{risk_html}</div>"
            )
    return "（无待审修改）"


class CommentViewPermissionMixin:
    """允许具备 comments.moderate_comment 或 comments.view_comment 权限的用户访问评论后台只读/审核视图"""

    def user_has_any_permission(self, permissions):
        user = self.request.user
        if user.is_superuser or user.has_perm("comments.moderate_comment") or user.has_perm("comments.view_comment"):
            return True
        return super().user_has_any_permission(permissions)


class CommentIndexView(CommentViewPermissionMixin, generic.IndexView):
    """定制评论管理列表：标题链接指向 inspect 只读页，提供操作按钮"""
    template_name = "comments/admin/comment_index.html"
    results_template_name = "comments/admin/comment_index_results.html"

    def get_add_url(self):
        return None

    def get_edit_url(self, instance):
        return None

    def get_delete_url(self, instance):
        return None

    def get_copy_url(self, instance):
        return None

    @cached_property
    def locked_page(self):
        page_id = self.request.GET.get("page_id", "")
        if not (page_id.isascii() and page_id.isdecimal() and len(page_id) <= 19):
            return None
        page = Page.objects.filter(pk=int(page_id)).specific().first()
        if page is None:
            return None
        user = self.request.user
        permissions = page.permissions_for_user(user)
        # Global comment review alone does not grant access to another author's page.
        if (
            user.is_superuser
            or user.has_perm("comments.govern_comment_globally")
            or "change" in permissions.permissions
            or permissions.can_edit()
            or permissions.can_publish()
        ):
            return page
        return None

    def filter_to_locked_page(self, queryset):
        if not self.request.GET.get("page_id"):
            return queryset
        if self.locked_page is None:
            return queryset.none()
        return queryset.filter(page_id=self.locked_page.pk)

    def get_queryset(self):
        qs = super().get_queryset().select_related(
            "page",
            "author",
            "latest_version",
            "approved_version",
            "pending_version",
        )
        page_type = self.request.GET.get("page_type", "all")
        type_entries = {e["key"]: e for e in _get_comment_page_type_entries()}
        if page_type in type_entries:
            entry = type_entries[page_type]
            qs = qs.filter(
                page__content_type__app_label=entry["app_label"],
                page__content_type__model=entry["model_name"],
            )

        qs = self.filter_to_locked_page(qs)

        if self.request.GET.get("pending_queue") == "1":
            qs = qs.filter(Q(pending_version__isnull=False) | Q(status="pending"))

        author_key = self.request.GET.get("author_key")
        if author_key:
            qs = qs.filter(Q(author_subject_key=author_key) | Q(author__username=author_key))

        ip = self.request.GET.get("ip")
        if ip:
            qs = qs.filter(ip_address=ip)

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base_qs = self.filter_to_locked_page(Comment.objects.all())
        next_url = safe_admin_next_url(self.request.GET.get("next"))

        context["current_page_type"] = self.request.GET.get("page_type", "all")
        context["current_page_id"] = self.request.GET.get("page_id", "")
        context["admin_next_url"] = next_url
        if self.locked_page is not None:
            page = self.locked_page
            context.update(
                locked_page_title=page.title,
                page_listing_url=page_listing_return_url(page, next_url),
                **page_content_links(page, self.request.user),
            )
            if can_view_page_analytics(self.request.user, page):
                context["page_analytics_url"] = reverse(
                    "analytics_admin_page_drawer",
                    args=[page.pk],
                    query={"next": next_url} if next_url else None,
                )
        context["current_author_key"] = self.request.GET.get("author_key", "")
        context["current_ip"] = self.request.GET.get("ip", "")
        context["current_status"] = self.request.GET.get("status", "")
        context["current_pending_queue"] = self.request.GET.get("pending_queue") == "1"
        type_entries = _get_comment_page_type_entries()
        agg_kwargs = {
            "all": Count("id"),
            "pending": Count("id", filter=Q(pending_version__isnull=False) | Q(status="pending")),
        }
        for entry in type_entries:
            agg_kwargs[f"ct_{entry['key']}"] = Count(
                "id",
                filter=Q(
                    page__content_type__app_label=entry["app_label"],
                    page__content_type__model=entry["model_name"],
                ),
            )
        agg = base_qs.aggregate(**agg_kwargs)
        tab_counts = {
            "all": agg["all"] or 0,
            "pending": agg["pending"] or 0,
        }
        page_type_tabs = []
        for entry in type_entries:
            cnt = agg.get(f"ct_{entry['key']}") or 0
            tab_counts[entry["key"]] = cnt
            page_type_tabs.append({
                "key": entry["key"],
                "label": entry["label"],
                "count": cnt,
                "is_active": context["current_page_type"] == entry["key"],
            })
        context["tab_counts"] = tab_counts
        context["page_type_tabs"] = page_type_tabs
        return context


class CommentInspectView(CommentViewPermissionMixin, generic.InspectView):
    """
    定制评论只读检查详情页。
    1. 禁用 edit/delete 链接，消除 ModelViewSet 剪除编辑/删除路由引起的 NoReverseMatch；
    2. 为计算字段提供中文标签与安全的展示方法；
    3. 展示完整版本列表与审计日志，便于管理员核对。
    """
    template_name = "comments/admin/comment_inspect.html"
    edit_url_name = None
    delete_url_name = None

    CUSTOM_FIELD_LABELS = {
        "id": "评论 ID",
        "page_display": "所属页面",
        "author_display": "作者",
        "current_safe_html": "当前公开生效正文",
        "pending_raw_content": "待审核新版本正文",
        "versions_history": "全部内容版本记录",
        "audit_history": "审核与治理审计记录",
    }

    def get_edit_url(self):
        return None

    def get_delete_url(self):
        return None

    def get_field_label(self, field_name, field):
        if field_name in self.CUSTOM_FIELD_LABELS:
            return self.CUSTOM_FIELD_LABELS[field_name]
        return super().get_field_label(field_name, field)

    def get_page_display_value(self):
        obj = self.object
        if obj.page_id and obj.page:
            comments_url = f"{reverse('comments:index')}?page_id={obj.page_id}"
            return format_html(
                '{} <span style="color:#64748b;">(Page #{})</span> '
                '<a href="{}" class="button button-small button-secondary" style="margin-left:8px;">查看该页全部评论</a>',
                obj.page.title,
                obj.page_id,
                comments_url,
            )
        return format_html(
            '{} <span style="color:#dc2626;">[页面已永久销毁]</span>',
            obj.page_title_snapshot or "未知页面",
        )

    def get_author_display_value(self):
        obj = self.object
        name = obj.author_display
        if obj.author_subject_key:
            trace_url = f"{reverse('comments:index')}?author_key={obj.author_subject_key}"
            return format_html(
                '{} <code style="margin-left:6px;">{}</code> '
                '<a href="{}" class="button button-small button-secondary" style="margin-left:8px;">全站溯源</a>',
                name,
                obj.author_subject_key,
                trace_url,
            )
        return name

    def get_current_safe_html_display_value(self):
        return format_current_safe_html(self.object)

    def get_pending_raw_content_display_value(self):
        return format_pending_raw_content(self.object)

    def get_deletion_reason_display_value(self):
        return self.object.get_deletion_reason_display() or "-"

    def get_ip_address_display_value(self):
        user = self.request.user
        if not (user.is_superuser or user.has_perm("comments.govern_comment_globally") or user.has_perm("comments.moderate_comment")):
            return "（无 IP 溯源权限）"
        if not self.object.ip_address:
            return "-"
        ip_url = f"{reverse('comments:index')}?ip={self.object.ip_address}"
        return format_html(
            '<code>{}</code> <a href="{}" class="button button-small button-secondary" style="margin-left:8px;">按 IP 溯源</a>',
            self.object.ip_address,
            ip_url,
        )

    def get_versions_history_display_value(self):
        versions = list(self.object.versions.select_related("reviewed_by").order_by("-version_number"))
        if not versions:
            return "（暂无版本记录）"
        rows = []
        for ver in versions:
            escaped_raw = html.escape(ver.raw_content, quote=True)
            reviewer = html.escape(ver.reviewed_by.username, quote=True) if ver.reviewed_by else "-"
            created = ver.created_at.strftime("%Y-%m-%d %H:%M:%S")
            status_label = html.escape(ver.get_status_display(), quote=True)
            rows.append(
                f"<div style='border:1px solid #e2e8f0;border-radius:6px;padding:10px;margin-bottom:8px;background:#fff;'>"
                f"<div style='font-size:12px;color:#475569;margin-bottom:6px;'>"
                f"<strong>V{ver.version_number}</strong> (ID={ver.id}) · 状态：{status_label} · 提交时间：{created} · 审核人：{reviewer}"
                f"</div>"
                f"<pre style='margin:0;white-space:pre-wrap;word-break:break-word;background:#f8fafc;padding:8px;border-radius:4px;'>{escaped_raw}</pre>"
                f"</div>"
            )
        return mark_safe("".join(rows))

    def get_audit_history_display_value(self):
        logs = list(CommentReviewAction.objects.filter(comment=self.object).select_related("actor").order_by("-created_at")[:20])
        if not logs:
            return "（暂无审核/治理审计记录）"
        rows = []
        for log in logs:
            actor = html.escape(log.actor.username, quote=True) if log.actor else "系统"
            action = html.escape(log.action, quote=True)
            reason = html.escape(log.reason, quote=True) if log.reason else "-"
            ts = log.created_at.strftime("%Y-%m-%d %H:%M:%S")
            ver_str = f"V{log.version_number}" if log.version_number else "-"
            rows.append(
                f"<li><code>{ts}</code> · <strong>{actor}</strong> 执行 <code>{action}</code> ({ver_str}) "
                f"[{html.escape(log.previous_status, quote=True)} → {html.escape(log.new_status, quote=True)}] · 说明：{reason}</li>"
            )
        return mark_safe(f"<ul style='margin:0;padding-left:18px;'>{''.join(rows)}</ul>")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context["can_moderate"] = user.is_superuser or user.has_perm("comments.moderate_comment")
        context["can_govern_globally"] = user.is_superuser or user.has_perm("comments.govern_comment_globally")
        return context


class CommentHistoryView(CommentViewPermissionMixin, generic_history.HistoryView):
    """定制评论历史视图：禁用 edit 链接避免 NoReverseMatch"""
    edit_url_name = None
    header_buttons = []


class CommentContentColumn(Column):
    """评论正文与来源主列：直接委派 viewset 渲染并挂稳定语义类名。"""

    def get_value(self, instance):
        return comment_viewset.content_overview(instance)


class CommentStatusColumn(Column):
    def get_value(self, instance):
        return comment_viewset.status_badge(instance)


class CommentVisibilityColumn(Column):
    def get_value(self, instance):
        return comment_viewset.visibility_badge(instance)


class CommentActionsColumn(Column):
    def get_cell_context_data(self, instance, parent_context):
        context = super().get_cell_context_data(instance, parent_context)
        request = parent_context.get("request") if parent_context else None
        user = getattr(request, "user", None)
        can_moderate = bool(
            user and (user.is_superuser or user.has_perm("comments.moderate_comment"))
        )
        context["value"] = comment_viewset.render_actions_column(instance, can_moderate=can_moderate)
        return context


class CommentViewSet(ModelViewSet):
    """Wagtail 8.1 全站评论管理与审核视图集"""
    model = Comment
    menu_label = "全站评论"
    icon = "comment-dots"
    menu_icon = "comment-dots"
    menu_order = 240
    add_to_admin_menu = True
    copy_view_enabled = False
    inspect_view_enabled = True
    index_view_class = CommentIndexView
    inspect_view_class = CommentInspectView
    history_view_class = CommentHistoryView

    list_display = [
        CommentContentColumn("content_overview", label="正文预览与来源", classname="comment-col-content"),
        CommentStatusColumn("status_badge", label="审核状态", classname="comment-col-status"),
        CommentVisibilityColumn("visibility_badge", label="前台可见", classname="comment-col-visibility"),
        CommentActionsColumn("actions_column", label="审核操作", classname="comment-col-actions"),
    ]
    list_filter = ["status", "is_publicly_visible", "created_at"]
    search_fields = [
        "author__username",
        "guest_name",
        "page_title_snapshot",
        "latest_version__raw_content",
        "pending_version__raw_content",
        "approved_version__raw_content",
    ]

    inspect_view_fields = [
        "id",
        "page_display",
        "author_display",
        "status",
        "is_publicly_visible",
        "is_pinned",
        "deletion_reason",
        "state_generation",
        "current_safe_html",
        "pending_raw_content",
        "versions_history",
        "audit_history",
        "reply_count",
        "like_count",
        "dislike_count",
        "can_edit_until",
        "ip_address",
        "created_at",
    ]

    @property
    def url_finder_class(self):
        inspect_url_name = self.get_url_name("inspect")

        class CommentAdminURLFinder(ModelAdminURLFinder):
            def construct_edit_url(self, instance):
                return reverse(inspect_url_name, args=(quote(instance.pk),))

            def get_edit_url(self, instance):
                if self.user and not (
                    self.user.is_superuser
                    or self.user.has_perm("comments.moderate_comment")
                    or self.user.has_perm("comments.view_comment")
                ):
                    return None
                return self.construct_edit_url(instance)

        return CommentAdminURLFinder

    def get_common_view_kwargs(self, **kwargs):
        view_kwargs = super().get_common_view_kwargs(**kwargs)
        view_kwargs.update({
            "add_url_name": None,
            "edit_url_name": None,
            "delete_url_name": None,
            "usage_url_name": None,
        })
        return view_kwargs

    @property
    def menu_item_class(self):
        def is_shown(_self, request):
            user = request.user
            return bool(
                user.is_superuser
                or user.has_perm("comments.moderate_comment")
                or user.has_perm("comments.view_comment")
            )

        return type(
            "CommentMenuItem",
            (MenuItem,),
            {"is_shown": is_shown},
        )

    def page_display(self, obj):
        if obj.page:
            return obj.page.title
        return f"{obj.page_title_snapshot} [页面已永久销毁]"
    page_display.short_description = "所属页面"

    def author_display(self, obj):
        return obj.author_display
    author_display.short_description = "作者"

    def content_snippet(self, obj):
        # 优先读取 get_queryset 已 select_related 的版本对象，避免列表逐行 N+1 查询。
        ver = obj.pending_version or obj.approved_version or obj.latest_version
        if ver:
            status_tag = f"[{ver.get_status_display()}] " if obj.pending_version_id else ""
            return f"{status_tag}{ver.raw_content[:60]}"
        return "（无内容）"
    content_snippet.short_description = "正文预览"

    def content_overview(self, obj):
        """突出评论正文预览与核心来源，将 ID/互动数/时间等次要字段折叠进原生 details 按需查看。"""
        ver = obj.pending_version or obj.approved_version or obj.latest_version
        raw_text = (ver.raw_content or "").strip() if ver else ""
        snippet = f"{raw_text[:120]}{'…' if len(raw_text) > 120 else ''}" if raw_text else "（无内容）"
        inspect_url = reverse(self.get_url_name("inspect"), args=(quote(obj.pk),))
        page_title = self.page_display(obj)
        author_name = self.author_display(obj)
        created_local = timezone.localtime(obj.created_at).strftime("%Y-%m-%d %H:%M") if obj.created_at else "-"

        pending_badge = (
            mark_safe('<span class="comment-inline-tag comment-inline-tag--pending">待审新版本</span> ')
            if obj.pending_version_id
            else ""
        )
        pinned_badge = (
            mark_safe(' <span class="comment-inline-tag comment-inline-tag--pinned">置顶</span>')
            if obj.is_pinned
            else ""
        )
        return format_html(
            '<div class="comment-cell-main">'
            '<a href="{inspect_url}" class="comment-body-link">{pending_badge}{snippet}</a>'
            '<div class="comment-row-source">'
            '<span class="comment-row-source__author">{author_name}</span>'
            '<span class="comment-row-source__sep" aria-hidden="true">·</span>'
            '<span class="comment-row-source__page">{page_title}</span>'
            '{pinned_badge}'
            '</div>'
            '<details class="comment-row-meta">'
            '<summary class="comment-row-meta__summary">更多信息</summary>'
            '<dl class="comment-row-meta__list">'
            '<div><dt>编号</dt><dd class="comment-num">#{comment_id}</dd></div>'
            '<div><dt>所属页面</dt><dd>{page_title}</dd></div>'
            '<div><dt>作者</dt><dd>{author_name}</dd></div>'
            '<div><dt>互动</dt><dd class="comment-num">回复 {reply_count} · 赞 {like_count}</dd></div>'
            '<div><dt>提交时间</dt><dd class="comment-num">{created_local}</dd></div>'
            '<div><dt>详情</dt><dd><a href="{inspect_url}" class="comment-row-meta__link">查看完整详情与审计</a></dd></div>'
            '</dl>'
            '</details>'
            '</div>',
            inspect_url=inspect_url,
            pending_badge=pending_badge,
            snippet=snippet,
            author_name=author_name,
            page_title=page_title,
            pinned_badge=pinned_badge,
            comment_id=obj.id,
            reply_count=obj.reply_count,
            like_count=obj.like_count,
            created_local=created_local,
        )
    content_overview.short_description = "评论正文与来源"

    def status_badge(self, obj):
        tone_map = {
            "pending": "warn",
            "active": "ok",
            "rejected": "danger",
            "hidden": "neutral",
            "deleted": "neutral",
        }
        tone = tone_map.get(obj.status, "neutral")
        return format_html(
            '<span class="comment-pill comment-pill--{tone}">{label}</span>',
            tone=tone,
            label=obj.get_status_display(),
        )
    status_badge.short_description = "审核状态"

    def visibility_badge(self, obj):
        if obj.is_publicly_visible:
            return format_html('<span class="comment-pill comment-pill--{}">{}</span>', "ok", "公开可见")
        return format_html('<span class="comment-pill comment-pill--{}">{}</span>', "neutral", "前台不可见")
    visibility_badge.short_description = "前台可见"

    def current_safe_html(self, obj):
        return format_current_safe_html(obj)
    current_safe_html.short_description = "当前公开生效正文"

    def pending_raw_content(self, obj):
        return format_pending_raw_content(obj)
    pending_raw_content.short_description = "待审核新版本正文"

    def render_actions_column(self, obj, *, can_moderate: bool = True):
        if not can_moderate:
            return format_html('<span class="comment-actions-readonly">{}</span>', "仅只读")
        actions_html = []
        if obj.pending_version_id:
            approve_url = reverse(self.get_url_name("approve"), args=[obj.id])
            reject_url = reverse(self.get_url_name("reject"), args=[obj.id])
            actions_html.append(
                format_html(
                    '<form method="POST" action="{approve_url}" class="comment-action-form">'
                    '<input type="hidden" name="csrfmiddlewaretoken" value="" class="js-csrf-token">'
                    '<input type="hidden" name="expected_version_id" value="{ver_id}">'
                    '<button type="submit" class="button button-small comment-action-btn comment-action-btn--approve">批准</button>'
                    '</form>'
                    '<form method="POST" action="{reject_url}" class="comment-action-form">'
                    '<input type="hidden" name="csrfmiddlewaretoken" value="" class="js-csrf-token">'
                    '<input type="hidden" name="expected_version_id" value="{ver_id}">'
                    '<button type="submit" class="button button-small comment-action-btn comment-action-btn--reject">驳回</button>'
                    '</form>',
                    approve_url=approve_url,
                    reject_url=reject_url,
                    ver_id=obj.pending_version_id,
                )
            )
        elif obj.status == "active":
            hide_url = reverse(self.get_url_name("hide"), args=[obj.id])
            pin_url = reverse(self.get_url_name("pin"), args=[obj.id])
            pin_text = "取消置顶" if obj.is_pinned else "置顶"
            actions_html.append(
                format_html(
                    '<form method="POST" action="{hide_url}" class="comment-action-form">'
                    '<input type="hidden" name="csrfmiddlewaretoken" value="" class="js-csrf-token">'
                    '<button type="submit" class="button button-small button-secondary comment-action-btn">下架隐藏</button>'
                    '</form>'
                    '<form method="POST" action="{pin_url}" class="comment-action-form">'
                    '<input type="hidden" name="csrfmiddlewaretoken" value="" class="js-csrf-token">'
                    '<button type="submit" class="button button-small button-secondary comment-action-btn">{pin_text}</button>'
                    '</form>',
                    hide_url=hide_url,
                    pin_url=pin_url,
                    pin_text=pin_text,
                )
            )
        if not actions_html:
            return format_html('<span class="comment-actions-empty">{}</span>', "-")
        return format_html('<div class="comment-actions-group">{}</div>', mark_safe("".join(actions_html)))

    def actions_column(self, obj):
        return self.render_actions_column(obj, can_moderate=True)
    actions_column.short_description = "审核操作"

    def get_urlpatterns(self):
        """剪除原生 add/edit/delete/copy 路由，挂载审核专用受控路由"""
        conv = self.pk_path_converter
        return [
            path("", self.index_view, name="index"),
            path("results/", self.index_results_view, name="index_results"),
            path(f"inspect/<{conv}:pk>/", self.inspect_view, name="inspect"),
            path(f"history/<{conv}:pk>/", self.history_view, name="history"),
            path(f"history-results/<{conv}:pk>/", self.history_results_view, name="history_results"),
            path(f"<int:pk>/approve/", self.approve_view, name="approve"),
            path(f"<int:pk>/reject/", self.reject_view, name="reject"),
            path(f"<int:pk>/hide/", self.hide_view, name="hide"),
            path(f"<int:pk>/pin/", self.pin_view, name="pin"),
            path("page-settings/<int:page_id>/", self.page_settings_view, name="page_settings"),
            path("page-comments/<int:page_id>/", self.page_comments_view, name="page_comments"),
            path("batch-hide/", self.batch_hide_view, name="batch_hide"),
            path("restrict-subject/", self.restrict_subject_view, name="restrict_subject"),
            path("lift-restriction/", self.lift_restriction_view, name="lift_restriction"),
        ]

    def _check_moderator_permission(self, request):
        if not (request.user.is_superuser or request.user.has_perm("comments.moderate_comment")):
            raise PermissionDenied("当前用户缺少评论审核权限 (comments.moderate_comment)。")

    def _check_global_governance_permission(self, request):
        if not (request.user.is_superuser or request.user.has_perm("comments.govern_comment_globally")):
            raise PermissionDenied("当前用户缺少全站评论治理权限 (comments.govern_comment_globally)。")

    def _redirect_back(self, request):
        next_url = get_valid_next_url_from_request(request)
        if next_url:
            return redirect(next_url)
        return redirect(self.get_url_name("index"))

    def _is_json_request(self, request):
        return (
            request.headers.get("x-requested-with") == "XMLHttpRequest"
            or request.POST.get("format") == "json"
            or request.GET.get("format") == "json"
        )

    def approve_view(self, request, pk):
        self._check_moderator_permission(request)
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        ver_id = request.POST.get("expected_version_id")
        expected_ver_id = int(ver_id) if ver_id and ver_id.isdigit() else None
        try:
            CommentService.moderate_comment(
                comment_id=pk,
                action="approve",
                reviewer=request.user,
                expected_version_id=expected_ver_id,
                require_expected_version=True,
            )
            if self._is_json_request(request):
                return JsonResponse({"status": "success", "message": f"评论 #{pk} 审核通过上线！"})
            messages.success(request, f"评论 #{pk} 已成功审核通过上线！")
        except Exception as exc:
            if self._is_json_request(request):
                return JsonResponse({"status": "error", "message": str(exc)}, status=400)
            messages.error(request, f"审核失败: {exc}")
        return self._redirect_back(request)

    def reject_view(self, request, pk):
        self._check_moderator_permission(request)
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        ver_id = request.POST.get("expected_version_id")
        expected_ver_id = int(ver_id) if ver_id and ver_id.isdigit() else None
        try:
            CommentService.moderate_comment(
                comment_id=pk,
                action="reject",
                reviewer=request.user,
                expected_version_id=expected_ver_id,
                require_expected_version=True,
            )
            if self._is_json_request(request):
                return JsonResponse({"status": "success", "message": f"评论 #{pk} 待审修改已驳回。"})
            messages.success(request, f"评论 #{pk} 的待审修改已被驳回。")
        except Exception as exc:
            if self._is_json_request(request):
                return JsonResponse({"status": "error", "message": str(exc)}, status=400)
            messages.error(request, f"驳回失败: {exc}")
        return self._redirect_back(request)

    def hide_view(self, request, pk):
        self._check_moderator_permission(request)
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        try:
            CommentService.moderate_comment(
                comment_id=pk,
                action="hide",
                reviewer=request.user,
            )
            if self._is_json_request(request):
                return JsonResponse({"status": "success", "message": f"评论 #{pk} 已下架隐藏。"})
            messages.success(request, f"评论 #{pk} 已下架隐藏。")
        except Exception as exc:
            if self._is_json_request(request):
                return JsonResponse({"status": "error", "message": str(exc)}, status=400)
            messages.error(request, f"隐藏失败: {exc}")
        return self._redirect_back(request)

    def pin_view(self, request, pk):
        self._check_moderator_permission(request)
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        try:
            comment = CommentService.toggle_pin_comment(
                comment_id=pk,
                actor=request.user,
            )
            action_str = "置顶" if comment.is_pinned else "取消置顶"
            if self._is_json_request(request):
                return JsonResponse({"status": "success", "is_pinned": comment.is_pinned, "message": f"评论 #{pk} 已{action_str}。"})
            messages.success(request, f"评论 #{pk} 已{action_str}。")
        except Exception as exc:
            if self._is_json_request(request):
                return JsonResponse({"status": "error", "message": str(exc)}, status=400)
            messages.error(request, f"置顶操作失败: {exc}")
        return self._redirect_back(request)

    def page_settings_view(self, request, page_id):
        if request.method not in ("GET", "HEAD", "POST"):
            return JsonResponse({"status": "error", "message": "Method not allowed"}, status=405)

        page = Page.objects.filter(id=page_id).first()
        if page is None:
            return JsonResponse({"status": "error", "message": "目标页面不存在"}, status=404)

        if not can_user_access_page_comment_settings(request.user, page):
            return JsonResponse({"status": "error", "message": "当前用户无权查看或修改该页面的评论设置。"}, status=403)

        can_manage_guest = can_user_manage_guest_comments(request.user, page)
        if request.method == "POST":
            has_guest_param = "allow_guest_comments" in request.POST
            if has_guest_param and not can_manage_guest:
                return JsonResponse(
                    {"status": "error", "message": "仅超级管理员、全站评论治理员或栏目主编可修改受控访客留言开关。"},
                    status=403,
                )

            allow_comments = request.POST.get("allow_comments") == "true"
            close_reason = request.POST.get("close_reason", "").strip()
            auto_moderate = request.POST.get("auto_moderate_new") == "true"
            allow_guest_val = (request.POST.get("allow_guest_comments") == "true") if has_guest_param else None

            try:
                settings_obj = CommentService.update_page_comment_settings(
                    page_id=page_id,
                    actor=request.user,
                    allow_comments=allow_comments,
                    close_reason=close_reason,
                    auto_moderate_new=auto_moderate,
                    allow_guest_comments=allow_guest_val,
                )
            except PermissionDenied as exc:
                return JsonResponse({"status": "error", "message": str(exc)}, status=403)
            except ValidationError as exc:
                return JsonResponse({"status": "error", "message": str(exc)}, status=400)

            return JsonResponse({
                "status": "success",
                "page_id": page_id,
                "allow_comments": settings_obj.allow_comments,
                "allow_guest_comments": settings_obj.allow_guest_comments,
                "close_reason": settings_obj.close_reason,
                "auto_moderate_new": settings_obj.auto_moderate_new,
                "can_manage_guest_comments": can_manage_guest,
            })

        settings_obj = PageCommentSettings.objects.filter(page_id=page_id).first()
        return JsonResponse({
            "status": "success",
            "page_id": page_id,
            "allow_comments": settings_obj.allow_comments if settings_obj else True,
            "allow_guest_comments": settings_obj.allow_guest_comments if settings_obj else False,
            "close_reason": settings_obj.close_reason if settings_obj else "",
            "auto_moderate_new": settings_obj.auto_moderate_new if settings_obj else False,
            "can_manage_guest_comments": can_manage_guest,
        })

    def page_comments_view(self, request, page_id):
        page = Page.objects.filter(id=page_id).first()
        if page is None:
            return JsonResponse({"status": "error", "message": "目标页面不存在"}, status=404)
        if not (
            can_user_access_page_comment_settings(request.user, page)
            or (
                request.user.is_authenticated
                and request.user.is_active
                and (
                    request.user.has_perm("comments.moderate_comment")
                    or request.user.has_perm("comments.view_comment")
                )
            )
        ):
            return JsonResponse({"status": "error", "message": "当前用户无权查看该页面的评论面板。"}, status=403)
        filt = request.GET.get("filter", "all")
        qs = Comment.objects.filter(page_id=page_id)
        if filt == "pending":
            qs = qs.filter(pending_version__isnull=False)
        elif filt == "active":
            qs = qs.filter(status="active", is_publicly_visible=True)

        comments = qs.select_related(
            "author", "author__member_profile", "pending_version", "approved_version"
        ).order_by("-is_pinned", "-created_at")[:50]
        items = []
        for c in comments:
            ver = c.pending_version or c.approved_version
            raw = ver.raw_content if ver else ""
            items.append({
                "id": c.id,
                "author_name": c.author_display,
                "status": c.status,
                "is_publicly_visible": c.is_publicly_visible,
                "is_pinned": c.is_pinned,
                "pending_version_id": c.pending_version_id,
                "pending_version_number": c.pending_version.version_number if c.pending_version else None,
                "content_snippet": raw[:120] if raw else "（无内容）",
                "created_at": c.created_at.strftime("%Y-%m-%d %H:%M"),
            })
        can_moderate = bool(request.user.is_superuser or request.user.has_perm("comments.moderate_comment"))
        return JsonResponse({"status": "success", "page_id": page_id, "can_moderate": can_moderate, "items": items})

    def batch_hide_view(self, request):
        try:
            self._check_global_governance_permission(request)
        except PermissionDenied as exc:
            return JsonResponse({"status": "error", "message": str(exc)}, status=403)
        if request.method != "POST":
            return JsonResponse({"status": "error", "message": "Method not allowed"}, status=405)
        c_ids = request.POST.getlist("comment_ids") or request.POST.getlist("comment_ids[]")
        if not c_ids:
            return JsonResponse({"status": "error", "message": "未选择评论"}, status=400)
        ids = [int(i) for i in c_ids if str(i).isdigit()]
        res = CommentService.batch_hide_comments(actor=request.user, comment_ids=ids)
        return JsonResponse({"status": "success", "result": res})

    def restrict_subject_view(self, request):
        try:
            self._check_global_governance_permission(request)
        except PermissionDenied as exc:
            return JsonResponse({"status": "error", "message": str(exc)}, status=403)
        if request.method != "POST":
            return JsonResponse({"status": "error", "message": "Method not allowed"}, status=405)
        kind = request.POST.get("kind", "user")
        subject_key = request.POST.get("subject_key", "").strip()
        reason = request.POST.get("reason", "管理后台限制").strip()
        if not subject_key:
            return JsonResponse({"status": "error", "message": "主体标识不能为空"}, status=400)
        try:
            sub = CommentService.restrict_subject(kind=kind, subject_key=subject_key, hours=24, reason=reason, actor=request.user)
            return JsonResponse({
                "status": "success",
                "subject_key": sub.subject_key,
                "restricted_until": sub.restricted_until.strftime("%Y-%m-%d %H:%M:%S"),
            })
        except Exception as e:
            return JsonResponse({"status": "error", "message": str(e)}, status=400)

    def lift_restriction_view(self, request):
        try:
            self._check_global_governance_permission(request)
        except PermissionDenied as exc:
            return JsonResponse({"status": "error", "message": str(exc)}, status=403)
        if request.method != "POST":
            return JsonResponse({"status": "error", "message": "Method not allowed"}, status=405)
        kind = request.POST.get("kind", "user")
        subject_key = request.POST.get("subject_key", "").strip()
        reason = request.POST.get("reason", "管理后台提前解封").strip()
        if not subject_key:
            return JsonResponse({"status": "error", "message": "主体标识不能为空"}, status=400)
        try:
            lifted = CommentService.lift_restriction(
                kind=kind,
                subject_key=subject_key,
                actor=request.user,
                reason=reason,
            )
            return JsonResponse({"status": "success", "lifted": lifted, "subject_key": subject_key})
        except Exception as exc:
            return JsonResponse({"status": "error", "message": str(exc)}, status=400)


comment_viewset = CommentViewSet("comments")


@hooks.register("register_admin_viewset")
def register_comment_viewset():
    return comment_viewset


@hooks.register("register_permissions")
def register_comment_permissions():
    """向 Wagtail 后台角色管理暴露评论专属审核权限"""
    from django.contrib.auth.models import Permission
    return Permission.objects.filter(
        content_type__app_label="comments",
        codename__in=[
            "moderate_comment",
            "govern_comment_globally",
            "view_comment",
            "change_communitysettings",
        ],
    )


@hooks.register("register_page_listing_more_buttons")
def page_listing_comment_button(page, user, next_url=None):
    """在 Wagtail 页面列表的更多菜单中追加评论管理入口。"""
    if getattr(page.specific_class, "supports_comments", False):
        if user.is_superuser or user.has_perm("comments.moderate_comment"):
            query = {"page_id": page.id}
            if next_url := safe_admin_next_url(next_url):
                query["next"] = next_url
            yield Button(
                "评论管理",
                url=reverse("comments:index", query=query),
                icon_name="comment",
                priority=25,
                attrs={"title": f"管理《{page.title}》的评论与互动"},
            )
