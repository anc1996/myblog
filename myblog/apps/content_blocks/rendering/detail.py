"""
全站详情页公共展示与单次服务端大纲目录 (TOC) 提取器。

职责：
1. 单次渲染 StreamField 每个积木并包裹受控根容器 `[data-cb-block]`；
2. 同一遍解析安全 HTML 中的 h1~h4 标题与 Guide/Step 卡片，跳过代码块、工具栏和提示卡片中的无关标题；
3. 为每个目录项生成并注入唯一确定性锚点（保留 `#step-<编号>` 兼容），确保无 JS 也能精准跳转；
4. 统一整理面包屑、作者列表与 TagIndexPage 详情页标签路由（缺失时安全降级为纯文本徽章）。
"""

from __future__ import annotations

import html
import hashlib
import json
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote

from django.core.cache import cache
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe

from content_blocks.rendering.images import is_loaded_image, load_image_dimensions
from discovery.suggestion_contracts import PUBLIC_RELATED_LIMIT

_HEADING_TAGS = {"h1", "h2", "h3", "h4"}
_RAW_SKIP_TAGS = {"pre", "code", "script", "style", "svg"}
_SKIP_CLASSES = {
    "cb-mermaid-header",
    "cb-mermaid-source-wrapper",
    "cb-mermaid-status",
    "cb-cell-code",
    "code-header",
    "code-body",
    "step-code-container",
    "step-header",
    "tutorial-tip-card",
    "block-tip",
    "tutorial-faq-card",
    "block-faq",
    "tutorial-lead-card",
    "block-lead",
    "tutorial-reference-card",
    "block-reference",
    "featured-posts-widget",
    "portfolio-repo-card",
    "portfolio-gallery-widget",
}
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}

# 正文阅读字数统计（word-count-v1），与前端 detail-word-count.js 严格保持同一口径。
WORD_COUNT_VERSION = "word-count-v1"
_WORD_UNIT_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]|[A-Za-z0-9_]+")
_WC_EXCLUDED_TAGS = {
    "pre", "script", "style", "svg", "noscript",
    "template", "button", "select", "option", "textarea",
}
_WC_EXCLUDED_CLASSES = {
    "cb-mermaid-header",
    "cb-mermaid-source-wrapper",
    "cb-mermaid-status",
    "cb-mermaid-viewport",
    "cb-table-toolbar",
    "cb-table-source-pane",
    "cb-table-copy-btn",
    "cb-table-split-btn",
    "code-header",
    "code-body",
    "step-code-container",
    "cb-cell-code",
    "katex-mathml",
}
_WC_MATH_CLASSES = {
    "cb-math",
    "cb-math-inline",
    "cb-math-display",
    "cb-math-block",
}
_WC_BLOCK_BOUNDARY_TAGS = {
    "address", "article", "aside", "blockquote", "br", "caption",
    "dd", "details", "dialog", "div", "dl", "dt", "figcaption",
    "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "hr", "li", "main", "nav", "ol", "p", "pre",
    "section", "summary", "table", "tbody", "td", "tfoot", "th",
    "thead", "tr", "ul",
}


def count_reading_units(text: str) -> int:
    """按 word-count-v1 口径统计文本阅读单位：单汉字=1，连续英文/数字/下划线词=1，标点空白=0。"""
    if not text:
        return 0
    return len(_WORD_UNIT_RE.findall(text))


def _make_body_stats(total_units: int, *, ready: bool = True) -> dict[str, Any]:
    safe_units = max(0, int(total_units)) if ready else 0
    return {
        "ready": bool(ready),
        "total_units": safe_units,
        "total_display": f"{safe_units:,}",
        "version": WORD_COUNT_VERSION,
    }


def _is_valid_cached_body_stats(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and value.get("version") == WORD_COUNT_VERSION
        and isinstance(value.get("ready"), bool)
        and isinstance(value.get("total_units"), int)
        and not isinstance(value.get("total_units"), bool)
        and value.get("total_units", -1) >= 0
        and isinstance(value.get("total_display"), str)
    )


def _parse_attrs_dict(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in attrs:
        lk = k.lower()
        if lk not in out:
            out[lk] = "" if v is None else v
    return out


def _format_start_tag(tag: str, attrs: list[tuple[str, str | None]], *, self_closing: bool = False) -> str:
    chunks: list[str] = []
    for k, v in attrs:
        if v is None:
            chunks.append(f" {k}")
        else:
            chunks.append(f' {k}="{html.escape(v, quote=True)}"')
    suffix = " />" if (self_closing and tag.lower() not in _VOID_TAGS) else ">"
    return f"<{tag}{''.join(chunks)}{suffix}"


def _unique_anchor(candidate: str, used_ids: set[str]) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]", "-", candidate).strip("-") or "section"
    if clean not in used_ids:
        used_ids.add(clean)
        return clean
    seq = 2
    while f"{clean}-{seq}" in used_ids:
        seq += 1
    final = f"{clean}-{seq}"
    used_ids.add(final)
    return final


