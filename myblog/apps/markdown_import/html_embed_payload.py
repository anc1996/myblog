"""Validate inline transport of approved HTML; no file, network or media IO."""

from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
import json
from typing import Any

from django.core.exceptions import ValidationError
from django.views.decorators.debug import sensitive_variables
from markdown_it.token import Token

from content_blocks.blocks.interactive_html import MAX_HTML_SOURCE_BYTES, CustomInteractiveHTMLBlock

from .html_embed import find_html_embed_fences, html_embed_fence_basename, is_html_embed_basename


MAX_HTML_EMBED_FENCES = 32
MAX_EXPANDED_HTML_BYTES = 2 * 1024 * 1024


class HtmlEmbedPayloadError(ValueError):
    def __init__(self, message: str, *, status: int = 422):
        self.status = status
        super().__init__(message)


@dataclass(frozen=True)
class HtmlEmbedPayload:
    sources: dict[str, str] = field(repr=False)
    values: dict[str, dict[str, Any]] = field(repr=False)
    source_order: tuple[str, ...]

    @property
    def count(self) -> int:
        return len(self.source_order)

    @sensitive_variables()
    def stream_blocks(self, body_markdown: str) -> list[dict[str, Any]]:
        """Use the body after the usual leading-H1 removal."""
        lines = body_markdown.split("\n")  # same line boundaries as markdown-it
        blocks = []
        previous_end = 0

        def append_markdown(start: int, end: int) -> None:
            text = "\n".join(lines[start:end])
            if text.strip():
                blocks.append({"type": "markdown", "value": text})

        fences = find_html_embed_fences(body_markdown)
        if len(fences) != self.count:
            raise HtmlEmbedPayloadError("无法按正文顺序构造 html-embed 积木。")
        for token in fences:
            start, end = token.map
            try:
                value = self.values[html_embed_fence_basename(token)]
            except (ValueError, KeyError):
                raise HtmlEmbedPayloadError("无法按正文顺序构造 html-embed 积木。") from None
            append_markdown(previous_end, start)
            blocks.append({"type": "interactive_html", "value": dict(value)})
            previous_end = end
        append_markdown(previous_end, len(lines))
        return blocks


def production_assets_sha256(images: list[dict[str, Any]], html: HtmlEmbedPayload) -> str:
    """Hash the frozen manifest order and each HTML basename's raw UTF-8 source in fence order."""
    html_rows = []
    for name in html.source_order:
        raw = html.sources[name].encode("utf-8")
        html_rows.append([name, len(raw), sha256(raw).hexdigest()])
    canonical = json.dumps(
        {
            "images": [[item["asset_key"], item["filename"], item["size"], item["sha256"].lower()] for item in images],
            "html": html_rows,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(canonical.encode("utf-8")).hexdigest()


@sensitive_variables()
def validate_html_embed_payload(fences: list[Token], sources: object, block: CustomInteractiveHTMLBlock) -> HtmlEmbedPayload:
    if len(fences) > MAX_HTML_EMBED_FENCES or (
        isinstance(sources, dict) and len(sources) > MAX_HTML_EMBED_FENCES
    ):
        raise HtmlEmbedPayloadError(f"单篇最多支持 {MAX_HTML_EMBED_FENCES} 个 html-embed 围栏或源码。", status=413)
    if not isinstance(sources, dict) or not sources:
        raise HtmlEmbedPayloadError("html-embed 必须同时提供非空的 html_sources 对象。")

    source_order = []
    for token in fences:
        try:
            source_order.append(html_embed_fence_basename(token))
        except ValueError as exc:
            raise HtmlEmbedPayloadError(f"正文第 {token.map[0] + 1} 行 html-embed：{exc}") from None
    references = Counter(source_order)
    if any(not isinstance(name, str) or not is_html_embed_basename(name) for name in sources):
        raise HtmlEmbedPayloadError("html_sources 键必须是无路径前缀的 .html 文件名。")
    if references.keys() - sources.keys():
        raise HtmlEmbedPayloadError("html-embed 围栏引用了未提供源码的文件。")
    if sources.keys() - references.keys():
        raise HtmlEmbedPayloadError("html_sources 含有未被 html-embed 围栏引用的文件。")

    values = {}
    expanded_bytes = 0
    for name, source in sources.items():
        if not isinstance(source, str):
            raise HtmlEmbedPayloadError("html_sources 的值必须是 UTF-8 HTML 文本。")
        try:
            size = len(source.encode("utf-8")) if len(source) <= MAX_HTML_SOURCE_BYTES else len(source)
        except UnicodeEncodeError:
            raise HtmlEmbedPayloadError("html_sources 的值必须是 UTF-8 HTML 文本。") from None
        if size > MAX_HTML_SOURCE_BYTES:
            raise HtmlEmbedPayloadError("每份 html-embed 源码不得超过 128 KiB。", status=413)
        # Scope the stored body, not just the deduplicated transport map.
        expanded_bytes += references[name] * size
        if expanded_bytes > MAX_EXPANDED_HTML_BYTES:
            raise HtmlEmbedPayloadError("html-embed 源码按引用展开后累计不得超过 2 MiB。", status=413)
        try:
            value = block.to_python({"html_source": source})
            values[name] = block.get_prep_value(block.clean(value))
        except ValidationError:
            # Don't include raw block errors, filenames or source in public diagnostics.
            raise HtmlEmbedPayloadError("html-embed 源码无效或未通过审核。") from None
    return HtmlEmbedPayload(sources=dict(sources), values=values, source_order=tuple(source_order))
