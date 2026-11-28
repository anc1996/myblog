"""
全站 AI 创作助手核心数据模型 (content_ai.models)。

模型拆分与安全边界：
1. AIChannel：上游 AI 渠道池（仅超级管理员可见与管理），API 密钥经 MultiFernet 加密落库，
   严禁继承 RevisionMixin，__str__/__repr__ 严禁包含密文或明文；
2. AIServiceSettings：站点级总开关与纯文本/视觉模型默认路由（BaseSiteSetting，默认 ai_enabled=False）；
3. AIPromptTemplate：可多场景复用的结构化提示词模板，修改内容时事务内原子递增 version；
4. AIPromptBinding：栏目 / 页面类型 / 站点默认三层自动绑定规则，由 PostgreSQL 条件唯一约束保护。
"""

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import DatabaseError, models, models as db_models, transaction
from django.views.decorators.debug import sensitive_variables
from wagtail.contrib.settings.models import BaseSiteSetting

from .crypto import decrypt_api_key, encrypt_api_key, mask_api_key_hint
from .engine.errors import LLMProviderError
from .engine.network_guard import normalize_base_url, validate_outbound_url


def _clean_model_list(raw_models) -> list[str]:
    if not raw_models:
        return []
    if not isinstance(raw_models, (list, tuple)):
        raise ValidationError("模型列表必须为字符串数组。")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_models:
        text = "".join(ch for ch in str(item or "") if ord(ch) >= 32 and ord(ch) != 127).strip()
        if not text:
            continue
        if len(text) > 160:
            raise ValidationError(f"模型名称过长（上限 160 字符）：{text[:32]}...")
        key = text.casefold()
        if key not in seen:
            seen.add(key)
            cleaned.append(text)
    return cleaned


