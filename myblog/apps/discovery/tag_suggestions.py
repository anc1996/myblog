"""CONTENT-01：只读标签词库匹配与连续证据截取。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import re
import unicodedata
from typing import Any

from django.db import DatabaseError
from taggit.models import Tag

from discovery.registry import get_suggestion_capabilities
from discovery.suggestion_contracts import (
    MAX_EVIDENCE_CHARS,
    MAX_SUGGESTED_TAGS,
    MAX_TAG_NAME_CHARS,
    SuggestionSourceSnapshot,
    TagSuggestion,
    TagSuggestionResult,
    iter_bounded_snapshot_segments,
)


_GENERIC_TAGS = {
    "技术",
    "博客",
    "文章",
    "教程",
    "笔记",
    "分享",
    "总结",
    "开发",
    "编程",
    "政治",
}
_ASCII_TAG_RE = re.compile(r"^[A-Za-z0-9_+#.-]+$")
_HAS_WORD_CHAR_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")
_NOISY_PREFIX_HEX_RE = re.compile(
    r"^(?:tag|pg|test|qa|tmp|demo|item|slug|post|doc)[-_]?[0-9a-f]{4,}$",
    re.IGNORECASE,
)
_NOISY_DASH_HEX_RE = re.compile(r"[-_]([0-9a-f]{4,})$", re.IGNORECASE)
_NOISY_WORD_HEX_RE = re.compile(
    r"^[A-Za-z]{3,}?([a-f][0-9][0-9a-f]{2,}|[0-9][a-f][0-9a-f]{2,})$",
    re.IGNORECASE,
)
_EXCLUDED_FIELDS = {"html_source", "raw_html", "html_document", "answer"}
_EXCLUDED_BLOCKS = {
    "code",
    "code_block",
    "table",
    "image",
    "embed",
    "interactive_html",
    "answer",
    "raw_html",
    "html_source",
    "html_document",
}


def _is_safe_literal_prefilter(text: str) -> bool:
    """判断 lower() 是否足以作为 IGNORECASE 字面量匹配的无损预过滤。"""
    for char in text:
        if char.isascii():
            continue
        codepoint = ord(char)
        if (
            0x3400 <= codepoint <= 0x4DBF
            or 0x4E00 <= codepoint <= 0x9FFF
            or 0x3040 <= codepoint <= 0x30FF
            or 0xAC00 <= codepoint <= 0xD7AF
        ):
            continue
        if unicodedata.category(char)[0] in {"P", "S", "N", "Z"}:
            continue
        return False
    return True


def _is_mixed_hex_token(token: str) -> bool:
    return (
        len(token) >= 4
        and any(char.isdigit() for char in token)
        and any(char.lower() in "abcdef" for char in token)
    )


def _is_noisy_tag(value: str) -> bool:
    clean = unicodedata.normalize("NFKC", str(value or "")).strip()
    if len(clean) < 2 or not _HAS_WORD_CHAR_RE.search(clean):
        return True
    if _NOISY_PREFIX_HEX_RE.match(clean):
        return True
    dash_match = _NOISY_DASH_HEX_RE.search(clean)
    if dash_match and _is_mixed_hex_token(dash_match.group(1)):
        return True
    word_match = _NOISY_WORD_HEX_RE.match(clean)
    return bool(word_match and _is_mixed_hex_token(word_match.group(1)))


def _normalise(value: Any) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _compile_term_pattern(term: str) -> re.Pattern[str] | None:
    """预编译单个词库标签正则，统一在归一化文本坐标系上匹配与截取证据。"""
    if not term:
        return None
    escaped = re.escape(term)
    if _ASCII_TAG_RE.fullmatch(term):
        return re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", re.IGNORECASE)
    return re.compile(escaped, re.IGNORECASE)


def _find_matches(norm_text: str, pattern: re.Pattern[str] | None) -> list[tuple[int, int]]:
    if not norm_text or pattern is None:
        return []
    return [(match.start(), match.end()) for match in pattern.finditer(norm_text)]


def _evidence(norm_text: str, matches: list[tuple[int, int]]) -> str:
    if not norm_text or not matches:
        return ""
    start, end = matches[0]
    if len(norm_text) <= MAX_EVIDENCE_CHARS:
        return norm_text
    match_len = end - start
    if match_len >= MAX_EVIDENCE_CHARS:
        return norm_text[start : start + MAX_EVIDENCE_CHARS]
    left = max(0, start - ((MAX_EVIDENCE_CHARS - match_len) // 2))
    right = min(len(norm_text), left + MAX_EVIDENCE_CHARS)
    left = max(0, right - MAX_EVIDENCE_CHARS)
    return norm_text[left:right]


def _coerce_vocabulary_item(item: Any) -> tuple[int, str, str]:
    if isinstance(item, str):
        return 0, item, item
    if isinstance(item, Mapping):
        raw_id = item.get("id", item.get("tag_id", 0))
        name = item.get("name", "")
        slug = item.get("slug", "")
    else:
        raw_id = getattr(item, "id", getattr(item, "tag_id", 0))
        name = getattr(item, "name", "")
        slug = getattr(item, "slug", "")
    try:
        tag_id = int(raw_id or 0)
    except (TypeError, ValueError):
        tag_id = 0
    return tag_id, str(name or ""), str(slug or "")


def _get_vocabulary(vocabulary: Iterable[Any] | None) -> list[tuple[int, str, str]]:
    if vocabulary is not None:
        return [_coerce_vocabulary_item(item) for item in vocabulary]
    return [
        _coerce_vocabulary_item(item)
        for item in Tag.objects.values("id", "name", "slug").order_by("id")
    ]


def _allowed_evidence(snapshot: SuggestionSourceSnapshot) -> tuple[list[tuple[str, str]], list[str]]:
    caps = get_suggestion_capabilities(snapshot.type_key)
    allowed_blocks = {
        str(block).casefold()
        for block in (getattr(caps, "allowed_evidence_blocks", ()) or ())
    }
    body: list[tuple[str, str]] = []
    for segment in iter_bounded_snapshot_segments(snapshot):
        field_name = segment.field_name.casefold()
        block_type = segment.block_type.casefold()
        if field_name in _EXCLUDED_FIELDS or block_type in _EXCLUDED_BLOCKS:
            continue
        is_top_level_plain_field = (
            field_name in {"summary", "intro", "title"} and block_type in {"", "text"}
        )
        if block_type not in allowed_blocks and not is_top_level_plain_field:
            continue
        norm_text = _normalise(segment.text)
        if norm_text:
            body.append((norm_text, field_name))

    summary_sources: list[str] = []
    seen_summary_texts: set[str] = set()
    top_summary = _normalise(snapshot.summary)
    if top_summary:
        summary_sources.append(top_summary)
        seen_summary_texts.add(top_summary)
    for text, field in body:
        if field in {"summary", "intro"} and text not in seen_summary_texts:
            summary_sources.append(text)
            seen_summary_texts.add(text)

    body_sources = [
        text for text, field in body
        if field not in {"summary", "intro", "title"}
    ]
    return body_sources, summary_sources


def suggest_tags_from_vocabulary(
    snapshot: SuggestionSourceSnapshot,
    *,
    limit: int = MAX_SUGGESTED_TAGS,
    vocabulary: Iterable[Any] | None = None,
) -> TagSuggestionResult:
    """从现有 Tag 词库返回有证据的只读建议，不自由生成新标签。"""
    caps = get_suggestion_capabilities(snapshot.type_key)
    fingerprint = snapshot.snapshot_fingerprint
    if caps is None or not caps.tag_suggestions_enabled:
        return TagSuggestionResult(snapshot_fingerprint=fingerprint)

    try:
        vocabulary_rows = _get_vocabulary(vocabulary)
    except DatabaseError:
        return TagSuggestionResult(
            snapshot_fingerprint=fingerprint,
            degraded=True,
            warnings=("vocabulary_query_failed",),
        )

    if not vocabulary_rows:
        return TagSuggestionResult(
            snapshot_fingerprint=fingerprint,
            warnings=("empty_vocabulary",),
        )

    try:
        effective_limit = max(0, min(int(limit), MAX_SUGGESTED_TAGS))
    except (TypeError, ValueError):
        effective_limit = 0
    if effective_limit == 0:
        return TagSuggestionResult(snapshot_fingerprint=fingerprint)

    selected_ids = {
        parsed
        for parsed in (_safe_int(value) for value in snapshot.selected_tag_ids)
        if parsed is not None
    }
    selected_ids.update(
        parsed
        for parsed in (_safe_int(ref.tag_id) for ref in snapshot.selected_tags)
        if parsed is not None
    )
    selected_names = {
        _normalise(value).casefold()
        for value in snapshot.selected_tag_names
        if _normalise(value)
    }
    selected_names.update(
        _normalise(ref.name).casefold()
        for ref in snapshot.selected_tags
        if _normalise(ref.name)
    )
    # 仅传 selected_tag_ids 时，先补齐对应词条的规范名，避免大小写重名标签漏排。
    if selected_ids:
        for tag_id, raw_name, _ in vocabulary_rows:
            if tag_id in selected_ids:
                canon_key = _normalise(raw_name).casefold()
                if canon_key:
                    selected_names.add(canon_key)

    body_sources, summary_sources = _allowed_evidence(snapshot)
    title = _normalise(snapshot.title)
    searchable_source = "\n".join([title, *summary_sources, *body_sources])
    searchable = searchable_source.lower()
    searchable_is_safe = _is_safe_literal_prefilter(searchable_source)
    scored: list[tuple[float, int, int, int, int, TagSuggestion]] = []
    seen_names: set[str] = set()

    for tag_id, raw_name, raw_slug in vocabulary_rows:
        name = _normalise(raw_name)
        name_key = name.casefold()
        if (
            not name
            or len(name) > MAX_TAG_NAME_CHARS
            or name_key in seen_names
            or tag_id in selected_ids
            or name_key in selected_names
            or _is_noisy_tag(name)
        ):
            continue
        seen_names.add(name_key)
        if (
            searchable_is_safe
            and _is_safe_literal_prefilter(name)
            and name_key not in searchable
        ):
            continue

        pattern = _compile_term_pattern(name)
        title_matches = _find_matches(title, pattern)
        summary_matches_with_text = [
            (text, match)
            for text in summary_sources
            for match in _find_matches(text, pattern)
        ]
        summary_matches = [match for _, match in summary_matches_with_text]
        body_matches = [
            (text, match)
            for text in body_sources
            for match in _find_matches(text, pattern)
        ]
        exact_count = len(title_matches) + len(summary_matches) + len(body_matches)
        if exact_count == 0:
            continue

        slug = _normalise(raw_slug)
        generic_penalty = 1.0 if name_key in _GENERIC_TAGS else 0.0
        score = (
            4 * len(title_matches)
            + 2 * len(summary_matches)
            + len(body_matches)
            + min(len(name), 12) / 12
            - generic_penalty
        )
        first_offset = (
            title_matches[0][0]
            if title_matches
            else (
                len(title) + summary_matches[0][0]
                if summary_matches
                else len(title) + sum(len(text) for text in summary_sources)
                + body_matches[0][1][0]
            )
        )
        evidence = ""
        if body_matches:
            evidence = _evidence(body_matches[0][0], [body_matches[0][1]])
        elif summary_matches_with_text:
            evidence = _evidence(
                summary_matches_with_text[0][0],
                [summary_matches_with_text[0][1]],
            )
        suggestion = TagSuggestion(
            tag_id=tag_id,
            name=name,
            slug=slug,
            score=score,
            evidence=evidence,
            exact_count=exact_count,
        )
        scored.append((score, exact_count, len(name), first_offset, tag_id, suggestion))

    scored.sort(key=lambda row: (-row[0], -row[1], -row[2], row[3], row[4]))
    return TagSuggestionResult(
        suggestions=tuple(row[-1] for row in scored[:effective_limit]),
        snapshot_fingerprint=fingerprint,
    )
