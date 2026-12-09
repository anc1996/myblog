"""
全站 AI 创作助手核心业务编排层 (content_ai.services)。

核心职责：
1. resolve_runtime_ai_config：严格按“站点总开关一票否决 -> 模板覆盖渠道 -> 站点默认渠道 ->
   (数据库无激活渠道时)环境变量兼容回退”解析运行时配置，绝不静默漂移到其他第三方渠道；
2. resolve_prompt_template：单次 SQL 沿页面 path 祖先链向上查找最近有效栏目绑定（不越过站点根、
   跳过别名与回收节点）-> 页面类型默认 -> 站点默认 -> 适配器默认 -> 内置规则；
3. authorize_page_ai_action：统一细粒度对象权限校验（自定义权限、编辑权、编辑锁、回收/别名拦截、
   父栏目建子页权限与受限作者树规则）；
4. generate_page_metadata_suggestion：串联纯文本提取、模板解析、限流、AI/本地生成、
   适配器字段白名单清洗与安全审计日志（严禁记录正文原文/提示词/密钥）。
"""

from dataclasses import dataclass, field
import logging
import os
import time
from typing import Any, Callable, Sequence

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError
from taggit.models import Tag
from wagtail.models import Page, Site
from wagtail.permissions import page_permission_policy

from content_lifecycle.models import RecycleEntry
from content_lifecycle.permissions import (
    can_restricted_author_add_under_parent,
    is_page_or_ancestor_recycled,
    user_is_restricted_author_for_page,
)

from .crypto import AIEncryptionConfigError
from .engine.errors import LLMProviderError
from .engine.httpx_provider import HttpxProvider
from .engine.network_guard import compute_effective_api_base
from .engine.openai_provider import OpenAISDKProvider
from .engine.service import generate_metadata_with_fallback
from .models import AIChannel, AIPromptBinding, AIPromptTemplate, AIServiceSettings
from .ratelimit import acquire_rate_limit, release_inflight_lock
from .registry import (
    AIFieldSpec,
    AIPageAdapter,
    get_ai_page_adapter,
    get_ai_page_adapter_for_model,
)
from .metadata_input import extract_metadata_input
from .text_extractor import extract_text_from_blocks

logger = logging.getLogger("content_ai.audit")


@dataclass(frozen=True)
class RuntimeAIConfig:
    """解析后的本次调用运行时模型通道配置（api_key 禁止出现在 repr 中）。"""

    enabled: bool
    source: str  # "disabled" | "config_error" | "template_override" | "site_channel" | "env_fallback" | "unconfigured" | "unavailable"
    channel: AIChannel | None = None
    channel_name: str = ""
    driver: str = "openai_sdk"
    protocol_mode: str = "chat_completions"
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    model: str = ""
    allow_store_false: bool = True
    timeout_seconds: int = 15
    max_input_chars: int = 16000
    reason: str = ""


@dataclass(frozen=True)
class TemplateResolution:
    """提示词模板自动匹配结果及向作者展示的命中说明。"""

    template: AIPromptTemplate | None
    match_scope: str  # "explicit" | "column" | "page_type" | "site_default" | "adapter_default" | "builtin"
    match_reason: str
    matched_column_title: str = ""
    matched_column_id: int | None = None


@dataclass(frozen=True)
class PageAIAuthContext:
    """通过权限核验后的页面编辑/新建上下文。"""

    adapter: AIPageAdapter
    page: Page | None = None
    parent_page: Page | None = None


def _read_env_setting(*names: str, default: str = "") -> str:
    for name in names:
        val = getattr(settings, name, None)
        if val is not None and str(val).strip():
            return str(val).strip()
        env_val = os.environ.get(name, "")
        if env_val.strip():
            return env_val.strip()
    return default


def _read_env_bool(*names: str, default: bool = True) -> bool:
    for name in names:
        if hasattr(settings, name):
            raw = getattr(settings, name)
            if isinstance(raw, bool):
                return raw
            return str(raw).strip().lower() not in {"0", "false", "no", "off"}
        if name in os.environ:
            return os.environ[name].strip().lower() not in {"0", "false", "no", "off"}
    return default


