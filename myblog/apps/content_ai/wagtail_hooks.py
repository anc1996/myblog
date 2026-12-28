"""
全站 AI 创作助手 Wagtail 8.1 管理后台集成钩子 (content_ai.wagtail_hooks)。

核心职责：
1. 注册 `AIPromptTemplate` 与 `AIPromptBinding` 为受控 Wagtail Snippet，
   由 `PromptGovernancePermissionPolicy` 限定仅超管或持有 `manage_prompt_templates` 权限者可管理；
2. 注册后台权限 `use_ai_assistant` / `manage_prompt_templates` 供 Wagtail 角色分组界面分配；
3. 注册超管专属渠道管理、站点 AI 路由设置路由及页面编辑页 AI 助手 bootstrap / generate 接口；
4. 通过 `construct_settings_menu` 与 `construct_main_menu` 保证非超管绝看不到 `AIServiceSettings`、渠道或站点路由菜单；
5. 通过 `insert_editor_css` / `insert_editor_js` 无侵入向页面编辑页注入 AI 助手抽屉脚本与样式。
"""

from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db.models import Q
from django.urls import path, reverse, reverse_lazy
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from wagtail import hooks
from wagtail.admin.menu import Menu, MenuItem, SubmenuMenuItem
from wagtail.admin.staticfiles import versioned_static
from wagtail.permission_policies import BasePermissionPolicy
from wagtail.permissions import register_permission_policy
from wagtail.snippets.models import register_snippet
from wagtail.snippets.views.snippets import (
    CreateView as SnippetCreateView,
    EditView as SnippetEditView,
    SnippetViewSet,
)

from .admin_views import (
    ai_settings_view,
    channel_create_view,
    channel_delete_view,
    channel_edit_view,
    channel_fetch_models_view,
    channel_list_view,
    channel_test_view,
    editor_bootstrap_view,
    editor_generate_view,
    editor_image_annotate_view,
    editor_outline_view,
    editor_rewrite_view,
    editor_structure_check_view,
    image_ai_status_view,
    image_library_annotate_view,
)
from .forms import AIPromptBindingAdminForm, AIPromptTemplateAdminForm
from .models import AIPromptBinding, AIPromptTemplate, AIServiceSettings
from .suggestion_views import content_suggestions_editor_preview

CONTENT_AI_ASSET_VERSION = "20261228b"


def _ai_static(asset_path: str) -> str:
    url = versioned_static(asset_path)
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}v={CONTENT_AI_ASSET_VERSION}"


# ==============================================================================
# 1. 权限策略与 Snippet 注册（AIPromptTemplate & AIPromptBinding）
# ==============================================================================


class PromptGovernancePermissionPolicy(BasePermissionPolicy):
    """提示词模板与绑定规则仅允许超管或拥有 `content_ai.manage_prompt_templates` 权限的管理员维护。"""

    def user_has_permission(self, user, action):
        if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return False
        if getattr(user, "is_superuser", False):
            return True
        return user.has_perm("content_ai.manage_prompt_templates")

    def user_has_any_permission(self, user, actions):
        return self.user_has_permission(user, next(iter(actions), "view") if actions else "view")

    def users_with_any_permission(self, actions):
        User = get_user_model()
        return User.objects.filter(is_active=True).filter(
            Q(is_superuser=True)
            | Q(
                user_permissions__content_type__app_label="content_ai",
                user_permissions__codename="manage_prompt_templates",
            )
            | Q(
                groups__permissions__content_type__app_label="content_ai",
                groups__permissions__codename="manage_prompt_templates",
            )
        ).distinct()


class PromptTemplateCreateView(SnippetCreateView):
    def save_instance(self):
        instance = self.form.save(commit=False)
        user = getattr(self.request, "user", None)
        if user and getattr(user, "is_authenticated", False):
            instance.created_by = user
            instance.updated_by = user
        instance.save()
        self.form.save_m2m()
        return instance


class PromptTemplateEditView(SnippetEditView):
    def save_instance(self):
        instance = self.form.save(commit=False)
        user = getattr(self.request, "user", None)
        if user and getattr(user, "is_authenticated", False):
            instance.updated_by = user
        instance.save()
        self.form.save_m2m()
        return instance


class AIPromptTemplateViewSet(SnippetViewSet):
    model = AIPromptTemplate
    menu_label = "提示词模板"
    icon = "doc-full"
    menu_order = 252
    add_to_admin_menu = False
    create_view_class = PromptTemplateCreateView
    edit_view_class = PromptTemplateEditView
    list_display = [
        "name",
        "template_key",
        "ability_key",
        "version",
        "is_active",
        "override_channel",
        "updated_at",
    ]
    list_filter = ["ability_key", "is_active"]
    search_fields = ["name", "template_key", "description"]

    def get_form_class(self, for_update=False):
        return AIPromptTemplateAdminForm


