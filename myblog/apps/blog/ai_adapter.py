"""
BlogPage 的全站 AI 创作助手适配器。

只以正文积木 `body` 作为 AI 提取输入，严禁把旧的 `intro` 喂回模型循环生成新简介；
`intro` 对应 BlogIntroBlocks（StreamField 单块 Markdown），配置为
`insert_when_empty_else_preview`：仅当简介为空时直接插入，已有内容时仅在抽屉对比预览与复制。

第 2 期新增写作辅助与发布前结构体检能力：
- 大纲风格 `structured_essay`；
- `check_blog_structure`：检测 `intro` 导语是否缺失，以及正文是否仅有超长代码块而缺少文字说明。
"""

import re
from typing import Any

from content_ai.registry import AIFieldSpec, AIPageAdapter

_FENCED_CODE_RE = re.compile(r"```[^\n]*\n([\s\S]*?)```|~~~[^\n]*\n([\s\S]*?)~~~")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CODE_LINE_COUNT_RE = re.compile(r"共\s*(\d+)\s*行")

_LONG_CODE_MIN_LINES = 15
_LONG_CODE_MIN_CHARS = 400
_MIN_EXPLANATION_CHARS = 20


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

    # 兼容单位置参数传入 context 字典：rules({"blocks": ..., "extraction": ..., "meta": ...})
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
        # 兼容不同顺序的位置参数传入（按鸭子类型归位）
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


def _has_non_empty_intro(meta: dict[str, Any]) -> bool:
    """判断 BlogPage 的 intro 字段是否已有实质内容（兼容纯文本与 StreamField 块列表）。"""
    raw_intro = meta.get("intro")
    if raw_intro is None and isinstance(meta.get("extra"), dict):
        raw_intro = meta["extra"].get("intro")

    if isinstance(raw_intro, str):
        plain = _HTML_TAG_RE.sub("", raw_intro).strip()
        return bool(plain)
    if isinstance(raw_intro, (list, tuple)):
        for item in raw_intro:
            if isinstance(item, str) and _HTML_TAG_RE.sub("", item).strip():
                return True
            if isinstance(item, dict):
                val = item.get("value")
                if isinstance(val, str) and _HTML_TAG_RE.sub("", val).strip():
                    return True
                if isinstance(val, dict):
                    for key in ("markdown", "content", "text", "value"):
                        sub = val.get(key)
                        if isinstance(sub, str) and _HTML_TAG_RE.sub("", sub).strip():
                            return True
        return False
    return bool(raw_intro)


def _extract_block_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("markdown", "content", "text", "value"):
            sub = value.get(key)
            if isinstance(sub, str) and sub.strip():
                return sub
    return ""


def _is_single_long_code_without_prose(blocks: list[dict[str, Any]], extraction: Any) -> bool:
    """检测正文是否仅有 1 个超长代码块且缺少文字说明。"""
    if blocks:
        code_texts: list[str] = []
        prose_chars = 0

        for item in blocks:
            btype = str(item.get("type") or "").strip().lower()
            bval = item.get("value")
            if btype == "code":
                raw_code = str(bval.get("code") if isinstance(bval, dict) else (bval or "")).strip()
                if raw_code:
                    code_texts.append(raw_code)
            elif btype in {"markdown", "markdown_block", "md"}:
                raw_md = _extract_block_text(bval)
                fenced = _FENCED_CODE_RE.findall(raw_md)
                for g1, g2 in fenced:
                    code_body = (g1 or g2 or "").strip()
                    if code_body:
                        code_texts.append(code_body)
                outside_md = _FENCED_CODE_RE.sub("", raw_md)
                outside_md = re.sub(r"[\s#>*`\-]+", "", outside_md)
                prose_chars += len(outside_md)
            elif btype in {"rich_text", "richtext", "paragraph", "text", "lead", "step", "faq", "tip", "media_text"}:
                raw_txt = _extract_block_text(bval)
                if not raw_txt and isinstance(bval, dict):
                    raw_txt = " ".join(
                        str(bval.get(k) or "")
                        for k in ("overview", "prerequisites", "answer", "body")
                    )
                plain = re.sub(r"\s+", "", _HTML_TAG_RE.sub("", raw_txt))
                prose_chars += len(plain)

        if len(code_texts) == 1 and prose_chars < _MIN_EXPLANATION_CHARS:
            code_body = code_texts[0]
            line_count = len(code_body.splitlines())
            return line_count >= _LONG_CODE_MIN_LINES or len(code_body) >= _LONG_CODE_MIN_CHARS
        return False

    # 未提供原始 blocks 时，退回依据 extraction 统计判断
    if extraction is not None:
        counts = (
            extraction.get("block_type_counts")
            if isinstance(extraction, dict)
            else getattr(extraction, "block_type_counts", None)
        ) or {}
        code_count = int(counts.get("code", 0) or 0)
        other_text_count = sum(
            int(counts.get(k, 0) or 0)
            for k in ("markdown", "markdown_block", "md", "rich_text", "richtext", "paragraph", "text", "lead", "step", "faq", "tip", "media_text")
        )
        if code_count == 1 and other_text_count == 0:
            md_text = (
                str(extraction.get("markdown_text") or "")
                if isinstance(extraction, dict)
                else str(getattr(extraction, "markdown_text", "") or "")
            )
            m = _CODE_LINE_COUNT_RE.search(md_text)
            if m and int(m.group(1)) >= _LONG_CODE_MIN_LINES:
                return True
            return len(md_text.strip()) >= _LONG_CODE_MIN_CHARS
    return False


