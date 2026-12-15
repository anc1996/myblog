"""
统一多积木实时纯文本提取器 (content_ai.text_extractor)。

安全与噪声过滤规则（严格对齐 RFC §3.1）：
1. 只处理编辑器提交的实时积木列表 JSON（或原始 Markdown），绝不发送原始 HTML、CSS、Base64 或 RustFS 对象键；
2. 入口设块数量、嵌套深度、单块字符数与总字符数硬上限，防止恶意大包拖垮内存；
3. 针对 markdown / rich_text / step / lead / faq / tip / reference / code / mermaid / table /
   image / media_text / audio / video / document / attachment / attachment_list / embed 执行差异化降噪；
4. 未知自定义积木安全跳过并计入 skipped_blocks，绝不抛出异常中断编辑。
"""

from dataclasses import dataclass, field, replace
import html
import json
import re
from typing import Any
from uuid import UUID

from .engine.digest import redact_sensitive_tokens, strip_html_media_and_links

MAX_EXTRACTOR_BLOCKS = 300
MAX_BLOCK_TEXT_CHARS = 200_000
MAX_TOTAL_EXTRACTED_CHARS = 500_000
MAX_NESTING_DEPTH = 6
MAX_CODE_PREVIEW_LINES = 8
MAX_TABLE_PREVIEW_ROWS = 5

_HEADING_HTML_RE = re.compile(r"<h([1-6])\b[^>]*>([\s\S]*?)</h\1>", re.IGNORECASE)
_BLOCK_BREAK_HTML_RE = re.compile(r"</?(?:p|div|li|br|tr|blockquote|section|article)\b[^>]*>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_IMAGE_BASE64_RE = re.compile(r"!\[([^\]]*)\]\(\s*data:[^)]+\)", re.IGNORECASE)
_MD_IMAGE_URL_RE = re.compile(r"!\[([^\]]*)\]\(([^)\n]+)\)")
_MERMAID_STYLE_LINE_RE = re.compile(r"^\s*(?:style|classDef|linkStyle|class)\b", re.IGNORECASE)
MARKDOWN_BLOCK_TYPES = frozenset({"markdown", "markdown_block", "md"})


@dataclass(frozen=True)
class BlockSource:
    field: str | None
    block_id: str | None
    block_index: int | None  # 字段内的有效积木顺序，不是提取后的积木顺序
    block_type: str


@dataclass(frozen=True)
class TextSpan:
    input_index: int
    start: int  # 相对于最终 markdown_text，右端点不包含在内
    end: int
    source: BlockSource
    subfield: str | None = None
    first_line: int | None = None  # 提取片段的第一行在原积木内的行号


@dataclass(frozen=True)
class TextExtractionResult:
    markdown_text: str
    plain_text: str
    block_count: int = 0
    extracted_blocks: int = 0
    skipped_blocks: int = 0
    block_type_counts: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    spans: tuple[TextSpan, ...] = ()
    block_sources: dict[int, BlockSource] = field(default_factory=dict)


def _strip_html_preserve_structure(raw_html: Any) -> str:
    """剥除 HTML 标签、媒体 src 与链接 href，保留图片 alt、链接文本、H1~H4 标题语义与段落换行。"""
    if not raw_html:
        return ""
    # 先将 <img alt="..."> 转为纯 alt 文本、将 <a href="...">文本</a> 转为纯链接文本，避免被通用标签正则清空 alt
    text = strip_html_media_and_links(str(raw_html))

    def _heading_sub(match: re.Match) -> str:
        level = min(4, int(match.group(1)))
        inner = html.unescape(_HTML_TAG_RE.sub(" ", match.group(2) or ""))
        inner = re.sub(r"\s+", " ", inner).strip()
        return f"\n{'#' * level} {inner}\n" if inner else "\n"

    text = _HEADING_HTML_RE.sub(_heading_sub, text)
    text = _BLOCK_BREAK_HTML_RE.sub("\n", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.replace("\r\n", "\n").split("\n")]
    cleaned = "\n".join(ln for ln in lines if ln)
    return redact_sensitive_tokens(cleaned)[:MAX_BLOCK_TEXT_CHARS]


def markdown_block_content(raw_md: Any) -> tuple[Any, str | None]:
    if isinstance(raw_md, dict):
        for key in ("markdown", "content", "text", "value"):
            if raw_md.get(key):
                return raw_md[key], key
        return "", None
    return raw_md, None