def _resolve_env_fallback_config() -> RuntimeAIConfig:
    """兼容读取服务端环境变量 CONTENT_AI_* / MARKDOWN_IMPORT_AI_* / AI_METADATA_*。"""
    api_key = _read_env_setting("CONTENT_AI_API_KEY", "MARKDOWN_IMPORT_AI_API_KEY", "AI_METADATA_API_KEY")
    raw_base_url = _read_env_setting("CONTENT_AI_BASE_URL", "MARKDOWN_IMPORT_AI_BASE_URL", "AI_METADATA_BASE_URL")
    model = _read_env_setting("CONTENT_AI_MODEL", "MARKDOWN_IMPORT_AI_MODEL", "AI_METADATA_MODEL")
    if not (api_key and raw_base_url and model):
        return RuntimeAIConfig(
            enabled=False,
            source="unconfigured",
            reason="尚未在后台配置可用 AI 渠道与模型，且服务端环境变量未配置。",
        )

    raw_driver = _read_env_setting(
        "CONTENT_AI_DRIVER", "MARKDOWN_IMPORT_AI_DRIVER", "AI_METADATA_DRIVER", default="openai_sdk"
    ).lower()
    driver = "httpx" if raw_driver == "httpx" else "openai_sdk"
    mode = _read_env_setting(
        "CONTENT_AI_PROTOCOL_MODE", "MARKDOWN_IMPORT_AI_MODE", "AI_METADATA_MODE", default="chat_completions"
    ).lower()
    if mode not in {"chat_completions", "chat_json_object", "responses"}:
        mode = "chat_completions"
    allow_store_false = _read_env_bool(
        "CONTENT_AI_ALLOW_STORE_FALSE", "MARKDOWN_IMPORT_AI_ALLOW_STORE_FALSE", "AI_METADATA_ALLOW_STORE_FALSE", default=True
    )
    prefix = _read_env_setting("CONTENT_AI_API_PATH_PREFIX", default="")
    try:
        effective_base = compute_effective_api_base(raw_base_url, prefix) if prefix else raw_base_url.rstrip("/")
    except ValueError as exc:
        return RuntimeAIConfig(enabled=False, source="unavailable", reason=f"环境变量 AI 地址非法：{exc}")

    return RuntimeAIConfig(
        enabled=True,
        source="env_fallback",
        channel=None,
        channel_name="环境变量兼容通道",
        driver=driver,
        protocol_mode=mode,
        base_url=effective_base,
        api_key=api_key,
        model=model,
        allow_store_false=allow_store_false,
        timeout_seconds=15,
        max_input_chars=16000,
    )


def _config_from_channel(
    channel: AIChannel,
    *,
    model: str,
    source: str,
) -> RuntimeAIConfig:
    if not channel.is_active:
        return RuntimeAIConfig(
            enabled=False,
            source="unavailable",
            channel=channel,
            channel_name=channel.name,
            reason=f"指定渠道“{channel.name}”已停用，按防漂移策略禁止自动切换其他渠道。",
        )
    if not channel.allow_store_false:
        return RuntimeAIConfig(
            enabled=False,
            source="unavailable",
            channel=channel,
            channel_name=channel.name,
            reason=f"渠道“{channel.name}”未允许 store=False 隐私策略，已禁止外发。",
        )
    clean_model = str(model or "").strip()
    if not clean_model:
        return RuntimeAIConfig(
            enabled=False,
            source="unconfigured",
            channel=channel,
            channel_name=channel.name,
            reason=f"渠道“{channel.name}”尚未选定目标模型。",
        )
    try:
        api_key = channel.get_api_key()
    except AIEncryptionConfigError as exc:
        return RuntimeAIConfig(
            enabled=False,
            source="unavailable",
            channel=channel,
            channel_name=channel.name,
            reason=str(exc),
        )
    if not api_key:
        return RuntimeAIConfig(
            enabled=False,
            source="unconfigured",
            channel=channel,
            channel_name=channel.name,
            reason=f"渠道“{channel.name}”尚未保存 API 密钥。",
        )
    try:
        effective_base = channel.effective_api_base()
    except ValueError as exc:
        return RuntimeAIConfig(
            enabled=False,
            source="unavailable",
            channel=channel,
            channel_name=channel.name,
            reason=f"渠道“{channel.name}”域名配置无效：{exc}",
        )
    return RuntimeAIConfig(
        enabled=True,
        source=source,
        channel=channel,
        channel_name=channel.name,
        driver=channel.driver,
        protocol_mode=channel.protocol_mode,
        base_url=effective_base,
        api_key=api_key,
        model=clean_model,
        allow_store_false=bool(channel.allow_store_false),
        timeout_seconds=int(channel.timeout_seconds or 15),
        max_input_chars=int(channel.max_input_chars or 16000),
    )