class AIChannel(models.Model):
    """
    AI 上游渠道池（仅限超级管理员维护）。
    严禁混入 Wagtail RevisionMixin，防止加密密钥与配置误入历史版本表。
    """

    PROVIDER_TYPE_CHOICES = [
        ("openai_compatible", "OpenAI 兼容接口（New API / OpenAI / DeepSeek / Ollama 等）"),
    ]
    DRIVER_CHOICES = [
        ("openai_sdk", "OpenAI 官方 SDK"),
        ("httpx", "轻量 HTTPX 驱动"),
    ]
    PROTOCOL_MODE_CHOICES = [
        ("chat_completions", "Chat Completions（JSON Schema 严格结构化）"),
        ("chat_json_object", "Chat Completions（JSON Object 广泛兼容）"),
        ("responses", "Responses API（JSON Schema）"),
    ]
    TEST_STATUS_CHOICES = [
        ("untested", "未测试"),
        ("ok", "连通正常"),
        ("error", "测试异常"),
    ]

    name = models.CharField(max_length=80, unique=True, verbose_name="渠道名称")
    provider_type = models.CharField(
        max_length=32,
        choices=PROVIDER_TYPE_CHOICES,
        default="openai_compatible",
        verbose_name="上游协议类型",
    )
    driver = models.CharField(
        max_length=24,
        choices=DRIVER_CHOICES,
        default="openai_sdk",
        verbose_name="底层驱动",
    )
    protocol_mode = models.CharField(
        max_length=32,
        choices=PROTOCOL_MODE_CHOICES,
        default="chat_completions",
        verbose_name="接口模式",
    )
    base_url = models.CharField(
        max_length=300,
        verbose_name="自定义 API 域名",
        help_text="填写协议与域名（例如 https://api.example.com），无需填尾部斜杠或 /v1。",
    )
    api_path_prefix = models.CharField(
        max_length=64,
        default="/v1",
        blank=True,
        verbose_name="API 路径前缀",
        help_text="绝大多数 OpenAI 兼容网关默认 /v1；非标准路径如 /coding/v1 可按需修改。",
    )
    encrypted_api_key = models.TextField(
        blank=True,
        default="",
        editable=False,
        verbose_name="加密 API 密钥",
    )
    api_key_hint = models.CharField(
        max_length=32,
        blank=True,
        default="",
        editable=False,
        verbose_name="密钥脱敏尾号",
    )
    models = db_models.JSONField(
        default=list,
        blank=True,
        verbose_name="已启用模型列表",
    )
    discovered_models = db_models.JSONField(
        default=list,
        blank=True,
        verbose_name="上游发现模型缓存",
    )
    models_synced_at = db_models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="最近同步模型时间",
    )
    allow_store_false = db_models.BooleanField(
        default=True,
        verbose_name="强制携带 store=False",
        help_text="隐私红线：关闭后将禁止向该渠道发送任何站内正文。",
    )
    timeout_seconds = db_models.PositiveSmallIntegerField(
        default=15,
        validators=[MinValueValidator(3), MaxValueValidator(60)],
        verbose_name="单次请求超时（秒）",
    )
    max_input_chars = db_models.PositiveIntegerField(
        default=16000,
        validators=[MinValueValidator(2000), MaxValueValidator(120000)],
        verbose_name="最大摘要字符预算",
    )
    is_active = db_models.BooleanField(default=True, db_index=True, verbose_name="启用渠道")
    last_tested_at = db_models.DateTimeField(null=True, blank=True, verbose_name="最近连通性测试时间")
    last_test_status = db_models.CharField(
        max_length=16,
        choices=TEST_STATUS_CHOICES,
        default="untested",
        verbose_name="最近测试状态",
    )
    last_test_message = db_models.CharField(
        max_length=300,
        blank=True,
        default="",
        verbose_name="最近测试诊断",
    )
    created_at = db_models.DateTimeField(auto_now_add=True, verbose_name="创建时间")
    updated_at = db_models.DateTimeField(auto_now=True, verbose_name="更新时间")

    class Meta:
        ordering = ["-is_active", "name"]
        verbose_name = "AI 上游渠道"
        verbose_name_plural = "AI 上游渠道"

    def __str__(self) -> str:
        state = "启用" if self.is_active else "停用"
        return f"{self.name}（{state}）"

    def __repr__(self) -> str:
        # 严禁在 repr 中输出 encrypted_api_key 或任何密钥片段
        return (
            f"<AIChannel id={self.pk!r} name={self.name!r} "
            f"provider={self.provider_type!r} active={self.is_active!r}>"
        )

    @property
    def has_api_key(self) -> bool:
        return bool((self.encrypted_api_key or "").strip())

    @sensitive_variables("plaintext", "cleaned")
    def set_api_key(self, plaintext: str) -> None:
        """加密写入新的 API 密钥并刷新脱敏尾号提示。"""
        cleaned = str(plaintext or "").strip()
        if not cleaned:
            raise ValueError("API 密钥不能为空。")
        self.encrypted_api_key = encrypt_api_key(cleaned)
        self.api_key_hint = mask_api_key_hint(cleaned)

    @sensitive_variables("plaintext")
    def get_api_key(self) -> str:
        """解密读取当前渠道的 API 密钥明文（仅限内存中发起出网请求瞬间使用）。"""
        if not self.has_api_key:
            return ""
        plaintext = decrypt_api_key(self.encrypted_api_key)
        return plaintext

    def effective_api_base(self) -> str:
        """推导无重复 `/v1` 且无尾部斜杠的实际 OpenAI 兼容接口根地址。"""
        return normalize_base_url(self.base_url, self.api_path_prefix)[2]

    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}
        try:
            clean_base, clean_prefix, effective_base = normalize_base_url(self.base_url, self.api_path_prefix)
            self.base_url = clean_base
            self.api_path_prefix = clean_prefix
            # 保存表单时先执行静态协议/userinfo/IP 字面量 SSRF 拦截（跳过真实外网 DNS，避免离线环境误阻断）
            validate_outbound_url(effective_base, skip_dns_for_mock=True)
        except (ValueError, LLMProviderError) as exc:
            errors["base_url"] = str(exc)

        try:
            self.models = _clean_model_list(self.models)
        except ValidationError as exc:
            errors["models"] = "; ".join(exc.messages)

        if self.discovered_models is None:
            self.discovered_models = []
        elif not isinstance(self.discovered_models, list):
            errors["discovered_models"] = "上游发现模型缓存必须为数组。"

        if errors:
            raise ValidationError(errors)


