"""
全站 AI 创作助手 Wagtail 管理后台视图 (content_ai.admin_views)。

安全与权限边界：
1. 渠道池增删改查、上游拉取模型、单模型探针与站点 AI 路由设置：
   仅限超级管理员（request.user.is_superuser），非超管一律返回 403 PermissionDenied；
2. 渠道密钥绝不向 HTML 响应或 JSON 响应输出明文或密文，仅展示脱敏尾号（api_key_hint）；
3. 删除、拉取模型、连通性测试、AI 建议生成均为 POST + Django CSRF 防护；
4. 编辑页 AI 助手 bootstrap / generate 接口统一经 `authorize_page_ai_action` 执行对象级权限校验。
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST
from wagtail.admin.auth import require_admin_access
from wagtail.models import Page, Site

from .crypto import AIEncryptionConfigError, resolve_encryption_keys
from .engine.discovery import fetch_upstream_models, probe_channel_model
from .engine.errors import LLMProviderError
from .forms import AIChannelForm, AIServiceSettingsForm
from .models import AIChannel, AIPromptTemplate, AIServiceSettings
from .registry import get_ai_page_adapter, get_ai_page_adapter_for_model
from .services import (
    _page_or_ancestors_recycled,
    authorize_page_ai_action,
    generate_page_metadata_suggestion,
    resolve_prompt_template,
    resolve_runtime_ai_config,
)
from .vision import (
    RestrictedImageConfirmationError,
    annotate_library_image,
    annotate_page_block_image,
    authorize_library_image_annotation,
    authorize_page_block_image_access,
)
from common.http import parse_bool_flag
from .writing import (
    OUTLINE_STYLES,
    REWRITE_ACTIONS,
    check_page_structure,
    generate_page_outline,
    rewrite_page_selection,
)

MAX_GENERATE_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB


def _require_superuser(request: HttpRequest) -> None:
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        raise PermissionDenied("请先登录管理员账号。")
    if not getattr(user, "is_superuser", False):
        raise PermissionDenied("仅超级管理员可访问 AI 渠道管理与站点路由配置。")


def _parse_int_param(raw: Any) -> int | None:
    if raw is None or not str(raw).strip():
        return None
    try:
        val = int(str(raw).strip())
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def _parse_bool_flag(raw: Any, *, default: bool = False) -> bool:
    return parse_bool_flag(raw, default=default)


def _serialize_runtime_status(runtime_cfg) -> dict[str, Any]:
    """组装前端状态徽章所需配置摘要（严禁包含 API 密钥与上游内网地址）。"""
    return {
        "external_enabled": bool(runtime_cfg.enabled),
        "source": str(runtime_cfg.source or ""),
        "channel_name": str(runtime_cfg.channel_name or ""),
        "model_name": str(runtime_cfg.model or ""),
        "reason": str(runtime_cfg.reason or ""),
        "will_fallback_local": not bool(runtime_cfg.enabled),
    }


def _resolve_site(request: HttpRequest, explicit_site_id: int | None = None) -> tuple[Site | None, list[Site]]:
    sites = list(Site.objects.select_related("root_page").order_by("-is_default_site", "id"))
    selected: Site | None = None
    if explicit_site_id is not None:
        for s in sites:
            if int(s.id) == int(explicit_site_id):
                selected = s
                break
    if selected is None:
        req_site = Site.find_for_request(request)
        if req_site is not None:
            for s in sites:
                if int(s.id) == int(req_site.id):
                    selected = s
                    break
    if selected is None and sites:
        selected = sites[0]
    return selected, sites


def _safe_effective_api_base(channel: AIChannel) -> str:
    try:
        return channel.effective_api_base()
    except ValueError:
        return str(channel.base_url or "")


def _check_encryption_ready() -> tuple[bool, str]:
    try:
        resolve_encryption_keys()
        return True, ""
    except AIEncryptionConfigError as exc:
        return False, str(exc)


def _nav_context(request: HttpRequest, active_tab: str) -> dict[str, Any]:
    user = getattr(request, "user", None)
    is_super = bool(user and getattr(user, "is_authenticated", False) and getattr(user, "is_superuser", False))
    can_prompts = bool(
        is_super or (user and getattr(user, "is_authenticated", False) and user.has_perm("content_ai.manage_prompt_templates"))
    )
    return {
        "active_tab": active_tab,
        "cai_nav": {
            "can_channels": is_super,
            "can_settings": is_super,
            "can_prompts": can_prompts,
        },
    }


def _build_channel_probe_models(channel: AIChannel) -> list[str]:
    """合并渠道已启用模型与上游发现模型（大小写无关去重），供测试下拉选择。"""
    merged: list[str] = []
    seen: set[str] = set()
    for source_list in (channel.models or [], channel.discovered_models or []):
        if not isinstance(source_list, list):
            continue
        for item in source_list:
            text = str(item or "").strip()
            if not text:
                continue
            key = text.casefold()
            if key not in seen:
                seen.add(key)
                merged.append(text)
    return merged


def _parse_json_body(request: HttpRequest) -> dict[str, Any]:
    raw_body = request.body or b""
    if len(raw_body) > MAX_GENERATE_BODY_BYTES:
        raise ValueError("请求体体积超过 2 MiB 安全上限。")
    if not raw_body.strip():
        return {}
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise ValueError("请求体必须是合法 UTF-8 JSON 对象。") from exc
    if not isinstance(data, dict):
        raise ValueError("请求体 JSON 顶层必须是对象。")
    return data


# ==============================================================================
# 1. 超级管理员：上游 AI 渠道池管理（列表 / 新建 / 编辑 / POST 删除 / 拉取模型 / 连通测试）
# ==============================================================================


@require_admin_access
def channel_list_view(request: HttpRequest) -> HttpResponse:
    _require_superuser(request)
    site, _ = _resolve_site(request)
    site_settings = AIServiceSettings.get_for_site_readonly(site)
    encryption_ready, encryption_error = _check_encryption_ready()

    rows: list[dict[str, Any]] = []
    for ch in AIChannel.objects.order_by("-is_active", "name"):
        models_list = list(ch.models or []) if isinstance(ch.models, list) else []
        rows.append(
            {
                "channel": ch,
                "effective_base": _safe_effective_api_base(ch),
                "models_count": len(models_list),
                "models_preview": models_list[:4],
            }
        )

    return render(
        request,
        "content_ai/admin/channel_list.html",
        {
            "rows": rows,
            "site": site,
            "site_settings": site_settings,
            "encryption_ready": encryption_ready,
            "encryption_error": encryption_error,
            **_nav_context(request, "channels"),
        },
    )


@sensitive_post_parameters("api_key_input")
@require_admin_access
def channel_create_view(request: HttpRequest) -> HttpResponse:
    _require_superuser(request)
    encryption_ready, encryption_error = _check_encryption_ready()

    if request.method == "POST":
        form = AIChannelForm(request.POST)
        if form.is_valid():
            try:
                channel = form.save()
                messages.success(
                    request,
                    f"已创建 AI 上游渠道“{channel.name}”。现在可从上游一键拉取模型或执行连通性测试。",
                )
                return redirect("content_ai_channel_edit", channel_id=channel.pk)
            except ValidationError as exc:
                for field_name, errs in exc.message_dict.items():
                    for err in errs:
                        form.add_error(field_name if field_name in form.fields else None, err)
    else:
        form = AIChannelForm()

    return render(
        request,
        "content_ai/admin/channel_form.html",
        {
            "form": form,
            "channel": None,
            "is_create": True,
            "enabled_models": [],
            "discovered_models": [],
            "probe_models": [],
            "effective_base": "",
            "encryption_ready": encryption_ready,
            "encryption_error": encryption_error,
            **_nav_context(request, "channels"),
        },
    )


@sensitive_post_parameters("api_key_input")
@require_admin_access
def channel_edit_view(request: HttpRequest, channel_id: int) -> HttpResponse:
    _require_superuser(request)
    channel = get_object_or_404(AIChannel, pk=channel_id)
    encryption_ready, encryption_error = _check_encryption_ready()

    if request.method == "POST":
        form = AIChannelForm(request.POST, instance=channel)
        if form.is_valid():
            try:
                channel = form.save()
                messages.success(request, f"已保存渠道“{channel.name}”配置。")
                return redirect("content_ai_channel_edit", channel_id=channel.pk)
            except ValidationError as exc:
                for field_name, errs in exc.message_dict.items():
                    for err in errs:
                        form.add_error(field_name if field_name in form.fields else None, err)
    else:
        form = AIChannelForm(instance=channel)

    enabled_models = list(channel.models or []) if isinstance(channel.models, list) else []
    discovered_models = list(channel.discovered_models or []) if isinstance(channel.discovered_models, list) else []

    return render(
        request,
        "content_ai/admin/channel_form.html",
        {
            "form": form,
            "channel": channel,
            "is_create": False,
            "enabled_models": enabled_models,
            "discovered_models": discovered_models,
            "probe_models": _build_channel_probe_models(channel),
            "effective_base": _safe_effective_api_base(channel),
            "encryption_ready": encryption_ready,
            "encryption_error": encryption_error,
            **_nav_context(request, "channels"),
        },
    )


@require_admin_access
@require_POST
def channel_delete_view(request: HttpRequest, channel_id: int) -> HttpResponse:
    _require_superuser(request)
    channel = get_object_or_404(AIChannel, pk=channel_id)
    channel_name = channel.name
    channel.delete()
    messages.success(request, f"已删除 AI 上游渠道“{channel_name}”。")
    return redirect("content_ai_channel_list")


@require_admin_access
@require_POST
def channel_fetch_models_view(request: HttpRequest, channel_id: int) -> JsonResponse:
    try:
        _require_superuser(request)
    except PermissionDenied as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=403)

    channel = get_object_or_404(AIChannel, pk=channel_id)
    try:
        res = fetch_upstream_models(channel, save=True)
    except AIEncryptionConfigError as exc:
        return JsonResponse({"ok": False, "error": str(exc), "category": "encryption_error"}, status=400)
    except LLMProviderError as exc:
        return JsonResponse({"ok": False, "error": exc.message, "category": exc.category}, status=400)

    return JsonResponse(
        {
            "ok": True,
            "models": res.models,
            "total_raw": res.total_raw,
            "truncated": res.truncated,
            "unsupported_endpoint": res.unsupported_endpoint,
            "message": res.message,
            "synced_at": channel.models_synced_at.isoformat() if channel.models_synced_at else "",
        }
    )


@require_admin_access
@require_POST
def channel_test_view(request: HttpRequest, channel_id: int) -> JsonResponse:
    try:
        _require_superuser(request)
    except PermissionDenied as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=403)

    channel = get_object_or_404(AIChannel, pk=channel_id)
    model_name = (request.POST.get("model") or "").strip()
    if not model_name and request.body:
        try:
            payload = _parse_json_body(request)
            model_name = str(payload.get("model") or "").strip()
        except ValueError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    try:
        res = probe_channel_model(channel, model_name, save=True)
    except AIEncryptionConfigError as exc:
        return JsonResponse({"ok": False, "error": str(exc), "category": "encryption_error"}, status=400)
    except LLMProviderError as exc:
        return JsonResponse({"ok": False, "error": exc.message, "category": exc.category}, status=400)

    return JsonResponse(
        {
            "ok": res.ok,
            "model": res.model,
            "protocol_mode": res.protocol_mode,
            "latency_ms": res.latency_ms,
            "status": res.status,
            "category": res.category,
            "message": res.message,
        }
    )


# ==============================================================================
# 2. 超级管理员：站点 AI 路由设置（AIServiceSettings 级联联动工作台）
# ==============================================================================


@require_admin_access
def ai_settings_view(request: HttpRequest) -> HttpResponse:
    _require_superuser(request)
    raw_site_id = request.POST.get("site_id") if request.method == "POST" else request.GET.get("site_id")
    site, sites = _resolve_site(request, explicit_site_id=_parse_int_param(raw_site_id))
    if site is None:
        messages.error(request, "当前系统尚未创建任何 Wagtail 站点。")
        return redirect("wagtailadmin_home")

    if request.method == "POST":
        settings_obj, _ = AIServiceSettings.objects.get_or_create(site=site)
        form = AIServiceSettingsForm(request.POST, instance=settings_obj)
        if form.is_valid():
            form.save()
            messages.success(request, f"已保存站点“{site.site_name or site.hostname}”的 AI 路由设置。")
            target = reverse("content_ai_settings")
            if len(sites) > 1:
                target = f"{target}?{urlencode({'site_id': site.id})}"
            return redirect(target)
    else:
        readonly_obj = AIServiceSettings.get_for_site_readonly(site)
        settings_obj = readonly_obj or AIServiceSettings(site=site)
        form = AIServiceSettingsForm(instance=settings_obj)

    channels_meta: dict[str, dict[str, Any]] = {}
    for ch in AIChannel.objects.order_by("-is_active", "name"):
        channels_meta[str(ch.pk)] = {
            "name": ch.name,
            "is_active": bool(ch.is_active),
            "models": list(ch.models or []) if isinstance(ch.models, list) else [],
        }

    return render(
        request,
        "content_ai/admin/ai_settings.html",
        {
            "site": site,
            "sites": sites,
            "form": form,
            "settings_obj": settings_obj,
            "channels_meta": channels_meta,
            **_nav_context(request, "settings"),
        },
    )


# ==============================================================================
# 3. 后台编辑页 AI 创作助手接口（bootstrap / generate / outline / rewrite / structure-check）
# ==============================================================================


def _resolve_editor_target(
    *,
    user,
    site: Site | None,
    page_id: int | None,
    parent_id: int | None,
    type_key: str,
    app_label: str,
    model_name: str,
) -> tuple[bool, str]:
    """
    轻量探测目标页面或新建模型是否已接入 AIAuthoringRegistry：
    先验证当前用户对目标页面 / 父栏目的站点归属、非回收站与基本编辑/建子页权限，
    不通过时统一抛出 PermissionDenied（避免通过差异响应枚举无权页面的存在性或类型）；
    返回 `(is_supported, resolved_type_key)`。
    未接入页面类型统一返回 `(False, "")`，供 bootstrap 返回 `{"supported": false}`（200）。
    """
    root_path = getattr(getattr(site, "root_page", None), "path", "") if site is not None else ""

    if page_id:
        raw_page = Page.objects.filter(id=page_id).first()
        if raw_page is None:
            raise PermissionDenied("没有访问或编辑目标页面的权限。")
        page = raw_page.specific
        if root_path and not page.path.startswith(root_path):
            raise PermissionDenied("没有访问或编辑目标页面的权限。")
        if getattr(page, "alias_of_id", None):
            raise PermissionDenied("没有访问或编辑目标页面的权限。")
        if _page_or_ancestors_recycled(page):
            raise PermissionDenied("没有访问或编辑目标页面的权限。")
        if not page.permissions_for_user(user).can_edit():
            raise PermissionDenied("没有访问或编辑目标页面的权限。")

        adapter = get_ai_page_adapter_for_model(type(page))
        if adapter is None:
            return False, ""
        return True, type_key or adapter.type_key

    if parent_id:
        raw_parent = Page.objects.filter(id=parent_id).first()
        if raw_parent is None:
            raise PermissionDenied("没有访问或操作目标栏目的权限。")
        parent_page = raw_parent.specific
        if root_path and not parent_page.path.startswith(root_path):
            raise PermissionDenied("没有访问或操作目标栏目的权限。")
        if getattr(parent_page, "alias_of_id", None):
            raise PermissionDenied("没有访问或操作目标栏目的权限。")
        if _page_or_ancestors_recycled(parent_page):
            raise PermissionDenied("没有访问或操作目标栏目的权限。")
        if not parent_page.permissions_for_user(user).can_add_subpage():
            raise PermissionDenied("没有访问或操作目标栏目的权限。")

        if type_key:
            adapter = get_ai_page_adapter(type_key)
            if adapter is None:
                return False, ""
            return True, adapter.type_key
        if app_label and model_name:
            adapter = get_ai_page_adapter_for_model(f"{app_label}.{model_name}")
            if adapter is None:
                return False, ""
            return True, adapter.type_key
        return False, ""

    return False, ""


@require_admin_access
@require_GET
def editor_bootstrap_view(request: HttpRequest) -> JsonResponse:
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return JsonResponse({"supported": False, "error": "请先登录后台账号。"}, status=403)
    if not (getattr(user, "is_superuser", False) or user.has_perm("content_ai.use_ai_assistant")):
        return JsonResponse(
            {"supported": False, "error": "当前账号没有使用后台 AI 创作助手的权限。"},
            status=403,
        )

    page_id = _parse_int_param(request.GET.get("page_id"))
    parent_id = _parse_int_param(request.GET.get("parent_id"))
    type_key = (request.GET.get("type_key") or "").strip()
    app_label = (request.GET.get("app_label") or "").strip()
    model_name = (request.GET.get("model") or "").strip()
    ability_key = (request.GET.get("ability_key") or "metadata").strip() or "metadata"

    site, _ = _resolve_site(request)
    try:
        is_supported, resolved_type_key = _resolve_editor_target(
            user=user,
            site=site,
            page_id=page_id,
            parent_id=parent_id,
            type_key=type_key,
            app_label=app_label,
            model_name=model_name,
        )
        if not is_supported:
            return JsonResponse({"supported": False})
        auth_ctx = authorize_page_ai_action(
            user,
            site=site,
            page_id=page_id,
            parent_id=parent_id,
            type_key=resolved_type_key,
        )
    except PermissionDenied as exc:
        return JsonResponse({"supported": False, "error": str(exc)}, status=403)

    page_model = None
    try:
        page_model = auth_ctx.adapter.resolve_model()
    except Exception:
        page_model = getattr(auth_ctx.page, "specific_class", None)

    tpl_res = resolve_prompt_template(
        site,
        ability_key=ability_key,
        page_model=page_model,
        page=auth_ctx.page,
        parent_page=auth_ctx.parent_page,
    )
    runtime_cfg = resolve_runtime_ai_config(
        site,
        ability_key=ability_key,
        template=tpl_res.template,
    )
    vision_cfg = resolve_runtime_ai_config(site, ability_key="image_annotation")
    # 复用现有分析菜单权限，只向有权用户暴露运营入口；前端不自行推断权限。
    from analytics.permissions import can_view_analytics_menu

    analytics_operations_url = (
        reverse("analytics_admin_operations")
        if can_view_analytics_menu(user)
        else ""
    )

    templates_payload = [
        {
            "template_key": tpl.template_key,
            "name": tpl.name,
            "description": tpl.description,
            "version": int(tpl.version),
        }
        for tpl in AIPromptTemplate.objects.filter(ability_key=ability_key, is_active=True).order_by("name")
    ]

    return JsonResponse(
        {
            "supported": True,
            "adapter": auth_ctx.adapter.to_client_descriptor(),
            "default_template": {
                "template_key": tpl_res.template.template_key if tpl_res.template else "",
                "name": tpl_res.template.name if tpl_res.template else "内置通用规则",
                "version": int(tpl_res.template.version) if tpl_res.template else 0,
                "match_scope": tpl_res.match_scope,
                "match_reason": tpl_res.match_reason,
                "matched_column_title": tpl_res.matched_column_title,
                "matched_column_id": tpl_res.matched_column_id,
            },
            "templates": templates_payload,
            "ai_status": _serialize_runtime_status(runtime_cfg),
            "vision_status": _serialize_runtime_status(vision_cfg),
            "outline_styles": list(OUTLINE_STYLES),
            "rewrite_actions": list(REWRITE_ACTIONS),
            "endpoints": {
                "generate": reverse("content_ai_editor_generate"),
                "outline": reverse("content_ai_editor_outline"),
                "rewrite": reverse("content_ai_editor_rewrite"),
                "structure_check": reverse("content_ai_editor_structure_check"),
                "image_annotate": reverse("content_ai_editor_image_annotate"),
            },
            "analytics_operations_url": analytics_operations_url,
        }
    )


def _execute_editor_ai_post(request: HttpRequest, runner) -> JsonResponse:
    """
    编辑页 AI 写作/元数据 POST 端点公共骨架：
    1. 校验请求体 JSON 合法性与 2 MiB 体积上限；
    2. 解析 page_id / parent_id / type_key 并执行对象级细粒度权限检查；
    3. 调用对应核心能力并返回统一 `{ok, ...}` JSON 响应。
    """
    try:
        payload = _parse_json_body(request)
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    page_id = _parse_int_param(payload.get("page_id"))
    parent_id = _parse_int_param(payload.get("parent_id"))
    type_key = str(payload.get("type_key") or "").strip()
    app_label = str(payload.get("app_label") or "").strip()
    model_name = str(payload.get("model") or "").strip()

    if not type_key and parent_id and app_label and model_name:
        adapter = get_ai_page_adapter_for_model(f"{app_label}.{model_name}")
        if adapter is not None:
            type_key = adapter.type_key

    site, _ = _resolve_site(request)
    try:
        auth_ctx = authorize_page_ai_action(
            request.user,
            site=site,
            page_id=page_id,
            parent_id=parent_id,
            type_key=type_key,
        )
    except PermissionDenied as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=403)

    try:
        result = runner(
            user=request.user,
            site=site,
            adapter=auth_ctx.adapter,
            payload=payload,
            page=auth_ctx.page,
            parent_page=auth_ctx.parent_page,
        )
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    return JsonResponse({"ok": True, **result})


@require_admin_access
@require_POST
def editor_generate_view(request: HttpRequest) -> JsonResponse:
    return _execute_editor_ai_post(request, generate_page_metadata_suggestion)


@require_admin_access
@require_POST
def editor_outline_view(request: HttpRequest) -> JsonResponse:
    return _execute_editor_ai_post(request, generate_page_outline)


@require_admin_access
@require_POST
def editor_rewrite_view(request: HttpRequest) -> JsonResponse:
    return _execute_editor_ai_post(request, rewrite_page_selection)


@require_admin_access
@require_POST
def editor_structure_check_view(request: HttpRequest) -> JsonResponse:
    return _execute_editor_ai_post(request, check_page_structure)


# ==============================================================================
# 4. 第 3 期：媒体库单图注释 & 文章正文插图上下文注释接口
# ==============================================================================


@require_admin_access
@require_GET
def image_ai_status_view(request: HttpRequest) -> JsonResponse:
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return JsonResponse({"supported": False})
    if not (getattr(user, "is_superuser", False) or user.has_perm("content_ai.use_ai_assistant")):
        return JsonResponse({"supported": False})

    raw_image_id = request.GET.get("image_id")
    image_visibility: str | None = None
    if raw_image_id is not None and str(raw_image_id).strip() != "":
        try:
            img = authorize_library_image_annotation(user, image_id=raw_image_id)
        except PermissionDenied as exc:
            return JsonResponse({"supported": False, "error": str(exc)}, status=403)
        image_visibility = str(getattr(img, "visibility", "restricted") or "restricted").strip().lower()

    site, _ = _resolve_site(request)
    vision_cfg = resolve_runtime_ai_config(site, ability_key="image_annotation")
    return JsonResponse(
        {
            "supported": True,
            "vision_status": _serialize_runtime_status(vision_cfg),
            "image_visibility": image_visibility,
        }
    )


@require_admin_access
@require_POST
def image_library_annotate_view(request: HttpRequest) -> JsonResponse:
    content_type = (request.content_type or "").lower()
    is_multipart = (
        "multipart/form-data" in content_type
        or "application/x-www-form-urlencoded" in content_type
        or bool(request.FILES)
    )

    if is_multipart:
        uploaded_file = request.FILES.get("image_file")
        raw_image_id = request.POST.get("image_id")
        raw_collection_id = request.POST.get("collection_id")
        user_instruction = str(request.POST.get("user_instruction") or "")
        confirm_restricted_outbound = _parse_bool_flag(
            request.POST.get("confirm_restricted_outbound"),
            default=False,
        )
        allow_external_ai = _parse_bool_flag(request.POST.get("allow_external_ai"), default=True)
    else:
        try:
            payload = _parse_json_body(request)
        except ValueError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        uploaded_file = None
        raw_image_id = payload.get("image_id")
        raw_collection_id = payload.get("collection_id")
        user_instruction = str(payload.get("user_instruction") or "")
        # JSON 分支严格校验布尔 True，拒绝字符串 "false"/"0" 等宽松解析误放行
        confirm_restricted_outbound = payload.get("confirm_restricted_outbound") is True
        allow_external_ai = _parse_bool_flag(payload.get("allow_external_ai"), default=True)

    has_image_id = raw_image_id is not None and str(raw_image_id).strip() != ""
    has_collection_id = raw_collection_id is not None and str(raw_collection_id).strip() != ""

    try:
        if has_image_id:
            img = authorize_library_image_annotation(request.user, image_id=raw_image_id)
            if uploaded_file is not None:
                return JsonResponse(
                    {"ok": False, "error": "不能同时提供 image_id 与上传文件 image_file。"},
                    status=400,
                )
        else:
            img = authorize_library_image_annotation(
                request.user,
                collection_id=raw_collection_id if has_collection_id else None,
            )
            if uploaded_file is None:
                return JsonResponse(
                    {"ok": False, "error": "必须提供有效的 image_id 或上传图片文件 image_file。"},
                    status=400,
                )
    except PermissionDenied as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=403)

    site, _ = _resolve_site(request)
    try:
        result = annotate_library_image(
            user=request.user,
            site=site,
            image=img,
            uploaded_file=uploaded_file,
            confirm_restricted_outbound=confirm_restricted_outbound,
            user_instruction=user_instruction,
            allow_external_ai=allow_external_ai,
        )
    except RestrictedImageConfirmationError as exc:
        return JsonResponse(
            {
                "ok": False,
                "code": exc.code,
                "message": exc.message,
                "image_id": exc.image_id,
                "visibility": exc.visibility,
            },
            status=409,
        )
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    return JsonResponse({"ok": True, **result})


@require_admin_access
@require_POST
def editor_image_annotate_view(request: HttpRequest) -> JsonResponse:
    try:
        payload = _parse_json_body(request)
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    page_id = _parse_int_param(payload.get("page_id"))
    parent_id = _parse_int_param(payload.get("parent_id"))
    type_key = str(payload.get("type_key") or "").strip()
    app_label = str(payload.get("app_label") or "").strip()
    model_name = str(payload.get("model") or "").strip()

    if not type_key and parent_id and app_label and model_name:
        adapter = get_ai_page_adapter_for_model(f"{app_label}.{model_name}")
        if adapter is not None:
            type_key = adapter.type_key

    site, _ = _resolve_site(request)
    try:
        auth_ctx = authorize_page_ai_action(
            request.user,
            site=site,
            page_id=page_id,
            parent_id=parent_id,
            type_key=type_key,
        )
    except PermissionDenied as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=403)

    raw_image_id = payload.get("image_id")
    if raw_image_id is None or str(raw_image_id).strip() == "":
        return JsonResponse({"ok": False, "error": "缺少有效的图片 ID（image_id）。"}, status=400)

    # 第二道权限防线：校验当前作者对目标图片的读取/选用权，防止借合法 page_id 探测他人受限图片
    try:
        img = authorize_page_block_image_access(request.user, image_id=raw_image_id)
    except PermissionDenied as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=403)

    try:
        result = annotate_page_block_image(
            user=request.user,
            site=site,
            adapter=auth_ctx.adapter,
            image=img,
            payload=payload,
            page=auth_ctx.page,
            parent_page=auth_ctx.parent_page,
        )
    except RestrictedImageConfirmationError as exc:
        return JsonResponse(
            {
                "ok": False,
                "code": exc.code,
                "message": exc.message,
                "image_id": exc.image_id,
                "visibility": exc.visibility,
            },
            status=409,
        )
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    return JsonResponse({"ok": True, **result})