def _has_any_active_db_channel() -> bool:
    """查询数据库是否存在激活渠道；不吞 DatabaseError，交由上层 Fail-Closed 处理。"""
    return AIChannel.objects.filter(is_active=True).exists()


def _config_error_runtime(
    reason: str = "读取站点 AI 配置失败，已禁止外部请求并切换本地兜底。",
) -> RuntimeAIConfig:
    return RuntimeAIConfig(
        enabled=False,
        source="config_error",
        reason=reason,
    )


def resolve_runtime_ai_config(
    site: Site | None,
    *,
    ability_key: str = "metadata",
    template: AIPromptTemplate | None = None,
    allow_env_when_no_site_settings: bool = False,
) -> RuntimeAIConfig:
    """
    解析本次请求实际使用的 AI 渠道与模型配置。

    严格遵守 RFC §2.1 优先级与防漂移铁律：
    1. AIServiceSettings.ai_enabled=False 一票否决，严禁任何外发；
    2. 读取数据库站点设置或渠道遇到 DatabaseError 时严格 Fail-Closed（source="config_error"），绝不回退环境变量；
    3. 文本能力优先使用模板 override_channel/override_model（若配置），其次站点 text_channel/text_model；
    4. 仅当站点已开启 ai_enabled 且未配置数据库渠道（且数据库无激活渠道）时，回退读取服务端环境变量；
    5. 已选定渠道停用/故障时绝不静默漂移到其他第三方渠道。
    """
    try:
        site_cfg = AIServiceSettings.get_for_site_strict(site)
    except DatabaseError:
        return _config_error_runtime()

    if site_cfg is None:
        if allow_env_when_no_site_settings:
            try:
                has_db_channel = _has_any_active_db_channel()
            except DatabaseError:
                return _config_error_runtime()
            if not has_db_channel:
                return _resolve_env_fallback_config()
        return RuntimeAIConfig(
            enabled=False,
            source="disabled",
            reason="当前站点尚未开启 AI 助手总开关。",
        )

    if not site_cfg.ai_enabled:
        return RuntimeAIConfig(
            enabled=False,
            source="disabled",
            reason="站点 AI 总开关已关闭，禁止向外部模型发送正文。",
        )

    if ability_key == "image_annotation":
        if not site_cfg.vision_enabled:
            return RuntimeAIConfig(
                enabled=False,
                source="disabled",
                reason="站点视觉识图开关尚未开启。",
            )
        try:
            vision_channel = site_cfg.vision_channel
        except DatabaseError:
            return _config_error_runtime()
        if vision_channel is None:
            return RuntimeAIConfig(
                enabled=False,
                source="unconfigured",
                reason="尚未在站点设置中指定视觉识图渠道。",
            )
        return _config_from_channel(
            vision_channel,
            model=site_cfg.vision_model,
            source="site_channel",
        )

    # 纯文本能力：先看模板级覆盖渠道
    if template is not None and template.override_channel_id:
        try:
            ov_channel = template.override_channel
        except DatabaseError:
            return _config_error_runtime()
        ov_model = (template.override_model or "").strip()
        if not ov_model and site_cfg.text_channel_id == template.override_channel_id:
            ov_model = (site_cfg.text_model or "").strip()
        if not ov_model and ov_channel and isinstance(ov_channel.models, list) and ov_channel.models:
            ov_model = str(ov_channel.models[0]).strip()
        return _config_from_channel(ov_channel, model=ov_model, source="template_override")

    # 其次使用站点默认纯文本渠道
    if site_cfg.text_channel_id:
        try:
            text_channel = site_cfg.text_channel
        except DatabaseError:
            return _config_error_runtime()
        if text_channel is not None:
            return _config_from_channel(
                text_channel,
                model=site_cfg.text_model,
                source="site_channel",
            )

    # 站点已开启 AI 但未选数据库渠道：仅当数据库无激活渠道时才允许环境变量兼容回退
    try:
        has_db_channel = _has_any_active_db_channel()
    except DatabaseError:
        return _config_error_runtime()
    if not has_db_channel:
        return _resolve_env_fallback_config()

    return RuntimeAIConfig(
        enabled=False,
        source="unconfigured",
        reason="站点已开启 AI 总开关，但尚未在“站点 AI 服务设置”中选定默认纯文本渠道与模型。",
    )