class AIServiceSettings(BaseSiteSetting):
    """
    站点级 AI 功能总开关与默认路由设置（仅超级管理员可修改）。
    默认关闭 ai_enabled=False，确保关闭 AI 时整站零外发、100% 正常运行。
    注：已移除 Wagtail 原生 @register_setting 入口，统一通过 /admin/content-ai/settings/ 专属超管视图管理。
    """

    ai_enabled = models.BooleanField(
        default=False,
        verbose_name="开启站点 AI 助手",
        help_text="总开关（一票否决）：关闭时所有后台编辑与导入均禁止向外部模型发送正文。",
    )
    text_channel = models.ForeignKey(
        AIChannel,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="text_site_settings",
        verbose_name="纯文本默认渠道",
    )
    text_model = models.CharField(
        max_length=160,
        blank=True,
        default="",
        verbose_name="纯文本默认模型",
    )
    vision_enabled = models.BooleanField(
        default=False,
        verbose_name="开启视觉识图辅助（第 3 期预留）",
    )
    vision_channel = models.ForeignKey(
        AIChannel,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="vision_site_settings",
        verbose_name="视觉识图默认渠道",
    )
    vision_model = models.CharField(
        max_length=160,
        blank=True,
        default="",
        verbose_name="视觉识图默认模型",
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="最后更新时间")

    class Meta:
        verbose_name = "站点 AI 服务设置"
        verbose_name_plural = "站点 AI 服务设置"

    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}
        self.text_model = "".join(ch for ch in str(self.text_model or "") if ord(ch) >= 32 and ord(ch) != 127).strip()
        self.vision_model = "".join(ch for ch in str(self.vision_model or "") if ord(ch) >= 32 and ord(ch) != 127).strip()

        if self.text_model and not self.text_channel_id:
            errors["text_channel"] = "指定纯文本默认模型时必须先选择对应的上游渠道。"
        if self.vision_model and not self.vision_channel_id:
            errors["vision_channel"] = "指定视觉识图模型时必须先选择对应的上游渠道。"
        if errors:
            raise ValidationError(errors)

    @classmethod
    def get_for_site_strict(cls, site) -> "AIServiceSettings | None":
        """严格只读获取站点 AI 设置；无记录返回 None，数据库异常直接向上抛出（Fail-Closed）。"""
        if site is None:
            return None
        site_id = getattr(site, "id", None) or (site if isinstance(site, int) else None)
        if not site_id:
            return None
        return (
            cls.objects.select_related("text_channel", "vision_channel")
            .filter(site_id=site_id)
            .first()
        )

    @classmethod
    def get_for_site_readonly(cls, site) -> "AIServiceSettings | None":
        """纯展示场景只读获取站点 AI 设置；空表或数据库异常时返回 None，绝不隐式写库。"""
        try:
            return cls.get_for_site_strict(site)
        except DatabaseError:
            return None


