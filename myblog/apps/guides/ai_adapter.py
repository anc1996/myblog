"""
GuidePage 的全站 AI 创作助手适配器。

除基础标题、摘要、标签与 SEO 描述外，额外声明专题指南特有的
`difficulty`（难度等级）与 `estimated_minutes`（预估实操耗时）结构化扩展字段，
并提供带中文同义词兼容与确定性本地兜底估算的清洗器 `sanitize_guide_extra_fields`。

第 2 期新增写作辅助与发布前结构体检能力：
- 声明 `supports_guide_steps=True` 与 `default_outline_style="practical_guide"`；
- `check_guide_structure`：在后台预检专题指南发布门禁（`topic` 与至少 1 个 `step` 积木）。
"""

import math
import re
from typing import Any

from content_ai.registry import AIFieldSpec, AIPageAdapter

GUIDE_DIFFICULTY_CODES: tuple[str, ...] = ("beginner", "intermediate", "advanced")

_DIFFICULTY_EXACT_ALIASES: dict[str, str] = {
    "beginner": "beginner",
    "easy": "beginner",
    "basic": "beginner",
    "starter": "beginner",
    "novice": "beginner",
    "入门": "beginner",
    "初阶": "beginner",
    "初级": "beginner",
    "入门初阶": "beginner",
    "新手": "beginner",
    "零基础": "beginner",
    "基础": "beginner",
    "1": "beginner",
    "intermediate": "intermediate",
    "medium": "intermediate",
    "normal": "intermediate",
    "进阶": "intermediate",
    "中级": "intermediate",
    "中等": "intermediate",
    "实战": "intermediate",
    "进阶实战": "intermediate",
    "常规": "intermediate",
    "2": "intermediate",
    "advanced": "advanced",
    "hard": "advanced",
    "expert": "advanced",
    "deep": "advanced",
    "高级": "advanced",
    "深入": "advanced",
    "高阶": "advanced",
    "调优": "advanced",
    "深入调优": "advanced",
    "深度": "advanced",
    "资深": "advanced",
    "专家": "advanced",
    "困难": "advanced",
    "3": "advanced",
}

GUIDE_EXTRA_SCHEMA_PROPERTIES: dict[str, dict[str, Any]] = {
    "search_description": {
        "type": "string",
        "description": "80-120字纯文本搜索引擎与站内检索描述，概括本指南的实操目标与关键技术栈，不超过255字。",
    },
    "difficulty": {
        "type": "string",
        "enum": list(GUIDE_DIFFICULTY_CODES),
        "description": "难度等级，严格从 beginner（入门初阶）/ intermediate（进阶实战）/ advanced（深入调优）中三选一。",
    },
    "estimated_minutes": {
        "type": "integer",
        "minimum": 1,
        "maximum": 480,
        "description": "预估实操耗时（分钟），必须为 1 到 480 之间的正整数。",
    },
}


def normalize_guide_difficulty(raw_value: Any, *, default: str = "intermediate") -> str:
    """将模型输出或用户输入规范为合法的 GuidePage.difficulty 枚举值。"""
    fallback = default if default in GUIDE_DIFFICULTY_CODES else "intermediate"
    if raw_value is None or isinstance(raw_value, bool):
        return fallback

    cleaned = str(raw_value).strip().lower()
    if not cleaned:
        return fallback

    # 去掉模型可能携带的前缀符号或空格（如 "🟢 入门初阶"）
    normalized_key = re.sub(r"[\s🟢🟡🔴【】\[\]()（）:：]+", "", cleaned)
    if normalized_key in _DIFFICULTY_EXACT_ALIASES:
        return _DIFFICULTY_EXACT_ALIASES[normalized_key]

    # 子串匹配兜底，避免直接丢回默认值导致中文同义词失效
    if any(tok in normalized_key for tok in ("beginner", "入门", "初级", "初阶", "新手", "零基础")):
        return "beginner"
    if any(tok in normalized_key for tok in ("advanced", "高级", "深入", "高阶", "调优", "资深", "专家", "困难")):
        return "advanced"
    if any(tok in normalized_key for tok in ("intermediate", "进阶", "中级", "中等", "实战")):
        return "intermediate"

    return fallback