class AIPromptBindingViewSet(SnippetViewSet):
    model = AIPromptBinding
    menu_label = "模板自动绑定"
    icon = "link"
    menu_order = 253
    add_to_admin_menu = False
    list_display = [
        "site",
        "ability_key",
        "scope_type",
        "column_page",
        "page_content_type",
        "template",
        "is_active",
    ]
    list_filter = ["site", "ability_key", "scope_type", "is_active"]
    search_fields = ["template__name", "template__template_key", "column_page__title"]

    def get_form_class(self, for_update=False):
        return AIPromptBindingAdminForm


register_permission_policy(AIPromptTemplate, PromptGovernancePermissionPolicy(AIPromptTemplate))
register_permission_policy(AIPromptBinding, PromptGovernancePermissionPolicy(AIPromptBinding))

prompt_template_viewset = AIPromptTemplateViewSet()
prompt_binding_viewset = AIPromptBindingViewSet()

register_snippet(AIPromptTemplate, AIPromptTemplateViewSet)
register_snippet(AIPromptBinding, AIPromptBindingViewSet)


@hooks.register("register_permissions")
def register_content_ai_permissions():
    """向 Wagtail 角色管理面板暴露 AI 创作助手与提示词治理独立权限。"""
    return Permission.objects.filter(
        content_type__app_label="content_ai",
        codename__in=[
            "use_ai_assistant",
            "manage_prompt_templates",
        ],
    )


# ==============================================================================
# 2. 后台专属路由注册
# ==============================================================================


@hooks.register("register_admin_urls")
def register_content_ai_admin_urls():
    return [
        path(
            "content-ai/channels/",
            channel_list_view,
            name="content_ai_channel_list",
        ),
        path(
            "content-ai/channels/new/",
            channel_create_view,
            name="content_ai_channel_create",
        ),
        path(
            "content-ai/channels/<int:channel_id>/edit/",
            channel_edit_view,
            name="content_ai_channel_edit",
        ),
        path(
            "content-ai/channels/<int:channel_id>/delete/",
            channel_delete_view,
            name="content_ai_channel_delete",
        ),
        path(
            "content-ai/channels/<int:channel_id>/fetch-models/",
            channel_fetch_models_view,
            name="content_ai_channel_fetch_models",
        ),
        path(
            "content-ai/channels/<int:channel_id>/test/",
            channel_test_view,
            name="content_ai_channel_test",
        ),
        path(
            "content-ai/settings/",
            ai_settings_view,
            name="content_ai_settings",
        ),
        path(
            "content-ai/editor/bootstrap/",
            editor_bootstrap_view,
            name="content_ai_editor_bootstrap",
        ),
        path(
            "content-ai/editor/generate/",
            editor_generate_view,
            name="content_ai_editor_generate",
        ),
        path(
            "content-ai/editor/outline/",
            editor_outline_view,
            name="content_ai_editor_outline",
        ),
        path(
            "content-ai/editor/rewrite/",
            editor_rewrite_view,
            name="content_ai_editor_rewrite",
        ),
        path(
            "content-ai/editor/structure-check/",
            editor_structure_check_view,
            name="content_ai_editor_structure_check",
        ),
        path(
            "content-ai/editor/image-annotate/",
            editor_image_annotate_view,
            name="content_ai_editor_image_annotate",
        ),
        path(
            "content-ai/images/status/",
            image_ai_status_view,
            name="content_ai_image_status",
        ),
        path(
            "content-ai/images/annotate/",
            image_library_annotate_view,
            name="content_ai_image_annotate",
        ),
        path(
            "content-suggestions/editor/preview/",
            content_suggestions_editor_preview,
            name="content_suggestions_editor_preview",
        ),
    ]


# ==============================================================================
# 3. 后台菜单与权限隔离守卫
# ==============================================================================


class SuperuserOnlyMenuItem(MenuItem):
    """仅超级管理员可见的渠道池与 AI 路由菜单项。"""

    def is_shown(self, request):
        user = getattr(request, "user", None)
        return bool(
            user
            and getattr(user, "is_authenticated", False)
            and getattr(user, "is_active", False)
            and getattr(user, "is_superuser", False)
        )


class PromptManageMenuItem(MenuItem):
    """超管或拥有 `content_ai.manage_prompt_templates` 的用户可见的提示词治理菜单项。"""

    def is_shown(self, request):
        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return False
        return bool(getattr(user, "is_superuser", False) or user.has_perm("content_ai.manage_prompt_templates"))


content_ai_submenu = Menu(
    items=[
        SuperuserOnlyMenuItem(
            "AI 渠道管理",
            reverse_lazy("content_ai_channel_list"),
            name="content_ai_channels",
            icon_name="globe",
            order=100,
        ),
        SuperuserOnlyMenuItem(
            "AI 路由设置",
            reverse_lazy("content_ai_settings"),
            name="content_ai_settings",
            icon_name="cogs",
            order=200,
        ),
        PromptManageMenuItem(
            "提示词模板",
            reverse_lazy("wagtailsnippets_content_ai_aiprompttemplate:list"),
            name="content_ai_prompt_templates",
            icon_name="doc-full",
            order=300,
        ),
        PromptManageMenuItem(
            "模板自动绑定",
            reverse_lazy("wagtailsnippets_content_ai_aipromptbinding:list"),
            name="content_ai_prompt_bindings",
            icon_name="link",
            order=400,
        ),
    ]
)