class _SinglePassTocHTMLRewriter(HTMLParser):
    """单遍扫描单个积木渲染后的 HTML，收集目录项并注入唯一锚点 ID。"""

    def __init__(
        self,
        *,
        safe_block_id: str,
        used_ids: set[str],
        is_step_block: bool = False,
        step_anchor: str = "",
    ) -> None:
        super().__init__(convert_charrefs=False)
        self.safe_block_id = safe_block_id
        self.used_ids = used_ids
        self.is_step_block = is_step_block
        self.step_anchor = step_anchor
        self._step_root_handled = False

        self.parts: list[str] = []
        self.toc_items: list[dict[str, Any]] = []
        self._heading_seq = 0

        # 元素栈跟踪跳过区域: tuple[tag, skip_flag]
        self._stack: list[tuple[str, bool]] = []
        self._skip_depth = 0

        # 独立于 TOC 跳过栈的正文阅读字数状态（保留行内 <code> 与提示/折叠正文）
        self._wc_stack: list[tuple[str, bool, bool]] = []  # tuple[tag, is_skip, is_math]
        self._wc_skip_depth = 0
        self._wc_math_depth = 0
        self._wc_text_parts: list[str] = []
        self._wc_math_count = 0

        # 当前正在采集的标题状态
        self._active_heading: dict[str, Any] | None = None

    def _flush_heading(self) -> None:
        if not self._active_heading:
            return
        item = self._active_heading
        self._active_heading = None
        raw_text = html.unescape("".join(item["text_parts"]))
        clean_text = re.sub(r"\s+", " ", raw_text).strip()
        attrs: list[tuple[str, str | None]] = item["attrs"]

        if clean_text:
            existing_id = ""
            for k, v in attrs:
                if k.lower() == "id" and v:
                    existing_id = v.strip()
                    break
            if existing_id and existing_id not in self.used_ids:
                anchor_id = existing_id
                self.used_ids.add(anchor_id)
            else:
                self._heading_seq += 1
                anchor_id = _unique_anchor(f"toc-{self.safe_block_id}-{self._heading_seq}", self.used_ids)

            new_attrs: list[tuple[str, str | None]] = []
            replaced = False
            for k, v in attrs:
                if k.lower() == "id":
                    if not replaced:
                        new_attrs.append(("id", anchor_id))
                        replaced = True
                else:
                    new_attrs.append((k, v))
            if not replaced:
                new_attrs.insert(0, ("id", anchor_id))
            attrs = new_attrs

            self.toc_items.append({
                "id": anchor_id,
                "text": clean_text,
                "level": item["level"],
                "is_step": False,
            })

        self.parts.append(_format_start_tag(item["tag"], attrs))
        self.parts.extend(item["inner_parts"])
        self.parts.append(f"</{item['tag']}>")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        ltag = tag.lower()
        attr_map = _parse_attrs_dict(attrs)
        classes = set(attr_map.get("class", "").split())

        # Step 卡片外层 div 同步唯一锚点 ID（保留 #step-<编号> 兼容性）
        if self.is_step_block and not self._step_root_handled and ltag == "div" and "block-step" in classes:
            self._step_root_handled = True
            new_attrs: list[tuple[str, str | None]] = []
            replaced = False
            for k, v in attrs:
                if k.lower() == "id":
                    if not replaced:
                        new_attrs.append(("id", self.step_anchor))
                        replaced = True
                else:
                    new_attrs.append((k, v))
            if not replaced:
                new_attrs.insert(0, ("id", self.step_anchor))
            attrs = new_attrs

        is_skip_node = (ltag in _RAW_SKIP_TAGS) or bool(classes & _SKIP_CLASSES)
        if ltag not in _VOID_TAGS:
            self._stack.append((ltag, is_skip_node))
            if is_skip_node:
                self._skip_depth += 1

        aria_hidden = str(attr_map.get("aria-hidden", "")).strip().lower() == "true"
        wc_is_skip = aria_hidden or (ltag in _WC_EXCLUDED_TAGS) or bool(classes & _WC_EXCLUDED_CLASSES)
        wc_is_math = bool(classes & _WC_MATH_CLASSES)
        if ltag in _WC_BLOCK_BOUNDARY_TAGS and self._wc_skip_depth == 0 and self._wc_math_depth == 0:
            self._wc_text_parts.append(" ")
        # 最外层公式容器计 1 个阅读单位并跳过内部 LaTeX 源码，避免嵌套重复计数。
        if wc_is_math and self._wc_skip_depth == 0 and self._wc_math_depth == 0 and not wc_is_skip:
            self._wc_math_count += 1
        if ltag not in _VOID_TAGS:
            self._wc_stack.append((ltag, wc_is_skip, wc_is_math))
            if wc_is_skip:
                self._wc_skip_depth += 1
            if wc_is_math:
                self._wc_math_depth += 1

        if self._active_heading is not None:
            self._active_heading["inner_parts"].append(_format_start_tag(tag, attrs))
            return

        if ltag in _HEADING_TAGS and self._skip_depth == 0:
            self._active_heading = {
                "tag": tag,
                "level": int(ltag[1]),
                "attrs": list(attrs),
                "inner_parts": [],
                "text_parts": [],
            }
            return

        self.parts.append(_format_start_tag(tag, attrs))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        ltag = tag.lower()
        attr_map = _parse_attrs_dict(attrs)
        classes = set(attr_map.get("class", "").split())
        aria_hidden = str(attr_map.get("aria-hidden", "")).strip().lower() == "true"
        wc_is_skip = aria_hidden or (ltag in _WC_EXCLUDED_TAGS) or bool(classes & _WC_EXCLUDED_CLASSES)
        if ltag in _WC_BLOCK_BOUNDARY_TAGS and self._wc_skip_depth == 0 and self._wc_math_depth == 0:
            self._wc_text_parts.append(" ")
        elif (classes & _WC_MATH_CLASSES) and self._wc_skip_depth == 0 and self._wc_math_depth == 0 and not wc_is_skip:
            self._wc_math_count += 1
        tag_str = _format_start_tag(tag, attrs, self_closing=True)
        if self._active_heading is not None:
            self._active_heading["inner_parts"].append(tag_str)
        else:
            self.parts.append(tag_str)

    def _pop_wc_stack(self, ltag: str) -> None:
        if ltag in _WC_BLOCK_BOUNDARY_TAGS and self._wc_skip_depth == 0 and self._wc_math_depth == 0:
            self._wc_text_parts.append(" ")
        for idx in range(len(self._wc_stack) - 1, -1, -1):
            st_tag, st_skip, st_math = self._wc_stack[idx]
            if st_tag == ltag:
                self._wc_stack.pop(idx)
                if st_skip and self._wc_skip_depth > 0:
                    self._wc_skip_depth -= 1
                if st_math and self._wc_math_depth > 0:
                    self._wc_math_depth -= 1
                break

    def handle_endtag(self, tag: str) -> None:
        ltag = tag.lower()
        if self._active_heading is not None:
            if ltag == self._active_heading["tag"].lower():
                self._flush_heading()
            else:
                self._active_heading["inner_parts"].append(f"</{tag}>")
            # 仍需弹出对应栈元素
            for idx in range(len(self._stack) - 1, -1, -1):
                st_tag, st_skip = self._stack[idx]
                if st_tag == ltag:
                    self._stack.pop(idx)
                    if st_skip and self._skip_depth > 0:
                        self._skip_depth -= 1
                    break
            self._pop_wc_stack(ltag)
            return

        for idx in range(len(self._stack) - 1, -1, -1):
            st_tag, st_skip = self._stack[idx]
            if st_tag == ltag:
                self._stack.pop(idx)
                if st_skip and self._skip_depth > 0:
                    self._skip_depth -= 1
                break
        self._pop_wc_stack(ltag)

        self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._wc_skip_depth == 0 and self._wc_math_depth == 0:
            self._wc_text_parts.append(data)
        if self._active_heading is not None:
            self._active_heading["inner_parts"].append(data)
            self._active_heading["text_parts"].append(data)
        else:
            self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        ref = f"&{name};"
        if self._wc_skip_depth == 0 and self._wc_math_depth == 0:
            self._wc_text_parts.append(html.unescape(ref))
        if self._active_heading is not None:
            self._active_heading["inner_parts"].append(ref)
            self._active_heading["text_parts"].append(ref)
        else:
            self.parts.append(ref)

    def handle_charref(self, name: str) -> None:
        ref = f"&#{name};"
        if self._wc_skip_depth == 0 and self._wc_math_depth == 0:
            self._wc_text_parts.append(html.unescape(ref))
        if self._active_heading is not None:
            self._active_heading["inner_parts"].append(ref)
            self._active_heading["text_parts"].append(ref)
        else:
            self.parts.append(ref)

    def handle_comment(self, data: str) -> None:
        if self._active_heading is None:
            self.parts.append(f"<!--{data}-->")

    def handle_decl(self, decl: str) -> None:
        if self._active_heading is None:
            self.parts.append(f"<!{decl}>")

    def render(self) -> str:
        if self._active_heading is not None:
            self._flush_heading()
        return "".join(self.parts)

    @property
    def word_count(self) -> int:
        text = "".join(self._wc_text_parts)
        return count_reading_units(text) + self._wc_math_count