def build_llm_client_from_config(
    config: RuntimeAIConfig,
    *,
    transport: Any = None,
    resolver: Callable[[str, int], Any] | None = None,
):
    """根据解析好的 RuntimeAIConfig 实例化底层大模型驱动。"""
    if not config.enabled:
        return None
    if transport is not None or config.driver == "httpx":
        return HttpxProvider(
            api_key=config.api_key,
            base_url=config.base_url,
            model=config.model,
            mode=config.protocol_mode,
            transport=transport,
            allow_store_false=config.allow_store_false,
            resolver=resolver,
        )
    return OpenAISDKProvider(
        api_key=config.api_key,
        base_url=config.base_url,
        model=config.model,
        mode=config.protocol_mode,
        allow_store_false=config.allow_store_false,
        resolver=resolver,
    )


def _ancestor_paths_within_site(anchor_page: Page, site: Site | None) -> list[str]:
    """
    按 Wagtail/treebeard 固定步长拆出 anchor_page 及其在 site.root_page 之内的全部祖先 path。
    绝不越过当前站点根页，且无需额外 SQL 查询。
    """
    path = str(getattr(anchor_page, "path", "") or "")
    if not path:
        return []
    steplen = int(getattr(Page, "steplen", 4) or 4)
    root_path = ""
    if site is not None and getattr(site, "root_page", None) is not None:
        root_path = str(site.root_page.path or "")
        if root_path and not path.startswith(root_path):
            return []
    min_len = len(root_path) if root_path else steplen
    paths: list[str] = []
    cur_len = len(path)
    while cur_len >= min_len and cur_len > 0:
        paths.append(path[:cur_len])
        cur_len -= steplen
    return paths


def resolve_prompt_template(
    site: Site | None,
    *,
    ability_key: str = "metadata",
    page_model: type | None = None,
    page: Page | None = None,
    parent_page: Page | None = None,
    explicit_template_key: str | None = None,
) -> TemplateResolution:
    """
    解析本次创作最匹配的提示词模板：
    1. 作者显式下拉选择的 template_key；
    2. 单次 SQL 沿当前页/父页祖先链向上查找最近有效栏目绑定（跳过别名与回收节点，不越过站点根）；
    3. 页面类型默认绑定；
    4. 站点通用默认绑定；
    5. 页面适配器声明的 default_template_key；
    6. 内置默认规则。
    """
    clean_explicit = str(explicit_template_key or "").strip()
    if clean_explicit:
        explicit_tpl = (
            AIPromptTemplate.objects.select_related("override_channel")
            .filter(template_key=clean_explicit, ability_key=ability_key, is_active=True)
            .first()
        )
        if explicit_tpl is not None:
            return TemplateResolution(
                template=explicit_tpl,
                match_scope="explicit",
                match_reason=f"已按手动选择使用模板：{explicit_tpl.name}（v{explicit_tpl.version}）",
            )

    if site is not None:
        anchor = page or parent_page
        if anchor is not None:
            ancestor_paths = _ancestor_paths_within_site(anchor, site)
            if ancestor_paths:
                recycled_ids = RecycleEntry.objects.filter(
                    status__in=["recycled", "restoring"]
                ).values("page_id")
                col_binding = (
                    AIPromptBinding.objects.select_related("template", "template__override_channel", "column_page")
                    .filter(
                        site=site,
                        ability_key=ability_key,
                        scope_type="column",
                        is_active=True,
                        template__is_active=True,
                        column_page__path__in=ancestor_paths,
                        column_page__alias_of__isnull=True,
                    )
                    .exclude(column_page_id__in=recycled_ids)
                    .order_by("-column_page__depth")
                    .first()
                )
                if col_binding is not None:
                    col_title = col_binding.column_page.title
                    tpl = col_binding.template
                    return TemplateResolution(
                        template=tpl,
                        match_scope="column",
                        match_reason=f"已按栏目【{col_title}】自动选中模板：{tpl.name}（v{tpl.version}）",
                        matched_column_title=col_title,
                        matched_column_id=col_binding.column_page_id,
                    )

        resolved_model = page_model or (getattr(page, "specific_class", None) if page is not None else None)
        if resolved_model is not None:
            ct = ContentType.objects.get_for_model(resolved_model)
            type_binding = (
                AIPromptBinding.objects.select_related("template", "template__override_channel")
                .filter(
                    site=site,
                    ability_key=ability_key,
                    scope_type="page_type",
                    page_content_type=ct,
                    is_active=True,
                    template__is_active=True,
                )
                .first()
            )
            if type_binding is not None:
                tpl = type_binding.template
                verbose = str(getattr(resolved_model._meta, "verbose_name", resolved_model.__name__))
                return TemplateResolution(
                    template=tpl,
                    match_scope="page_type",
                    match_reason=f"已按页面类型【{verbose}】自动选中模板：{tpl.name}（v{tpl.version}）",
                )

        site_binding = (
            AIPromptBinding.objects.select_related("template", "template__override_channel")
            .filter(
                site=site,
                ability_key=ability_key,
                scope_type="site_default",
                is_active=True,
                template__is_active=True,
            )
            .first()
        )
        if site_binding is not None:
            tpl = site_binding.template
            return TemplateResolution(
                template=tpl,
                match_scope="site_default",
                match_reason=f"已按站点默认规则选中模板：{tpl.name}（v{tpl.version}）",
            )

    resolved_model = page_model or (getattr(page, "specific_class", None) if page is not None else None)
    if resolved_model is not None:
        adapter = get_ai_page_adapter_for_model(resolved_model)
        if adapter is not None and adapter.default_template_key:
            adapter_tpl = (
                AIPromptTemplate.objects.select_related("override_channel")
                .filter(
                    template_key=adapter.default_template_key,
                    ability_key=ability_key,
                    is_active=True,
                )
                .first()
            )
            if adapter_tpl is not None:
                return TemplateResolution(
                    template=adapter_tpl,
                    match_scope="adapter_default",
                    match_reason=f"已按【{adapter.label}】推荐模板选中：{adapter_tpl.name}（v{adapter_tpl.version}）",
                )

    return TemplateResolution(
        template=None,
        match_scope="builtin",
        match_reason="未命中自定义模板，当前使用内置通用元数据提取规则。",
    )


