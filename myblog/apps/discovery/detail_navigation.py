"""
全站详情页的上下篇、章节连读与同栏/同标签推荐，只读 SQL，不加载外置正文。
"""

from __future__ import annotations

import logging
from datetime import date
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote, urlsplit

from django.core.exceptions import DisallowedHost
from django.db import DatabaseError
from django.db.models import Exists, OuterRef, QuerySet
from django.urls import NoReverseMatch
from django.utils import timezone
from wagtail.models import Page, Site

from content_lifecycle.public_access import _match_site_strict_for_request
from discovery.eligibility import apply_public_eligibility_filter
from discovery.facets import get_type_display_label
from discovery.models import PublishedSearchDocument, PublishedSearchTag
from discovery.ordering import order_boundary, order_fields, reading_type_keys, resolve_column_order
from discovery.registry import get_archive_enabled_type_keys

logger = logging.getLogger(__name__)
_SERIES_MAX = 60
_NAVIGATION_FIELDS = ("page_id", "title", "type_key", "authored_on")


def resolve_site_readonly(request: Any = None, page: Any = None) -> Site | None:
    """
    纯只读解析并交叉核验当前请求与页面的所属 Wagtail Site。
    若请求站点与页面所属站点明确冲突，返回 None，防止跨站数据泄漏。
    """
    req_site = None
    if request is not None:
        try:
            req_site = Site.find_for_request(request)
        except Exception:
            req_site = None

    page_site = None
    if page is not None and hasattr(page, "get_site"):
        try:
            page_site = page.get_site()
        except Exception:
            page_site = None

    if req_site is not None and page_site is not None and req_site.id != page_site.id:
        return None

    resolved = req_site or page_site
    if resolved is None:
        try:
            resolved = Site.objects.select_related("root_page").filter(is_default_site=True).first()
        except DatabaseError:
            return None

    if resolved is None:
        return None

    root_page = getattr(resolved, "root_page", None)
    if root_page is None or not getattr(root_page, "path", None):
        return None

    page_path = getattr(page, "path", None) if page is not None else None
    if page_path and not str(page_path).startswith(root_page.path):
        return None

    return resolved


def _get_nested_site_root_paths(site: Site) -> list[str]:
    """找出挂在当前站点根路径之下的嵌套子站点根路径，避免查询越界到子站点。"""
    root_path = site.root_page.path
    nested: list[str] = []
    try:
        for other in Site.objects.exclude(id=site.id).select_related("root_page"):
            other_root = getattr(other, "root_page", None)
            other_path = getattr(other_root, "path", None) if other_root else None
            if other_path and other_path.startswith(root_path) and len(other_path) > len(root_path):
                nested.append(other_path)
    except DatabaseError:
        return []
    return nested


def _navigation_item(row: dict, title: str, url: str) -> dict:
    return {
        "page_id": row["page_id"],
        "title": title or row["title"],
        "url": url,
        "authored_on": row["authored_on"],
        "type_key": row["type_key"],
        "type_label": get_type_display_label(row["type_key"]),
        "source": row.get("source", ""),
        "source_label": row.get("source_label", ""),
    }


def _series_url(page: Page, site: Site, cache_object: Any) -> str:
    """取 Wagtail 规范路由的本站相对路径，不用投影地址或请求路径拼接链接。"""
    try:
        parts = page.get_url_parts(request=cache_object)
        if not parts or parts[0] != site.pk or not isinstance(parts[2], str):
            return ""
        url = parts[2]
        decoded_path = unquote(url)
        parsed = urlsplit(url)
        if (
            not url.startswith("/")
            or decoded_path.startswith("//")
            or "\\" in decoded_path
            or any(ord(char) < 32 or ord(char) == 127 for char in decoded_path)
            or any(part in {".", ".."} for part in decoded_path.split("/"))
            or parsed.netloc or parsed.scheme or parsed.path != url
        ):
            return ""
        return url
    except (NoReverseMatch, ValueError):
        return ""


