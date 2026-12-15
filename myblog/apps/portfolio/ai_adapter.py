"""
ProjectPage 的全站 AI 创作助手适配器。

以项目详情正文 `body` 为唯一输入源，生成项目标题、项目摘要、技术标签与 SEO 检索描述，
默认绑定 `project_showcase` 提示词模板。

第 2 期新增写作辅助与发布前结构体检能力：
- 大纲风格 `project_showcase`；
- `check_project_structure`：温和提醒开源仓库链接 `repo_url` 与正文技术栈/架构说明完整度。
"""

import re
from typing import Any

from content_ai.registry import AIFieldSpec, AIPageAdapter

_TECH_ARCH_PATTERN = re.compile(
    r"(技术栈|系统架构|架构设计|整体架构|技术选型|核心模块|部署方式|依赖|框架|数据库|"
    r"tech\s*stack|architecture|framework|stack|pipeline|workflow|backend|frontend)",
    re.IGNORECASE,
)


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


def _collect_project_text(blocks: list[dict[str, Any]], extraction: Any) -> str:
    """汇总项目正文可读文本，用于判断是否存在技术栈或架构说明。"""
    if extraction is not None:
        if isinstance(extraction, dict):
            md = str(extraction.get("markdown_text") or "")
            plain = str(extraction.get("plain_text") or "")
        else:
            md = str(getattr(extraction, "markdown_text", "") or "")
            plain = str(getattr(extraction, "plain_text", "") or "")
        combined = f"{md}\n{plain}".strip()
        if combined:
            return combined

    parts: list[str] = []
    for item in blocks:
        bval = item.get("value")
        if isinstance(bval, str):
            parts.append(bval)
        elif isinstance(bval, dict):
            for key in ("markdown", "content", "text", "value", "title", "overview"):
                sub = bval.get(key)
                if isinstance(sub, str) and sub.strip():
                    parts.append(sub)
    return "\n".join(parts)


def _has_tech_or_arch_section(blocks: list[dict[str, Any]], extraction: Any) -> bool:
    """判断项目正文是否包含技术栈/架构说明（含 Mermaid 架构图或关键词描述）。"""
    if extraction is not None:
        counts = (
            extraction.get("block_type_counts")
            if isinstance(extraction, dict)
            else getattr(extraction, "block_type_counts", None)
        ) or {}
        if int(counts.get("mermaid", 0) or 0) > 0:
            return True

    if any(str(item.get("type") or "").strip().lower() == "mermaid" for item in blocks):
        return True

    body_text = _collect_project_text(blocks, extraction)
    return bool(_TECH_ARCH_PATTERN.search(body_text))


def check_project_structure(
    blocks: Any = None,
    extraction: Any = None,
    meta: dict[str, Any] | None = None,
    **kwargs: Any,
) -> list[dict[str, str]]:
    """ProjectPage 专属发布前结构体检规则（提示开源仓库与技术架构完整性，不强迫私有项目）。"""
    block_list, resolved_extraction, meta_dict = _normalize_structure_inputs(
        blocks=blocks,
        extraction=extraction,
        meta=meta,
        kwargs=kwargs,
    )
    findings: list[dict[str, str]] = []

    extra = meta_dict.get("extra") if isinstance(meta_dict.get("extra"), dict) else {}
    raw_repo = extra.get("repo_url") if "repo_url" in extra else meta_dict.get("repo_url")
    has_repo_url = bool(str(raw_repo).strip()) if raw_repo is not None else False
    has_tech_arch = _has_tech_or_arch_section(block_list, resolved_extraction)

    if not has_repo_url:
        findings.append(
            {
                "level": "suggestion",
                "code": "project_missing_repo_url",
                "title": "未填写代码仓库链接",
                "message": "尚未填写代码仓库地址（repo_url），若为开源项目建议补充以便读者查阅源码（私有项目可忽略）。",
                "field": "repo_url",
            }
        )

    if not has_tech_arch:
        findings.append(
            {
                "level": "suggestion",
                "code": "project_missing_tech_stack_or_arch",
                "title": "缺少技术栈或架构说明",
                "message": "正文暂未明确提及技术栈选型或系统架构说明，建议补充核心技术栈、模块划分或架构图以提升项目展示效果。",
                "field": "body",
            }
        )

    if has_repo_url and has_tech_arch:
        findings.append(
            {
                "level": "pass",
                "code": "project_showcase_ready",
                "title": "项目作品结构要素完整",
                "message": "已填写代码仓库链接并包含技术栈或系统架构说明。",
            }
        )

    return findings


def build_project_ai_adapter() -> AIPageAdapter:
    """构造 ProjectPage 的 AI 创作助手字段契约与能力声明。"""
    return AIPageAdapter(
        type_key="project_page",
        model_label="portfolio.ProjectPage",
        label="项目作品",
        source_fields=("body",),
        structure_target_fields=("featured_image", "repo_url"),
        target_fields=(
            AIFieldSpec(
                field_name="title",
                label="项目名称",
                kind="text",
                max_length=255,
                prompt_key="title",
                dom_selector="#id_title",
                overwrite_policy="replace",
            ),
            AIFieldSpec(
                field_name="summary",
                label="项目摘要",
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
                schema_description="80-120字纯文本搜索引擎与站内检索描述，突出项目名称、解决的问题与核心技术栈，不超过255字。",
                dom_selector="#id_search_description",
                overwrite_policy="replace",
            ),
        ),
        supported_abilities=("metadata", "outline", "rewrite_selection", "structure_check", "image_annotation"),
        default_template_key="project_showcase",
        default_outline_style="project_showcase",
        structure_check_rules=check_project_structure,
    )


PROJECT_PAGE_AI_ADAPTER = build_project_ai_adapter()