def _resolve_tag_index_page(request: Any = None, page: Any = None):
    """仅在当前站点下查找已发布、未回收且无访问限制的 TagIndexPage，严禁跨站回退。"""
    from discovery.navigation import resolve_tag_index_page
    return resolve_tag_index_page(request=request, page=page)


def resolve_tag_links(page: Any, request: Any = None) -> list[dict[str, Any]]:
    """将页面标签统一解析为 TagIndexPage 详情路由；未部署 TagIndexPage 时返回 url=None（纯文本标签）。"""
    from discovery.navigation import build_tag_detail_url

    tags = list(page.tags.all()) if hasattr(page, "tags") else []
    if not tags:
        return []

    tag_index = _resolve_tag_index_page(request, page=page)
    base_url = ""
    if tag_index is not None:
        try:
            base_url = tag_index.get_url(request) or tag_index.url or ""
        except Exception:
            base_url = tag_index.url or ""

    links: list[dict[str, Any]] = []
    for tag in tags:
        resolved_url = build_tag_detail_url(tag_index, tag.slug, base_url=base_url, request=request)
        links.append({
            "tag": tag,
            "id": tag.id,
            "name": tag.name,
            "slug": tag.slug,
            "url": resolved_url,
        })
    return links


def _resolve_author_badges(page: Any, request: Any, *, is_preview: bool) -> list[dict[str, Any]]:
    """
    生成文章详情页统一署名徽章 DTO（支持跳转至 /authors/<slug>/ 与未署名兜底「佚名」）：
    - 公开浏览优先读取与当前 live_revision_id 严格匹配的 PublishedSearchAuthor + 最新 Person 资料；
    - 副本暂缺时从当前 page.authors / 历史核准计算，不在 GET 中写库或水合正文；
    - 后台预览读取预览对象草稿作者，仅在对方已具备有效公开专栏目标时附链接。
    """
    if not hasattr(page, "authors"):
        return []

    from django.urls import NoReverseMatch, reverse
    from django.conf import settings
    from django.utils import timezone
    from wagtail.models import Site
    from media_library.models import VisibilityChoices
    from people.attribution import (
        extract_raw_author_refs_from_page,
        extract_raw_author_refs_from_revision_content,
        resolve_author_attributions,
    )
    from people.author_identity import normalize_author_role
    from people.models import Person

    author_discovery_enabled = getattr(settings, "AUTHOR_DISCOVERY_ENABLED", True)

    def _author_url(slug: str) -> str:
        if not author_discovery_enabled:
            return ""
        try:
            return reverse("people:author_detail", kwargs={"slug": slug})
        except NoReverseMatch:
            return f"/authors/{slug}/"

    def _avatar_url_for_person(p: Person | None) -> str:
        if p is None or not getattr(p, "avatar_id", None):
            return ""
        av = getattr(p, "avatar", None)
        if av is None or getattr(av, "visibility", None) != VisibilityChoices.PUBLIC:
            return ""
        return f"/media-gateway/image/{av.public_id}/"

    live_rev_id = getattr(page, "live_revision_id", None)
    page_id = getattr(page, "id", None)

    if not is_preview and getattr(page, "live", False) and page_id and live_rev_id:
        from discovery.models import PublishedSearchAuthor, PublishedSearchDocument

        doc = (
            PublishedSearchDocument.objects.filter(
                page_id=page_id,
                effective_revision_id=live_rev_id,
                index_generation=1,
                is_live=True,
                is_recycled=False,
            )
            .only("id")
            .first()
        )
        if doc is not None:
            rows = list(
                PublishedSearchAuthor.objects.filter(document=doc)
                .order_by("sort_order", "id")
                .values("person_id", "author_name", "author_slug", "role")
            )
            if rows:
                persons_map = {
                    p.pk: p
                    for p in Person.objects.select_related("avatar").filter(
                        pk__in=[r["person_id"] for r in rows]
                    )
                }
                badges: list[dict[str, Any]] = []
                for r in rows:
                    p = persons_map.get(r["person_id"])
                    slug = p.slug if p else r["author_slug"]
                    name = p.name if p else r["author_name"]
                    is_anon = bool(p.is_system_anonymous) if p else (slug == "anonymous")
                    _, role_label = normalize_author_role(r["role"])
                    badges.append({
                        "name": name,
                        "slug": slug,
                        "url": _author_url(slug),
                        "avatar_url": _avatar_url_for_person(p),
                        "role": r["role"],
                        "role_label": role_label,
                        "is_anonymous": is_anon,
                    })
                return badges

    if not is_preview and live_rev_id:
        live_rev = getattr(page, "live_revision", None)
        if live_rev is None or getattr(live_rev, "id", None) != live_rev_id:
            from wagtail.models import Revision
            live_rev = Revision.objects.filter(id=live_rev_id).first()
        raw_refs = extract_raw_author_refs_from_revision_content(
            getattr(live_rev, "content", None) if live_rev is not None else None
        )
    else:
        raw_refs = extract_raw_author_refs_from_page(page)
    try:
        resolved = resolve_author_attributions(
            raw_refs,
            revision_id=None if is_preview else live_rev_id,
            allow_anonymous=True,
        )
    except RuntimeError:
        resolved = []

    if not resolved:
        return []

    persons_map = {
        p.pk: p
        for p in Person.objects.select_related("avatar").filter(
            pk__in=[a.person_id for a in resolved]
        )
    }

    active_preview_pids: set[int] = set()
    if is_preview:
        from discovery.eligibility import apply_public_eligibility_filter
        from discovery.models import PublishedSearchAuthor, PublishedSearchDocument
        from discovery.registry import get_author_enabled_type_keys

        site = Site.find_for_request(request) if request is not None else None
        eligible = PublishedSearchDocument.objects.filter(
            is_live=True,
            is_recycled=False,
            type_key__in=get_author_enabled_type_keys(),
            authored_on__lte=timezone.localdate(),
        )
        if site is not None:
            eligible = eligible.filter(site_id=site.id)
        eligible = apply_public_eligibility_filter(eligible)
        active_preview_pids = set(
            PublishedSearchAuthor.objects.filter(
                person_id__in=[a.person_id for a in resolved],
                document__in=eligible,
            ).values_list("person_id", flat=True)
        )

    badges = []
    for a in resolved:
        p = persons_map.get(a.person_id)
        url = _author_url(a.slug) if (not is_preview or a.person_id in active_preview_pids) else ""
        badges.append({
            "name": p.name if p else a.name,
            "slug": a.slug,
            "url": url,
            "avatar_url": _avatar_url_for_person(p),
            "role": a.role,
            "role_label": a.role_label,
            "is_anonymous": a.is_anonymous,
        })
    return badges


