"""
全站通用 Wagtail 页面管理与受控回收站安全视图覆写 (Phase 4)。

统一收口 Wagtail 原生页面视图的已知旁路，不针对具体页面类型硬编码：
1. OwnershipAddSubpageView: 过滤掉受限作者无权创建的栏目页/单页模型；
2. OwnershipCreateView: 创建保存时强制绑定 owner = request.user；
3. OwnershipPreviewOnCreateView: 禁止受限作者直接访问非 author_creatable 模型或非授权父页的新建预览端点；
4. OwnershipChooseParentView: 过滤掉不可创建类型的父页候选与非 author_allow_child_creation 父节点；
5. OwnershipCopyView: 隐藏并禁止受限作者的 Alias 别名创建与直接复制上线；
6. OwnershipPageViewSet: 替换 Wagtail 默认 PageViewSet，全站 Page 类型自动生效。
"""

from contextlib import nullcontext

from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect
from django.utils.translation import gettext as _
from django.views.generic import TemplateView
from wagtail.admin.ui.tables import Column
from wagtail.admin.views import generic
from wagtail.admin.views.pages.choose_parent import GenericChooseParentView
from wagtail.admin.views.pages.copy import CopyView
from wagtail.admin.views.pages.create import AddSubpageView, CreateView
from wagtail.admin.views.pages.edit import EditView
from wagtail.admin.views.pages.preview import PreviewOnCreateView, PreviewOnEditView, ViewDraftView
from wagtail.admin.views.pages.revisions import RevisionsCompareView, RevisionsRevertView
from wagtail.admin.viewsets.pages import PageViewSet
from wagtail.models import Page

from content_lifecycle.models import guard_draft_trial_action
from content_lifecycle.permissions import (
    _exclude_recycled_subtrees_q,
    _get_recycled_path_prefixes,
    can_restricted_author_add_under_parent,
    get_author_allow_child_content_type_ids,
    get_author_allow_own_child_content_type_ids,
    is_page_or_ancestor_recycled,
    user_is_restricted_author_for_page,
)


def _ensure_page_hydrated(page, *, force_public: bool = False):
    """
    确保从 PostgreSQL 加载的脱水页面实例在进入后台编辑/预览/历史对比前已按生效版本从 MongoDB 水合。
    解决已发布且无未发布草稿时 Wagtail 基类 Page.get_latest_revision_as_object() 直接返回脱水 self.specific 的问题。
    """
    if hasattr(page, "hydrate_from_mongo") and not getattr(page, "_hydrated_from_revision", False):
        from content_lifecycle.access import AccessContext, AccessMode

        is_clean_live = bool(getattr(page, "live", False) and not getattr(page, "has_unpublished_changes", False))
        mode = AccessMode.PUBLIC if (force_public or is_clean_live) else AccessMode.PREVIEW_DRAFT
        page.hydrate_from_mongo(access_context=AccessContext(mode=mode))
        page._hydrated_from_revision = True
    return page


def _guard_draft_trial_read(page, user, *, editing=False):
    guard = getattr(page, "guard_draft_trial_read", None)
    if guard:
        guard(user, editing=editing)
    return page


class DraftTrialFormActionMixin:
    def form_valid(self, form):
        if self.action_name in {"publish", "submit", "restart_workflow", "perform_workflow_action"}:
            guard_draft_trial_action(form.instance, self.action_name, user=self.request.user)
        write_as = getattr(form.instance, "interactive_html_write_as", None)
        with write_as(self.request.user) if write_as else nullcontext():
            return super().form_valid(form)


class OwnershipAddSubpageView(AddSubpageView):
    """按操作人模式过滤允许新建的子页面类型列表。"""

    def dispatch(self, request, parent_page_id, *args, **kwargs):
        self.parent_page = get_object_or_404(Page, id=parent_page_id).specific
        if not self.parent_page.permissions_for_user(request.user).can_add_subpage():
            raise PermissionDenied

        is_restricted = user_is_restricted_author_for_page(request.user, self.parent_page)
        creatable_models = []
        for model in type(self.parent_page).creatable_subpage_models():
            if not model.can_create_at(self.parent_page):
                continue
            if is_restricted and not getattr(model, "author_creatable", False):
                continue
            creatable_models.append(model)

        if not creatable_models:
            raise PermissionDenied("当前栏目下没有允许当前账号创建的页面类型。")

        self.page_types = []
        for model in creatable_models:
            self.page_types.append(
                (
                    model.get_verbose_name(),
                    model._meta.app_label,
                    model._meta.model_name,
                    model.get_page_description(),
                )
            )
        self.page_types.sort(key=lambda page_type: page_type[0].lower())

        if len(self.page_types) == 1:
            _, app_label, model_name, _ = self.page_types[0]
            return redirect("wagtailadmin_pages:add", app_label, model_name, self.parent_page.id)

        return TemplateView.dispatch(self, request, parent_page_id, *args, **kwargs)