def _get_detail_series(
    page: Page, request: Any, *, site: Site, parent: Page | None, eligible: QuerySet,
    reading_sort: str, listing_mode: str, legacy: bool, site_today: date,
):
    """只有完整、可链接的同父集合才输出系列及对应的上下篇。"""
    empty = (None, None, None)
    if parent is None:
        return empty
    if request is not None:
        matched_site = _match_site_strict_for_request(request)
        if matched_site is None or matched_site.pk != site.pk:
            return empty
        site = matched_site

    rows = list(eligible.order_by(*order_fields(reading_sort)).values(
        *_NAVIGATION_FIELDS, "root_path", "effective_revision_id",
    )[:_SERIES_MAX + 1])
    if not 2 <= len(rows) <= _SERIES_MAX:
        return empty
    current_index = next((
        i for i, row in enumerate(rows)
        if row["page_id"] == page.pk
        and row["root_path"] == page.path
        and row["effective_revision_id"] == page.live_revision_id
    ), None)
    if current_index is None:
        return empty

    authored_on = getattr(parent, "authored_on", None)
    if legacy and authored_on is not None and authored_on > site_today:
        return empty

    targets = Page.objects.filter(
        pk__in=[row["page_id"] for row in rows], live=True, alias_of_id__isnull=True,
    ).in_bulk()
    cache_object = request if request is not None else SimpleNamespace()
    items = []
    for position, row in enumerate(rows, 1):
        target = targets.get(row["page_id"])
        if (
            target is None
            or target.path != row["root_path"]
            or target.depth != page.depth
            or target.live_revision_id != row["effective_revision_id"]
        ):
            return empty
        url = _series_url(target, site, cache_object)
        if not url:
            return empty
        items.append({
            "page_id": target.pk,
            "title": target.title or row["title"],
            "url": url,
            "position": position,
        })

    # 延迟导入：列表 mixin 自身使用本模块的站点解析函数。
    from discovery.listing.mixins import HierarchicalListingMixin

    parent_is_index = isinstance(parent, HierarchicalListingMixin)
    parent_url = _series_url(parent, site, cache_object)
    parent_link_label = ""
    if parent_url and parent_is_index:
        parent_link_label = "返回栏目列表"
    elif parent_url:
        parent_link_label = "返回父页"
        get_policy = getattr(parent, "get_child_listing_policy", None)
        policy = get_policy(request) if callable(get_policy) else None
        if policy is not None and {row["type_key"] for row in rows}.issubset(policy.type_keys):
            parent_url += "?view=children"
            parent_link_label = "返回上级列表"

    def neighbor(index):
        if 0 <= index < len(items):
            item = items[index]
            return _navigation_item(rows[index], item["title"], item["url"])
        return None

    return {
        "site_id": site.pk,
        "parent_id": parent.pk,
        "parent_title": parent.title,
        "parent_url": parent_url,
        "parent_link_label": parent_link_label,
        "series_label": "本栏连读" if parent_is_index else "本系列",
        "parent_is_index": parent_is_index,
        "current_page_id": page.pk,
        "current_position": current_index + 1,
        "total": len(items),
        "items": items,
        "allow_client_reverse": listing_mode != "study_toc",
        "order_mode": "legacy" if legacy else "official",
    }, neighbor(current_index - 1), neighbor(current_index + 1)