def _build_toc_tree(flat_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    根据平铺标题列表构建真实多级嵌套树（支持最多 4 级：如 h2→h3→h4，兼容旧文含 h1）。
    规则：以最近一个级别更高的标题作父节点，跳级不补空层。
    """
    if not flat_items:
        return []

    min_level = min(item["level"] for item in flat_items)
    roots: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = []

    for item in flat_items:
        node = {
            "id": item["id"],
            "text": item["text"],
            "heading_level": item["level"],
            "depth": max(0, min(3, item["level"] - min_level)),
            "is_step": bool(item.get("is_step")),
            "children": [],
        }
        while stack and stack[-1]["heading_level"] >= node["heading_level"]:
            stack.pop()
        if stack:
            stack[-1]["children"].append(node)
        else:
            roots.append(node)
        stack.append(node)

    return roots


def _build_column_reading(nav_data: dict[str, Any]) -> dict[str, Any] | None:
    """只重组已查出的同父目标，不查询数据库，也不改变完整系列。"""
    series = nav_data["series"]
    next_page = nav_data["next_page"]
    prev_page = nav_data["prev_page"]
    items = []
    title = "同栏阅读"
    parent_url = parent_label = ""

    if series is not None:
        title = "同栏连读" if series["parent_is_index"] else "系列阅读"
        parent_url = series["parent_url"]
        parent_label = series["parent_link_label"]
        excluded_ids = {series["current_page_id"]}
        # 排除已在上方「上一篇 / 下一篇」入口展示的相邻篇，避免同卡重复。
        if prev_page:
            excluded_ids.add(prev_page["page_id"])
        if next_page:
            excluded_ids.add(next_page["page_id"])
        current_position = series["current_position"]
        for item in sorted(series["items"], key=lambda item: abs(item["position"] - current_position)):
            if item["page_id"] not in excluded_ids:
                items.append(item)
                excluded_ids.add(item["page_id"])
                if len(items) == 3:
                    break
    else:
        items = [item for item in nav_data["recommendations"] if item["source"] == "column"][:3]

    if prev_page is None and next_page is None and not items:
        return None
    return {
        "title": title,
        "prev_page": prev_page,
        "next_page": next_page,
        "items": items,
        "parent_url": parent_url,
        "parent_label": parent_label,
    }


_ASSET_CAPABILITY_KEYS = (
    "has_markdown",
    "has_code",
    "has_code_runner",
    "has_math",
    "has_mermaid",
    "has_table",
    "has_images",
    "has_media",
    "has_embed",
    "has_interactive_html",
    "has_blockquote_collapse",
    "has_stage_viewer",
)


def _flatten_block_text(value: Any) -> str:
    """只提取块数据中的文本用于能力扫描，不调用渲染器，也不执行外部 IO。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(_flatten_block_text(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return "\n".join(_flatten_block_text(item) for item in value)
    return str(value)


def _compute_asset_capabilities(stream_val: list[Any]) -> dict[str, bool]:
    """扫描块类型与 Markdown 内容，不能只依赖顶层 block 名。"""
    result = {key: False for key in _ASSET_CAPABILITY_KEYS}
    markdown_text_parts: list[str] = []
    for bound_block in stream_val:
        block_type = str(getattr(bound_block, "block_type", "") or "").strip().lower()
        value = getattr(bound_block, "value", None)
        text = _flatten_block_text(value)
        if block_type == "markdown":
            result["has_markdown"] = True
            markdown_text_parts.append(text)
        elif block_type == "code":
            result["has_code"] = True
            if isinstance(value, dict) and str(value.get("mode") or "").lower() == "runner":
                result["has_code_runner"] = True
        elif block_type == "mermaid":
            result["has_mermaid"] = True
        elif block_type == "table":
            result["has_table"] = True
        elif block_type in {"image", "images", "gallery"}:
            result["has_images"] = True
        elif block_type == "media_text":
            result["has_media"] = True
            result["has_images"] = True
        elif block_type == "step":
            if isinstance(value, dict):
                if value.get("code_snippet"):
                    result["has_code"] = True
                if value.get("image"):
                    result["has_images"] = True
        elif block_type in {"audio", "video", "document", "media", "attachment_list"}:
            result["has_media"] = True
        elif block_type in {"embed", "oembed"}:
            result["has_embed"] = True
        elif block_type == "interactive_html":
            result["has_interactive_html"] = True
        if "stage_viewer" in block_type or "stage-viewer" in block_type:
            result["has_stage_viewer"] = True
        if block_type in {"rich_text", "blockquote", "quote"} and "<blockquote" in text.lower():
            result["has_blockquote_collapse"] = True
        if block_type != "markdown" and text:
            markdown_text_parts.append(text)

    markdown_text = "\n".join(markdown_text_parts)
    if (
        re.search(r"(?m)^\s*(?:```|~~~)(?!\s*mermaid(?:\s|$))", markdown_text, re.IGNORECASE)
        or re.search(r"<(?:pre|code)\b", markdown_text, re.IGNORECASE)
    ):
        result["has_code"] = True
    if re.search(r"(?:```|~~~)[ \t]*(?:mermaid)(?:\s|$)", markdown_text, re.IGNORECASE):
        result["has_mermaid"] = True
    if re.search(r"(?<!\\)(?:\$\$?[^$\n]+\$\$?|\\\(|\\\[)", markdown_text):
        result["has_math"] = True
    if re.search(r"(?m)^\s*\|.+\|\s*$", markdown_text):
        result["has_table"] = True
    if (
        re.search(r"!\[[^\]]*\]\([^)]+\)", markdown_text)
        or re.search(r"!\[[^\]]*\]\[[^\]]*\]", markdown_text)
        or re.search(r"<img\b", markdown_text, re.IGNORECASE)
        or re.search(r"""embedtype\s*=\s*["']image["']""", markdown_text, re.IGNORECASE)
        or "asset://image/" in markdown_text.lower()
    ):
        result["has_images"] = True
    if re.search(r"(?m)^\s*>\s+", markdown_text) or "<blockquote" in markdown_text.lower():
        result["has_blockquote_collapse"] = True
    if re.search(r"<(?:iframe|embed|object)\b", markdown_text, re.IGNORECASE):
        result["has_embed"] = True
    return result


def _detail_render_cache_key(
    page: Any,
    request: Any,
    site: Any,
    *,
    asset_capabilities: dict[str, bool],
    body_field: str = "body",
) -> str | None:
    """仅为匿名、公开且不含私有/动态资源的正文生成共享缓存键。"""
    if (
        not getattr(page, "live", False)
        or getattr(page, "alias_of_id", None) is not None
        or request is None
        or bool(getattr(getattr(request, "user", None), "is_authenticated", False))
        or asset_capabilities.get("has_images")
        or asset_capabilities.get("has_media")
        or asset_capabilities.get("has_embed")
        or asset_capabilities.get("has_interactive_html")
    ):
        return None
    try:
        from content_lifecycle.public_access import get_public_access_cache_token

        public_token = get_public_access_cache_token(request=request)
        if public_token is None:
            return None

        revision = getattr(page, "live_revision", None)
        content = getattr(revision, "content", {}) if revision is not None else {}
        if isinstance(content, str):
            content = json.loads(content)
        mongo_versions = sorted(
            str(item.get("version_id"))
            for item in (content.get("_external_field_pointers", []) if isinstance(content, dict) else [])
            if isinstance(item, dict) and item.get("version_id")
        )
        theme = str(request.GET.get("theme") or request.COOKIES.get("theme") or "")
        mode = str(request.GET.get("mode") or request.COOKIES.get("mode") or "")
        raw = "|".join(
            (
                page.__class__.__module__ + "." + page.__class__.__name__,
                str(page.id),
                str(getattr(page, "live_revision_id", "") or ""),
                str(body_field),
                ",".join(mongo_versions),
                str(getattr(site, "id", "") or ""),
                public_token,
                "detail-render-v5",
                theme,
                mode,
            )
        )
        return "myblog:detail-render:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()
    except Exception:
        return None


def build_detail_presentation(page: Any, request: Any = None, *, body_field: str = "body") -> dict[str, Any]:
    """
    单次遍历并渲染页面主体 StreamField，输出：
    - rendered_body_html: 带 [data-cb-block] 包裹与确定性锚点 ID 的安全 HTML
    - toc_items: 供桌面左侧折叠目录与手机/iPad <dialog> 抽屉复用的分级大纲
    - toc_tree: 嵌套树形目录节点列表（支持二级/三级/四级标题逐级折叠与定位）
    - has_toc: 是否存在至少 1 个有效目录项
    - series / has_series / has_left_sidebar: 完整公开章节、连读可用性和左栏可用性
    - reading: 公开阅读所需的站点、页面和正式发布版本标识
    - breadcrumbs / authors / tag_links / is_preview
    """
    stream_val = list(getattr(page, body_field, None) or ())
    # 预先保留详情页壳层自身 ID，防止正文标题锚点撞车
    used_ids: set[str] = {
        "page-top",
        "article-start",
        "article-end",
        "detail-toc-aside",
        "detail-toc-dialog",
        "detail-left-panel-toc-desktop",
        "detail-left-panel-series-desktop",
        "detail-left-panel-toc-drawer",
        "detail-left-panel-series-drawer",
        "detail-left-tab-toc-desktop",
        "detail-left-tab-series-desktop",
        "detail-left-tab-toc-drawer",
        "detail-left-tab-series-drawer",
        "detail-series-completion",
        "detail-series-nojs",
        "comments-section",
    }
    rendered_blocks: list[str] = []
    toc_items: list[dict[str, Any]] = []
    is_preview = bool(
        request is not None
        and (getattr(request, "is_preview", False) or getattr(request, "in_preview_panel", False))
    )
    resolver = getattr(request, "resolver_match", None)
    resolver_kwargs = getattr(resolver, "kwargs", {}) if resolver is not None else {}
    is_history_revision = bool(
        getattr(request, "target_revision_id", None)
        or resolver_kwargs.get("revision_id")
        or resolver_kwargs.get("revision")
    )
    block_context = {
        "request": request,
        "page": page,
        "is_preview": is_preview,
    }
    try:
        asset_capabilities: dict[str, bool] | None = (
            None if (is_preview or is_history_revision) else _compute_asset_capabilities(stream_val)
        )
    except Exception:
        asset_capabilities = None

    from discovery.detail_navigation import resolve_site_readonly

    breadcrumb_site = resolve_site_readonly(request, page)
    body_cache_key = (
        _detail_render_cache_key(
            page,
            request,
            breadcrumb_site,
            asset_capabilities=asset_capabilities,
            body_field=body_field,
        )
        if asset_capabilities is not None
        else None
    )
    cached_body = cache.get(body_cache_key) if body_cache_key else None
    body_stats = _make_body_stats(0, ready=False)
    if (
        isinstance(cached_body, dict)
        and "html" in cached_body
        and "toc_items" in cached_body
        and _is_valid_cached_body_stats(cached_body.get("body_stats"))
    ):
        rendered_blocks = [str(cached_body["html"])]
        toc_items = list(cached_body["toc_items"])
        body_stats = dict(cached_body["body_stats"])

    from media_library.storage import has_private_media_prefix

    render_failed = False
    total_word_units = 0
    if not rendered_blocks:
        image_ids = set()
        loaded_private_images = {}
        for bound_block in stream_val:
            block = getattr(bound_block, "block", None)
            kind = getattr(block, "type_name", None)
            if kind in {"markdown", "table"}:
                image_ids.update(
                    ref.asset_id for ref in block.extract_media_refs(bound_block.value)
                    if ref.asset_type == "image"
                )
            elif kind in {"image", "media_text", "step"} and bound_block.value:
                image = bound_block.value.get("image")
                if is_loaded_image(image) and has_private_media_prefix(image.file.name):
                    loaded_private_images[image.public_id] = image
        block_context["image_dimensions"] = load_image_dimensions(
            image_ids, context={**block_context, "_loaded_dimension_images": loaded_private_images},
        )

        for idx, bound_block in enumerate(stream_val):
            block_type = str(getattr(bound_block, "block_type", "") or "unknown")
            raw_id = str(getattr(bound_block, "id", "") or f"b{idx}")
            safe_block_id = re.sub(r"[^a-zA-Z0-9_-]", "", raw_id) or f"b{idx}"

            try:
                raw_block_html = str(bound_block.render(context=block_context))
            except Exception:
                render_failed = True
                raw_block_html = ""

            step_anchor = ""
            is_step = block_type == "step"
            if is_step:
                val = getattr(bound_block, "value", None) or {}
                step_num = str(val.get("step_number") or (idx + 1)).strip()
                step_title = str(val.get("title") or "").strip()
                step_anchor = _unique_anchor(f"step-{step_num}", used_ids)
                if step_title:
                    toc_items.append({
                        "id": step_anchor,
                        "text": f"第 {step_num} 步: {step_title}" if step_num else step_title,
                        "level": 2,
                        "is_step": True,
                    })

            rewriter = _SinglePassTocHTMLRewriter(
                safe_block_id=safe_block_id,
                used_ids=used_ids,
                is_step_block=is_step,
                step_anchor=step_anchor,
            )
            rewriter.feed(raw_block_html)
            rewriter.close()
            rewritten_html = rewriter.render()
            toc_items.extend(rewriter.toc_items)
            total_word_units += rewriter.word_count

            rendered_blocks.append(
                f'<div class="cb-block-root" data-cb-block="{html.escape(block_type, quote=True)}" '
                f'data-cb-block-id="{html.escape(safe_block_id, quote=True)}">{rewritten_html}</div>'
            )
        if render_failed:
            asset_capabilities = None
            body_cache_key = None
            body_stats = _make_body_stats(0, ready=False)
        else:
            body_stats = _make_body_stats(total_word_units, ready=True)
        if body_cache_key:
            cache.set(
                body_cache_key,
                {"html": "".join(rendered_blocks), "toc_items": toc_items, "body_stats": body_stats},
                timeout=300,
            )

    if toc_items:
        min_level = min(item["level"] for item in toc_items)
        for item in toc_items:
            item["indent_level"] = max(0, min(3, item["level"] - min_level))
    toc_tree = _build_toc_tree(toc_items)

    breadcrumb_root = getattr(breadcrumb_site, "root_page", None) if breadcrumb_site is not None else None
    breadcrumb_root_id = getattr(breadcrumb_site, "root_page_id", None) if breadcrumb_site is not None else None
    min_breadcrumb_depth = int(getattr(breadcrumb_root, "depth", 2) or 2) if breadcrumb_root is not None else 2

    breadcrumbs = [
        ancestor
        for ancestor in page.get_ancestors()
        if not ancestor.is_root()
        and not getattr(ancestor, "is_recycled", False)
        and int(getattr(ancestor, "depth", 0) or 0) > min_breadcrumb_depth
        and (breadcrumb_root_id is None or ancestor.id != breadcrumb_root_id)
    ]
    tag_links = resolve_tag_links(page, request)
    authors = _resolve_author_badges(page, request, is_preview=is_preview)
    is_anonymous_fallback = (
        not is_preview
        and bool(authors)
        and all(a.get("is_anonymous") is True for a in authors)
    )

    announcement = None
    author_card = None
    nav_data = {"prev_page": None, "next_page": None, "recommendations": [], "series": None}
    if not is_preview:
        from discovery.detail_navigation import get_detail_navigation_and_recommendations
        from site_settings.models import SiteAnnouncementSettings

        try:
            if breadcrumb_site is not None:
                announcement = SiteAnnouncementSettings.get_active_for_site_readonly(breadcrumb_site, request=request)
        except Exception:
            pass
        try:
            nav_data = get_detail_navigation_and_recommendations(
                page,
                request,
                include_recommendations=(announcement is None),
                rec_limit=PUBLIC_RELATED_LIMIT,
                column_only=is_anonymous_fallback and announcement is None,
            )
        except Exception:
            pass
        if not is_anonymous_fallback:
            from people.sidebar import build_author_sidebar_card

            try:
                author_card = build_author_sidebar_card(page, request)
            except Exception:
                pass

    prev_page = nav_data["prev_page"]
    next_page = nav_data["next_page"]
    series = nav_data["series"]
    column_reading = _build_column_reading(nav_data) if is_anonymous_fallback else None
    recommendations = nav_data["recommendations"] if announcement is None and not is_anonymous_fallback else []
    has_right_sidebar = bool(
        author_card
        or column_reading
        or tag_links
        or announcement
        or recommendations
        or (body_stats["ready"] and body_stats["total_units"] > 0)
    )

    # 直接公开下级内容计数与 ?view=children 入口（仅公开、非预览、非别名、无访问限制树展示）
    direct_child_count = 0
    direct_child_count_label = ""
    children_listing_url = ""
    if (
        not is_preview
        and getattr(page, "live", False)
        and not getattr(page, "is_recycled", False)
        and getattr(page, "alias_of_id", None) is None
        and breadcrumb_site is not None
        and hasattr(page, "get_child_listing_policy")
    ):
        try:
            child_policy = page.get_child_listing_policy(request)
            if child_policy is not None:
                from wagtail.models import PageViewRestriction
                from discovery.detail_navigation import _get_nested_site_root_paths
                from discovery.query import count_public_direct_children_for_page

                page_path = getattr(page, "path", "") or ""
                in_nested_site = bool(
                    page_path
                    and any(
                        page_path.startswith(np)
                        for np in _get_nested_site_root_paths(breadcrumb_site, request=request)
                    )
                )
                ancestor_and_self_ids = (
                    [page.id, *page.get_ancestors().values_list("id", flat=True)]
                    if getattr(page, "id", None)
                    else []
                )
                has_restriction = bool(
                    ancestor_and_self_ids
                    and PageViewRestriction.objects.filter(page_id__in=ancestor_and_self_ids).exists()
                )
                if not in_nested_site and not has_restriction:
                    direct_child_count, direct_child_count_label = count_public_direct_children_for_page(
                        page,
                        site=breadcrumb_site,
                    )
                    if direct_child_count > 0:
                        page_url = (
                            page.get_url(request)
                            if hasattr(page, "get_url")
                            else getattr(page, "url", "")
                        ) or ""
                        if page_url:
                            sep = "&" if "?" in page_url else "?"
                            children_listing_url = f"{page_url}{sep}view=children"
        except Exception:
            direct_child_count = 0
            direct_child_count_label = ""
            children_listing_url = ""

    from discovery.public_articles import build_public_reading_context

    reading = build_public_reading_context(page, request, is_preview=is_preview)
    if reading["enabled"]:
        from identity.reading_service import is_page_bookmarked

        user = getattr(request, "user", None)
        authenticated = bool(user is not None and user.is_authenticated)
        center_url = reverse("identity:reading")
        decoded_path = unquote(request.path)
        if not (
            decoded_path.startswith("/")
            and "\\" not in decoded_path
            and url_has_allowed_host_and_scheme(decoded_path, allowed_hosts=set())
        ):
            article_path = center_url
        else:
            article_path = request.path

        reading.update({
            "is_bookmarked": authenticated and is_page_bookmarked(
                user=user, site_id=reading["site_id"], page_id=reading["page_id"],
            ),
            "is_authenticated": authenticated,
            "bookmark_api_url": reverse("api_v1:reading:bookmark_set", args=[reading["page_id"]]),
            "bookmark_form_url": reverse("identity:reading_bookmark_set", args=[reading["page_id"]]),
            "reading_center_url": center_url,
            "login_next_url": reverse("identity:login", query={"next": article_path}),
        })

    return {
        "rendered_body_html": mark_safe("".join(rendered_blocks)),
        "toc_items": toc_items,
        "toc_tree": toc_tree,
        "has_toc": bool(toc_items),
        "body_stats": body_stats,
        "has_series": series is not None,
        "has_left_sidebar": bool(toc_items) or series is not None,
        "series": series,
        "reading": reading,
        "breadcrumbs": breadcrumbs,
        "authors": authors,
        "tag_links": tag_links,
        "is_preview": is_preview,
        "is_anonymous_fallback": is_anonymous_fallback,
        "prev_page": prev_page,
        "next_page": next_page,
        "has_prev_next": bool(prev_page or next_page),
        "announcement": announcement,
        "recommendations": recommendations,
        "author_card": author_card,
        "column_reading": column_reading,
        "has_right_sidebar": has_right_sidebar,
        "direct_child_count": direct_child_count,
        "direct_child_count_label": direct_child_count_label,
        "children_listing_url": children_listing_url,
        "asset_capabilities": asset_capabilities,
        "has_study_candidates": (
            True
            if asset_capabilities is None
            else bool(
                asset_capabilities.get("has_markdown")
                and asset_capabilities.get("has_blockquote_collapse")
            )
        ),
    }
