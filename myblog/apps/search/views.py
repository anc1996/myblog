import logging
from typing import Any
from urllib.parse import urlencode

from django.db import DatabaseError
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.urls import NoReverseMatch, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from wagtail.models import Site

from common.http import no_store_json
from content_lifecycle.access import AccessContext, AccessMode
from discovery.contracts import QuerySpec
from discovery.facets import get_type_display_label
from discovery.listing_response import is_fragment_request
from discovery.models import PublishedSearchDocument, PublishedSearchTag
from discovery.navigation import (
    build_tag_detail_url,
    get_site_directory_tree,
    resolve_site_for_navigation,
    resolve_tag_index_page,
)
from discovery.query import ContentQuery
from discovery.registry import get_archive_enabled_type_keys

from .services import (
    AUTHOR_ROLE_LABELS,
    AUTHOR_ROLE_OPTIONS,
    ALLOWED_DAYS,
    ALLOWED_SORTS,
    DAYS_OPTIONS,
    DEFAULT_PAGE_SIZE,
    MAX_AUTHOR_FILTERS,
    MAX_PAGE_SIZE,
    MAX_SIDEBAR_TAG_FACETS,
    SORT_LABELS,
    TRUE_VALUES,
    UNIFIED_TYPE_OPTIONS,
    _build_search_url,
    _empty_search_context,
    _parse_author_slugs,
    _parse_tag_tokens,
    _query_public_tag_items,
    _resolve_active_author_options,
    _resolve_tag_tokens,
    build_search_page_data,
)

logger = logging.getLogger(__name__)


@never_cache
@require_GET
def tag_lookup_view(request):
    """全站搜索页标签远程联想接口：只读返回当前站点公开已发布内容的活跃标签（最多 25 条）。"""
    q = (request.GET.get("q") or "").strip()[:80]
    site = Site.find_for_request(request)
    items = _query_public_tag_items(q, site=site, limit=25)
    return JsonResponse({
        "items": [
            {"value": it["value"], "label": f"#{it['name']} ({it['count']})"}
            for it in items
        ]
    })


@require_GET
def quick_search_view(request):
    """
    全站 Ctrl+K 快捷搜索只读接口（B-04）：
    按当前站点安全返回最多 5 条栏目、5 条文章与 5 条标签；
    任何 DatabaseError 或运行时异常均安全降级为空列表，不跨站且不泄漏受限/草稿/回收内容。
    """
    raw_q = request.GET.get("q")
    q = (str(raw_q) if raw_q is not None else "").replace("\x00", "").strip()[:80]

    directories: list[dict[str, Any]] = []
    articles: list[dict[str, Any]] = []
    tags: list[dict[str, Any]] = []

    try:
        site = resolve_site_for_navigation(request)
    except Exception:
        logger.warning("quick_search_view failed to resolve site", exc_info=True)
        site = None

    if site is not None:
        # 1. 栏目匹配：空查询返回前 5 个一级主栏目；非空查询展平目录树按标题大小写不敏感子串匹配
        try:
            tree = get_site_directory_tree(request, site=site)
            if not q:
                for node in tree[:5]:
                    directories.append({
                        "title": str(node.get("title") or ""),
                        "url": str(node.get("url") or ""),
                        "article_count": int(node.get("article_count") or 0),
                    })
            else:
                q_lower = q.lower()
                queue = list(tree)
                while queue:
                    node = queue.pop(0)
                    title = str(node.get("title") or "")
                    if q_lower in title.lower():
                        directories.append({
                            "title": title,
                            "url": str(node.get("url") or ""),
                            "article_count": int(node.get("article_count") or 0),
                        })
                        if len(directories) >= 5:
                            break
                    for child in node.get("children") or []:
                        queue.append(child)
        except DatabaseError:
            logger.debug("quick_search_view directories degraded on DatabaseError", exc_info=True)
            directories = []
        except Exception:
            logger.warning("quick_search_view directories degraded gracefully", exc_info=True)
            directories = []

        # 2. 文章与标签匹配：仅在 q 非空时执行，空查询直接返回 [] 避免无意义全站查询
        if q:
            try:
                archive_type_keys = get_archive_enabled_type_keys()
                if archive_type_keys:
                    result = ContentQuery.execute(
                        QuerySpec(
                            q=q,
                            site_id=site.id,
                            type_keys=archive_type_keys,
                            page_size=5,
                            count_mode="bounded",
                            compute_facets_flag=False,
                        ),
                        AccessContext(mode=AccessMode.PUBLIC),
                    )
                    for it in result.items[:5]:
                        articles.append({
                            "title": str(it.title or ""),
                            "url": str(it.url or ""),
                            "type_label": get_type_display_label(it.type_key),
                            "authored_on": it.authored_on.isoformat() if it.authored_on else "",
                        })
            except DatabaseError:
                logger.debug("quick_search_view articles degraded on DatabaseError", exc_info=True)
                articles = []
            except Exception:
                logger.warning("quick_search_view articles degraded gracefully", exc_info=True)
                articles = []

            try:
                tag_items = _query_public_tag_items(
                    q,
                    site=site,
                    limit=5,
                    exclude_nested_sites=True,
                )
                tag_index = resolve_tag_index_page(request, site=site)
                tag_base_url = ""
                if tag_index is not None:
                    try:
                        tag_base_url = tag_index.get_url(request) or tag_index.url or ""
                    except Exception:
                        tag_base_url = getattr(tag_index, "url", "") or ""
                try:
                    search_base = reverse("search")
                except NoReverseMatch:
                    search_base = "/search/"

                for it in tag_items[:5]:
                    slug_val = str(it["value"] or "").strip()
                    detail_url = build_tag_detail_url(
                        tag_index,
                        slug_val,
                        base_url=tag_base_url,
                        request=request,
                    )
                    if not detail_url:
                        detail_url = f"{search_base}?{urlencode({'tag': slug_val})}"
                    tags.append({
                        "name": str(it["name"] or ""),
                        "slug": slug_val,
                        "url": detail_url,
                        "count": int(it["count"] or 0),
                    })
            except DatabaseError:
                logger.debug("quick_search_view tags degraded on DatabaseError", exc_info=True)
                tags = []
            except Exception:
                logger.warning("quick_search_view tags degraded gracefully", exc_info=True)
                tags = []

    return no_store_json(
        {
            "q": q,
            "directories": directories,
            "articles": articles,
            "tags": tags,
        },
        ensure_ascii=True,
    )



def search(request):
    """全站统一中文搜索与组合筛选入口。"""
    data = build_search_page_data(request)
    context = data["context"]
    http_status = data["http_status"]

    if is_fragment_request(request):
        html_fragment = render_to_string(
            "search/partials/_search_content.html",
            context,
            request=request,
        )
        return JsonResponse(
            {
                "html": html_fragment,
                "canonical_url": context["canonical_url"],
                "full_url": data["full_url"],
                "total_count": data["total_count"],
                "cursor_reset": data["cursor_reset"],
                "facets": data["facets"],
                "next_cursor": data["next_cursor"],
                "previous_cursor": data["previous_cursor"],
                "error_message": data["error_message"],
                "active_filters": data["active_filters"],
            },
            status=http_status,
        )

    from django.template.response import TemplateResponse

    return TemplateResponse(
        request,
        "search/search.html",
        context,
        status=http_status,
    )