def _clean_markdown_block(raw_md: Any, *, line_origin: list[int] | None = None) -> str:
    text = str(raw_md or "")
    if not text.strip():
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # 替换 Markdown 图片中的 Base64 与长路径，仅保留有意义的 alt 描述
    def image_caption(match: re.Match) -> str:
        alt = match.group(1).strip()
        return f"[图片: {alt}]" if alt else ""

    without_images = _MD_IMAGE_BASE64_RE.sub(image_caption, text)
    without_images = _MD_IMAGE_URL_RE.sub(image_caption, without_images)
    trimmed = without_images.strip()
    cleaned = redact_sensitive_tokens(trimmed)
    # 图片替换和脱敏可能折叠多行；HTML img 的实体解码还可能新增换行。
    # 仅在确认转换保持行边界时，才从提取偏移推回积木中的行号。
    if (
        line_origin is not None
        and isinstance(raw_md, str)
        and text.count("\n") == without_images.count("\n")
        and not re.search(r"<img\b", trimmed, re.IGNORECASE)
        and trimmed.count("\n") == cleaned.count("\n")
    ):
        line_origin.append(1 + without_images.count("\n", 0, len(without_images) - len(without_images.lstrip())))
    return cleaned[:MAX_BLOCK_TEXT_CHARS]