class AIPromptTemplate(models.Model):
    """
    跨页面复用的结构化 AI 提示词模板。
    每当 system_persona 或 field_prompts 内容变动时，在 save() 事务内原子自增 version。
    """

    ABILITY_CHOICES = [
        ("metadata", "元数据智能生成"),
        ("outline", "大纲与文章骨架生成"),
        ("rewrite_selection", "局部段落辅助改写"),
        ("structure_check", "发布前结构体检"),
        ("image_annotation", "图片辅助注释"),
    ]

    template_key = models.SlugField(
        max_length=64,
        unique=True,
        verbose_name="模板唯一标识",
        help_text="稳定英文标识（如 tech_database、gov_exam_notes），用于预置与绑定引用。",
    )
    ability_key = models.CharField(
        max_length=32,
        choices=ABILITY_CHOICES,
        default="metadata",
        db_index=True,
        verbose_name="适用能力",
    )
    name = models.CharField(max_length=80, verbose_name="模板名称")
    description = models.CharField(max_length=255, blank=True, default="", verbose_name="适用场景说明")
    system_persona = models.TextField(
        max_length=2000,
        verbose_name="角色与文风总指令",
        help_text="定义 AI 扮演的编辑角色、行文风格与严谨度要求（上限 2,000 字）。",
    )
    field_prompts = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="分字段细分提示词",
        help_text="JSON 键值对，例如 {\"title\": \"...\", \"summary\": \"...\", \"tags\": \"...\"}。",
    )
    is_active = models.BooleanField(default=True, db_index=True, verbose_name="启用模板")
    version = models.PositiveIntegerField(default=1, editable=False, verbose_name="模板版本号")
    override_channel = models.ForeignKey(
        AIChannel,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="override_templates",
        verbose_name="覆盖渠道（可选）",
        help_text="留空时自动继承站点默认文本渠道。",
    )
    override_model = models.CharField(
        max_length=160,
        blank=True,
        default="",
        verbose_name="覆盖模型（可选）",
        help_text="留空时自动继承站点默认文本模型。",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_ai_prompt_templates",
        verbose_name="创建人",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_ai_prompt_templates",
        verbose_name="最后修改人",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="更新时间")

    class Meta:
        ordering = ["ability_key", "name"]
        verbose_name = "AI 提示词模板"
        verbose_name_plural = "AI 提示词模板"
        permissions = [
            ("use_ai_assistant", "可使用后台 AI 创作助手"),
            ("manage_prompt_templates", "可管理 AI 提示词模板"),
        ]

    def __str__(self) -> str:
        return f"{self.name}（{self.template_key} v{self.version}）"

    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}
        if len(str(self.system_persona or "")) > 2000:
            errors["system_persona"] = "角色与文风总指令不能超过 2,000 字。"
        if self.field_prompts is None:
            self.field_prompts = {}
        if not isinstance(self.field_prompts, dict):
            errors["field_prompts"] = "分字段细分提示词必须是 JSON 对象。"
        else:
            cleaned_fp: dict[str, str] = {}
            for k, v in self.field_prompts.items():
                key = str(k or "").strip()
                if not key or len(key) > 64:
                    errors["field_prompts"] = "分字段提示词的字段名不能为空且不超过 64 字符。"
                    break
                val = str(v or "").strip()
                if len(val) > 1000:
                    errors["field_prompts"] = f"字段 `{key}` 的提示词长度不能超过 1,000 字。"
                    break
                if val:
                    cleaned_fp[key] = val
            if "field_prompts" not in errors:
                self.field_prompts = cleaned_fp

        self.override_model = "".join(
            ch for ch in str(self.override_model or "") if ord(ch) >= 32 and ord(ch) != 127
        ).strip()
        if self.override_model and not self.override_channel_id:
            errors["override_channel"] = "指定覆盖模型时必须同时选择覆盖渠道。"

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        should_check_version = (
            self.pk is not None
            and not kwargs.get("force_insert", False)
            and (
                update_fields is None
                or "system_persona" in update_fields
                or "field_prompts" in update_fields
                or "version" in update_fields
            )
        )
        if should_check_version:
            with transaction.atomic():
                existing = (
                    type(self)
                    .objects.select_for_update()
                    .filter(pk=self.pk)
                    .only("system_persona", "field_prompts", "version")
                    .first()
                )
                if existing is not None:
                    if (
                        existing.system_persona != self.system_persona
                        or (existing.field_prompts or {}) != (self.field_prompts or {})
                    ):
                        self.version = int(existing.version) + 1
                        if update_fields is not None and "version" not in update_fields:
                            kwargs["update_fields"] = list(update_fields) + ["version"]
                    else:
                        # 即使提示词正文未改动，也强制同步锁内最新版本号，杜绝并发写入导致版本倒退
                        self.version = int(existing.version)
                return super().save(*args, **kwargs)
        return super().save(*args, **kwargs)


