"""
全站页面 AI 创作适配器注册表 (AIAuthoringRegistry)。

严格遵守共享层零页面硬编码铁律：
- 本模块绝不 import 任何具体业务 Page 模型（如 BlogPage / GuidePage / ProjectPage）；
- 各业务 App 在 AppConfig.ready() 中主动注册自身 AIPageAdapter；
- 新增第 4 类页面 XxPage 时，仅需在其所属 App 注册适配器，共享层 content_ai 零改动即可获得后台 AI 助手。
"""

from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from django.apps import apps

SUPPORTED_FIELD_KINDS = frozenset(
    {
        "text",
        "textarea",
        "streamfield_single_markdown",
        "tags",
        "choice",
        "integer",
    }
)

SUPPORTED_OVERWRITE_POLICIES = frozenset(
    {
        "replace",
        "insert_when_empty_else_preview",
        "preview_only",
    }
)

_BASE_SUGGESTION_FIELDS = frozenset({"title", "summary", "intro", "tags"})


@dataclass(frozen=True)
class AIFieldSpec:
    """声明某个页面类型允许 AI 建议与回填的单个字段契约。"""

    field_name: str
    label: str
    kind: str = "text"
    max_length: int | None = None
    choices: tuple[tuple[str, str], ...] = ()
    min_value: int | None = None
    max_value: int | None = None
    schema_description: str = ""
    prompt_key: str = ""
    required: bool = False
    dom_selector: str = ""
    overwrite_policy: str = "replace"
    default_value: Any = None

    def __post_init__(self) -> None:
        if not str(self.field_name or "").strip():
            raise ValueError("AIFieldSpec.field_name 不能为空。")
        if self.kind not in SUPPORTED_FIELD_KINDS:
            raise ValueError(f"不支持的字段类型 kind={self.kind!r}")
        if self.overwrite_policy not in SUPPORTED_OVERWRITE_POLICIES:
            raise ValueError(f"不支持的回填策略 overwrite_policy={self.overwrite_policy!r}")

    def to_json_schema_property(self) -> dict[str, Any]:
        """为扩展字段自动推导严格的 OpenAI JSON Schema 定义。"""
        if self.kind == "choice" and self.choices:
            prop: dict[str, Any] = {
                "type": "string",
                "enum": [str(code) for code, _ in self.choices],
            }
        elif self.kind == "integer":
            prop = {"type": "integer"}
            if self.min_value is not None:
                prop["minimum"] = int(self.min_value)
            if self.max_value is not None:
                prop["maximum"] = int(self.max_value)
        elif self.kind == "tags":
            prop = {"type": "array", "items": {"type": "string"}}
        else:
            prop = {"type": "string"}
        if self.schema_description:
            prop["description"] = self.schema_description
        return prop

    def to_client_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["choices"] = [{"value": k, "label": v} for k, v in self.choices]
        return data


@dataclass
class AIPageAdapter:
    """业务页面类型向全站 AI 创作助手注册的能力与字段契约。"""

    type_key: str
    model_label: str
    label: str
    source_fields: tuple[str, ...] = ("body",)
    target_fields: tuple[AIFieldSpec, ...] = ()
    supported_abilities: tuple[str, ...] = ("metadata",)
    default_template_key: str = ""
    extra_schema_properties: dict[str, dict[str, Any]] = field(default_factory=dict)
    extra_field_sanitizer: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    supports_guide_steps: bool = False
    default_outline_style: str = ""
    structure_check_rules: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None
    metadata_input_policy: dict[str, tuple[str, ...] | None] | None = None
    metadata_output_policy: bool = False
    structure_target_fields: tuple[str, ...] = ()
    study_check_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self.type_key = str(self.type_key or "").strip()
        self.model_label = str(self.model_label or "").strip()
        self.label = str(self.label or "").strip()
        if not self.type_key:
            raise ValueError("AIPageAdapter.type_key 不能为空。")
        if not self.model_label or "." not in self.model_label:
            raise ValueError(f"AIPageAdapter '{self.type_key}' 的 model_label 必须为 'app.Model' 格式。")
        if not self.label:
            raise ValueError(f"AIPageAdapter '{self.type_key}' 必须声明中文 label。")
        if not self.source_fields:
            self.source_fields = ("body",)
        self.supports_guide_steps = bool(self.supports_guide_steps)
        self.default_outline_style = str(self.default_outline_style or "").strip()

    @property
    def normalized_model_label(self) -> str:
        return self.model_label.lower()

    def resolve_model(self):
        app_label, model_name = self.model_label.split(".", 1)
        return apps.get_model(app_label, model_name)

    def field_map(self) -> dict[str, AIFieldSpec]:
        return {spec.field_name: spec for spec in self.target_fields}

    def summary_target_field(self) -> str | None:
        """返回当前页面接收正文摘要的字段名（例如 summary 或 intro）。"""
        fmap = self.field_map()
        if "summary" in fmap:
            return "summary"
        if "intro" in fmap:
            return "intro"
        return None

    def build_extra_schema(self) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """收集除 title/summary/tags 外的全部扩展字段 JSON Schema 与必填列表。"""
        props: dict[str, dict[str, Any]] = {}
        required: list[str] = []
        for spec in self.target_fields:
            if spec.field_name in _BASE_SUGGESTION_FIELDS:
                continue
            props[spec.field_name] = spec.to_json_schema_property()
            required.append(spec.field_name)
        for key, schema_def in (self.extra_schema_properties or {}).items():
            if key not in _BASE_SUGGESTION_FIELDS and isinstance(schema_def, dict):
                props[key] = schema_def
                if key not in required:
                    required.append(key)
        return props, required

    def to_client_descriptor(self) -> dict[str, Any]:
        """序列化给后台编辑页 AI 抽屉的只读元数据契约。"""
        descriptor = {
            "type_key": self.type_key,
            "model_label": self.model_label,
            "label": self.label,
            "source_fields": list(self.source_fields),
            "supported_abilities": list(self.supported_abilities),
            "default_template_key": self.default_template_key,
            "supports_guide_steps": bool(self.supports_guide_steps),
            "default_outline_style": self.default_outline_style,
            "target_fields": [spec.to_client_dict() for spec in self.target_fields],
            "structure_target_fields": list(self.structure_target_fields),
        }
        if self.metadata_input_policy is not None:
            descriptor["metadata_input_policy"] = {
                "block_fields": {
                    kind: list(fields) if fields is not None else None
                    for kind, fields in self.metadata_input_policy.items()
                },
            }
        return descriptor


