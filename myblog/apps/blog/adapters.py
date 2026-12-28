"""
BlogPage 与 BlogIndexPage 的统一内容发现适配器 (TypeAdapter)。

实现 TypeAdapterContract 接口，从有效发布快照中提取统一数据载荷 PublishedPayload，
严格遵循面向契约架构，绝不让 discovery 反向依赖 blog 模型。
"""

import re
from datetime import date
from typing import Any
from discovery.contracts import (
    AnalyticsCapabilities,
    PublishedAuthorRef,
    PublishedPayload,
    PublicListingCapabilities,
    SuggestionCapabilities,
    TextSegment,
    TypeAdapterContract,
)
from people.attribution import extract_raw_author_refs_from_page


_INTERACTIVE_HTML_NOTICE = "公开 API 不提供交互内容。"


class BlogPageAdapter:
    type_key = "blog_page"
    model_label = "blog.BlogPage"
    schema_version = 1
    extractor_version = 1
    allowed_filters = ["year", "month", "tag_ids", "authored_on"]
    weight_profile = {
        "title": 1.0,
        "intro": 0.4,
        "body": 0.1,
    }
    capabilities = PublicListingCapabilities(
        public_type_slug="blog",
        feed_enabled=True,
        archive_enabled=True,
        supported_dimensions=("type", "tag", "author"),
    )
    suggestion_capabilities = SuggestionCapabilities(
        tag_suggestions_enabled=True,
        auto_related_enabled=True,
    )
    analytics_capabilities = AnalyticsCapabilities(
        kind="detail",
        metric_keys=("pv", "uv", "read_depth", "code_copy", "mermaid_view"),
        rating_enabled=True,
        rank_eligible=True,
        curation_eligible=True,
        body_markers=("article-start", "article-end"),
    )

    def extract(self, page: Any) -> PublishedPayload:
        # 方案 A【彻底脱水模式】：若 Page 处于脱水状态，在提取搜索文本前先从 MongoDB 水合
        if hasattr(page, "hydrate_from_mongo") and (not getattr(page, "body", None) or len(getattr(page, "body", [])) == 0):
            page.hydrate_from_mongo()

        title = getattr(page, "title", "")
        doc_uuid = str(getattr(page, "document_uuid", ""))
        authored_on = getattr(page, "authored_on", None)
        if not authored_on:
            authored_on = date.today()
        url_path = page.get_url() if hasattr(page, "get_url") else getattr(page, "url_path", "")

        # 提取 intro 文字
        intro_text = ""
        intro_val = getattr(page, "intro", None)
        if intro_val:
            intro_text = self._extract_stream_text(intro_val)

        # 提取 body 文字
        body_text = ""
        body_val = getattr(page, "body", None)
        if body_val:
            body_text = self._extract_stream_text(body_val)

        # 提取 tags
        tag_ids = []
        tags_data = []
        if hasattr(page, "tags"):
            for t in page.tags.all():
                tag_ids.append(t.id)
                tags_data.append({"id": t.id, "name": t.name, "slug": t.slug})

        # 仅提取原始作者引用，由 discovery/projection.py 统一调用 people.attribution 解析与落库
        raw_author_refs = extract_raw_author_refs_from_page(page)
        author_refs = [
            PublishedAuthorRef(
                person_id=r["person_id"],
                role=str(r.get("role") or ""),
                sort_order=int(r["sort_order"]) if r.get("sort_order") is not None else idx,
            )
            for idx, r in enumerate(raw_author_refs)
        ]

        extra_data = {
            "authors": [],
            "last_published_at": page.last_published_at.isoformat() if getattr(page, "last_published_at", None) else None,
            "topic_slug": "",
            "topic_name": "",
        }
        featured_img = getattr(page, "featured_image", None)
        if featured_img is not None and getattr(featured_img, "public_id", None):
            extra_data["cover_public_id"] = str(featured_img.public_id)

        # 生成摘要
        summary = intro_text[:200] if intro_text else body_text[:200]

        segments = [
            TextSegment(field_name="title", text=title),
        ]
        if intro_text:
            segments.append(TextSegment(field_name="intro", text=intro_text))
        if body_text:
            segments.append(TextSegment(field_name="body", text=body_text))

        return PublishedPayload(
            page_id=page.id,
            document_uuid=doc_uuid,
            type_key=self.type_key,
            title=title,
            url_path=url_path,
            authored_on=authored_on,
            summary=summary,
            text_segments=segments,
            tag_ids=tag_ids,
            tags_data=tags_data,
            author_refs=author_refs,
            extra_data=extra_data,
        )

    def _extract_stream_text(self, stream_value: Any) -> str:
        parts = []
        try:
            for child in stream_value:
                block = getattr(child, "block", None)
                if block and hasattr(block, "extract_text"):
                    try:
                        ext = block.extract_text(child.value)
                    except Exception:
                        continue  # A broken block must not expose the raw stream or suppress later descriptions.
                    if ext and ext.plain_text:
                        parts.append(ext.plain_text)
                else:
                    v_str = str(getattr(child, "value", ""))
                    clean = re.sub(r"<[^>]+>", " ", v_str)
                    clean = re.sub(r"\s+", " ", clean).strip()
                    if clean:
                        parts.append(clean)
        except Exception:
            # Stringifying a lazy stream can render an interactive block (including its srcdoc).
            pass
        return " \n".join(parts)

    def get_api_list_queryset(self, model_cls: Any, request: Any):
        qs = model_cls.objects.filter(live=True, is_recycled=False).order_by("-authored_on", "-first_published_at")
        tag_slug = request.GET.get("tag", "").strip()
        if tag_slug:
            qs = qs.filter(tags__slug=tag_slug)
        return qs.select_related("featured_image").prefetch_related("tags", "authors__person")

    def serialize_api_list_item(self, page: Any) -> dict[str, Any]:
        authors = [{"id": a.person.id, "name": a.person.name, "role": a.role} for a in page.authors.all() if a.person]
        tags = [{"id": t.id, "name": t.name, "slug": t.slug} for t in page.tags.all()]
        return {
            "id": page.id,
            "title": page.title,
            "slug": page.slug,
            "url": page.url,
            "authored_on": page.authored_on.strftime("%Y-%m-%d") if page.authored_on else None,
            "cover_url": page.featured_image.gateway_url if page.featured_image else None,
            "authors": authors,
            "tags": tags,
        }

    def serialize_api_detail(self, page: Any, request: Any = None) -> dict[str, Any]:
        from django.utils.html import format_html
        from django.utils.safestring import mark_safe
        from content_blocks.blocks.rich_text import sanitize_block_value_for_public

        block_context = {"request": request, "page": page, "is_preview": False}
        blocks_data = []
        rendered_html_parts = []
        for b in page.body:
            if b.block_type == "interactive_html":
                # API consumers must not receive executable frames or staff-visible source.
                blocks_data.append({"type": b.block_type, "value": {"message": _INTERACTIVE_HTML_NOTICE}})
                rendered_html_parts.append(format_html("<p>{}</p>", _INTERACTIVE_HTML_NOTICE))
                continue
            val = b.block.get_prep_value(b.value) if hasattr(b.block, "get_prep_value") else b.value
            val = sanitize_block_value_for_public(val, context=block_context)
            blocks_data.append({"type": b.block_type, "value": val})
            if hasattr(b.block, "render_clean"):
                chunk = b.block.render_clean(b.value, context=block_context).html
            else:
                chunk = b.render(context=block_context)
            if chunk:
                rendered_html_parts.append(chunk)

        intro_html_parts = []
        if page.intro:
            for ib in page.intro:
                if ib.block_type == "interactive_html":
                    ichunk = format_html("<p>{}</p>", _INTERACTIVE_HTML_NOTICE)
                elif hasattr(ib.block, "render_clean"):
                    ichunk = ib.block.render_clean(ib.value, context=block_context).html
                else:
                    ichunk = ib.render(context=block_context)
                if ichunk:
                    intro_html_parts.append(ichunk)

        authors_data = []
        from people.models import extract_person_bio_text

        for a in page.authors.select_related("person").all():
            if a.person:
                authors_data.append({
                    "id": a.person.id,
                    "name": a.person.name,
                    "role": a.role or "作者",
                    "bio": extract_person_bio_text(a.person.bio),
                    "avatar_url": a.person.avatar.gateway_url if getattr(a.person, "avatar", None) else None,
                })

        tags_data = [{"id": t.id, "name": t.name, "slug": t.slug} for t in page.tags.all()]
        cover_data = None
        if page.featured_image:
            cover_data = {
                "id": page.featured_image.id,
                "title": page.featured_image.title,
                "public_id": str(page.featured_image.public_id),
                "url": page.featured_image.gateway_url,
                "width": page.featured_image.width,
                "height": page.featured_image.height,
            }

        page_url = (page.get_url(request=request) if hasattr(page, "get_url") else page.url) or page.url
        return {
            "id": page.id,
            "title": page.title,
            "slug": page.slug,
            "url": page_url,
            "authored_on": page.authored_on.strftime("%Y-%m-%d") if page.authored_on else None,
            "intro": "\n".join(intro_html_parts),
            "featured_image": cover_data,
            "authors": authors_data,
            "tags": tags_data,
            "blocks": blocks_data,
            "safe_html": mark_safe("\n".join(rendered_html_parts)),
        }