def _page_or_ancestors_recycled(page: Page) -> bool:
    return is_page_or_ancestor_recycled(page)


def authorize_page_ai_action(
    user,
    *,
    site: Site | None,
    page_id: int | None = None,
    parent_id: int | None = None,
    type_key: str | None = None,
) -> PageAIAuthContext:
    """
    统一执行后台页面 AI 助手对象级细粒度鉴权：
    1. 必须是活跃登录用户且拥有 content_ai.use_ai_assistant（或超级管理员）；
    2. 编辑已有页：同站、非别名、非回收（含祖先）、can_edit()、未受他人编辑锁阻断、页面类型已注册；
    3. 新建页面：页面类型已注册、父页同站非别名非回收、can_add_subpage()、满足页面树父子规则与受限作者约束。
    """
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        raise PermissionDenied("请先登录后台账号。")

    if not (getattr(user, "is_superuser", False) or user.has_perm("content_ai.use_ai_assistant")):
        raise PermissionDenied("当前账号没有使用后台 AI 创作助手的权限（需授予 content_ai.use_ai_assistant）。")

    root_path = getattr(getattr(site, "root_page", None), "path", "") if site is not None else ""

    if page_id:
        raw_page = Page.objects.filter(id=page_id).first()
        if raw_page is None:
            raise PermissionDenied("目标页面不存在。")
        page = raw_page.specific
        if root_path and not page.path.startswith(root_path):
            raise PermissionDenied("目标页面不属于当前站点。")
        if getattr(page, "alias_of_id", None):
            raise PermissionDenied("别名页面不支持直接运行 AI 创作助手，请前往源页面操作。")
        if _page_or_ancestors_recycled(page):
            raise PermissionDenied("已移入回收站的页面禁止使用 AI 创作助手。")

        adapter = get_ai_page_adapter_for_model(type(page))
        if adapter is None:
            raise PermissionDenied("当前页面类型尚未接入 AI 创作助手。")

        if type_key and str(type_key).strip() != adapter.type_key:
            raise PermissionDenied("请求声明的页面类型与目标页面实际类型不一致。")

        if not page.permissions_for_user(user).can_edit():
            raise PermissionDenied("当前账号没有编辑此页面的权限。")

        lock = page.get_lock()
        if lock is not None and lock.for_user(user):
            raise PermissionDenied("该页面当前已被其他用户锁定，无法执行 AI 辅助操作。")

        return PageAIAuthContext(adapter=adapter, page=page, parent_page=page.get_parent())

    if parent_id:
        clean_type_key = str(type_key or "").strip()
        adapter = get_ai_page_adapter(clean_type_key)
        if adapter is None:
            raise PermissionDenied("未识别或未接入 AI 创作助手的页面类型。")

        target_model = adapter.resolve_model()
        raw_parent = Page.objects.filter(id=parent_id).first()
        if raw_parent is None:
            raise PermissionDenied("目标父栏目不存在。")
        parent_page = raw_parent.specific
        if root_path and not parent_page.path.startswith(root_path):
            raise PermissionDenied("目标父栏目不属于当前站点。")
        if getattr(parent_page, "alias_of_id", None):
            raise PermissionDenied("不能在别名页面下新建内容。")
        if _page_or_ancestors_recycled(parent_page):
            raise PermissionDenied("目标父栏目或其祖先已移入回收站。")

        if not parent_page.permissions_for_user(user).can_add_subpage():
            raise PermissionDenied("当前账号没有在此栏目下新建子页面的权限。")

        allowed_parents = tuple(target_model.allowed_parent_page_models())
        if (
            not target_model.can_create_at(parent_page)
            or parent_page.specific_class not in allowed_parents
            or target_model not in parent_page.specific_class.creatable_subpage_models()
        ):
            raise PermissionDenied(f"栏目“{parent_page.title}”不允许创建“{adapter.label}”。")

        if user_is_restricted_author_for_page(user, parent_page, policy=page_permission_policy):
            if not getattr(target_model, "author_creatable", False):
                raise PermissionDenied("受限作者无权新建此页面类型。")
            if not can_restricted_author_add_under_parent(user, parent_page):
                raise PermissionDenied("受限作者无权在该父页面下直接创建子页面，请选择栏目页或本人名下的未回收页面。")

        return PageAIAuthContext(adapter=adapter, page=None, parent_page=parent_page)

    raise PermissionDenied("必须提供有效的目标页面 ID 或父栏目 ID。")