def get_detail_navigation_and_recommendations(
    page: Any,
    request: Any = None,
    *,
    include_recommendations: bool = True,
    rec_limit: int = 4,
    column_only: bool = False,
) -> dict[str, Any]:
    """
    查询当前公开详情页的「上一篇 / 下一篇」、章节连读及推荐。
    仅服务公开、已发布、未回收、非别名且命中当前正式 Revision 投影的页面。
    column_only 只为没有完整系列的页面补充同父推荐，不查同标签或全站推荐。
    """
    empty = {"prev_page": None, "next_page": None, "recommendations": [], "series": None}

    if page is None:
        return empty
    if request is not None:
        try:
            request.get_host()
        except DisallowedHost:
            return empty
    page_id = getattr(page, "id", None)
    page_path = getattr(page, "path", None) or ""
    page_depth = int(getattr(page, "depth", 0) or 0)
    live_rev_id = getattr(page, "live_revision_id", None)

    if (
        not page_id
        or not page_path
        or not live_rev_id
        or not getattr(page, "live", False)
        or getattr(page, "is_recycled", False)
        or getattr(page, "alias_of_id", None) is not None
    ):
        return empty

    site = resolve_site_readonly(request, page)
    if site is None:
        return empty

    detail_type_keys = get_archive_enabled_type_keys()
    if not detail_type_keys:
        return empty

    site_root_path = site.root_page.path
    site_today = timezone.localdate()
    has_direct_parent = len(page_path) > Page.steplen and page_depth > 1
    parent_path = page_path[:-Page.steplen] if has_direct_parent else ""

    try:
        base_parent = Page.objects.filter(
            path=parent_path, depth=page_depth - 1, live=True, alias_of_id__isnull=True,
        ).first() if has_direct_parent else None
        # 只读父栏目配置，不加载详情父页的正文。
        parent = base_parent.specific_deferred if base_parent is not None else None
        get_policy = getattr(parent, "get_listing_policy", None)
        parent_is_column = callable(get_policy)
        if parent_is_column:
            # 两个非延迟的栏目字段一起读取；specific_deferred 不包含子类字段。
            settings = type(parent).objects.filter(pk=parent.pk).values("listing_mode", "default_sort_mode").first()
            if settings is None:
                return empty
            parent.listing_mode = settings["listing_mode"]
            parent.default_sort_mode = settings["default_sort_mode"]
        listing_mode, _, reading_sort, legacy = resolve_column_order(parent)

        base_qs = PublishedSearchDocument.objects.filter(
            index_generation=1,
            is_live=True,
            is_recycled=False,
            type_key__in=detail_type_keys,
            authored_on__lte=site_today,
            root_path__startswith=site_root_path,
        )
        reading_qs = base_qs
        if not legacy:
            if request is not None:
                matched_site = _match_site_strict_for_request(request)
                if matched_site is None or matched_site.pk != site.pk:
                    return empty
            policy = get_policy(request)
            reading_qs = base_qs.filter(type_key__in=reading_type_keys(policy.type_keys))
        siblings = (
            apply_public_eligibility_filter(reading_qs, site=site, direct_parent_path=parent_path)
            if parent is not None else reading_qs.none()
        )
        series, series_prev, series_next = _get_detail_series(
            page, request, site=site, parent=parent, eligible=siblings, reading_sort=reading_sort,
            listing_mode=listing_mode, legacy=legacy, site_today=site_today,
        )
        if series is not None and (column_only or not include_recommendations or rec_limit <= 0):
            return {**empty, "series": series, "prev_page": series_prev, "next_page": series_next}

        # 保留原有推荐范围；无完整系列时也保留原有的两条有界上下篇查询。
        for nested_root in _get_nested_site_root_paths(site):
            base_qs = base_qs.exclude(root_path__startswith=nested_root)

        eligible_docs = apply_public_eligibility_filter(base_qs)

        # 当前页必须命中与自身 live_revision_id 严格一致的合格投影，不回退到旧投影或草稿
        current_doc = (
            (eligible_docs if legacy else siblings).filter(
                page_id=page_id,
                effective_revision_id=live_rev_id,
            )
            .values("id", "page_id", "authored_on", "root_path")
            .first()
        )
        if current_doc is None:
            return empty

        cur_value = current_doc["root_path"] if reading_sort == "tree_asc" else current_doc["authored_on"]
        cur_id = int(current_doc["page_id"])

        prev_row: dict[str, Any] | None = None
        next_row: dict[str, Any] | None = None

        if has_direct_parent and series is None:
            sibling_qs = (
                eligible_docs.filter(root_path__startswith=parent_path, depth=page_depth)
                if legacy else siblings
            )

            prev_row = (
                sibling_qs.filter(order_boundary(reading_sort, cur_value, cur_id, reverse=True))
                .order_by(*order_fields(reading_sort, reverse=True))
                .values(*_NAVIGATION_FIELDS)
                .first()
            )
            next_row = (
                sibling_qs.filter(order_boundary(reading_sort, cur_value, cur_id))
                .order_by(*order_fields(reading_sort))
                .values(*_NAVIGATION_FIELDS)
                .first()
            )

        rec_rows: list[dict[str, Any]] = []
        if include_recommendations and rec_limit > 0:
            excluded_ids: set[int] = {int(page_id)}
            excluded_ids.update(
                int(row["page_id"]) for row in (series_prev, series_next, prev_row, next_row) if row is not None
            )

            if has_direct_parent:
                col_rows = list(
                    eligible_docs.filter(
                        root_path__startswith=parent_path,
                        depth=page_depth,
                    )
                    .exclude(page_id__in=excluded_ids)
                    .order_by("-authored_on", "-page_id")
                    .values("page_id", "title", "type_key", "authored_on")[:rec_limit]
                )
                for r in col_rows:
                    r["source"] = "column"
                    r["source_label"] = "同栏推荐"
                    rec_rows.append(r)

            remaining = rec_limit - len(rec_rows)
            if not column_only and remaining > 0:
                tag_ids = list(
                    PublishedSearchTag.objects.filter(document_id=current_doc["id"])
                    .values_list("tag_id", flat=True)
                )
                if tag_ids:
                    used_ids = excluded_ids | {int(r["page_id"]) for r in rec_rows}
                    has_shared_tag = Exists(
                        PublishedSearchTag.objects.filter(
                            document_id=OuterRef("pk"),
                            tag_id__in=tag_ids,
                        )
                    )
                    tag_rows = list(
                        eligible_docs.filter(has_shared_tag)
                        .exclude(page_id__in=used_ids)
                        .order_by("-authored_on", "-page_id")
                        .values("page_id", "title", "type_key", "authored_on")[:remaining]
                    )
                    for r in tag_rows:
                        r["source"] = "tag"
                        r["source_label"] = "同标签推荐"
                        rec_rows.append(r)

            remaining = rec_limit - len(rec_rows)
            if not column_only and remaining > 0:
                used_ids = excluded_ids | {int(r["page_id"]) for r in rec_rows}
                site_rows = list(
                    eligible_docs.exclude(page_id__in=used_ids)
                    .order_by("-authored_on", "-page_id")
                    .values("page_id", "title", "type_key", "authored_on")[:remaining]
                )
                for r in site_rows:
                    r["source"] = "site"
                    r["source_label"] = "全站推荐"
                    rec_rows.append(r)

        # 仅对最终极少量目标页（<=6）批量查基础 Page 解析真实 URL，绝不查 Mongo 正文
        target_ids: list[int] = []
        for row in (prev_row, next_row, *rec_rows):
            if row is not None:
                pid = int(row["page_id"])
                if pid not in target_ids:
                    target_ids.append(pid)

        pages_by_id = {
            p.id: p
            for p in Page.objects.filter(
                id__in=target_ids,
                live=True,
                alias_of_id__isnull=True,
            )
        }

        def _serialize_item(row: dict[str, Any] | None) -> dict[str, Any] | None:
            if row is None:
                return None
            pid = int(row["page_id"])
            target = pages_by_id.get(pid)
            if target is None:
                return None
            target_site = target.get_site() if hasattr(target, "get_site") else None
            if target_site is not None and target_site.id != site.id:
                return None
            url = (target.get_url(request) if request is not None else target.url) or ""
            if not url:
                return None
            return _navigation_item(row, target.title, url)

        return {
            "series": series,
            "prev_page": series_prev if series is not None else _serialize_item(prev_row),
            "next_page": series_next if series is not None else _serialize_item(next_row),
            "recommendations": [
                item
                for item in (_serialize_item(r) for r in rec_rows)
                if item is not None
            ],
        }
    except DatabaseError as exc:
        logger.debug("detail_navigation query degraded gracefully: %s", exc)
        return empty