class OwnershipCreateView(DraftTrialFormActionMixin, CreateView):
    """服务端创建固定绑定 owner = request.user，防止伪造提交。"""

    def _verify_parent_inside_guard(self):
        fresh_parent = Page.objects.filter(pk=self.parent_page.pk).first()
        if fresh_parent is None:
            raise PermissionDenied("目标父页面不存在。")
        fresh_parent = fresh_parent.specific
        if is_page_or_ancestor_recycled(fresh_parent) or not fresh_parent.permissions_for_user(
            self.request.user
        ).can_add_subpage():
            raise PermissionDenied("目标父页面或其祖先已移入回收站或当前无建页权限。")
        if user_is_restricted_author_for_page(self.request.user, fresh_parent):
            if not can_restricted_author_add_under_parent(self.request.user, fresh_parent) or not getattr(
                self.page_class, "author_creatable", False
            ):
                raise PermissionDenied("受限作者无权在目标父页面下创建此类型内容。")

    def save_action(self):
        from content_lifecycle.guard import content_mutation_guard

        with content_mutation_guard(timeout_seconds=5):
            self._verify_parent_inside_guard()
            self.page = self.form.save(commit=False)
            self.page.owner = self.request.user
            return super().save_action()

    def publish_action(self):
        from content_lifecycle.guard import content_mutation_guard

        with content_mutation_guard(timeout_seconds=5):
            self._verify_parent_inside_guard()
            self.page = self.form.save(commit=False)
            self.page.owner = self.request.user
            return super().publish_action()

    def submit_action(self):
        from content_lifecycle.guard import content_mutation_guard

        with content_mutation_guard(timeout_seconds=5):
            self._verify_parent_inside_guard()
            self.page = self.form.save(commit=False)
            self.page.owner = self.request.user
            return super().submit_action()


class OwnershipPreviewOnCreateView(PreviewOnCreateView):
    """封堵 PreviewOnCreateView 对非授权栏目/非 author_creatable 模型的预览绕过。"""

    def get_object(self):
        model_class = self.content_type.model_class()
        parent_page = get_object_or_404(Page, id=self.parent_object_id).specific
        if (
            model_class is None
            or not issubclass(model_class, Page)
            or model_class not in parent_page.creatable_subpage_models()
            or not model_class.can_create_at(parent_page)
        ):
            raise PermissionDenied
        if not parent_page.permissions_for_user(self.request.user).can_add_subpage():
            raise PermissionDenied
        if user_is_restricted_author_for_page(self.request.user, parent_page):
            if (
                not can_restricted_author_add_under_parent(self.request.user, parent_page)
                or not getattr(model_class, "author_creatable", False)
            ):
                raise PermissionDenied("受限作者无权预览创建此页面类型。")
        page = super().get_object()
        page.owner = self.request.user
        return page


class OwnershipChooseParentView(GenericChooseParentView):
    """收口 /admin/pages/create/<app>/<model> 选择父页面视图。"""

    def dispatch(self, request, *args, **kwargs):
        from django.contrib.contenttypes.models import ContentType

        target_model = ContentType.objects.get_by_natural_key(
            kwargs.get("app_label"),
            kwargs.get("model_name"),
        ).model_class()
        if not request.user.is_superuser:
            change_codename = self.permission_policy._get_permission_codename("change")
            has_any_change = any(
                p.permission.codename == change_codename
                for p in self.permission_policy.get_cached_permissions_for_user(request.user)
            )
            if not has_any_change and not getattr(target_model, "author_creatable", False):
                raise PermissionDenied("受限作者无权创建此页面类型。")
        return super().dispatch(request, *args, **kwargs)

    def get_valid_parent_pages(self, user):
        parents = super().get_valid_parent_pages(user)
        recycled_prefixes = _get_recycled_path_prefixes()
        if recycled_prefixes:
            parents = parents.filter(_exclude_recycled_subtrees_q(recycled_prefixes))
        if user.is_superuser:
            return parents

        allow_child_ct_ids = set(get_author_allow_child_content_type_ids())
        allow_own_child_ct_ids = set(get_author_allow_own_child_content_type_ids())
        target_is_creatable = bool(getattr(self.model, "author_creatable", False))
        allowed_ids = []
        for parent in parents:
            if is_page_or_ancestor_recycled(parent):
                continue
            if not user_is_restricted_author_for_page(user, parent, policy=self.permission_policy):
                allowed_ids.append(parent.id)
            elif target_is_creatable and (
                parent.content_type_id in allow_child_ct_ids
                or (parent.content_type_id in allow_own_child_ct_ids and parent.owner_id == user.pk)
            ):
                allowed_ids.append(parent.id)
        return parents.filter(id__in=allowed_ids)