def check_blog_structure(
    blocks: Any = None,
    extraction: Any = None,
    meta: dict[str, Any] | None = None,
    **kwargs: Any,
) -> list[dict[str, str]]:
    """BlogPage 专属发布前结构体检规则（只读建议，不阻断发布）。"""
    block_list, resolved_extraction, meta_dict = _normalize_structure_inputs(
        blocks=blocks,
        extraction=extraction,
        meta=meta,
        kwargs=kwargs,
    )
    findings: list[dict[str, str]] = []

    if not _has_non_empty_intro(meta_dict):
        findings.append(
            {
                "level": "suggestion",
                "code": "blog_missing_intro",
                "title": "缺少简介导语",
                "message": "博客文章未填写简介导语，建议使用「元数据」一键生成或在列表页展示更清晰",
                "field": "intro",
            }
        )

    if _is_single_long_code_without_prose(block_list, resolved_extraction):
        findings.append(
            {
                "level": "suggestion",
                "code": "blog_code_only_without_explanation",
                "title": "代码块缺少文字说明",
                "message": "正文仅有 1 个超长代码块而缺少文字说明，建议补充背景介绍、关键原理解析或使用注意事项。",
                "field": "body",
            }
        )

    return findings


def build_blog_ai_adapter() -> AIPageAdapter:
    """构造 BlogPage 的 AI 创作助手字段契约与能力声明。"""
    return AIPageAdapter(
        type_key="blog_page",
        model_label="blog.BlogPage",
        label="博客文章",
        source_fields=("body",),
        structure_target_fields=("featured_image",),
        target_fields=(
            AIFieldSpec(
                field_name="title",
                label="文章标题",
                kind="text",
                max_length=255,
                prompt_key="title",
                dom_selector="#id_title",
                overwrite_policy="replace",
            ),
            AIFieldSpec(
                field_name="intro",
                label="文章简介",
                kind="streamfield_single_markdown",
                max_length=500,
                prompt_key="summary",
                dom_selector="[data-contentpath='intro']",
                overwrite_policy="insert_when_empty_else_preview",
            ),
            AIFieldSpec(
                field_name="tags",
                label="全站标签",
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
                schema_description="80-120字纯文本搜索引擎与站内检索描述，提炼文章核心主题与关键技术词，不超过255字。",
                dom_selector="#id_search_description",
                overwrite_policy="replace",
            ),
        ),
        supported_abilities=("metadata", "outline", "rewrite_selection", "structure_check", "image_annotation"),
        # BlogPage 承载多种文体栏目，留空以优先由栏目绑定或站点默认模板决定
        default_template_key="",
        default_outline_style="structured_essay",
        structure_check_rules=check_blog_structure,
        study_check_fields=("body",),
        metadata_input_policy={
            "rich_text": None,
            "markdown": None,
            "media_text": ("body",),
            "code": ("title", "language", "code"),
            "table": ("caption", "has_header_row", "has_header_col", "table_data"),
        },
        metadata_output_policy=True,
    )


BLOG_PAGE_AI_ADAPTER = build_blog_ai_adapter()