def estimate_guide_minutes_from_stats(extraction_stats: dict[str, Any] | None, *, default: int = 15) -> int:
    """依据步骤块数量与正文字符数给出确定性本地耗时估算（限制在 1..480）。"""
    stats = extraction_stats or {}
    block_counts = stats.get("block_type_counts") or {}
    try:
        step_count = max(0, int(block_counts.get("step", 0) or 0))
    except (TypeError, ValueError):
        step_count = 0
    try:
        plain_chars = max(0, int(stats.get("plain_text_chars", 0) or 0))
    except (TypeError, ValueError):
        plain_chars = 0

    if step_count > 0 or plain_chars > 0:
        estimated = step_count * 5 + max(5, (plain_chars // 450) * 5)
    else:
        estimated = default
    return max(1, min(480, int(estimated)))


def normalize_guide_estimated_minutes(
    raw_value: Any,
    *,
    extraction_stats: dict[str, Any] | None = None,
    default: int = 15,
) -> int:
    """清洗并裁剪指南预估耗时，确保返回 1..480 之间的正整数。"""
    parsed: int | None = None

    if isinstance(raw_value, bool):
        parsed = None
    elif isinstance(raw_value, int):
        parsed = raw_value
    elif isinstance(raw_value, float):
        if math.isfinite(raw_value):
            parsed = int(round(raw_value))
    elif isinstance(raw_value, str):
        text = raw_value.strip()
        if text:
            range_match = re.search(r"(\d+)\s*[-~～到至]\s*(\d+)", text)
            if range_match:
                low = int(range_match.group(1))
                high = int(range_match.group(2))
                parsed = int(round((low + high) / 2))
            else:
                num_match = re.search(r"\d+", text)
                if num_match:
                    parsed = int(num_match.group(0))

    if parsed is None or parsed <= 0:
        return estimate_guide_minutes_from_stats(extraction_stats, default=default)
    return max(1, min(480, parsed))


def sanitize_guide_extra_fields(fields_out: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """对 GuidePage 建议结果执行字段白名单后置清洗与本地估算兜底。"""
    ctx = context or {}
    extraction_stats = ctx.get("extraction_stats") or {}
    sanitized = dict(fields_out)

    sanitized["difficulty"] = normalize_guide_difficulty(sanitized.get("difficulty"))
    sanitized["estimated_minutes"] = normalize_guide_estimated_minutes(
        sanitized.get("estimated_minutes"),
        extraction_stats=extraction_stats,
    )
    if "search_description" in sanitized:
        sanitized["search_description"] = str(sanitized.get("search_description") or "").strip()[:255]
    return sanitized


def _normalize_structure_inputs(
    blocks: Any = None,
    extraction: Any = None,
    meta: dict[str, Any] | None = None,
    kwargs: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], Any, dict[str, Any]]:
    """兼容位置参数、关键字参数与单字典上下文等多种调用约定。"""
    extra_kw = kwargs or {}
    if blocks is None and "blocks" in extra_kw:
        blocks = extra_kw["blocks"]
    if extraction is None and "extraction" in extra_kw:
        extraction = extra_kw["extraction"]
    if meta is None and "meta" in extra_kw:
        meta = extra_kw["meta"]

    if (
        extraction is None
        and meta is None
        and isinstance(blocks, dict)
        and any(k in blocks for k in ("blocks", "extraction", "extraction_stats", "meta"))
    ):
        ctx = blocks
        blocks = ctx.get("blocks")
        extraction = ctx.get("extraction") or ctx.get("extraction_stats")
        meta = ctx.get("meta") or ctx.get("page_meta")
    else:
        candidates = [item for item in (blocks, extraction, meta) if item is not None]
        if len(candidates) >= 2 and not isinstance(blocks, (list, tuple)):
            resolved_blocks: Any = None
            resolved_extraction: Any = None
            resolved_meta: dict[str, Any] | None = None
            for item in candidates:
                if isinstance(item, (list, tuple)) and resolved_blocks is None:
                    resolved_blocks = item
                elif (hasattr(item, "block_type_counts") or (isinstance(item, dict) and "block_type_counts" in item)) and resolved_extraction is None:
                    resolved_extraction = item
                elif isinstance(item, dict) and resolved_meta is None:
                    resolved_meta = item
            if resolved_blocks is not None or resolved_extraction is not None:
                blocks = resolved_blocks
                extraction = resolved_extraction
                meta = resolved_meta

    block_list = [item for item in (blocks or []) if isinstance(item, dict)] if isinstance(blocks, (list, tuple)) else []
    meta_dict = meta if isinstance(meta, dict) else {}
    return block_list, extraction, meta_dict


def _count_step_blocks(blocks: list[dict[str, Any]], extraction: Any) -> int:
    """从 extraction.block_type_counts 或原始 blocks 统计实操步骤（step）积木数量。"""
    extraction_steps = 0
    if extraction is not None:
        counts = (
            extraction.get("block_type_counts")
            if isinstance(extraction, dict)
            else getattr(extraction, "block_type_counts", None)
        ) or {}
        try:
            extraction_steps = max(0, int(counts.get("step", 0) or 0))
        except (TypeError, ValueError):
            extraction_steps = 0

    raw_steps = sum(
        1
        for item in blocks
        if str(item.get("type") or "").strip().lower() == "step"
    )
    return max(extraction_steps, raw_steps)


def check_guide_structure(
    blocks: Any = None,
    extraction: Any = None,
    meta: dict[str, Any] | None = None,
    **kwargs: Any,
) -> list[dict[str, str]]:
    """GuidePage 专属发布前结构体检规则（提前预警 GuidePage 发布门禁要求）。"""
    block_list, resolved_extraction, meta_dict = _normalize_structure_inputs(
        blocks=blocks,
        extraction=extraction,
        meta=meta,
        kwargs=kwargs,
    )
    findings: list[dict[str, str]] = []

    has_step = _count_step_blocks(block_list, resolved_extraction) >= 1
    extra = meta_dict.get("extra") if isinstance(meta_dict.get("extra"), dict) else {}
    raw_topic = extra.get("topic") if "topic" in extra else meta_dict.get("topic")
    has_topic = bool(str(raw_topic).strip()) if raw_topic is not None else False

    if not has_step:
        findings.append(
            {
                "level": "warning",
                "code": "guide_missing_step",
                "title": "缺少实操步骤积木",
                "message": "专题指南发布前必须包含至少 1 个「实操步骤（step）」积木，否则将被发布门禁拦截。",
                "field": "body",
            }
        )

    if not has_topic:
        findings.append(
            {
                "level": "warning",
                "code": "guide_missing_topic",
                "title": "未绑定专栏主题",
                "message": "尚未选择所属专栏主题（topic），正式发布前需先绑定主题。",
                "field": "topic",
            }
        )

    if has_step and has_topic:
        findings.append(
            {
                "level": "pass",
                "code": "guide_publish_ready",
                "title": "专题指南门禁预检通过",
                "message": "已具备专题指南所需专栏主题与实操步骤积木。",
            }
        )

    return findings


def build_guide_ai_adapter() -> AIPageAdapter:
    """构造 GuidePage 的 AI 创作助手字段契约与扩展字段清洗器。"""
    return AIPageAdapter(
        type_key="guide_page",
        model_label="guides.GuidePage",
        label="专题指南",
        source_fields=("body",),
        structure_target_fields=("featured_image", "topic"),
        target_fields=(
            AIFieldSpec(
                field_name="title",
                label="指南标题",
                kind="text",
                max_length=255,
                prompt_key="title",
                dom_selector="#id_title",
                overwrite_policy="replace",
            ),
            AIFieldSpec(
                field_name="summary",
                label="摘要导语",
                kind="textarea",
                max_length=500,
                prompt_key="summary",
                dom_selector="#id_summary",
                overwrite_policy="replace",
            ),
            AIFieldSpec(
                field_name="tags",
                label="技术标签",
                kind="tags",
                prompt_key="tags",
                dom_selector="#id_tags",
                overwrite_policy="replace",
            ),
            AIFieldSpec(
                field_name="search_description",
                label="SEO 检索描述",
                kind="textarea",
                max_length=255,
                prompt_key="search_description",
                schema_description=GUIDE_EXTRA_SCHEMA_PROPERTIES["search_description"]["description"],
                dom_selector="#id_search_description",
                overwrite_policy="replace",
            ),
            AIFieldSpec(
                field_name="difficulty",
                label="难度等级",
                kind="choice",
                choices=(
                    ("beginner", "入门初阶"),
                    ("intermediate", "进阶实战"),
                    ("advanced", "深入调优"),
                ),
                prompt_key="difficulty",
                schema_description=GUIDE_EXTRA_SCHEMA_PROPERTIES["difficulty"]["description"],
                dom_selector="#id_difficulty",
                overwrite_policy="replace",
                default_value="intermediate",
            ),
            AIFieldSpec(
                field_name="estimated_minutes",
                label="预估实操耗时(分钟)",
                kind="integer",
                min_value=1,
                max_value=480,
                prompt_key="estimated_minutes",
                schema_description=GUIDE_EXTRA_SCHEMA_PROPERTIES["estimated_minutes"]["description"],
                dom_selector="#id_estimated_minutes",
                overwrite_policy="replace",
                default_value=15,
            ),
        ),
        supported_abilities=("metadata", "outline", "rewrite_selection", "structure_check", "image_annotation"),
        supports_guide_steps=True,
        default_template_key="guide_practical",
        default_outline_style="practical_guide",
        extra_schema_properties=dict(GUIDE_EXTRA_SCHEMA_PROPERTIES),
        extra_field_sanitizer=sanitize_guide_extra_fields,
        structure_check_rules=check_guide_structure,
    )


GUIDE_PAGE_AI_ADAPTER = build_guide_ai_adapter()
