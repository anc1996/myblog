"""CONTENT-01/02 的只读建议服务数据合同。

这些结构只描述一次建议请求及其返回值，不保存建议、不创建标签，也不触发
Wagtail Revision 或外置正文读取。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import hashlib
import json
import unicodedata
from typing import Any, Iterable


MAX_SUGGESTED_TAGS = 5
ADMIN_RELATED_LIMIT = 6
PUBLIC_RELATED_LIMIT = 3
MAX_EVIDENCE_CHARS = 160
RECALL_BRANCH_LIMIT = 50
RECALL_MERGED_LIMIT = 150
MAX_TAG_NAME_CHARS = 30
MAX_SNAPSHOT_SEGMENTS = 64
MAX_SEGMENT_CHARS = 4000
MAX_TOTAL_SNAPSHOT_CHARS = 32000
MAX_RECALL_TERMS = 12


@dataclass(frozen=True)
class SuggestionTextSegment:
    """编辑器或正式副本提供的一个受限文本段。"""

    field_name: str
    text: str
    block_type: str = "text"
    char_offset: int = 0


@dataclass(frozen=True)
class SelectedTagRef:
    """快照中已经选择的标签引用。"""

    tag_id: int | None = None
    name: str = ""
    slug: str = ""


@dataclass(frozen=True)
class SuggestionSourceSnapshot:
    """标签建议与后台相关文章候选共同使用的只读页面快照。"""

    type_key: str
    page_id: int | None = None
    revision_id: int | None = None
    title: str = ""
    summary: str = ""
    text_segments: tuple[SuggestionTextSegment, ...] = ()
    selected_tag_ids: tuple[int, ...] = ()
    selected_tag_names: tuple[str, ...] = ()
    site_id: int | None = None
    session_nonce: str = ""
    selected_tags: tuple[SelectedTagRef, ...] = ()

    @property
    def snapshot_fingerprint(self) -> str:
        """返回稳定、可比较但不携带原文的快照指纹。"""
        return calculate_snapshot_fingerprint(self)


def _normalise_text(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value or ""))


def _segment_payload(segment: SuggestionTextSegment) -> dict[str, Any]:
    return {
        "field_name": _normalise_text(segment.field_name).strip(),
        "block_type": _normalise_text(segment.block_type).strip(),
        "text": _normalise_text(segment.text)[:MAX_SEGMENT_CHARS],
        "char_offset": int(segment.char_offset or 0),
    }


def calculate_snapshot_fingerprint(snapshot: SuggestionSourceSnapshot) -> str:
    """按有界、排序稳定的快照摘要计算 SHA-256 指纹。"""
    segments: list[dict[str, Any]] = []
    total_chars = 0
    for segment in snapshot.text_segments[:MAX_SNAPSHOT_SEGMENTS]:
        payload = _segment_payload(segment)
        remaining = max(0, MAX_TOTAL_SNAPSHOT_CHARS - total_chars)
        payload["text"] = payload["text"][:remaining]
        total_chars += len(payload["text"])
        segments.append(payload)
        if total_chars >= MAX_TOTAL_SNAPSHOT_CHARS:
            break

    payload = {
        "type_key": _normalise_text(snapshot.type_key).strip(),
        "page_id": snapshot.page_id,
        "revision_id": snapshot.revision_id,
        "title": _normalise_text(snapshot.title)[:MAX_SEGMENT_CHARS],
        "summary": _normalise_text(snapshot.summary)[:MAX_SEGMENT_CHARS],
        "text_segments": segments,
        "selected_tag_ids": [int(value) for value in snapshot.selected_tag_ids],
        "selected_tag_names": [_normalise_text(value).strip() for value in snapshot.selected_tag_names],
        "selected_tags": [
            {
                "tag_id": ref.tag_id,
                "name": _normalise_text(ref.name).strip(),
                "slug": _normalise_text(ref.slug).strip(),
            }
            for ref in snapshot.selected_tags
        ],
        "site_id": snapshot.site_id,
        "session_nonce": _normalise_text(snapshot.session_nonce),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


@dataclass(frozen=True)
class TagSuggestion:
    tag_id: int
    name: str
    slug: str
    score: float
    evidence: str = ""
    exact_count: int = 0
    source: str = "vocabulary"


@dataclass(frozen=True)
class RelatedCandidate:
    page_id: int
    title: str
    url: str
    type_key: str
    authored_on: date | None = None
    score: float = 0.0
    source: str = "site"
    reason_label: str = "站内最新"
    summary: str = ""


@dataclass(frozen=True)
class TagSuggestionResult:
    suggestions: tuple[TagSuggestion, ...] = ()
    snapshot_fingerprint: str = ""
    degraded: bool = False
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class RelatedCandidateResult:
    candidates: tuple[RelatedCandidate, ...] = ()
    snapshot_fingerprint: str = ""
    degraded: bool = False
    warnings: tuple[str, ...] = ()


def iter_bounded_snapshot_segments(
    snapshot: SuggestionSourceSnapshot,
) -> Iterable[SuggestionTextSegment]:
    """按快照契约有界遍历文本段，截断规则与 calculate_snapshot_fingerprint 保持一致。"""
    total_chars = 0
    for segment in snapshot.text_segments[:MAX_SNAPSHOT_SEGMENTS]:
        text = _normalise_text(segment.text)[:MAX_SEGMENT_CHARS]
        remaining = MAX_TOTAL_SNAPSHOT_CHARS - total_chars
        if remaining <= 0:
            break
        if len(text) > remaining:
            text = text[:remaining]
        total_chars += len(text)
        yield SuggestionTextSegment(
            field_name=_normalise_text(segment.field_name).strip(),
            text=text,
            block_type=_normalise_text(segment.block_type).strip(),
            char_offset=int(segment.char_offset or 0),
        )