def _preview_code_lines(code_text: Any, *, language: str = "", title: str = "") -> str:
    raw = str(code_text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not raw.strip():
        return ""
    lines = raw.split("\n")
    kept = [redact_sensitive_tokens(ln) for ln in lines[:MAX_CODE_PREVIEW_LINES]]
    label_parts = [p for p in (language.strip(), title.strip()) if p]
    header = f"[代码块: {' / '.join(label_parts)}，共 {len(lines)} 行]" if label_parts else f"[代码块，共 {len(lines)} 行]"
    if len(lines) > MAX_CODE_PREVIEW_LINES:
        return f"{header}\n" + "\n".join(kept) + f"\n…（省略其余 {len(lines) - MAX_CODE_PREVIEW_LINES} 行代码）"
    return f"{header}\n" + "\n".join(kept)


def _extract_table_block(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    caption = str(value.get("caption") or "").strip()
    raw_data = value.get("table_data")
    if isinstance(raw_data, str):
        try:
            payload = json.loads(raw_data)
        except Exception:
            payload = {}
    elif isinstance(raw_data, dict):
        payload = raw_data
    elif isinstance(raw_data, list):
        payload = {"rows": raw_data}
    else:
        payload = {}

    rows = payload.get("rows") if isinstance(payload, dict) else []
    if not isinstance(rows, list):
        rows = []

    out_lines: list[str] = []
    if caption:
        out_lines.append(f"[表格: {redact_sensitive_tokens(caption)}，共 {len(rows)} 行]")
    elif rows:
        out_lines.append(f"[表格，共 {len(rows)} 行]")

    # 保留表头 + 前 5 行示例
    preview_limit = 1 + MAX_TABLE_PREVIEW_ROWS
    for row in rows[:preview_limit]:
        if not isinstance(row, list):
            continue
        cells: list[str] = []
        for cell in row[:20]:
            raw_cell = cell.get("value", "") if isinstance(cell, dict) else cell
            clean_cell = _strip_html_preserve_structure(raw_cell).replace("\n", " ").strip()
            if clean_cell:
                cells.append(clean_cell[:80])
        if cells:
            out_lines.append("| " + " | ".join(cells) + " |")
    if len(rows) > preview_limit:
        out_lines.append(f"…（其余 {len(rows) - preview_limit} 行表格明细已省略）")
    return "\n".join(out_lines).strip()


def _extract_single_block(block_type: str, value: Any, *, depth: int = 0) -> tuple[str | None, bool]:
    """
    提取单个积木的干净文本。
    返回 (提取出的文本或空串, 是否为已识别积木)。
    未识别的自定义积木返回 (None, False)，由调用方安全跳过并计入 skipped_blocks。
    """
    if depth > MAX_NESTING_DEPTH:
        return None, False

    btype = str(block_type or "").strip().lower()
    if not btype:
        return None, False

    if btype in MARKDOWN_BLOCK_TYPES:
        return _clean_markdown_block(markdown_block_content(value)[0]), True

    if btype in {"rich_text", "richtext", "paragraph", "text"}:
        raw = value.get("content") or value.get("text") or value.get("value") if isinstance(value, dict) else value
        return _strip_html_preserve_structure(raw), True

    if btype == "heading":
        raw = value.get("text") or value.get("title") if isinstance(value, dict) else value
        clean = _strip_html_preserve_structure(raw)
        return (f"## {clean}" if clean else ""), True

    if btype == "lead":
        if not isinstance(value, dict):
            return _strip_html_preserve_structure(value), True
        parts: list[str] = []
        title = redact_sensitive_tokens(str(value.get("title") or "").strip())
        prereq = _strip_html_preserve_structure(value.get("prerequisites"))
        overview = _strip_html_preserve_structure(value.get("overview"))
        if title:
            parts.append(f"## {title}")
        if prereq:
            parts.append(f"先决条件：{prereq}")
        if overview:
            parts.append(overview)
        return "\n".join(parts).strip(), True

    if btype == "step":
        if not isinstance(value, dict):
            return _strip_html_preserve_structure(value), True
        parts = []
        step_no = str(value.get("step_number") or "").strip()
        title = redact_sensitive_tokens(str(value.get("title") or "").strip())
        if title:
            prefix = f"步骤 {step_no}: " if step_no else "步骤: "
            parts.append(f"## {prefix}{title}")
        content = _strip_html_preserve_structure(value.get("content"))
        if content:
            parts.append(content)
        code_snip = _preview_code_lines(
            value.get("code_snippet"),
            language=str(value.get("code_language") or ""),
        )
        if code_snip:
            parts.append(code_snip)
        caption = redact_sensitive_tokens(str(value.get("image_caption") or "").strip())
        if caption:
            parts.append(f"[步骤配图说明: {caption}]")
        return "\n".join(parts).strip(), True

    if btype == "faq":
        if not isinstance(value, dict):
            return _strip_html_preserve_structure(value), True
        parts = []
        q = redact_sensitive_tokens(str(value.get("question") or "").strip())
        a = _strip_html_preserve_structure(value.get("answer"))
        if q:
            parts.append(f"### 常见问题: {q}")
        if a:
            parts.append(a)
        return "\n".join(parts).strip(), True

    if btype == "tip":
        if not isinstance(value, dict):
            return _strip_html_preserve_structure(value), True
        parts = []
        title = redact_sensitive_tokens(str(value.get("title") or "").strip())
        content = _strip_html_preserve_structure(value.get("content"))
        if title:
            parts.append(f"### 提示: {title}")
        if content:
            parts.append(content)
        return "\n".join(parts).strip(), True

    if btype == "reference":
        if not isinstance(value, dict):
            return "", True
        title = redact_sensitive_tokens(str(value.get("title") or "").strip())
        desc = redact_sensitive_tokens(str(value.get("description") or "").strip())
        text = " — ".join(p for p in (title, desc) if p)
        return (f"[参考资料: {text}]" if text else ""), True

    if btype == "code":
        if not isinstance(value, dict):
            return _preview_code_lines(value), True
        return _preview_code_lines(
            value.get("code"),
            language=str(value.get("language") or ""),
            title=str(value.get("title") or ""),
        ), True

    if btype == "mermaid":
        if not isinstance(value, dict):
            return "", True
        title = redact_sensitive_tokens(str(value.get("title") or "").strip())
        raw_code = str(value.get("diagram_code") or "").replace("\r\n", "\n")
        meaningful = [
            redact_sensitive_tokens(ln.strip())
            for ln in raw_code.split("\n")
            if ln.strip() and not _MERMAID_STYLE_LINE_RE.match(ln)
        ][:MAX_CODE_PREVIEW_LINES]
        header = f"[Mermaid 图表: {title}]" if title else "[Mermaid 图表]"
        if meaningful:
            return header + "\n" + "\n".join(meaningful), True
        return (header if title else ""), True

    if btype == "table":
        return _extract_table_block(value), True

    if btype == "image":
        if not isinstance(value, dict):
            return "", True
        caption = redact_sensitive_tokens(str(value.get("caption") or "").strip())
        alt = redact_sensitive_tokens(str(value.get("alt_text") or "").strip())
        meta = " / ".join(p for p in (caption, alt) if p and p != caption) if caption else alt
        if caption and alt and alt != caption:
            meta = f"{caption}（{alt}）"
        elif caption:
            meta = caption
        return (f"[图片: {meta}]" if meta else ""), True

    if btype == "media_text":
        if not isinstance(value, dict):
            return "", True
        parts = []
        caption = redact_sensitive_tokens(str(value.get("caption") or "").strip())
        if caption:
            parts.append(f"[配图: {caption}]")
        body = _strip_html_preserve_structure(value.get("body"))
        if body:
            parts.append(body)
        return "\n".join(parts).strip(), True

    if btype in {"audio", "video", "document", "attachment"}:
        if not isinstance(value, dict):
            return "", True
        title = redact_sensitive_tokens(
            str(value.get("title_override") or value.get("title") or value.get("filename") or "").strip()
        )
        desc = redact_sensitive_tokens(str(value.get("description") or "").strip())
        detail = " — ".join(p for p in (title, desc) if p)
        return (f"[{btype}: {detail}]" if detail else ""), True

    if btype == "attachment_list":
        if not isinstance(value, dict):
            return "", True
        parts = []
        heading = redact_sensitive_tokens(str(value.get("heading") or "").strip())
        if heading:
            parts.append(f"### {heading}")
        items = value.get("items")
        if isinstance(items, list):
            for sub in items[:30]:
                sub_txt, _ = _extract_single_block("document", sub, depth=depth + 1)
                if sub_txt:
                    parts.append(sub_txt)
        return "\n".join(parts).strip(), True

    if btype == "embed":
        if not isinstance(value, dict):
            return "", True
        title = redact_sensitive_tokens(str(value.get("title") or value.get("caption") or "").strip())
        return (f"[嵌入媒体: {title}]" if title else ""), True

    if btype == "interactive_html":
        # 仅提取语义标题与图注，绝不把 html_source 原始 HTML/JS 源码送入大模型
        if not isinstance(value, dict):
            return "", True
        title = redact_sensitive_tokens(str(value.get("title") or "").strip())
        caption = redact_sensitive_tokens(str(value.get("caption") or "").strip())
        detail = " — ".join(p for p in (title, caption) if p)
        return (f"[交互式演示: {detail}]" if detail else "[交互式演示]"), True

    if btype in {"gallery", "image_gallery"}:
        if not isinstance(value, dict):
            return "", True
        parts = []
        title = redact_sensitive_tokens(str(value.get("title") or "").strip())
        if title:
            parts.append(f"[图集: {title}]")
        items = value.get("images") or value.get("items")
        if isinstance(items, list):
            for sub in items[:20]:
                sub_txt, _ = _extract_single_block("image", sub, depth=depth + 1)
                if sub_txt:
                    parts.append(sub_txt)
        return "\n".join(parts).strip(), True

    # 未知自定义积木：安全跳过
    return None, False


def extract_text_from_blocks(
    blocks: Any,
    *,
    raw_markdown: str = "",
    max_blocks: int = MAX_EXTRACTOR_BLOCKS,
    max_total_chars: int = MAX_TOTAL_EXTRACTED_CHARS,
    track_spans: bool = False,
    source_fields: tuple[str, ...] = (),
) -> TextExtractionResult:
    """
    从编辑器提交的实时积木列表 JSON（和/或补充原始 Markdown）提取干净结构化纯文本。

    参数：
    - blocks: 形如 `[{"type": "markdown", "value": "..."}, {"type": "step", "value": {...}}]` 的列表；
    - raw_markdown: 可选纯 Markdown 补充文本（无积木列表或单独传 Markdown 时使用）。
    - track_spans: 记录文本范围及可验证的积木来源；raw_markdown 本身没有编辑器来源。
    """
    warnings: list[str] = []
    type_counts: dict[str, int] = {}
    chunks: list[str] = []
    spans: list[TextSpan] = []
    block_sources: dict[int, BlockSource] = {}
    field_counts: dict[str, int] = {}
    seen_ids: set[tuple[str, str]] = set()
    duplicate_ids: set[tuple[str, str]] = set()
    total_chars = 0
    extracted_blocks = 0
    skipped_blocks = 0
    block_count = 0

    if isinstance(blocks, str) and blocks.strip():
        try:
            blocks = json.loads(blocks)
        except Exception:
            warnings.append("积木列表 JSON 解析失败，已忽略异常块输入。")
            blocks = []

    if isinstance(blocks, (list, tuple)):
        if len(blocks) > max_blocks:
            warnings.append(f"正文积木数量超过上限（{max_blocks} 个），已截取前 {max_blocks} 个积木参与分析。")
            iterable = blocks[:max_blocks]
        else:
            iterable = blocks

        for input_index, item in enumerate(iterable):
            block_count += 1
            if isinstance(item, dict):
                btype = str(item.get("type") or "").strip().lower()
                bval = item.get("value")
            else:
                skipped_blocks += 1
                continue

            source = BlockSource(None, None, None, btype)
            subfield = None
            line_origin: list[int] = []
            if track_spans:
                name = item.get("field")
                if isinstance(name, str) and name in source_fields and btype:
                    index = field_counts.get(name, 0)
                    field_counts[name] = index + 1
                    supplied = item.get("index", index)
                    if type(supplied) is int and supplied == index:
                        block_id = item.get("id")
                        if isinstance(block_id, str) and len(block_id) == 36:
                            try:
                                block_id = str(UUID(block_id))
                            except ValueError:
                                block_id = None
                        else:
                            block_id = None
                        if block_id:
                            key = (name, block_id)
                            if key in seen_ids:
                                duplicate_ids.add(key)
                            seen_ids.add(key)
                        source = BlockSource(name, block_id, index, btype)

            if track_spans and btype in MARKDOWN_BLOCK_TYPES:
                value, subfield = markdown_block_content(bval)
                extracted, recognized = _clean_markdown_block(value, line_origin=line_origin), True
            else:
                extracted, recognized = _extract_single_block(btype, bval, depth=0)
            if not recognized:
                skipped_blocks += 1
                continue

            type_counts[btype] = type_counts.get(btype, 0) + 1
            remaining = max_total_chars - total_chars
            if track_spans and source.field is not None and remaining > 0 and len(extracted) <= remaining:
                # 图片积木即使没有可提取文本，原图描述规则仍能定位；截断区不注册位置。
                if len(extracted) < MAX_BLOCK_TEXT_CHARS:
                    block_sources[input_index] = source
            if extracted:
                if remaining <= 0:
                    warnings.append("提取总字数已达安全上限，其余内容已截断。")
                    break
                clipped = extracted[:remaining]
                if track_spans:
                    start = total_chars + 2 * len(chunks)  # join 时插入的两个换行不计入提取预算
                    end = len(clipped)
                    if len(clipped) < len(extracted) or len(extracted) >= MAX_BLOCK_TEXT_CHARS:
                        # 不把被截断的最后半行识别成可定位的标题或段落。
                        end = max(clipped.rfind("\n"), clipped.rfind("\r"), 0)
                    spans.append(TextSpan(input_index, start, start + end, source, subfield,
                                          line_origin[0] if line_origin else None))
                chunks.append(clipped)
                total_chars += len(clipped)
                extracted_blocks += 1

    if raw_markdown and str(raw_markdown).strip():
        cleaned_md = _clean_markdown_block(markdown_block_content(raw_markdown)[0])
        if cleaned_md:
            remaining = max_total_chars - total_chars
            if remaining > 0:
                chunks.append(cleaned_md[:remaining])
                total_chars += min(len(cleaned_md), remaining)
                if block_count == 0:
                    extracted_blocks += 1
                    type_counts["markdown"] = type_counts.get("markdown", 0) + 1

    joined = "\n\n".join(chunks)
    markdown_text = joined.strip()
    def without_duplicate_id(source: BlockSource) -> BlockSource:
        return replace(source, block_id=None) if (source.field, source.block_id) in duplicate_ids else source

    if spans:
        trim_start = len(joined) - len(joined.lstrip())
        adjusted = []
        for span in spans:
            start = max(span.start - trim_start, 0)
            end = min(span.end - trim_start, len(markdown_text))
            if start >= end:
                continue
            first_line = span.first_line
            if first_line is not None and span.start < trim_start:
                first_line += joined.count("\n", span.start, trim_start)
            adjusted.append(replace(span, start=start, end=end, first_line=first_line,
                                    source=without_duplicate_id(span.source)))
        spans = adjusted
    if duplicate_ids:
        block_sources = {i: without_duplicate_id(source) for i, source in block_sources.items()}
    plain_text = re.sub(r"[#*`>\[\]|_~]+", " ", markdown_text)
    plain_text = re.sub(r"\s+", " ", plain_text).strip()

    return TextExtractionResult(
        markdown_text=markdown_text,
        plain_text=plain_text,
        block_count=block_count,
        extracted_blocks=extracted_blocks,
        skipped_blocks=skipped_blocks,
        block_type_counts=type_counts,
        warnings=warnings,
        spans=tuple(spans),
        block_sources=block_sources,
    )
