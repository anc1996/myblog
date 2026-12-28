"""CONTENT-02：只读、有限召回的相关文章候选服务。"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from types import SimpleNamespace
from typing import Any

from django.db import DatabaseError, connection
from django.db.models import Case, Count, Exists, IntegerField, OuterRef, Q, Value, When
from django.utils import timezone
from taggit.models import Tag
from wagtail.models import Page, Site

from content_lifecycle.public_access import resolve_public_site_for_request
from discovery.analysis import tokenize_text
from discovery.eligibility import apply_public_eligibility_filter, get_safe_public_page_url
from discovery.models import PublishedSearchChunk, PublishedSearchDocument, PublishedSearchTag
from discovery.registry import get_archive_enabled_type_keys, get_suggestion_capabilities
from discovery.suggestion_contracts import (
    ADMIN_RELATED_LIMIT,
    MAX_RECALL_TERMS,
    MAX_SNAPSHOT_SEGMENTS,
    MAX_TOTAL_SNAPSHOT_CHARS,
    PUBLIC_RELATED_LIMIT,
    RECALL_BRANCH_LIMIT,
    RECALL_MERGED_LIMIT,
    RelatedCandidate,
    RelatedCandidateResult,
    SuggestionSourceSnapshot,
    iter_bounded_snapshot_segments,
)


_STOP_WORDS = {
    "的",
    "了",
    "和",
    "与",
    "或",
    "在",
    "是",
    "这",
    "那",
    "一个",
    "the",
    "and",
    "for",
    "with",
    "from",
    "this",
    "that",
    "文章",
    "博客",
    "全站",
    "内容",
    "页面",
    "推荐",
    "教程",
    "笔记",
    "分享",
    "总结",
}
_PROTECTED_TERM_REPLACEMENTS = {
    "techcpp": "c++",
    "techcsharp": "c#",
    "techpostgres18": "postgresql 18",
    "techpostgres17": "postgresql 17",
    "techdjango61": "django 6.1",
    "techworkflowstate": "workflowstate",
}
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
_SOURCE_PRIORITY = {"tag": 0, "column": 1, "text": 2, "site": 3}
_SOURCE_LABELS = {
    "tag": "标签相关",
    "column": "同栏内容",
    "text": "主题相近",
    "site": "站内最新",
}
_MAX_SELECTED_TAG_NAME_LOOKUPS = 64
_MAX_SELECTED_TAG_NAME_CHARS = 160
_REGEX_META_RE = re.compile(r"([.^$*+?()\[\]{}|\\])")


def _empty(snapshot: SuggestionSourceSnapshot, warning: str | None = None) -> RelatedCandidateResult:
    return RelatedCandidateResult(
        snapshot_fingerprint=snapshot.snapshot_fingerprint,
        warnings=(warning,) if warning else (),
    )


def _bounded_limit(value: Any, default: int, maximum: int) -> int:
    if value is None:
        return default
    try:
        return max(0, min(int(value), maximum))
    except (TypeError, ValueError):
        return 0


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _resolve_site(
    snapshot: SuggestionSourceSnapshot,
    site: Site | None,
    request: Any,
) -> Site | None:
    if site is None:
        if snapshot.site_id is None:
            return None
        site = (
            Site.objects.select_related("root_page")
            .filter(pk=snapshot.site_id)
            .first()
        )
    if site is None:
        return None
    if snapshot.site_id is not None and int(snapshot.site_id) != int(site.pk):
        return None
    return resolve_public_site_for_request(request, site=site)


def _nested_site_root_paths(site: Site) -> tuple[str, ...]:
    site_root = getattr(getattr(site, "root_page", None), "path", "") or ""
    if not site_root:
        return ()
    paths = (
        Site.objects.exclude(pk=site.pk)
        .filter(root_page__path__startswith=site_root)
        .exclude(root_page__path=site_root)
        .values_list("root_page__path", flat=True)
    )
    return tuple(path for path in paths if path)


def _valid_parent_path(
    site: Site,
    parent_path: str | None,
    nested_roots: tuple[str, ...] = (),
) -> bool:
    if parent_path is None:
        return True
    root_path = getattr(getattr(site, "root_page", None), "path", "") or ""
    return bool(
        parent_path
        and root_path
        and parent_path.startswith(root_path)
        and len(parent_path) % Page.steplen == 0
        and not any(parent_path.startswith(nested_root) for nested_root in nested_roots)
    )


def _extract_terms_from_pieces(pieces: list[str]) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for token in tokenize_text(" ".join(piece for piece in pieces if piece)):
        term = str(token).strip().casefold()
        term = _PROTECTED_TERM_REPLACEMENTS.get(term, term)
        if (
            not term
            or term in _STOP_WORDS
            or len(term) < 2
            or term in seen
        ):
            continue
        seen.add(term)
        terms.append(term)
        if len(terms) >= MAX_RECALL_TERMS:
            break
    return terms


def _snapshot_terms(snapshot: SuggestionSourceSnapshot) -> list[str]:
    caps = get_suggestion_capabilities(snapshot.type_key)
    allowed_blocks = {
        str(block).casefold()
        for block in (getattr(caps, "allowed_evidence_blocks", ()) or ())
    }
    pieces = [snapshot.title, snapshot.summary]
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
        pieces.append(segment.text)
    return _extract_terms_from_pieces(pieces)


def _published_doc_terms(current_doc: dict[str, Any]) -> list[str]:
    """public_live 仅从已核验的正式投影及其分块提取检索词，绝不读取草稿快照文本。"""
    pieces = [str(current_doc.get("title") or ""), str(current_doc.get("summary") or "")]
    total_chars = sum(len(piece) for piece in pieces)
    chunk_texts = (
        PublishedSearchChunk.objects.filter(document_id=current_doc["id"])
        .exclude(field_name__in=("title", "summary", "intro"))
        .order_by("field_name", "chunk_index")
        .values_list("normalized_text", flat=True)[:MAX_SNAPSHOT_SEGMENTS]
    )
    for text in chunk_texts:
        remaining = MAX_TOTAL_SNAPSHOT_CHARS - total_chars
        if remaining <= 0:
            break
        chunk = str(text or "")[:remaining]
        if chunk:
            pieces.append(chunk)
            total_chars += len(chunk)
    return _extract_terms_from_pieces(pieces)


def _document_fields():
    return (
        "id",
        "page_id",
        "title",
        "summary",
        "type_key",
        "authored_on",
        "root_path",
        "depth",
        "effective_revision_id",
    )


def _text_regex_pattern(terms: list[str]) -> str:
    """将多个词安全合并为一个 PostgreSQL ~* 字面量匹配表达式。"""
    escaped_terms = []
    for term in terms:
        clean_term = str(term).replace("\x00", "")
        if clean_term:
            escaped_terms.append(_REGEX_META_RE.sub(r"\\\1", clean_term))
    return "(?:" + "|".join(escaped_terms) + ")" if escaped_terms else ""


def _body_term_masks(
    merged_doc_ids: list[int],
    terms: list[str],
    *,
    site_id: int,
) -> dict[int, int]:
    """一次读取正文分块并用位掩码计算每篇文档命中的词集合。"""
    # 当前 MAX_RECALL_TERMS = 12，远低于 30；切片保护确保位掩码严格落在 PostgreSQL int4 范围内。
    body_terms = [str(term).replace("\x00", "") for term in terms[:30]]
    body_terms = [term for term in body_terms if term]
    if not merged_doc_ids or not body_terms:
        return {}

    quote_name = connection.ops.quote_name
    document_meta = PublishedSearchDocument._meta
    chunk_meta = PublishedSearchChunk._meta
    document_id_column = quote_name(document_meta.get_field("id").column)
    document_index_generation_column = quote_name(
        document_meta.get_field("index_generation").column
    )
    document_is_live_column = quote_name(document_meta.get_field("is_live").column)
    document_is_recycled_column = quote_name(
        document_meta.get_field("is_recycled").column
    )
    document_site_id_column = quote_name(document_meta.get_field("site_id").column)
    chunk_document_id_column = quote_name(
        chunk_meta.get_field("document").column
    )
    chunk_field_name_column = quote_name(chunk_meta.get_field("field_name").column)
    chunk_normalized_text_column = quote_name(
        chunk_meta.get_field("normalized_text").column
    )
    document_table = quote_name(document_meta.db_table)
    chunk_table = quote_name(chunk_meta.db_table)
    id_placeholders = ", ".join(["%s"] * len(merged_doc_ids))
    mask_parts = []
    mask_params: list[Any] = []
    for index, term in enumerate(body_terms):
        mask_parts.append(
            "CASE WHEN strpos(txt, UPPER(%s)) > 0 THEN %s ELSE 0 END"
        )
        mask_params.extend((term, 1 << index))

    sql = f"""
        WITH candidate_chunks AS MATERIALIZED (
            SELECT
                c.{chunk_document_id_column} AS document_id,
                UPPER(COALESCE(c.{chunk_normalized_text_column}, '')) AS txt
            FROM {chunk_table} AS c
            INNER JOIN {document_table} AS d
                ON d.{document_id_column} = c.{chunk_document_id_column}
            WHERE c.{chunk_document_id_column} IN ({id_placeholders})
              AND c.{chunk_field_name_column} = %s
              AND d.{document_index_generation_column} = %s
              AND d.{document_is_live_column} = %s
              AND d.{document_is_recycled_column} = %s
              AND d.{document_site_id_column} = %s
        )
        SELECT document_id, BIT_OR({" + ".join(mask_parts)}) AS body_term_mask
        FROM candidate_chunks
        GROUP BY document_id
    """
    params = [
        *merged_doc_ids,
        "body",
        1,
        True,
        False,
        site_id,
        *mask_params,
    ]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return {
            int(document_id): int(mask or 0)
            for document_id, mask in cursor.fetchall()
        }


def _merge_rows(branch_rows: list[tuple[str, list[dict[str, Any]]]]) -> dict[int, dict[str, Any]]:
    merged: dict[int, dict[str, Any]] = {}
    for source, rows in branch_rows:
        for row in rows[:RECALL_BRANCH_LIMIT]:
            page_id = int(row["page_id"])
            item = merged.setdefault(
                page_id,
                {
                    **row,
                    "sources": set(),
                    "shared_tag_count": 0,
                    "same_direct_parent": 0,
                },
            )
            item["sources"].add(source)
            item["shared_tag_count"] = max(
                int(item.get("shared_tag_count") or 0),
                int(row.get("shared_tag_count") or 0),
            )
            if source == "column":
                item["same_direct_parent"] = 1
    return dict(list(merged.items())[:RECALL_MERGED_LIMIT])


def _score_rows(
    rows: dict[int, dict[str, Any]],
    *,
    today: date,
) -> list[dict[str, Any]]:
    scored: list[dict[str, Any]] = []
    for row in rows.values():
        title_hits = int(row.get("title_term_hit") or 0)
        summary_hits = int(row.get("summary_term_hit") or 0)
        body_hits = int(row.get("body_term_hit") or 0)
        authored_on = row.get("authored_on")
        age_days = max(0, (today - authored_on).days) if authored_on else 3650
        recency_bonus = max(0.0, 1.0 - min(age_days, 3650) / 3650)
        score = (
            8 * int(row.get("shared_tag_count") or 0)
            + 4 * int(row.get("same_direct_parent") or 0)
            + 3 * title_hits
            + 2 * summary_hits
            + body_hits
            + recency_bonus
        )
        sources = row.get("sources") or {"site"}
        source = min(sources, key=lambda value: _SOURCE_PRIORITY.get(value, 99))
        scored.append(
            {
                **row,
                "score": float(score),
                "source": source,
                "reason_label": _SOURCE_LABELS[source],
            }
        )
    scored.sort(
        key=lambda row: (
            -row["score"],
            -(row["authored_on"].toordinal() if row.get("authored_on") else 0),
            -int(row["page_id"]),
        )
    )
    return scored


def get_related_candidates(
    snapshot: SuggestionSourceSnapshot,
    *,
    mode: str = "editor_draft",
    limit: int | None = None,
    site: Site | None = None,
    parent_path: str | None = None,
    excluded_page_ids=(),
    suggested_tag_ids=(),
    request=None,
) -> RelatedCandidateResult:
    """返回有界、公开资格已核验的相关文章候选。"""
    if mode not in {"editor_draft", "public_live"}:
        raise ValueError(f"unknown related candidate mode: {mode!r}")

    fingerprint = snapshot.snapshot_fingerprint
    caps = get_suggestion_capabilities(snapshot.type_key)
    if caps is None or not caps.auto_related_enabled:
        return RelatedCandidateResult(snapshot_fingerprint=fingerprint)

    max_limit = ADMIN_RELATED_LIMIT if mode == "editor_draft" else PUBLIC_RELATED_LIMIT
    effective_limit = _bounded_limit(limit, max_limit, max_limit)
    if effective_limit == 0:
        return RelatedCandidateResult(snapshot_fingerprint=fingerprint)

    try:
        site = _resolve_site(snapshot, site, request)
        if site is None:
            return _empty(snapshot, "site_unresolved")
        site_root = getattr(getattr(site, "root_page", None), "path", "") or ""
        if not site_root:
            return _empty(snapshot, "site_unresolved")
        nested_roots = _nested_site_root_paths(site)
        if not _valid_parent_path(site, parent_path, nested_roots):
            return _empty(snapshot, "invalid_parent_path")
        archive_types = get_archive_enabled_type_keys()
        if not archive_types:
            return _empty(snapshot)

        current_page_values = None
        current_doc = None
        if mode == "public_live":
            if snapshot.page_id is None:
                return _empty(snapshot, "source_page_missing")
            current_page_values = (
                Page.objects.filter(pk=snapshot.page_id)
                .values("id", "path", "depth", "live", "alias_of_id", "live_revision_id")
                .first()
            )
            if (
                current_page_values is None
                or not current_page_values["live"]
                or current_page_values["alias_of_id"] is not None
                or not current_page_values["live_revision_id"]
                or not str(current_page_values["path"]).startswith(site_root)
                or any(str(current_page_values["path"]).startswith(path) for path in nested_roots)
            ):
                return _empty(snapshot)

        base_docs = PublishedSearchDocument.objects.filter(
            index_generation=1,
            is_live=True,
            is_recycled=False,
            site_id=site.pk,
            authored_on__lte=timezone.localdate(),
            root_path__startswith=site_root,
            type_key__in=archive_types,
        )
        # 设计稿 §5.2/§6 允许 Guide/Blog/Project 作为候选；只有源页面的
        # auto_related_enabled 决定是否进入本服务。嵌套子站仍必须隔离。
        for nested_root in nested_roots:
            base_docs = base_docs.exclude(root_path__startswith=nested_root)
        eligible_docs = apply_public_eligibility_filter(
            base_docs,
            site=site,
            request=request,
        ).filter(
            is_live=True,
            is_recycled=False,
            site_id=site.pk,
            type_key__in=archive_types,
        )

        active_tag_ids: set[int] = set()
        if mode == "public_live":
            current_doc = (
                eligible_docs.filter(
                    page_id=snapshot.page_id,
                    effective_revision_id=current_page_values["live_revision_id"],
                    root_path=current_page_values["path"],
                    depth=current_page_values["depth"],
                )
                .values(*_document_fields())
                .first()
            )
            if current_doc is None:
                return _empty(snapshot)
            active_tag_ids = {
                parsed
                for value in PublishedSearchTag.objects.filter(document_id=current_doc["id"])
                .values_list("tag_id", flat=True)
                if (parsed := _safe_int(value)) is not None
            }
        else:
            active_tag_ids.update(
                parsed
                for value in snapshot.selected_tag_ids
                if (parsed := _safe_int(value)) is not None
            )
            active_tag_ids.update(
                parsed
                for ref in snapshot.selected_tags
                if (parsed := _safe_int(ref.tag_id)) is not None
            )
            selected_tag_names: list[str] = []
            seen_tag_names: set[str] = set()
            for ref in snapshot.selected_tags[:_MAX_SELECTED_TAG_NAME_LOOKUPS]:
                if ref.tag_id is not None:
                    continue
                name = unicodedata.normalize("NFKC", str(ref.name or "")).strip()
                if not name:
                    continue
                name = name[:_MAX_SELECTED_TAG_NAME_CHARS]
                name_key = name.casefold()
                if name_key in seen_tag_names:
                    continue
                seen_tag_names.add(name_key)
                selected_tag_names.append(name)
            if selected_tag_names:
                tag_name_query = Q()
                for name in selected_tag_names:
                    tag_name_query |= Q(name__iexact=name)
                active_tag_ids.update(
                    int(tag_id)
                    for tag_id in Tag.objects.filter(tag_name_query).values_list("id", flat=True)
                )
            active_tag_ids.update(
                parsed
                for value in suggested_tag_ids
                if (parsed := _safe_int(value)) is not None
            )

        excluded_ids = {int(value) for value in excluded_page_ids}
        if snapshot.page_id is not None:
            excluded_ids.add(int(snapshot.page_id))
        if excluded_ids:
            eligible_docs = eligible_docs.exclude(page_id__in=excluded_ids)
        recall_base_docs = base_docs.exclude(page_id__in=excluded_ids) if excluded_ids else base_docs

        branches: list[tuple[str, list[dict[str, Any]]]] = []
        if active_tag_ids:
            tag_rows = list(
                eligible_docs.filter(search_tags__tag_id__in=active_tag_ids)
                .annotate(
                    shared_tag_count=Count(
                        "search_tags__tag_id",
                        filter=Q(search_tags__tag_id__in=active_tag_ids),
                        distinct=True,
                    )
                )
                .order_by("-shared_tag_count", "-authored_on", "-page_id")
                .values(*_document_fields(), "shared_tag_count")[:RECALL_BRANCH_LIMIT]
            )
            branches.append(("tag", tag_rows))

        if parent_path is not None:
            parent_depth = len(parent_path) // Page.steplen
            column_rows = list(
                eligible_docs.filter(
                    root_path__startswith=parent_path,
                    depth=parent_depth + 1,
                )
                .order_by("-authored_on", "-page_id")
                .values(*_document_fields())[:RECALL_BRANCH_LIMIT]
            )
            branches.append(("column", column_rows))

        raw_terms = _published_doc_terms(current_doc) if mode == "public_live" else _snapshot_terms(snapshot)
        terms = [
            clean_term
            for raw in raw_terms
            if (clean_term := str(raw).replace("\x00", ""))
        ]
        if terms:
            text_pattern = _text_regex_pattern(terms)
            if text_pattern:
                # 使用 Django 原生 __iregex（PostgreSQL 生成 "U0"."normalized_text" ~* %s），
                # 零 RawSQL、自动绑定表别名并安全参数化。
                chunk_hit = PublishedSearchChunk.objects.filter(
                    document_id=OuterRef("pk"),
                    normalized_text__iregex=text_pattern,
                )
                # 先在单表 base_docs 上用 EXISTS 召回，避免 4 列 wagtailcore_page 关联
                # 让 PG18 低估行数而放弃日期索引提前终止和 trigram GIN；再用 eligible_docs 严格复核实时资格。
                text_doc_ids = list(
                    recall_base_docs.filter(Exists(chunk_hit))
                    .order_by("-authored_on", "-page_id")
                    .values_list("pk", flat=True)[:RECALL_BRANCH_LIMIT]
                )
                if text_doc_ids:
                    text_rows = list(
                        eligible_docs.filter(pk__in=text_doc_ids)
                        .order_by("-authored_on", "-page_id")
                        .values(*_document_fields())[:RECALL_BRANCH_LIMIT]
                    )
                    if (
                        len(text_doc_ids) == RECALL_BRANCH_LIMIT
                        and len(text_rows) < RECALL_BRANCH_LIMIT
                    ):
                        text_rows = list(
                            eligible_docs.filter(Exists(chunk_hit))
                            .order_by("-authored_on", "-page_id")
                            .values(*_document_fields())[:RECALL_BRANCH_LIMIT]
                        )
                else:
                    text_rows = []
                branches.append(("text", text_rows))

        site_rows = list(
            eligible_docs.order_by("-authored_on", "-page_id")
            .values(*_document_fields())[:RECALL_BRANCH_LIMIT]
        )
        branches.append(("site", site_rows))
        merged = _merge_rows(branches)
        if not merged:
            return RelatedCandidateResult(snapshot_fingerprint=fingerprint)

        if terms:
            # 单条有界聚合按“命中词数”计算 title/summary/body 分数，避免多 chunk 重复放大 body 分。
            title_expr = None
            summary_expr = None
            for term in terms:
                title_hit = Case(
                    When(title__icontains=term, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
                summary_hit = Case(
                    When(summary__icontains=term, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
                title_expr = title_hit if title_expr is None else title_expr + title_hit
                summary_expr = summary_hit if summary_expr is None else summary_expr + summary_hit

            merged_doc_ids = [int(item["id"]) for item in merged.values()]
            body_term_mask = _body_term_masks(
                merged_doc_ids,
                terms,
                site_id=int(site.pk),
            )
            hit_rows = list(
                PublishedSearchDocument.objects.filter(
                    id__in=merged_doc_ids,
                    index_generation=1,
                    is_live=True,
                    is_recycled=False,
                    site_id=site.pk,
                )
                .annotate(
                    title_term_hit=title_expr,
                    summary_term_hit=summary_expr,
                )
                .values(
                    "id",
                    "page_id",
                    "title_term_hit",
                    "summary_term_hit",
                )
            )
            for row in hit_rows:
                item = merged.get(int(row["page_id"]))
                if item is not None and int(item["id"]) == int(row["id"]):
                    item["title_term_hit"] = row["title_term_hit"]
                    item["summary_term_hit"] = row["summary_term_hit"]
                    item["body_term_hit"] = int(
                        body_term_mask.get(int(row["id"]), 0)
                    ).bit_count()

        scored_rows = _score_rows(merged, today=timezone.localdate())
        final_rows = scored_rows[:effective_limit]
        final_ids = [int(row["page_id"]) for row in final_rows]
        cache_object = request if request is not None else SimpleNamespace()
        pages_by_id = {
            page.pk: page
            for page in Page.objects.filter(
                id__in=final_ids,
                live=True,
                alias_of_id__isnull=True,
            )
        }

        candidates: list[RelatedCandidate] = []
        for row in final_rows:
            page = pages_by_id.get(int(row["page_id"]))
            if (
                page is None
                or page.path != row["root_path"]
                or page.depth != row["depth"]
                or page.live_revision_id != row["effective_revision_id"]
            ):
                continue
            url = get_safe_public_page_url(page, site, cache_object)
            if not url:
                continue
            candidates.append(
                RelatedCandidate(
                    page_id=int(row["page_id"]),
                    title=page.title or row["title"],
                    url=url,
                    type_key=row["type_key"],
                    authored_on=row.get("authored_on"),
                    score=row["score"],
                    source=row["source"],
                    reason_label=row["reason_label"],
                    summary=row.get("summary") or "",
                )
            )
        return RelatedCandidateResult(
            candidates=tuple(candidates),
            snapshot_fingerprint=fingerprint,
        )
    except DatabaseError:
        return RelatedCandidateResult(
            snapshot_fingerprint=fingerprint,
            degraded=True,
            warnings=("related_query_failed",),
        )
