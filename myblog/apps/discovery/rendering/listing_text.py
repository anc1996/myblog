"""Safe, presentation-only Markdown rendering for public listing cards."""

from __future__ import annotations

import re
from html import unescape

import nh3
from django.utils.html import strip_tags
from django.utils.safestring import mark_safe

from content_blocks.rendering.markdown_engine import render_markdown_to_html

_ALLOWED_TAGS = {"strong", "b", "em", "i", "code", "mark", "br", "p"}
_ALLOWED_ATTRIBUTES = {"mark": {"class"}}
_PARAGRAPH_RE = re.compile(r"<p>([\s\S]*?)</p>", re.IGNORECASE)


def _attribute_filter(tag: str, attr: str, value: str) -> str | None:
    if tag == "mark" and attr == "class":
        return value if value == "search-hit" else None
    return value


def _render(text: str, *, limit: int) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    plain = unescape(strip_tags(raw))
    if len(plain) > limit:
        raw = plain[:limit].rstrip() + "…"
    rendered = render_markdown_to_html(raw, allow_raw_html=False)
    cleaned = nh3.clean(
        rendered,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRIBUTES,
        attribute_filter=_attribute_filter,
    ).strip()
    # Cards already provide the outer heading/paragraph element. Avoid nesting
    # a block <p> inside <h3> or another <p>.
    paragraphs = _PARAGRAPH_RE.findall(cleaned)
    if paragraphs:
        cleaned = "<br>".join(part.strip() for part in paragraphs)
    return mark_safe(cleaned)


def render_listing_title(text: str, *, limit: int = 180) -> str:
    """Render safe inline Markdown suitable for a card title."""
    return _render(" ".join(str(text or "").split()), limit=limit)


def render_listing_summary(text: str, *, limit: int = 260) -> str:
    """Render safe lightweight Markdown suitable for a card summary."""
    return _render(text, limit=limit)
