"""
全站层级列表与多维检索核心服务 (IndexListingService)。

落实 RFC 规范与 B-01/B-03/D1~D4 闭环：
1. 单入口服务：接收 Page 与 Request，生成开箱即用的 ListingViewModel；
2. 缓存 Site 实例至 request._wagtail_site，实现 base.html 模板渲染 0 延迟 SQL；
3. 显式支持 Wagtail 8.1 后台预览模式 (is_preview)，新建未落库时返回空模型避免 404；
4. 规范化组装 QuerySpec 并通过 ContentQuery.execute 单快照安全交付。
"""

import logging
from urllib.parse import urlencode
from typing import Any
from wagtail.models import Site

from django.http import Http404
from django.utils import timezone
from discovery.contracts import QuerySpec
from discovery.pagination import PageWindowExceededError, build_count_meta, build_pagination_payload
from discovery.query import ContentQuery
from discovery.ranking import InvalidCursorError
from discovery.listing.contracts import ListingPolicy, ListingFilters, ListingViewModel
from discovery.listing.params import listing_sort_options, parse_listing_filters
from discovery.ordering import reading_type_keys, resolve_column_order
from content_lifecycle.access import AccessContext, AccessMode

logger = logging.getLogger(__name__)


class IndexListingService:
    """全站层级列表与多维检索核心应用服务"""

    @classmethod
    def build(
        cls,
        index_page: Any,
        request: Any,
        *,
        policy_override: ListingPolicy | None = None,
        view_mode: str = "",
        readonly_tree_scope: tuple[str, int] | None = None,
        site_override: Site | None = None,
    ) -> ListingViewModel:
        """针对指定的 IndexPage 或文章下钻实例与当前请求构建统一的 ListingViewModel"""
        is_preview = bool(
            getattr(request, "_is_listing_preview", False)
            or getattr(request, "is_preview", False)
            or getattr(request, "in_preview_panel", False)
        )

        # 获取页面能力声明策略（显式覆写优先；缺失策略时失败关闭，绝不硬编码默认业务类型）
        if policy_override is not None:
            policy: ListingPolicy = policy_override
        elif hasattr(index_page, "get_listing_policy"):
            policy = index_page.get_listing_policy(request)
        else:
            policy = ListingPolicy(type_keys=())

        listing_mode, default_sort, _, legacy = resolve_column_order(index_page, children=view_mode == "children")
        filters: ListingFilters = parse_listing_filters(request, policy, default_sort=default_sort)
        active_filters: dict[str, Any] = {
            "q": filters.q,
            "title_only": filters.title_only,
            "include_descendants": filters.include_descendants,
            "date_from": filters.date_from.isoformat() if filters.date_from else "",
            "date_to": filters.date_to.isoformat() if filters.date_to else "",
            "seek_date": filters.seek_date.isoformat() if filters.seek_date else "",
            "seek_direction": filters.seek_direction if filters.seek_direction == "oldest" else "",
            "sort": filters.sort,
            **filters.extra_filters,
        }
        preserved_params = {
            key: str(value) for key, value in active_filters.items()
            if value and key not in {"title_only", "include_descendants", "sort", "seek_date", "seek_direction"}
        }
        if filters.title_only:
            preserved_params["title_only"] = "1"
        if filters.include_descendants != policy.descendants_default:
            preserved_params["include_descendants"] = "1" if filters.include_descendants else "0"
        if filters.sort_explicit:
            preserved_params["sort"] = filters.sort
        if "page_size" in request.GET:
            preserved_params["page_size"] = str(filters.page_size)
        if view_mode == "children":
            preserved_params["view"] = "children"
        presentation = {
            "listing_mode": listing_mode,
            "default_sort": default_sort,
            "sort_options": listing_sort_options(filters.q),
            "show_date_jump": filters.sort != "tree_asc",
            "preserved_params": list(preserved_params.items()),
            "active_filters": active_filters,
            "query_string": urlencode(preserved_params),
        }

        # Wagtail 8.1 后台新建预览特殊防御 (B-01): self.pk 为 None 时直接返回空模型
        if is_preview and not getattr(index_page, "pk", None):
            return ListingViewModel(
                items=[],
                total_count=0,
                facets={},
                is_preview=True,
                is_empty=True,
                canonical_url="",
                descendants_default=policy.descendants_default,
                descendants_toggle=policy.descendants_toggle,
                view_mode=view_mode,
                reset_url="",
                count_label="共 0 项内容",
                **presentation,
            )

        # 解析并缓存站点实例（优先沿用已核验的 site_override，只读树模式绝不降级成 site_id=None）
        site = site_override or getattr(request, "_wagtail_site", None)
        if site is None:
            try:
                site = Site.find_for_request(request)
            except Exception:
                site = None
        if site is not None:
            request._wagtail_site = site
        elif readonly_tree_scope is not None:
            raise Http404("无法解析当前请求的所属站点")

        # 按是否包含下级动态选择本次生效类型白名单
        if filters.include_descendants and getattr(policy, "descendant_type_keys", ()):
            effective_policy_types = tuple(policy.descendant_type_keys)
        else:
            effective_policy_types = tuple(policy.type_keys)
        if not legacy:
            effective_policy_types = reading_type_keys(effective_policy_types)
        show_type_badge = len(effective_policy_types) > 1

        # 只读树范围参数：绕开写库重建分支，仍保留 root_page_id 绑定游标指纹防重放
        root_tree_path: str | None = None
        root_tree_depth: int | None = None
        allow_root_auto_project = True
        if readonly_tree_scope is not None:
            root_tree_path = str(readonly_tree_scope[0])
            root_tree_depth = int(readonly_tree_scope[1])
            allow_root_auto_project = False

        # 组装公共查询规范 (QuerySpec)
        site_id = site.id if site else None
        spec = QuerySpec(
            q=filters.q or None,
            search_fields="title" if filters.title_only else "all",
            type_keys=list(effective_policy_types),
            site_id=site_id,
            root_page_id=index_page.pk,
            root_tree_path=root_tree_path,
            root_tree_depth=root_tree_depth,
            allow_root_auto_project=allow_root_auto_project,
            tree_scope="descendants" if filters.include_descendants else "children",
            include_root=False,
            include_listing_scope=True,
            navigation_type_keys=list(getattr(policy, "navigation_type_keys", ()) or ()),
            date_from=filters.date_from,
            date_to=filters.date_to,
            sort=filters.sort,
            facets=list(policy.facet_keys),
            page_size=filters.page_size,
            cursor=filters.cursor,
            page=filters.page,
            seek_date=filters.seek_date,
            seek_direction=filters.seek_direction,
            count_mode="bounded",
            navigation_cursor=filters.navigation_cursor,
            extra_filters=filters.extra_filters,
            authored_through=None if legacy else timezone.localdate(),
            track_sequence=(
                listing_mode == "study_toc"
                and filters.sort == default_sort
                and not filters.sort_explicit
                and not filters.q
                and not filters.title_only
                and filters.include_descendants == policy.descendants_default
                and filters.date_from is None
                and filters.date_to is None
                and filters.seek_date is None
                and filters.seek_direction != "oldest"
                and not filters.extra_filters
            ),
        )

        # 计算规范化 URL 与分页查询参数
        try:
            canonical_url = index_page.get_url(request) if hasattr(index_page, "get_url") else getattr(index_page, "url_path", "")
        except Exception:
            canonical_url = getattr(index_page, "url_path", "")
        canonical_url = canonical_url or ""

        canonical_sep = "&" if "?" in canonical_url else "?"
        reset_url = f"{canonical_url}{canonical_sep}view=children" if view_mode == "children" else canonical_url

        expand_descendants_url = ""
        if filters.q and (not filters.include_descendants) and policy.descendants_toggle:
            expand_qs = urlencode({**preserved_params, "include_descendants": "1"})
            expand_descendants_url = f"{canonical_url}{canonical_sep}{expand_qs}"

        # 调用全站统一查询引擎 (单快照执行，0 MongoDB 网络访问)
        try:
            query_result = ContentQuery.execute(spec, AccessContext(mode=AccessMode.PUBLIC))
        except (PageWindowExceededError, InvalidCursorError) as exc:
            if isinstance(exc, InvalidCursorError):
                status = 400
                message = "分页链接无效，请返回第一页。"
            else:
                status = 422
                message = f"页码 {exc.requested_page} 超出直跳窗口上限（最多支持直跳第 {exc.max_jump_page} 页），请使用「下一页」游标"
                if filters.sort != "tree_asc":
                    message += "或按成文日期定位"
                message += "。"
            return ListingViewModel(
                items=[],
                total_count=0,
                facets={},
                canonical_url=canonical_url,
                is_empty=True,
                http_status=status,
                error_message=message,
                is_preview=is_preview,
                pagination=build_pagination_payload(
                    mode="shallow_page",
                    current_page=None,
                    page_size=filters.page_size,
                    total_count=0,
                    count_kind="lower_bound",
                    has_next=False,
                    has_previous=False,
                    next_cursor=None,
                    previous_cursor=None,
                ),
                count_meta=build_count_meta(value=0, kind="lower_bound"),
                show_type_badge=show_type_badge,
                descendants_default=policy.descendants_default,
                descendants_toggle=policy.descendants_toggle,
                view_mode=view_mode,
                expand_descendants_url=expand_descendants_url,
                reset_url=reset_url,
                count_label="共 0 项内容",
                **presentation,
            )
        except Http404:
            if is_preview:
                return ListingViewModel(
                    items=[],
                    total_count=0,
                    facets={},
                    is_preview=True,
                    is_empty=True,
                    canonical_url=canonical_url,
                    show_type_badge=show_type_badge,
                    descendants_default=policy.descendants_default,
                    descendants_toggle=policy.descendants_toggle,
                    view_mode=view_mode,
                    expand_descendants_url=expand_descendants_url,
                    reset_url=reset_url,
                    count_label="共 0 项内容",
                    **presentation,
                )
            raise
        except Exception as exc:
            logger.exception("IndexListingService ContentQuery failed for page %s: %s", getattr(index_page, "pk", None), exc)
            return ListingViewModel(
                items=[],
                total_count=0,
                facets={},
                canonical_url=canonical_url,
                is_empty=True,
                http_status=500,
                error_message="检索服务暂时不可用，请稍后重试。",
                show_type_badge=show_type_badge,
                descendants_default=policy.descendants_default,
                descendants_toggle=policy.descendants_toggle,
                view_mode=view_mode,
                expand_descendants_url=expand_descendants_url,
                reset_url=reset_url,
                count_label="共 0 项内容",
                **presentation,
            )

        count_kind = (query_result.count_meta or {}).get("kind", "exact")
        if count_kind == "lower_bound":
            count_label = f"共 {query_result.total_count}+ 项内容"
        else:
            count_label = f"共 {query_result.total_count} 项内容"

        return ListingViewModel(
            items=query_result.items,
            total_count=query_result.total_count,
            facets=query_result.facets,
            next_cursor=query_result.next_cursor,
            previous_cursor=query_result.previous_cursor,
            navigation_items=query_result.navigation_items,
            navigation_total_count=query_result.navigation_total_count,
            canonical_url=canonical_url,
            is_empty=(query_result.total_count == 0),
            http_status=200,
            cursor_reset=query_result.cursor_reset,
            is_preview=is_preview,
            corpus_epoch=query_result.corpus_epoch,
            pagination=query_result.pagination,
            count_meta=query_result.count_meta,
            show_type_badge=show_type_badge,
            descendants_default=policy.descendants_default,
            descendants_toggle=policy.descendants_toggle,
            view_mode=view_mode,
            expand_descendants_url=expand_descendants_url,
            reset_url=reset_url,
            count_label=count_label,
            sequence_start=query_result.sequence_start,
            # 仅为同站公开查询已核验的条目提供阅读进度键；空结果无需初始化。
            reading_site_id=(
                site_id
                if listing_mode == "study_toc"
                and not is_preview
                and type(site_id) is int
                and site_id > 0
                and query_result.items
                else None
            ),
            **presentation,
        )