class AIPromptBinding(models.Model):
    """
    提示词模板三层自动套用绑定规则：
    1. column：按祖先栏目链最近匹配（兼容多级子栏目与嵌套子文章）；
    2. page_type：按页面 ContentType 默认匹配；
    3. site_default：站点级兜底默认模板。
    """

    SCOPE_TYPE_CHOICES = [
        ("column", "指定栏目（含子页面自动继承）"),
        ("page_type", "页面类型默认"),
        ("site_default", "站点通用默认"),
    ]

    site = models.ForeignKey(
        "wagtailcore.Site",
        on_delete=models.CASCADE,
        related_name="ai_prompt_bindings",
        verbose_name="所属站点",
    )
    ability_key = models.CharField(
        max_length=32,
        choices=AIPromptTemplate.ABILITY_CHOICES,
        default="metadata",
        db_index=True,
        verbose_name="适用能力",
    )
    scope_type = models.CharField(
        max_length=24,
        choices=SCOPE_TYPE_CHOICES,
        verbose_name="绑定层级",
    )
    column_page = models.ForeignKey(
        "wagtailcore.Page",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="ai_prompt_bindings",
        verbose_name="目标栏目页",
    )
    page_content_type = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="ai_prompt_bindings",
        verbose_name="目标页面类型",
    )
    template = models.ForeignKey(
        AIPromptTemplate,
        on_delete=models.PROTECT,
        related_name="bindings",
        verbose_name="绑定模板",
    )
    is_active = models.BooleanField(default=True, db_index=True, verbose_name="启用绑定")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="更新时间")

    class Meta:
        ordering = ["site_id", "ability_key", "scope_type", "-updated_at"]
        verbose_name = "AI 模板自动绑定"
        verbose_name_plural = "AI 模板自动绑定"
        constraints = [
            models.UniqueConstraint(
                fields=["site", "ability_key", "column_page"],
                condition=models.Q(scope_type="column", is_active=True),
                name="content_ai_uniq_active_column_binding",
            ),
            models.UniqueConstraint(
                fields=["site", "ability_key", "page_content_type"],
                condition=models.Q(scope_type="page_type", is_active=True),
                name="content_ai_uniq_active_page_type_binding",
            ),
            models.UniqueConstraint(
                fields=["site", "ability_key"],
                condition=models.Q(scope_type="site_default", is_active=True),
                name="content_ai_uniq_active_site_default_binding",
            ),
        ]

    def __str__(self) -> str:
        target = ""
        if self.scope_type == "column" and self.column_page_id:
            target = f"栏目:{self.column_page.title}"
        elif self.scope_type == "page_type" and self.page_content_type_id:
            target = f"类型:{self.page_content_type.app_label}.{self.page_content_type.model}"
        else:
            target = "站点默认"
        return f"[{self.ability_key}] {target} -> {self.template.name}"

    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}

        if self.scope_type == "column":
            if not self.column_page_id:
                errors["column_page"] = "按栏目绑定时必须选择目标栏目页。"
            if self.page_content_type_id:
                errors["page_content_type"] = "按栏目绑定时不能同时指定页面类型。"
            if self.column_page_id and self.site_id:
                root_path = getattr(getattr(self.site, "root_page", None), "path", "")
                if root_path and not self.column_page.path.startswith(root_path):
                    errors["column_page"] = "所选栏目页不属于当前站点。"
                if getattr(self.column_page, "alias_of_id", None):
                    errors["column_page"] = "不能将 AI 模板绑定到别名页面。"
        elif self.scope_type == "page_type":
            if not self.page_content_type_id:
                errors["page_content_type"] = "按页面类型绑定时必须选择目标页面类型。"
            if self.column_page_id:
                errors["column_page"] = "按页面类型绑定时不能同时指定栏目页。"
        elif self.scope_type == "site_default":
            if self.column_page_id:
                errors["column_page"] = "站点默认绑定不能指定栏目页。"
            if self.page_content_type_id:
                errors["page_content_type"] = "站点默认绑定不能指定页面类型。"

        if self.template_id and self.template.ability_key != self.ability_key:
            errors["template"] = "所选模板的适用能力与当前绑定规则不一致。"

        if errors:
            raise ValidationError(errors)