class AIAuthoringRegistry:
    """全站页面 AI 适配器注册表。"""

    def __init__(self) -> None:
        self._by_type_key: dict[str, AIPageAdapter] = {}
        self._by_model_label: dict[str, AIPageAdapter] = {}

    def register(self, adapter: AIPageAdapter, *, replace: bool = False) -> None:
        if not isinstance(adapter, AIPageAdapter):
            raise TypeError("注册对象必须为 AIPageAdapter 实例。")
        norm_label = adapter.normalized_model_label
        if not replace:
            if adapter.type_key in self._by_type_key:
                raise ValueError(f"AIPageAdapter type_key 重复注册: '{adapter.type_key}'")
            if norm_label in self._by_model_label:
                raise ValueError(f"AIPageAdapter model_label 重复注册: '{adapter.model_label}'")
        else:
            existing = self._by_type_key.get(adapter.type_key)
            if existing is not None:
                self._by_model_label.pop(existing.normalized_model_label, None)
        self._by_type_key[adapter.type_key] = adapter
        self._by_model_label[norm_label] = adapter

    def get(self, type_key: str) -> AIPageAdapter | None:
        return self._by_type_key.get(str(type_key or "").strip())

    def get_for_model(self, model_or_label: type | str) -> AIPageAdapter | None:
        if isinstance(model_or_label, str):
            label = model_or_label.strip().lower()
        else:
            meta = getattr(model_or_label, "_meta", None)
            if meta is None:
                return None
            label = f"{meta.app_label}.{meta.model_name}".lower()
        return self._by_model_label.get(label)

    def list_all(self) -> list[AIPageAdapter]:
        return list(self._by_type_key.values())

    def clear(self) -> None:
        self._by_type_key.clear()
        self._by_model_label.clear()


_DEFAULT_REGISTRY = AIAuthoringRegistry()


def register_ai_page_adapter(adapter: AIPageAdapter, *, replace: bool = False) -> None:
    """注册页面类型 AI 创作适配器。"""
    _DEFAULT_REGISTRY.register(adapter, replace=replace)


def get_ai_page_adapter(type_key: str) -> AIPageAdapter | None:
    """按 type_key 获取已注册的 AI 页面适配器。"""
    return _DEFAULT_REGISTRY.get(type_key)


def get_ai_page_adapter_for_model(model_or_label: type | str) -> AIPageAdapter | None:
    """按 Django Model 类或 'app.Model' 标签获取已注册的 AI 页面适配器。"""
    return _DEFAULT_REGISTRY.get_for_model(model_or_label)


def list_ai_page_adapters() -> list[AIPageAdapter]:
    """按注册顺序返回全部已注册的 AI 页面适配器。"""
    return _DEFAULT_REGISTRY.list_all()


def clear_ai_page_adapters() -> None:
    """清空全站 AI 页面适配器注册表（仅限单元测试使用）。"""
    _DEFAULT_REGISTRY.clear()