def _sanitize_spec_value(
    spec: AIFieldSpec,
    raw_val: Any,
    *,
    extraction_stats: dict[str, Any],
    plain_text_len: int,
    summary_text: str,
) -> Any:
    """按 AIFieldSpec 声明的类型、枚举与范围规则通用清洗扩展字段，零硬编码具体模型。"""
    if spec.field_name == "search_description":
        text = str(raw_val or "").strip() or summary_text
        max_len = spec.max_length or 160
        return text[:max_len]

    if spec.kind == "choice":
        valid_codes = [str(code) for code, _ in spec.choices]
        candidate = str(raw_val or "").strip()
        if candidate in valid_codes:
            return candidate
        # 大小写无关兼容
        lower_map = {code.lower(): code for code in valid_codes}
        if candidate.lower() in lower_map:
            return lower_map[candidate.lower()]
        if spec.default_value in valid_codes:
            return spec.default_value
        # 若无默认，依据正文长度与步骤数粗略选择中档或首项
        if valid_codes:
            return valid_codes[1] if len(valid_codes) >= 3 else valid_codes[0]
        return ""

    if spec.kind == "integer":
        min_v = spec.min_value if spec.min_value is not None else 1
        max_v = spec.max_value if spec.max_value is not None else 600
        parsed_int: int | None = None
        if isinstance(raw_val, bool):
            parsed_int = None
        elif isinstance(raw_val, (int, float)):
            parsed_int = int(round(raw_val))
        elif isinstance(raw_val, str) and raw_val.strip():
            digits = "".join(ch for ch in raw_val if ch.isdigit())
            if digits:
                parsed_int = int(digits)
        if parsed_int is None:
            # 本地确定性兜底：结合步骤块数与正文长度估算（如指南预估耗时）
            step_count = int((extraction_stats.get("block_type_counts") or {}).get("step", 0))
            est = step_count * 5 + max(5, (plain_text_len // 450) * 5)
            if spec.default_value is not None and est <= 0:
                est = int(spec.default_value)
            parsed_int = est
        return max(min_v, min(max_v, parsed_int))

    text = str(raw_val or "").strip()
    if spec.max_length:
        text = text[: spec.max_length]
    return text


def generate_page_metadata_suggestion(
    *,
    user,
    site: Site | None,
    adapter: AIPageAdapter,
    payload: dict[str, Any],
    page: Page | None = None,
    parent_page: Page | None = None,
    transport: Any = None,
    resolver: Callable[[str, int], Any] | None = None,
    llm_client_override: Any = None,
) -> dict[str, Any]:
    """
    后台编辑页「元数据智能生成」主入口：
    - 读取编辑器实时积木；仅旧适配器支持 raw_markdown，不回读旧简介或 MongoDB 正式稿；
    - 自动按栏目/页面类型/站点解析模板，支持作者传入临时微调指令；
    - 执行 Redis 轻量限流并在 finally 释放防连点锁；
    - 严格按适配器 target_fields 白名单过滤与清洗返回建议，区分站内已有规范标签与建议新词。
    """
    started = time.monotonic()
    metadata_input = None
    if adapter.metadata_input_policy is not None:
        # This is the authorized adapter, never a policy supplied by the request.
        metadata_input = extract_metadata_input(payload.get("blocks"), policy=adapter.metadata_input_policy)
        extraction = metadata_input
        markdown_text = extraction.markdown_text
        plain_text_len = len(markdown_text)
        skipped = extraction.block_count - extraction.extracted_blocks
    else:
        extraction = extract_text_from_blocks(
            payload.get("blocks"),
            raw_markdown=str(payload.get("raw_markdown") or ""),
        )
        markdown_text = extraction.markdown_text
        plain_text_len = len(extraction.plain_text)
        skipped = extraction.skipped_blocks
    warnings = list(extraction.warnings)

    if not markdown_text.strip():
        raise ValueError("当前正文内容为空，请先输入正文文字后再生成 AI 元数据建议。")

    page_model = None
    try:
        page_model = adapter.resolve_model()
    except Exception:
        page_model = getattr(page, "specific_class", None)

    tpl_res = resolve_prompt_template(
        site,
        ability_key="metadata",
        page_model=page_model,
        page=page,
        parent_page=parent_page,
        explicit_template_key=payload.get("template_key"),
    )
    template = tpl_res.template

    runtime_cfg = resolve_runtime_ai_config(
        site,
        ability_key="metadata",
        template=template,
    )

    allow_external_req = bool(payload.get("allow_external_ai", True))
    allow_new_tags = bool(payload.get("allow_new_tags", False))
    user_instruction = str(payload.get("user_instruction") or "").strip()[:300]
    existing_title = str(payload.get("existing_title") or "").strip()
    source_name = str(payload.get("source_name") or "").strip()

    vocab_names = list(Tag.objects.order_by("name").values_list("name", flat=True)[:2000])
    extra_schema, extra_required = adapter.build_extra_schema()

    rate_decision = None
    llm_client = None
    use_external = False
    rate_limit_reason = ""
    total_deadline_seconds = float(min(max(runtime_cfg.timeout_seconds + 5, 10), 45))
    # 站点总开关关闭或数据库配置异常时一票否决，即使调用方传入 llm_client_override 也严禁外发
    external_allowed_by_policy = runtime_cfg.source not in {"disabled", "config_error"}

    if allow_external_req and external_allowed_by_policy and (runtime_cfg.enabled or llm_client_override is not None):
        site_id = int(getattr(site, "id", 0) or 0)
        user_id = int(getattr(user, "id", 0) or 0)
        rate_decision = acquire_rate_limit(
            site_id=site_id,
            user_id=user_id,
            ability_key="metadata",
            lock_ttl_seconds=int(total_deadline_seconds) + 5,
        )
        if rate_decision.allowed:
            use_external = True
            llm_client = llm_client_override or build_llm_client_from_config(
                runtime_cfg,
                transport=transport,
                resolver=resolver,
            )
        else:
            rate_limit_reason = rate_decision.reason
            warnings.append(rate_decision.message)
    elif allow_external_req and (not external_allowed_by_policy or not runtime_cfg.enabled):
        if runtime_cfg.reason:
            warnings.append(runtime_cfg.reason)

    try:
        suggestion = generate_metadata_with_fallback(
            markdown_text,
            source_name=source_name,
            existing_title=existing_title,
            allow_external_ai=use_external,
            llm_client=llm_client,
            vocabulary_tags=vocab_names,
            allow_new_tags=allow_new_tags,
            total_deadline_seconds=total_deadline_seconds,
            request_timeout_seconds=runtime_cfg.timeout_seconds,
            initial_budget_chars=int(runtime_cfg.max_input_chars or 16000),
            system_persona=(template.system_persona if template is not None else ""),
            field_prompts=(template.field_prompts if template is not None else None),
            user_instruction=user_instruction,
            extra_schema_properties=extra_schema or None,
            extra_required_fields=extra_required or None,
            template_key=(template.template_key if template is not None else ""),
            template_version=(int(template.version) if template is not None else 1),
            channel_name=runtime_cfg.channel_name,
            model_name=runtime_cfg.model,
            metadata_input=metadata_input,
            metadata_output_policy=adapter.metadata_output_policy,
        )
    finally:
        release_inflight_lock(rate_decision)

    warnings.extend(suggestion.warnings)

    # 按适配器声明的 target_fields 白名单组装可回填字段，绝不溢出任何未声明字段
    extraction_stats = {
        "block_count": extraction.block_count,
        "extracted_blocks": extraction.extracted_blocks,
        "skipped_blocks": skipped,
        "block_type_counts": extraction.block_type_counts,
        "plain_text_chars": plain_text_len,
    }
    fields_out: dict[str, Any] = {}
    allowed_names = set(adapter.field_map().keys())
    raw_extra_fields: dict[str, Any] = dict(suggestion.extra_fields or {})

    for spec in adapter.target_fields:
        fname = spec.field_name
        if fname == "title":
            val = suggestion.title[: spec.max_length] if spec.max_length else suggestion.title
            fields_out["title"] = val
        elif fname in {"summary", "intro"}:
            if adapter.metadata_output_policy:
                fields_out[fname] = suggestion.summary or None
            else:
                fields_out[fname] = suggestion.summary[: spec.max_length] if spec.max_length else suggestion.summary
        elif fname == "tags":
            fields_out["tags"] = list(suggestion.tags)
        elif fname in raw_extra_fields:
            fields_out[fname] = raw_extra_fields[fname]
        else:
            fields_out[fname] = None

    if callable(adapter.extra_field_sanitizer):
        sanitized = adapter.extra_field_sanitizer(
            dict(fields_out),
            {
                "extraction_stats": extraction_stats,
                "source": suggestion.source,
                "allow_new_tags": allow_new_tags,
                "raw_extra_fields": dict(raw_extra_fields),
            },
        )
        if isinstance(sanitized, dict):
            # 严格白名单过滤，防止 sanitizer 意外引入未声明字段
            fields_out = {k: v for k, v in sanitized.items() if k in allowed_names}

    # 最终由通用 spec 校验器兜底清洗所有非基础字段，保证枚举、数值区间与最大长度永不越界
    for spec in adapter.target_fields:
        fname = spec.field_name
        if fname in {"title", "summary", "intro", "tags"}:
            continue
        fields_out[fname] = _sanitize_spec_value(
            spec,
            fields_out.get(fname),
            extraction_stats=extraction_stats,
            plain_text_len=plain_text_len,
            summary_text=suggestion.summary,
        )

    latency_ms = max(1, int((time.monotonic() - started) * 1000))

    # 安全审计日志：仅记录能力、模板版本、渠道/模型名、耗时与来源，绝不记录正文、提示词或密钥
    logger.info(
        "content_ai.metadata_suggest user_id=%s site_id=%s type_key=%s source=%s "
        "template=%s@v%s channel=%s model=%s blocks=%s skipped=%s latency_ms=%s rate_limit=%s",
        getattr(user, "id", None),
        getattr(site, "id", None),
        adapter.type_key,
        suggestion.source,
        template.template_key if template else "builtin",
        template.version if template else 0,
        runtime_cfg.channel_name or "-",
        runtime_cfg.model or "-",
        extraction.extracted_blocks,
        skipped,
        latency_ms,
        rate_limit_reason or "ok",
    )

    return {
        "suggestions": fields_out,
        "matched_tags": list(suggestion.matched_tags),
        "suggested_new_tags": list(suggestion.suggested_new_tags),
        "source": suggestion.source,
        "template": {
            "template_key": template.template_key if template else "",
            "name": template.name if template else "内置默认规则",
            "version": int(template.version) if template else 0,
            "match_scope": tpl_res.match_scope,
            "match_reason": tpl_res.match_reason,
            "matched_column_title": tpl_res.matched_column_title,
            "matched_column_id": tpl_res.matched_column_id,
        },
        "warnings": warnings,
        "extraction_stats": extraction_stats,
        "digest_stats": dict(suggestion.digest_stats or {}),
        "runtime": {
            "channel_name": runtime_cfg.channel_name,
            "model_name": runtime_cfg.model,
            "config_source": runtime_cfg.source,
            "latency_ms": latency_ms,
        },
    }
