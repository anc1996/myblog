"""
全站 AI 创作助手后台表单定义 (content_ai.forms)。

安全与交互约定：
1. AIChannelForm 中的 API 密钥输入框永远保持为空白密码框（render_value=False），
   编辑页绝不向 HTML 源码回填加密密文或明文；留空提交自动保留原有密钥；
2. 已启用模型列表支持 JSON 数组或逗号/换行文本双向解析，并复用模型层 _clean_model_list 去重清洗；
3. AIPromptTemplateAdminForm 与 AIPromptBindingAdminForm 供 Wagtail SnippetViewSet 使用。
"""

from __future__ import annotations

import json
import re
from typing import Any

from django import forms
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.views.decorators.debug import sensitive_variables
from wagtail.admin.forms import WagtailAdminModelForm

from .crypto import AIEncryptionConfigError, resolve_encryption_keys
from .models import (
    AIChannel,
    AIPromptBinding,
    AIPromptTemplate,
    AIServiceSettings,
    _clean_model_list,
)
from .registry import list_ai_page_adapters


class AIChannelForm(forms.ModelForm):
    """上游 AI 渠道新增/编辑表单（支持空白密码留空保留、模型 Chips JSON 同步）。"""

    api_key_input = forms.CharField(
        label="API 密钥",
        required=False,
        strip=True,
        widget=forms.PasswordInput(
            render_value=False,
            attrs={
                "autocomplete": "new-password",
                "class": "cai-input",
            },
        ),
        help_text="密钥将使用 MultiFernet 对称加密存储；页面源码绝不输出明文或密文。",
    )
    models_json = forms.CharField(
        label="已启用模型列表",
        required=False,
        widget=forms.HiddenInput(
            attrs={
                "data-ai-models-json": "true",
            }
        ),
    )

    class Meta:
        model = AIChannel
        fields = [
            "name",
            "provider_type",
            "driver",
            "protocol_mode",
            "base_url",
            "api_path_prefix",
            "timeout_seconds",
            "max_input_chars",
            "allow_store_false",
            "is_active",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "cai-input", "placeholder": "例如：主站 OpenAI / DeepSeek"}),
            "provider_type": forms.Select(attrs={"class": "cai-select"}),
            "driver": forms.Select(attrs={"class": "cai-select"}),
            "protocol_mode": forms.Select(attrs={"class": "cai-select"}),
            "base_url": forms.TextInput(attrs={"class": "cai-input", "placeholder": "https://api.example.com"}),
            "api_path_prefix": forms.TextInput(attrs={"class": "cai-input", "placeholder": "/v1"}),
            "timeout_seconds": forms.NumberInput(attrs={"class": "cai-input", "min": 3, "max": 60}),
            "max_input_chars": forms.NumberInput(attrs={"class": "cai-input", "min": 2000, "max": 120000}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and self.instance.has_api_key:
            self.fields["api_key_input"].widget.attrs["placeholder"] = "留空以保留现有密钥"
        else:
            self.fields["api_key_input"].widget.attrs["placeholder"] = "请输入上游 API 密钥（加密保存）"

        if self.instance and self.instance.pk:
            self.fields["models_json"].initial = json.dumps(
                list(self.instance.models or []),
                ensure_ascii=False,
            )
        else:
            self.fields["models_json"].initial = "[]"

    def clean_models_json(self) -> list[str]:
        raw = (self.cleaned_data.get("models_json") or "").strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValidationError(f"模型列表 JSON 格式错误：{exc}") from exc
            return _clean_model_list(parsed)
        # 兼容纯文本逗号/换行分隔输入
        items = [seg.strip() for seg in re.split(r"[\r\n,;]+", raw) if seg.strip()]
        return _clean_model_list(items)

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        api_key = (cleaned.get("api_key_input") or "").strip()
        if api_key:
            try:
                resolve_encryption_keys()
            except AIEncryptionConfigError as exc:
                self.add_error("api_key_input", str(exc))

        if "models_json" in cleaned:
            self.instance.models = cleaned["models_json"]
        return cleaned

    @sensitive_variables("raw_key", "api_key", "plaintext")
    def save(self, commit: bool = True) -> AIChannel:
        instance: AIChannel = super().save(commit=False)
        instance.models = self.cleaned_data.get("models_json", [])
        api_key = (self.cleaned_data.get("api_key_input") or "").strip()
        is_existing = instance.pk is not None
        if api_key:
            try:
                instance.set_api_key(api_key)
            except AIEncryptionConfigError as exc:
                raise ValidationError({"api_key_input": str(exc)}) from exc
        if commit:
            if is_existing and not api_key:
                # 编辑已有渠道且密钥留空时，仅更新非密钥字段，防止并发密钥轮换或写入被旧表单覆盖
                instance.save(
                    update_fields=[
                        "name",
                        "provider_type",
                        "driver",
                        "protocol_mode",
                        "base_url",
                        "api_path_prefix",
                        "timeout_seconds",
                        "max_input_chars",
                        "allow_store_false",
                        "is_active",
                        "models",
                        "updated_at",
                    ]
                )
            else:
                instance.save()
        return instance


class AIServiceSettingsForm(forms.ModelForm):
    """站点级 AI 总开关与纯文本/视觉识图默认路由设置表单。"""

    class Meta:
        model = AIServiceSettings
        fields = [
            "ai_enabled",
            "text_channel",
            "text_model",
            "vision_enabled",
            "vision_channel",
            "vision_model",
        ]
        widgets = {
            "text_channel": forms.Select(attrs={"class": "cai-select", "data-ai-channel-select": "text"}),
            "text_model": forms.TextInput(attrs={"class": "cai-input", "data-ai-model-input": "text"}),
            "vision_channel": forms.Select(attrs={"class": "cai-select", "data-ai-channel-select": "vision"}),
            "vision_model": forms.TextInput(attrs={"class": "cai-input", "data-ai-model-input": "vision"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        channel_qs = AIChannel.objects.order_by("-is_active", "name")
        self.fields["text_channel"].queryset = channel_qs
        self.fields["text_channel"].empty_label = "— 未指定（无激活渠道时可兼容环境变量）—"
        self.fields["vision_channel"].queryset = channel_qs
        self.fields["vision_channel"].empty_label = "— 未指定 —"

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        ai_enabled = bool(cleaned.get("ai_enabled"))
        vision_enabled = bool(cleaned.get("vision_enabled"))
        text_channel: AIChannel | None = cleaned.get("text_channel")
        vision_channel: AIChannel | None = cleaned.get("vision_channel")

        if ai_enabled and text_channel is not None and not text_channel.is_active:
            self.add_error("text_channel", "所选纯文本默认渠道处于停用状态，请先启用或改选其他可用渠道。")
        if vision_enabled and vision_channel is not None and not vision_channel.is_active:
            self.add_error("vision_channel", "所选视觉识图渠道处于停用状态，请先启用或改选其他可用渠道。")
        return cleaned


class AIPromptTemplateAdminForm(WagtailAdminModelForm):
    """Wagtail Snippet 后台管理使用的提示词模板表单。"""

    class Meta:
        model = AIPromptTemplate
        fields = [
            "template_key",
            "ability_key",
            "name",
            "description",
            "system_persona",
            "field_prompts",
            "is_active",
            "override_channel",
            "override_model",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "override_channel" in self.fields:
            self.fields["override_channel"].queryset = AIChannel.objects.order_by("-is_active", "name")
        fp = self.initial.get("field_prompts")
        if isinstance(fp, dict):
            self.initial["field_prompts"] = json.dumps(fp, ensure_ascii=False, indent=2)


class AIPromptBindingAdminForm(WagtailAdminModelForm):
    """Wagtail Snippet 后台管理使用的模板三层自动绑定表单。"""

    class Meta:
        model = AIPromptBinding
        fields = [
            "site",
            "ability_key",
            "scope_type",
            "column_page",
            "page_content_type",
            "template",
            "is_active",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "page_content_type" in self.fields:
            adapters = list_ai_page_adapters()
            ct_ids: list[int] = []
            for adapter in adapters:
                try:
                    model_cls = adapter.resolve_model()
                    ct_ids.append(ContentType.objects.get_for_model(model_cls).pk)
                except Exception:
                    continue
            if not adapters or not ct_ids:
                self.fields["page_content_type"].queryset = ContentType.objects.none()
            else:
                if getattr(self.instance, "page_content_type_id", None):
                    ct_ids.append(self.instance.page_content_type_id)
                self.fields["page_content_type"].queryset = ContentType.objects.filter(
                    pk__in=ct_ids
                ).order_by("app_label", "model")
        if "template" in self.fields:
            self.fields["template"].queryset = AIPromptTemplate.objects.order_by("ability_key", "name")