@hooks.register("register_admin_menu_item")
def register_content_ai_menu_item():
    return SubmenuMenuItem(
        "AI 创作助手",
        content_ai_submenu,
        name="content_ai",
        icon_name="sliders",
        order=250,
    )


@hooks.register("construct_settings_menu")
def hide_ai_service_settings_for_non_superusers(request, menu_items):
    """非超级管理员一律在「设置」菜单中隐藏原生 AIServiceSettings 入口。"""
    user = getattr(request, "user", None)
    if user and getattr(user, "is_authenticated", False) and getattr(user, "is_superuser", False):
        return
    menu_items[:] = [
        item
        for item in menu_items
        if getattr(item, "model", None) is not AIServiceSettings
        and "aiservicesettings" not in str(getattr(item, "url", "") or "").lower()
        and getattr(item, "name", "") != "content_ai_settings"
    ]


@hooks.register("construct_main_menu")
def guard_content_ai_main_menu_for_non_superusers(request, menu_items):
    """双重防线：确保非超管主菜单中绝不出现渠道管理或站点 AI 路由入口。"""
    user = getattr(request, "user", None)
    if user and getattr(user, "is_authenticated", False) and getattr(user, "is_superuser", False):
        return
    menu_items[:] = [
        item
        for item in menu_items
        if getattr(item, "name", "") not in {"content_ai_channels", "content_ai_settings"}
    ]


# ==============================================================================
# 4. 页面编辑页无侵入注入 AI 助手抽屉样式与脚本
# ==============================================================================


@hooks.register("insert_global_admin_css")
def insert_content_ai_admin_css():
    return format_html(
        '<link rel="stylesheet" href="{}">',
        _ai_static("content_ai/css/admin-content-ai.css"),
    ) + format_html(
        '<link rel="stylesheet" href="{}">',
        _ai_static("content_ai/css/admin-content-suggestions.css"),
    )


@hooks.register("insert_editor_js")
def insert_content_ai_editor_js():
    generate_url = reverse("content_ai_editor_generate")
    outline_url = reverse("content_ai_editor_outline")
    rewrite_url = reverse("content_ai_editor_rewrite")
    structure_check_url = reverse("content_ai_editor_structure_check")
    image_annotate_url = reverse("content_ai_editor_image_annotate")
    suggestions_preview_url = reverse("content_suggestions_editor_preview")
    config = {
        "bootstrapUrl": reverse("content_ai_editor_bootstrap"),
        "generateUrl": generate_url,
        "outlineUrl": outline_url,
        "rewriteUrl": rewrite_url,
        "structureCheckUrl": structure_check_url,
        "imageAnnotateUrl": image_annotate_url,
        "endpoints": {
            "generate": generate_url,
            "outline": outline_url,
            "rewrite": rewrite_url,
            "structure_check": structure_check_url,
            "image_annotate": image_annotate_url,
        },
    }
    config_json = mark_safe(json.dumps(config).replace("<", "\\u003c"))
    suggestions_config = {
        "previewUrl": suggestions_preview_url,
        "limits": {"tags": 5, "related": 6},
    }
    suggestions_config_json = mark_safe(json.dumps(suggestions_config).replace("<", "\\u003c"))
    return format_html(
        "<script>window.CONTENT_AI_EDITOR_CONFIG = Object.assign(window.CONTENT_AI_EDITOR_CONFIG || {{}}, {});</script>"
        "<script>window.CONTENT_SUGGESTIONS_CONFIG = Object.assign(window.CONTENT_SUGGESTIONS_CONFIG || {{}}, {});</script>"
        '<script src="{}"></script><script src="{}"></script>',
        config_json,
        suggestions_config_json,
        _ai_static("content_ai/js/admin-ai-assistant.js"),
        _ai_static("content_ai/js/admin-content-suggestions.js"),
    )


@hooks.register("insert_global_admin_js")
def insert_content_ai_image_js():
    config = {
        "statusUrl": reverse("content_ai_image_status"),
        "annotateUrl": reverse("content_ai_image_annotate"),
    }
    config_json = mark_safe(json.dumps(config).replace("<", "\\u003c"))
    return format_html(
        "<script>window.CONTENT_AI_IMAGE_CONFIG = Object.assign(window.CONTENT_AI_IMAGE_CONFIG || {{}}, {});</script>"
        '<script src="{}"></script>',
        config_json,
        _ai_static("content_ai/js/admin-ai-image.js"),
    )