class BlogIndexPageAdapter:
    type_key = "blog_index"
    model_label = "blog.BlogIndexPage"
    schema_version = 1
    extractor_version = 1
    allowed_filters = ["year", "month", "authored_on"]
    weight_profile = {
        "title": 1.0,
        "intro": 0.4,
    }
    capabilities = PublicListingCapabilities(
        public_type_slug="blog_index",
        feed_enabled=False,
        archive_enabled=False,
        supported_dimensions=(),
    )
    analytics_capabilities = AnalyticsCapabilities(
        kind="entry",
        entry_kind="blog_index",
        metric_keys=("pv", "uv", "card_exposure", "entry_click"),
    )

    def extract(self, page: Any) -> PublishedPayload:
        from content_blocks.blocks.rich_text import extract_richtext_field_text

        title = getattr(page, "title", "")
        doc_uuid = str(getattr(page, "document_uuid", ""))
        authored_on = getattr(page, "authored_on", None)
        if not authored_on:
            authored_on = date.today()
        url_path = page.get_url() if hasattr(page, "get_url") else getattr(page, "url_path", "")
        intro_text = extract_richtext_field_text(getattr(page, "intro", ""))
        extra_data: dict[str, Any] = {"intro": intro_text}
        featured_img = getattr(page, "featured_image", None)
        if featured_img is not None and getattr(featured_img, "public_id", None):
            extra_data["cover_public_id"] = str(featured_img.public_id)

        segments = [
            TextSegment(field_name="title", text=title),
        ]
        if intro_text:
            segments.append(TextSegment(field_name="intro", text=intro_text))

        return PublishedPayload(
            page_id=page.id,
            document_uuid=doc_uuid,
            type_key=self.type_key,
            title=title,
            url_path=url_path,
            authored_on=authored_on,
            summary=intro_text[:200],
            text_segments=segments,
            tag_ids=[],
            tags_data=[],
            extra_data=extra_data,
        )