class OwnershipCopyView(CopyView):
    """收口页面复制：对源页或目标父页任一侧处于受限作者模式的请求屏蔽并阻断 Alias 别名、复制子页与直接复制上线。"""

    restricted_options = ("alias", "publish_copies", "copy_subpages")

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if user_is_restricted_author_for_page(self.request.user, self.page):
            for option in self.restricted_options:
                form.fields.pop(option, None)
        return form

    def _check_copy_permissions(self, parent, *, cleaned_data=None):
        user = self.request.user
        if parent is None or is_page_or_ancestor_recycled(parent):
            raise PermissionDenied("目标父页面不存在或已移入回收站。")

        cleaned_data = cleaned_data or {}
        if user_is_restricted_author_for_page(user, self.page) or user_is_restricted_author_for_page(user, parent):
            if any(option in self.request.POST or cleaned_data.get(option) for option in self.restricted_options):
                raise PermissionDenied("受限作者或跨向受限子树的复制禁止创建别名、复制子页或直接复制发布。")
        if not self.page.permissions_for_user(user).can_copy_to(
            parent, recursive=bool(cleaned_data.get("copy_subpages"))
        ):
            raise PermissionDenied("无权将页面复制到目标父节点。")
        if (cleaned_data.get("alias") or cleaned_data.get("publish_copies")) and not (
            parent.permissions_for_user(user).can_publish_subpage()
        ):
            raise PermissionDenied("无权在目标父节点下发布副本或创建别名。")

    def post(self, request, page_id, *args, **kwargs):
        form = self.get_form()
        # Wagtail 8.1.1 隐藏无权递归的选项；不能把伪造的递归请求当成单页复制。
        if "copy_subpages" in request.POST and "copy_subpages" not in form.fields:
            raise PermissionDenied("当前页面不允许复制子页。")
        # 先解析目标、检查原始选项；CopyForm.clean() 可能返回表单错误或根本不含该选项。
        try:
            parent_field = form["new_parent_page"]
            self.parent_page = parent_field.field.clean(parent_field.data)
        except ValidationError as exc:
            raise PermissionDenied("目标父页面无效。") from exc
        self._check_copy_permissions(self.parent_page)
        if form.is_valid():
            return self.form_valid(form)
        return self.form_invalid(form)

    def form_valid(self, form):
        from content_lifecycle.guard import content_mutation_guard

        with content_mutation_guard(timeout_seconds=5):
            self.page = get_object_or_404(Page, pk=self.page.pk)
            new_parent = Page.objects.filter(pk=form.cleaned_data["new_parent_page"].pk).first()
            self._check_copy_permissions(new_parent, cleaned_data=form.cleaned_data)
            # 原生 CopyView 对 Alias 跳过 action 鉴权，必须使用上面已复核的同一目标。
            form.cleaned_data["new_parent_page"] = new_parent
            if not form.cleaned_data.get("alias"):
                self.page = _ensure_page_hydrated(self.page.specific)
            return super().form_valid(form)


class OwnershipEditView(DraftTrialFormActionMixin, EditView):
    """收口后台编辑视图：通过 specific 调用子类水合逻辑，避免无草稿已发布页打开编辑器正文为空。"""

    def get_object(self):
        page = self.real_page_record.specific.get_latest_revision_as_object()
        return _guard_draft_trial_read(_ensure_page_hydrated(page), self.request.user, editing=True)


class OwnershipRevisionsRevertView(DraftTrialFormActionMixin, RevisionsRevertView):
    def get_object(self):
        return _guard_draft_trial_read(super().get_object(), self.request.user, editing=True)


class OwnershipPreviewOnEditView(PreviewOnEditView):
    """收口编辑预览视图：确保基础页面未修改正文时也能从 MongoDB 还原生效正文。"""

    def get_object(self):
        page = (
            get_object_or_404(
                Page.objects.select_related("latest_revision"),
                id=self.kwargs["page_id"],
            )
            .specific.get_latest_revision_as_object()
        )
        page = _ensure_page_hydrated(page)
        page_perms = page.permissions_for_user(self.request.user)
        if not page_perms.can_edit():
            raise PermissionDenied
        return _guard_draft_trial_read(page, self.request.user, editing=True)


class OwnershipViewDraftView(ViewDraftView):
    """收口后台草稿查看视图：确保水合当前最新或已发布正文。"""

    def dispatch(self, request, page_id, *args, **kwargs):
        page = get_object_or_404(Page, id=page_id).specific.get_latest_revision_as_object()
        page = _ensure_page_hydrated(page)
        perms = page.permissions_for_user(request.user)
        if not (perms.can_publish() or perms.can_edit()):
            raise PermissionDenied
        _guard_draft_trial_read(page, request.user)
        try:
            preview_mode = request.GET.get("mode", page.default_preview_mode)
        except IndexError as exc:
            raise PermissionDenied from exc
        return page.make_preview_request(request, preview_mode)


class OwnershipRevisionsCompareView(RevisionsCompareView):
    """收口版本对比视图：确保 live 正式版基准在比较前完成水合。"""

    def get_object(self, queryset=None):
        page = super().get_object(queryset=queryset)
        return _ensure_page_hydrated(page, force_public=bool(getattr(page, "live", False)))

    def _get_revision_and_heading(self, revision_id):
        if revision_id == "live" and getattr(self.object, "live_revision", None):
            page, heading = self.object.live_revision.as_object(), _("Live")
        else:
            page, heading = super()._get_revision_and_heading(revision_id)
        return _guard_draft_trial_read(page, self.request.user, editing=True), heading


class OwnershipPageViewSet(PageViewSet):
    """替换 Wagtail 默认 base_page_viewset 的通用页面视图集。"""

    add_view_class = OwnershipCreateView
    add_subpage_view_class = OwnershipAddSubpageView
    choose_parent_view_class = OwnershipChooseParentView
    copy_view_class = OwnershipCopyView
    edit_view_class = OwnershipEditView
    preview_on_add_view_class = OwnershipPreviewOnCreateView
    preview_on_edit_view_class = OwnershipPreviewOnEditView
    view_draft_view_class = OwnershipViewDraftView
    revisions_compare_view_class = OwnershipRevisionsCompareView
    revisions_revert_view_class = OwnershipRevisionsRevertView


class RecycleBatchIndexView(generic.IndexView):
    """受控回收站列表视图：关闭增删改表单，仅展示当前操作人可见的批次。"""

    any_permission_required = ["view"]

    def get_add_url(self):
        return None

    def get_edit_url(self, instance):
        return None

    def get_delete_url(self, instance):
        return None

    def get_base_queryset(self):
        return self.permission_policy.instances_user_has_any_permission_for(self.request.user, ["view"])


class RecycleBatchInspectView(generic.InspectView):
    """受控回收站详情视图：仅限具备该批次查看权限的操作人访问。"""

    any_permission_required = ["view"]

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        if not self.permission_policy.user_has_permission_for_instance(self.request.user, "view", obj):
            raise PermissionDenied("无权查看该回收批次详情。")
        return obj


class RecycleBatchActionsColumn(Column):
    """按请求用户角色动态渲染回收站操作列：非超管绝不渲染'彻底销毁'按钮。"""

    def get_value(self, instance):
        return ""

    def get_cell_context_data(self, instance, parent_context):
        context = super().get_cell_context_data(instance, parent_context)
        from django.urls import reverse
        from django.utils.safestring import mark_safe

        request = parent_context.get("request")
        user = getattr(request, "user", None) if request else None
        if instance.status == "restored":
            context["value"] = mark_safe('<span style="color:#16a34a;font-weight:600;">已恢复为草稿</span>')
            return context
        if instance.status == "purged":
            context["value"] = mark_safe('<span style="color:#94a3b8;">已彻底销毁</span>')
            return context
        if instance.status != "recycled":
            context["value"] = mark_safe(f'<span style="color:#64748b;">{instance.get_status_display()}</span>')
            return context

        buttons = []
        try:
            restore_url = reverse("recycle_bin:restore", args=[instance.pk])
            buttons.append(
                f'<a href="{restore_url}" class="button button-small button-secondary" style="margin-right:8px;">一键恢复</a>'
            )
        except Exception:
            pass
        if user and getattr(user, "is_superuser", False):
            try:
                purge_url = reverse("recycle_bin:purge", args=[instance.pk])
                buttons.append(
                    f'<a href="{purge_url}" class="button button-small button-danger" style="background:#dc2626;color:#fff;">彻底销毁</a>'
                )
            except Exception:
                pass
        context["value"] = mark_safe("".join(buttons) or "待恢复处理")
        return context
