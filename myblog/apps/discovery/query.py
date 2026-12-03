"""
全站统一内容查询与发现核心服务 (ContentQuery)。

落实契约：
1. 单次只读快照 (REPEATABLE READ READ ONLY) 保障列表、精确总数与分桶统计快照一致 (SEARCH-RANK-02)；
2. 严格遵循 SEARCH-MODE-02 规则：
   - 模式 A（原句连续包含）：A >= 5 条时默认仅展示 A；1 <= A < 5 时默认仅展示 A 并在底部提供手动展开 B 按钮；
   - 模式 A 命中为 0 时自动转入模式 B（Jieba 分词多词组 AND）；
   - 模式 B 命中少于 10 条且 expand!='off' 时自动触发模式 C（受控同义词扩展）；
   - 若 spec.secondary == 'words'，在模式 A 底部手动展开模式 B；
   - 无关键词查询走 FILTER 模式；
3. 游标失效自动刷新机制 (RECYCLE-DISCOVERY-02)：
   - 游标中编码当前 Epoch；若因内容更新导致 Epoch 不一致，自动重置回第 1 页并标记 cursor_reset=True；
4. 组合筛选：支持类型、栏目树（descendants / children / include_root）、标签（ANY / ALL）、成文日期闭区间。
"""

import base64
from datetime import date
import html
import json
import logging
import re
from typing import Any
from django.db import connection, transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.db.models.functions import Length, Substr
from django.contrib.postgres.search import SearchQuery
from django.http import Http404
from django.utils import timezone

from discovery.contracts import QuerySpec, QueryResult, SearchResultItem
from discovery.eligibility import apply_public_eligibility_filter
from discovery.ranking import (
    MATCH_MODE_TO_TIER_RANK,
    TIER_RANK_FILTER,
    compute_query_fingerprint,
    encode_keyset_cursor,
    decode_keyset_cursor,
    compare_keyset_order,
)
from discovery.models import (
    ContentDiscoveryEpoch,
    PublishedSearchAuthor,
    PublishedSearchDocument,
    PublishedSearchChunk,
    PublishedSearchTag,
)
from people.author_identity import roles_for_filter_key
from discovery.analysis import normalize_text, protect_tech_terms, tokenize_text
from discovery.synonyms import expand_terms
from discovery.facets import (
    NAVIGATION_TYPE_KEYS,
    compute_facets,
    compute_archive_groups,
    get_type_display_label,
)
from discovery.pagination import (
    COUNT_PROBE_LIMIT,
    PageWindowExceededError,
    build_count_meta,
    build_pagination_payload,
    compute_max_jump_page,
    try_summary_count_from_archive_daily,
)
from content_lifecycle.access import AccessContext, AccessMode

logger = logging.getLogger(__name__)


def _resolve_cover_url(extra_data: Any) -> str:
    """从适配器通用 extra_data 解析受控封面地址（零具体页面硬编码）。"""
    if not isinstance(extra_data, dict):
        return ""
    public_id = str(extra_data.get("cover_public_id") or "").strip()
    if public_id:
        return f"/media-gateway/image/{public_id}/"
    raw_url = str(extra_data.get("cover_url") or "").strip()
    if raw_url.startswith("/media-gateway/"):
        return raw_url
    return ""


def _enrich_listing_cards_metadata(
    docs: list[PublishedSearchDocument],
    *,
    site_id: int | None,
) -> tuple[dict[int, list[dict[str, Any]]], dict[int, int] | None]:
    """
    为当前页展示条目批量补齐作者信息与公开阅读次数（零 N+1 查询，零具体页面硬编码）：
    - 作者仅针对启用作者发现的详情页类型查询，无署名时回退「佚名」；
    - 浏览次数仅针对 AnalyticsCapabilities.kind == 'detail' 类型查询，受站点 public_pv_display_enabled 门禁控制。
    """
    if not docs:
        return {}, None

    from django.conf import settings
    from django.urls import NoReverseMatch, reverse
    from discovery.registry import get_analytics_capabilities, get_author_enabled_type_keys
    from people.models import Person

    author_enabled_types = set(get_author_enabled_type_keys())
    author_discovery_enabled = getattr(settings, "AUTHOR_DISCOVERY_ENABLED", True)
    authors_by_doc_id: dict[int, list[dict[str, Any]]] = {}

    if author_discovery_enabled and author_enabled_types:
        author_doc_ids = [d.id for d in docs if d.type_key in author_enabled_types]
        if author_doc_ids:
            raw_rows = list(
                PublishedSearchAuthor.objects.filter(document_id__in=author_doc_ids)
                .order_by("sort_order", "id")
                .values("document_id", "person_id", "author_name", "author_slug")
            )
            person_ids = {r["person_id"] for r in raw_rows if r.get("person_id")}
            persons_map = (
                {
                    p["id"]: p
                    for p in Person.objects.filter(id__in=person_ids).values("id", "name", "slug", "is_system_anonymous")
                }
                if person_ids
                else {}
            )

            def _author_url(slug_val: str) -> str:
                try:
                    return reverse("people:author_detail", kwargs={"slug": slug_val})
                except NoReverseMatch:
                    return f"/authors/{slug_val}/"

            for r in raw_rows:
                p_info = persons_map.get(r["person_id"])
                slug_val = p_info["slug"] if p_info else r["author_slug"]
                name_val = p_info["name"] if p_info else r["author_name"]
                is_anon = bool(p_info["is_system_anonymous"]) if p_info else (slug_val == "anonymous")
                authors_by_doc_id.setdefault(r["document_id"], []).append({
                    "name": name_val,
                    "slug": slug_val,
                    "url": _author_url(slug_val),
                    "is_anonymous": is_anon,
                })

            anon_url = _author_url("anonymous")
            for d in docs:
                if d.type_key in author_enabled_types and not authors_by_doc_id.get(d.id):
                    authors_by_doc_id[d.id] = [{
                        "name": "佚名",
                        "slug": "anonymous",
                        "url": anon_url,
                        "is_anonymous": True,
                    }]

    detail_pairs: list[tuple[int, int]] = []
    for d in docs:
        caps = get_analytics_capabilities(d.type_key)
        if caps is not None and caps.kind == "detail":
            detail_pairs.append((int(d.page_id), int(d.effective_revision_id or 0)))

    pv_map: dict[int, int] | None = None
    if detail_pairs:
        effective_site_id = site_id
        if effective_site_id is None:
            effective_site_id = next((d.site_id for d in docs if d.site_id is not None), None)
        try:
            from analytics.services import get_batch_public_pv_readonly
            pv_map = get_batch_public_pv_readonly(effective_site_id, detail_pairs)
        except Exception:
            pv_map = None

    return authors_by_doc_id, pv_map


def _expand_type_keys(type_keys: list[str] | None) -> list[str]:
    """将复合类型别名（如 navigation）展开为底层的具体页面 type_key 列表"""
    expanded: list[str] = []
    for tk in (type_keys or []):
        if tk == "navigation":
            for nav_tk in NAVIGATION_TYPE_KEYS:
                if nav_tk not in expanded:
                    expanded.append(nav_tk)
        elif tk and tk not in expanded:
            expanded.append(tk)
    return expanded


def _resolve_allowed_child_type_keys_for_model(model_cls: Any) -> tuple[str, ...]:
    """从业务页面模型动态读取 child_listing_policy.type_keys，共享层零页面类名硬编码。"""
    if model_cls is None:
        return ()
    policy = getattr(model_cls, "child_listing_policy", None)
    if policy is None:
        return ()
    raw_keys = getattr(policy, "type_keys", ()) or ()
    return tuple(_expand_type_keys(list(raw_keys)))


def count_public_direct_children(
    parent_specs: list[tuple[int, str, int, tuple[str, ...]]],
    *,
    site: Any = None,
    bound_limit: int = 999,
) -> dict[int, tuple[int, str]]:
    """
    单次 SQL 有界聚合批量计算各父页的公开直接子项数量（零 N+1、零 MongoDB、纯只读）。
    口径与无筛选 `?view=children` 严格一致：
    - 仅统计 PublishedSearchDocument(index_generation=1, is_live=True, is_recycled=False)；
    - 经过 apply_public_eligibility_filter 与站点根路径/排除嵌套子站点核验；
    - 不额外加 authored_on <= today 截断，避免未来成文日期已发布子文章漏算。
    """
    if not parent_specs:
        return {}

    effective_bound = max(1, int(bound_limit))
    valid_specs: list[tuple[int, str, int, set[str]]] = []
    parent_by_path: dict[str, tuple[int, set[str]]] = {}
    all_allowed_types: set[str] = set()

    for page_id, root_path, depth, allowed_keys in parent_specs:
        if not page_id or not root_path or depth is None or not allowed_keys:
            continue
        expanded = set(_expand_type_keys(list(allowed_keys)))
        if not expanded:
            continue
        pid = int(page_id)
        rpath = str(root_path)
        rdepth = int(depth)
        valid_specs.append((pid, rpath, rdepth, expanded))
        parent_by_path[rpath] = (pid, expanded)
        all_allowed_types.update(expanded)

    if not valid_specs or not all_allowed_types:
        return {}

    qs = PublishedSearchDocument.objects.filter(
        index_generation=1,
        is_live=True,
        is_recycled=False,
        type_key__in=all_allowed_types,
    )
    if site is not None:
        from discovery.detail_navigation import _get_nested_site_root_paths

        site_root_path = getattr(getattr(site, "root_page", None), "path", None)
        if not site_root_path:
            return {}
        qs = qs.filter(site_id=site.id, root_path__startswith=site_root_path)
        for nested_path in _get_nested_site_root_paths(site):
            qs = qs.exclude(root_path__startswith=nested_path)

    qs = apply_public_eligibility_filter(qs, site=site)

    # 单父页场景：直接用 LIMIT (bound_limit + 1) 做数据库行级有界计数，防止极端大节点扫全子树
    if len(valid_specs) == 1:
        pid, rpath, rdepth, allowed_set = valid_specs[0]
        probe_cnt = (
            qs.filter(
                root_path__startswith=rpath,
                depth=rdepth + 1,
                type_key__in=allowed_set,
            )
            .order_by()
            .values_list("id", flat=True)[: effective_bound + 1]
            .count()
        )
        if probe_cnt <= 0:
            return {}
        if probe_cnt > effective_bound:
            return {pid: (effective_bound, f"{effective_bound}+")}
        return {pid: (probe_cnt, str(probe_cnt))}

    # 批量父页场景（单页 15~50 条）：单次 SQL 按 (parent_path, type_key) 分组聚合
    tree_q = Q()
    for _pid, rpath, rdepth, allowed_set in valid_specs:
        tree_q |= Q(root_path__startswith=rpath, depth=rdepth + 1, type_key__in=allowed_set)

    rows = (
        qs.filter(tree_q)
        .annotate(parent_path=Substr("root_path", 1, Length("root_path") - 4))
        .values("parent_path", "type_key")
        .annotate(child_count=Count("id"))
    )

    raw_totals: dict[int, int] = {}
    for row in rows:
        p_path = row.get("parent_path")
        tk = row.get("type_key")
        cnt = int(row.get("child_count") or 0)
        spec_info = parent_by_path.get(p_path)
        if not spec_info:
            continue
        pid, allowed_set = spec_info
        if tk in allowed_set:
            raw_totals[pid] = raw_totals.get(pid, 0) + cnt

    result: dict[int, tuple[int, str]] = {}
    for pid, cnt in raw_totals.items():
        if cnt <= 0:
            continue
        if cnt > effective_bound:
            result[pid] = (effective_bound, f"{effective_bound}+")
        else:
            result[pid] = (cnt, str(cnt))
    return result


def count_public_direct_children_for_docs(
    docs: list[PublishedSearchDocument],
    site: Any = None,
    *,
    bound_limit: int = 999,
) -> dict[int, tuple[int, str]]:
    """针对当前页 PublishedSearchDocument 列表批量统计直接子级公开数量。"""
    if not docs:
        return {}

    from discovery.registry import get_model_for_type_key

    type_allowed_cache: dict[str, tuple[str, ...]] = {}
    parent_specs: list[tuple[int, str, int, tuple[str, ...]]] = []
    for doc in docs:
        tk = getattr(doc, "type_key", "") or ""
        if tk not in type_allowed_cache:
            model_cls = get_model_for_type_key(tk)
            type_allowed_cache[tk] = _resolve_allowed_child_type_keys_for_model(model_cls)
        allowed_types = type_allowed_cache[tk]
        if not allowed_types:
            continue
        parent_specs.append((int(doc.page_id), str(doc.root_path), int(doc.depth), allowed_types))

    if not parent_specs:
        return {}
    return count_public_direct_children(parent_specs, site=site, bound_limit=bound_limit)


def count_public_direct_children_for_page(
    page: Any,
    site: Any = None,
    *,
    bound_limit: int = 999,
) -> tuple[int, str]:
    """针对单个详情页实例统计直接子级公开数量，口径与卡片 `>` 和 `?view=children` 严格一致。"""
    if page is None:
        return 0, ""
    page_id = getattr(page, "pk", None) or getattr(page, "id", None)
    page_path = getattr(page, "path", None) or ""
    page_depth = getattr(page, "depth", None)
    if not page_id or not page_path or page_depth is None:
        return 0, ""

    policy = (
        page.get_child_listing_policy()
        if hasattr(page, "get_child_listing_policy")
        else getattr(page, "child_listing_policy", None)
    )
    if policy is None:
        return 0, ""
    allowed_types = tuple(_expand_type_keys(list(getattr(policy, "type_keys", ()) or ())))
    if not allowed_types:
        return 0, ""

    counts = count_public_direct_children(
        [(int(page_id), str(page_path), int(page_depth), allowed_types)],
        site=site,
        bound_limit=bound_limit,
    )
    return counts.get(int(page_id), (0, ""))


def _encode_cursor(epoch: int, offset: int) -> str:
    """将翻页位置与当前 Epoch 打包为 Base64 游标"""
    data = {"epoch": epoch, "offset": offset}
    payload = json.dumps(data).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("utf-8")


def _decode_cursor(cursor_str: str | None) -> tuple[int | None, int]:
    """解析游标，返回 (cursor_epoch, offset)"""
    if not cursor_str:
        return None, 0
    try:
        payload = base64.urlsafe_b64decode(cursor_str.encode("utf-8")).decode("utf-8")
        data = json.loads(payload)
        return data.get("epoch"), int(data.get("offset", 0))
    except Exception:
        return None, 0


def _extract_highlight(text: str, query_term: str, window_size: int = 120) -> str:
    """从原文提取包含关键词的高亮摘要片段 (带 HTML 转义免疫 XSS，安全注入 mark 标签)"""
    if not text or not query_term:
        return html.escape(text[:window_size] if text else "")
    idx = text.lower().find(query_term.lower())
    if idx == -1:
        return html.escape(text[:window_size])
    start = max(0, idx - 40)
    end = min(len(text), idx + len(query_term) + 80)
    snippet = text[start:end]
    if start > 0:
        snippet = "..." + snippet
    if end < len(text):
        snippet = snippet + "..."
    escaped_snippet = html.escape(snippet)
    escaped_term = html.escape(query_term)
    pattern = re.compile(re.escape(escaped_term), re.IGNORECASE)
    return pattern.sub(lambda m: f"<mark>{m.group(0)}</mark>", escaped_snippet)


class ContentQuery:
    """全站统一内容检索与发现核心入口"""

    @classmethod
    def execute(cls, spec: QuerySpec, context: AccessContext | None = None) -> QueryResult:
        """
        执行全站统一内容检索与组合筛选：
        在单一 REPEATABLE READ READ ONLY 事务中完成匹配、排序、精确总数与分桶统计。
        """
        if context is None:
            context = AccessContext(mode=AccessMode.PUBLIC)

        page_size = max(1, min(spec.page_size, 50))
        effective_type_keys = _expand_type_keys(spec.type_keys)
        norm_author_slugs = sorted({str(s).strip().lower() for s in (spec.author_slugs or []) if str(s).strip()})
        norm_author_role = (spec.author_role or "").strip().lower() or None
        query_fp = compute_query_fingerprint(
            q=spec.q,
            search_fields=spec.search_fields,
            root_page_id=spec.root_page_id,
            tree_scope=spec.tree_scope,
            type_keys=effective_type_keys,
            date_from=spec.date_from,
            date_to=spec.date_to,
            sort=spec.sort,
            page_size=page_size,
            site_id=spec.site_id,
            tag_ids=spec.tag_ids,
            tag_mode=spec.tag_mode,
            expand=spec.expand,
            secondary=spec.secondary,
            extra_filters=spec.extra_filters,
            author_slugs=norm_author_slugs,
            author_role=norm_author_role,
        )

        # 快照事务状态机检查 (B-03)
        is_outer_testcase = False
        if connection.in_atomic_block:
            if all(getattr(b, "_from_testcase", False) for b in connection.atomic_blocks):
                is_outer_testcase = True
            elif getattr(connection, "_in_discovery_snapshot", False):
                # 嵌套在同一个快照事务中
                pass
            else:
                raise RuntimeError("ContentQuery cannot be called inside a foreign read-write atomic transaction block.")

        # 决定是否需要在本层开启事务与设置只读隔离级别
        should_manage_atomic = not connection.in_atomic_block
        atomic_ctx = transaction.atomic() if should_manage_atomic else transaction.atomic(savepoint=is_outer_testcase)

        with atomic_ctx:
            prev_snapshot_flag = getattr(connection, "_in_discovery_snapshot", False)
            connection._in_discovery_snapshot = True
            try:
                if connection.vendor == "postgresql" and should_manage_atomic and not is_outer_testcase:
                    try:
                        with connection.cursor() as cur:
                            cur.execute("SET LOCAL TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL statement_timeout = '2000ms';")
                    except Exception as exc:
                        logger.warning("Failed to set REPEATABLE READ isolation level: %s", exc)
                        raise

                return cls._execute_snapshot(spec, context, page_size, query_fp, effective_type_keys)
            finally:
                connection._in_discovery_snapshot = prev_snapshot_flag

    @classmethod
    def _execute_snapshot(
        cls,
        spec: QuerySpec,
        context: AccessContext,
        page_size: int,
        query_fp: str,
        effective_type_keys: list[str] | None = None,
    ) -> QueryResult:
        """在已确立的快照环境中执行真正的过滤、检索、排序与统计"""
        current_epoch = ContentDiscoveryEpoch.get_current_epoch_readonly()
        if effective_type_keys is None:
            effective_type_keys = _expand_type_keys(spec.type_keys)

        # 严格列表模式空类型白名单失败关闭（Fail-Closed）：
        # 无论是否带关键词（覆盖无搜索词与有搜索词双分支），绝不跳过类型过滤放开全站类型
        if spec.include_listing_scope and not effective_type_keys:
            empty_pagination = build_pagination_payload(
                mode="shallow_page",
                current_page=1,
                page_size=page_size,
                total_count=0,
                count_kind="exact",
                has_next=False,
                has_previous=False,
                next_cursor=None,
                previous_cursor=None,
            )
            empty_count_meta = build_count_meta(value=0, kind="exact")
            return QueryResult(
                items=[],
                total_count=0,
                facets={},
                archive_groups=[],
                next_cursor=None,
                previous_cursor=None,
                navigation_items=[],
                navigation_total_count=0,
                match_policy="filter_only" if not (spec.q or "").strip() else "tier_ranked",
                expansion_used=False,
                secondary_used=False,
                corpus_epoch=current_epoch,
                cursor_reset=False,
                pagination=empty_pagination,
                count_meta=empty_count_meta,
            )

        # 游标解析：双轨支持 v2 Keyset 游标与旧 Base64 Offset 游标
        is_keyset = spec.cursor is not None and spec.cursor.startswith("v2:")
        keyset_payload: dict[str, Any] | None = None
        cursor_reset = False
        offset = 0

        if is_keyset:
            valid_ks, ks_data, err = decode_keyset_cursor(spec.cursor, current_epoch, query_fp)
            if err == "reset":
                cursor_reset = True
            elif err == "invalid":
                raise ValueError("Invalid keyset cursor signature or format.")
            elif valid_ks:
                keyset_payload = ks_data
        else:
            c_epoch, c_offset = _decode_cursor(spec.cursor)
            offset = c_offset
            if spec.cursor is not None and c_epoch is not None and c_epoch != current_epoch:
                cursor_reset = True
                offset = 0

        # 1. 基础候选集与严格公开资格核验 (A-04 / B-03)
        candidates = PublishedSearchDocument.objects.filter(is_live=True, is_recycled=False)
        resolved_query_site = None
        if spec.site_id is not None:
            from wagtail.models import Site as QuerySite
            from discovery.detail_navigation import _get_nested_site_root_paths

            resolved_query_site = (
                QuerySite.objects.select_related("root_page")
                .filter(id=spec.site_id)
                .first()
            )
            site_root_path = (
                getattr(getattr(resolved_query_site, "root_page", None), "path", None)
                if resolved_query_site is not None
                else None
            )
            if not site_root_path:
                candidates = candidates.none()
            else:
                candidates = candidates.filter(site_id=spec.site_id, root_path__startswith=site_root_path)
                for nested_path in _get_nested_site_root_paths(resolved_query_site):
                    candidates = candidates.exclude(root_path__startswith=nested_path)

        candidates = apply_public_eligibility_filter(candidates, site=resolved_query_site)

        # 页面树层级范围过滤 (descendants / children / include_root)
        navigation_items: list[dict[str, Any]] = []
        navigation_total_count = 0
        root_doc = None
        resolved_root_path: str | None = None
        resolved_root_depth: int | None = None
        has_explicit_tree_scope = bool(spec.root_tree_path) and spec.root_tree_depth is not None

        if has_explicit_tree_scope:
            # 纯只读树范围（如文章 ?view=children）：严禁调用 project_page_to_discovery 写库
            resolved_root_path = str(spec.root_tree_path)
            resolved_root_depth = int(spec.root_tree_depth)
        elif spec.root_page_id:
            root_doc = PublishedSearchDocument.objects.filter(page_id=spec.root_page_id, is_live=True, is_recycled=False).first()
            if root_doc:
                resolved_root_path = root_doc.root_path
                resolved_root_depth = root_doc.depth
            elif spec.include_listing_scope:
                # 尝试为尚未初始投影的合法 live 页面生成副本
                from wagtail.models import Page
                from content_lifecycle.models import RecycleEntry

                db_page = Page.objects.filter(id=spec.root_page_id).first()
                is_db_recycled = bool(
                    getattr(db_page, "is_recycled", False)
                    or RecycleEntry.objects.filter(
                        page_id=spec.root_page_id,
                        status__in=["recycled", "restoring"],
                    ).exists()
                )
                if not db_page or not db_page.live or is_db_recycled:
                    raise Http404(f"Root listing page {spec.root_page_id} not found or not published.")
                if spec.allow_root_auto_project:
                    from discovery.projection import project_page_to_discovery
                    root_doc = project_page_to_discovery(db_page)
                    if root_doc:
                        resolved_root_path = root_doc.root_path
                        resolved_root_depth = root_doc.depth
                else:
                    # 只读模式禁用自动投影写库，直接回退读取 Page 表的 (path, depth)
                    resolved_root_path = db_page.path
                    resolved_root_depth = int(db_page.depth)

        if has_explicit_tree_scope or spec.root_page_id:
            if resolved_root_path and resolved_root_depth is not None:
                if spec.tree_scope == "children":
                    tree_q = Q(root_path__startswith=resolved_root_path, depth=resolved_root_depth + 1)
                else:
                    tree_q = Q(root_path__startswith=resolved_root_path, depth__gt=resolved_root_depth)
                if spec.include_root:
                    if spec.root_page_id:
                        tree_q |= Q(page_id=spec.root_page_id)
                    else:
                        tree_q |= Q(root_path=resolved_root_path, depth=resolved_root_depth)
                candidates = candidates.filter(tree_q)

                # D4-A: 获取直接子栏目导航项
                if spec.include_listing_scope:
                    from wagtail.models import Page as WagtailPage, Site as WagtailSite
                    from discovery.detail_navigation import _get_nested_site_root_paths
                    from discovery.registry import get_directory_index_type_keys

                    if spec.navigation_type_keys:
                        nav_type_keys = list(spec.navigation_type_keys)
                    elif has_explicit_tree_scope:
                        nav_type_keys = []
                    else:
                        nav_type_keys = get_directory_index_type_keys()
                    db_root_page = WagtailPage.objects.filter(id=spec.root_page_id).first() if spec.root_page_id else None
                    resolved_site = None
                    if spec.site_id is not None:
                        resolved_site = (
                            WagtailSite.objects.select_related("root_page")
                            .filter(id=spec.site_id)
                            .first()
                        )
                    if resolved_site is None and db_root_page is not None:
                        try:
                            resolved_site = db_root_page.get_site()
                        except Exception:
                            resolved_site = None

                    # 若同时存在 spec.site_id 与 root_page 归属站点且两者冲突，拒绝越权列举
                    site_conflict = False
                    if spec.site_id is not None and db_root_page is not None:
                        try:
                            page_site = db_root_page.get_site()
                            if page_site is not None and page_site.id != spec.site_id:
                                site_conflict = True
                        except Exception:
                            pass

                    if site_conflict or not nav_type_keys:
                        child_indexes_qs = PublishedSearchDocument.objects.none()
                    else:
                        child_indexes_qs = PublishedSearchDocument.objects.filter(
                            root_path__startswith=resolved_root_path,
                            depth=resolved_root_depth + 1,
                            type_key__in=nav_type_keys,
                            is_live=True,
                            is_recycled=False,
                        )
                        if resolved_site is not None and getattr(resolved_site, "root_page", None):
                            child_indexes_qs = child_indexes_qs.filter(
                                root_path__startswith=resolved_site.root_page.path
                            )
                            for nested_path in _get_nested_site_root_paths(resolved_site):
                                child_indexes_qs = child_indexes_qs.exclude(
                                    root_path__startswith=nested_path
                                )
                        child_indexes_qs = apply_public_eligibility_filter(child_indexes_qs).order_by(
                            "title", "page_id"
                        )

                    child_indexes = list(child_indexes_qs[:50])
                    navigation_total_count = (
                        len(child_indexes)
                        if len(child_indexes) < 50
                        else child_indexes_qs.count()
                    )
                    navigation_items = [
                        {
                            "page_id": c.page_id,
                            "title": c.title,
                            "url": c.url_path,
                            "summary": c.summary,
                            "extra_data": c.extra_data,
                            "cover_url": _resolve_cover_url(c.extra_data),
                        }
                        for c in child_indexes
                    ]
            else:
                candidates = candidates.none()

        # 单页面过滤
        if spec.page_id:
            candidates = candidates.filter(page_id=spec.page_id)

        # 标签过滤 (ANY / ALL)
        if spec.tag_ids:
            if spec.tag_mode == "ALL":
                for tid in spec.tag_ids:
                    candidates = candidates.filter(search_tags__tag_id=tid)
            else:
                candidates = candidates.filter(search_tags__tag_id__in=spec.tag_ids).distinct()

        # 作者与同一关系行贡献角色过滤 (Exists 绝不将合著文章扩成多行)
        norm_author_slugs = sorted({str(s).strip().lower() for s in (spec.author_slugs or []) if str(s).strip()})
        norm_author_role = (spec.author_role or "").strip().lower() or None
        if norm_author_slugs or norm_author_role:
            candidates = candidates.filter(authored_on__lte=timezone.localdate())
            author_rows = PublishedSearchAuthor.objects.filter(document_id=OuterRef("pk"))
            if norm_author_slugs:
                author_rows = author_rows.filter(author_slug__in=norm_author_slugs)
            if norm_author_role:
                role_codes = roles_for_filter_key(norm_author_role)
                if role_codes:
                    author_rows = author_rows.filter(role__in=role_codes)
                else:
                    author_rows = author_rows.none()
            candidates = candidates.filter(Exists(author_rows))

        # 日期过滤 (闭区间)
        if spec.year:
            candidates = candidates.filter(authored_on__year=spec.year)
        if spec.month:
            candidates = candidates.filter(authored_on__month=spec.month)
        if spec.date_from:
            candidates = candidates.filter(authored_on__gte=spec.date_from)
        if spec.date_to:
            candidates = candidates.filter(authored_on__lte=spec.date_to)

        # 专属业务筛选器过滤 (A-03)
        if spec.extra_filters:
            for f_param, f_val in spec.extra_filters.items():
                if f_val is not None and str(f_val).strip():
                    from discovery.listing.registry import _FILTER_REGISTRY
                    matched_filter = None
                    for filter_def in _FILTER_REGISTRY.values():
                        if filter_def.query_param == f_param:
                            matched_filter = filter_def
                            break
                    if matched_filter:
                        candidates = matched_filter.apply_filter(candidates, f_val)
                    else:
                        candidates = candidates.filter(**{f"extra_data__{f_param}": f_val})

        # 2. 搜索模式判定与执行
        raw_q = (spec.q or "").strip()
        match_mode = "FILTER"
        expansion_used = False
        secondary_used = False
        matched_doc_ids: list[int] = []
        doc_tier_map: dict[int, int] = {}  # doc_id -> match_tier (A=0, B=1, C=2, FILTER=0)
        doc_item_mode_map: dict[int, str] = {}

        if not raw_q:
            # 无关键词：纯 FILTER 模式 (先计算跨类型分桶统计，再按 type_keys 切片，BLK-03 / R04)
            facets_data = (
                compute_facets(candidates, spec.facets, active_author_role=norm_author_role)
                if (spec.compute_facets_flag and spec.facets)
                else {}
            )
            archive_data = compute_archive_groups(candidates) if (not spec.include_listing_scope and spec.count_mode == "exact") else []

            # 应用当前选中的类型过滤
            filtered_candidates = candidates
            if effective_type_keys:
                filtered_candidates = filtered_candidates.filter(type_key__in=effective_type_keys)
            elif spec.include_listing_scope:
                filtered_candidates = filtered_candidates.none()

            match_mode = "FILTER"
            if spec.count_mode == "bounded":
                probe_count = filtered_candidates.order_by().values_list("id", flat=True)[: COUNT_PROBE_LIMIT + 1].count()
                if probe_count <= COUNT_PROBE_LIMIT:
                    total_count = probe_count
                    count_kind = "exact"
                else:
                    can_use_summary = (
                        not spec.tag_ids
                        and not norm_author_slugs
                        and not norm_author_role
                        and not spec.root_page_id
                        and not spec.root_tree_path
                        and not spec.page_id
                        and not spec.year
                        and not spec.month
                        and not spec.extra_filters
                    )
                    summary_val = (
                        try_summary_count_from_archive_daily(
                            site_id=spec.site_id,
                            type_keys=effective_type_keys,
                            date_from=spec.date_from,
                            date_to=spec.date_to,
                        )
                        if can_use_summary
                        else None
                    )
                    if summary_val is not None:
                        total_count = summary_val
                        count_kind = "summary"
                    else:
                        total_count = COUNT_PROBE_LIMIT
                        count_kind = "lower_bound"
            else:
                total_count = filtered_candidates.count()
                count_kind = "exact"

            if spec.sort == "authored_asc":
                ordered_qs = filtered_candidates.order_by("authored_on", "page_id").prefetch_related("search_tags")
                reverse_qs = filtered_candidates.order_by("-authored_on", "-page_id").prefetch_related("search_tags")
            else:
                ordered_qs = filtered_candidates.order_by("-authored_on", "-page_id").prefetch_related("search_tags")
                reverse_qs = filtered_candidates.order_by("authored_on", "page_id").prefetch_related("search_tags")

            # 双向 Keyset / 日期定位 / 浅页直跳分页
            page_mode = "shallow_page"
            current_page: int | None = 1
            has_more = False
            has_prev = False

            if is_keyset and keyset_payload:
                page_mode = "cursor"
                current_page = None
                bound_ao = date.fromisoformat(keyset_payload["ao"])
                bound_pid = keyset_payload["pid"]
                ks_dir = keyset_payload.get("dir", "next")

                if spec.sort == "authored_asc":
                    if ks_dir == "prev":
                        back_qs = reverse_qs.filter(
                            Q(authored_on__lt=bound_ao) | Q(authored_on=bound_ao, page_id__lt=bound_pid)
                        )
                        paged_docs = list(back_qs[: page_size + 1])
                        has_prev = len(paged_docs) > page_size
                        items_to_render = list(reversed(paged_docs[:page_size]))
                        has_more = bool(items_to_render) and ordered_qs.filter(
                            Q(authored_on__gt=items_to_render[-1].authored_on)
                            | Q(authored_on=items_to_render[-1].authored_on, page_id__gt=items_to_render[-1].page_id)
                        ).exists()
                    else:
                        fwd_qs = ordered_qs.filter(
                            Q(authored_on__gt=bound_ao) | Q(authored_on=bound_ao, page_id__gt=bound_pid)
                        )
                        paged_docs = list(fwd_qs[: page_size + 1])
                        has_more = len(paged_docs) > page_size
                        items_to_render = paged_docs[:page_size]
                        has_prev = bool(items_to_render) and reverse_qs.filter(
                            Q(authored_on__lt=items_to_render[0].authored_on)
                            | Q(authored_on=items_to_render[0].authored_on, page_id__lt=items_to_render[0].page_id)
                        ).exists()
                else:
                    if ks_dir == "prev":
                        back_qs = reverse_qs.filter(
                            Q(authored_on__gt=bound_ao) | Q(authored_on=bound_ao, page_id__gt=bound_pid)
                        )
                        paged_docs = list(back_qs[: page_size + 1])
                        has_prev = len(paged_docs) > page_size
                        items_to_render = list(reversed(paged_docs[:page_size]))
                        has_more = bool(items_to_render) and ordered_qs.filter(
                            Q(authored_on__lt=items_to_render[-1].authored_on)
                            | Q(authored_on=items_to_render[-1].authored_on, page_id__lt=items_to_render[-1].page_id)
                        ).exists()
                    else:
                        fwd_qs = ordered_qs.filter(
                            Q(authored_on__lt=bound_ao) | Q(authored_on=bound_ao, page_id__lt=bound_pid)
                        )
                        paged_docs = list(fwd_qs[: page_size + 1])
                        has_more = len(paged_docs) > page_size
                        items_to_render = paged_docs[:page_size]
                        has_prev = bool(items_to_render) and reverse_qs.filter(
                            Q(authored_on__gt=items_to_render[0].authored_on)
                            | Q(authored_on=items_to_render[0].authored_on, page_id__gt=items_to_render[0].page_id)
                        ).exists()
            elif not cursor_reset and spec.seek_direction == "oldest":
                page_mode = "oldest"
                current_page = None
                paged_docs = list(reverse_qs[: page_size + 1])
                has_prev = len(paged_docs) > page_size
                items_to_render = list(reversed(paged_docs[:page_size]))
                has_more = False
            elif not cursor_reset and spec.seek_date is not None:
                page_mode = "seek_date"
                current_page = None
                if spec.sort == "authored_asc":
                    seek_qs = ordered_qs.filter(authored_on__gte=spec.seek_date)
                    paged_docs = list(seek_qs[: page_size + 1])
                    has_more = len(paged_docs) > page_size
                    items_to_render = paged_docs[:page_size]
                    has_prev = bool(items_to_render) and reverse_qs.filter(
                        Q(authored_on__lt=items_to_render[0].authored_on)
                        | Q(authored_on=items_to_render[0].authored_on, page_id__lt=items_to_render[0].page_id)
                    ).exists()
                else:
                    seek_qs = ordered_qs.filter(authored_on__lte=spec.seek_date)
                    paged_docs = list(seek_qs[: page_size + 1])
                    has_more = len(paged_docs) > page_size
                    items_to_render = paged_docs[:page_size]
                    has_prev = bool(items_to_render) and reverse_qs.filter(
                        Q(authored_on__gt=items_to_render[0].authored_on)
                        | Q(authored_on=items_to_render[0].authored_on, page_id__gt=items_to_render[0].page_id)
                    ).exists()
            elif not cursor_reset and spec.page is not None:
                max_jump_page = compute_max_jump_page(page_size)
                if spec.page > max_jump_page:
                    raise PageWindowExceededError(spec.page, max_jump_page)
                page_mode = "shallow_page"
                current_page = max(1, spec.page)
                shallow_offset = (current_page - 1) * page_size
                paged_docs = list(ordered_qs[shallow_offset : shallow_offset + page_size + 1])
                has_more = len(paged_docs) > page_size
                items_to_render = paged_docs[:page_size]
                has_prev = current_page > 1
            else:
                if offset > 0 and spec.count_mode == "bounded":
                    max_jump_page = compute_max_jump_page(page_size)
                    derived_page = (offset // page_size) + 1
                    if derived_page > max_jump_page:
                        raise PageWindowExceededError(derived_page, max_jump_page)
                    current_page = derived_page
                else:
                    current_page = (offset // page_size) + 1 if offset >= 0 else 1
                paged_docs = list(ordered_qs[offset : offset + page_size + 1])
                has_more = len(paged_docs) > page_size
                items_to_render = paged_docs[:page_size]
                has_prev = offset > 0

            authors_map, pv_map = _enrich_listing_cards_metadata(
                items_to_render,
                site_id=spec.site_id,
            )
            child_counts_map = count_public_direct_children_for_docs(
                items_to_render,
                site=resolved_query_site,
            )
            items = [
                SearchResultItem(
                    page_id=doc.page_id,
                    effective_revision_id=doc.effective_revision_id,
                    type_key=doc.type_key,
                    title=doc.title,
                    url=doc.url_path,
                    authored_on=doc.authored_on,
                    summary=doc.summary,
                    match_mode="FILTER",
                    score_key=0,
                    tags=[
                        {"id": t.tag_id, "name": t.tag_name, "slug": t.tag_slug}
                        for t in doc.search_tags.all()
                    ],
                    column_metadata=doc.extra_data,
                    cover_url=_resolve_cover_url(doc.extra_data),
                    authors=authors_map.get(doc.id, []),
                    view_count=pv_map.get(doc.page_id) if (pv_map is not None and doc.page_id in pv_map) else None,
                    direct_child_count=child_counts_map.get(doc.page_id, (0, ""))[0],
                    direct_child_count_label=child_counts_map.get(doc.page_id, (0, ""))[1],
                    type_label=get_type_display_label(doc.type_key),
                )
                for doc in items_to_render
            ]

            next_cursor = None
            previous_cursor = None
            if has_more and items_to_render:
                last_doc = items_to_render[-1]
                if is_keyset or spec.include_listing_scope or spec.count_mode == "bounded" or spec.use_keyset:
                    next_cursor = encode_keyset_cursor(
                        epoch=current_epoch,
                        direction="next",
                        tier_rank=TIER_RANK_FILTER,
                        score_key=0,
                        authored_on=last_doc.authored_on,
                        page_id=last_doc.page_id,
                        fingerprint=query_fp,
                    )
                else:
                    next_cursor = _encode_cursor(current_epoch, offset + page_size)

            if (is_keyset and keyset_payload) or offset > 0:
                pass
            if has_prev:
                if items_to_render:
                    first_doc = items_to_render[0]
                    if is_keyset or spec.include_listing_scope or spec.count_mode == "bounded" or spec.use_keyset:
                        previous_cursor = encode_keyset_cursor(
                            epoch=current_epoch,
                            direction="prev",
                            tier_rank=TIER_RANK_FILTER,
                            score_key=0,
                            authored_on=first_doc.authored_on,
                            page_id=first_doc.page_id,
                            fingerprint=query_fp,
                        )
                    else:
                        previous_cursor = _encode_cursor(current_epoch, max(0, offset - page_size))

            pagination_payload = build_pagination_payload(
                mode=page_mode,
                current_page=current_page,
                page_size=page_size,
                total_count=total_count,
                count_kind=count_kind,
                has_next=has_more,
                has_previous=has_prev,
                next_cursor=next_cursor,
                previous_cursor=previous_cursor,
            )
            count_meta = build_count_meta(value=total_count, kind=count_kind)

            return QueryResult(
                items=items,
                total_count=total_count,
                facets=facets_data,
                archive_groups=archive_data,
                next_cursor=next_cursor,
                previous_cursor=previous_cursor,
                navigation_items=navigation_items,
                navigation_total_count=navigation_total_count,
                match_policy="filter_only",
                expansion_used=False,
                secondary_used=False,
                corpus_epoch=current_epoch,
                cursor_reset=cursor_reset,
                pagination=pagination_payload,
                count_meta=count_meta,
            )

        # 有关键词检索：落实 SEARCH-MODE-02 规则
        norm_q = normalize_text(raw_q)
        prot_q = protect_tech_terms(norm_q)

        # Step 1: 优先检查模式 A（连续原句匹配）
        chunks_A_qs = PublishedSearchChunk.objects.filter(document__in=candidates)
        if spec.search_fields == "title":
            chunks_A_qs = chunks_A_qs.filter(field_name="title")

        chunks_A = chunks_A_qs.filter(
            Q(normalized_text__contains=norm_q) | Q(normalized_text__contains=prot_q)
        )
        doc_ids_A = list(chunks_A.values_list("document_id", flat=True).distinct())
        count_A = len(doc_ids_A)

        if count_A >= 5:
            match_mode = "A"
            secondary_used = False
            matched_doc_ids = doc_ids_A
            for did in doc_ids_A:
                doc_tier_map[did] = 0
                doc_item_mode_map[did] = "A"
        elif 1 <= count_A < 5:
            match_mode = "A"
            if spec.secondary == "words":
                secondary_used = True
                for did in doc_ids_A:
                    doc_tier_map[did] = 0
                    doc_item_mode_map[did] = "A"
                terms = tokenize_text(norm_q) or [norm_q]
                doc_ids_B_extra = cls._match_mode_b_doc_ids(
                    candidates.exclude(id__in=doc_ids_A), terms, spec.search_fields
                )
                for did in doc_ids_B_extra:
                    doc_tier_map[did] = 1
                    doc_item_mode_map[did] = "B"
                matched_doc_ids = doc_ids_A + doc_ids_B_extra
            else:
                secondary_used = False
                matched_doc_ids = doc_ids_A
                for did in doc_ids_A:
                    doc_tier_map[did] = 0
                    doc_item_mode_map[did] = "A"
        else:
            # 模式 A 命中 0 条：自动转入模式 B
            terms = tokenize_text(norm_q) or [norm_q]
            doc_ids_B = cls._match_mode_b_doc_ids(candidates, terms, spec.search_fields)
            count_B = len(doc_ids_B)
            for did in doc_ids_B:
                doc_tier_map[did] = 1
                doc_item_mode_map[did] = "B"

            doc_ids_C_extra: list[int] = []
            if count_B < 10 and spec.expand != "off":
                concept_groups, exp_used = expand_terms(terms)
                if exp_used:
                    all_doc_ids_C = cls._match_mode_c_doc_ids(candidates, concept_groups, spec.search_fields)
                    doc_ids_C_extra = [did for did in all_doc_ids_C if did not in doc_ids_B]
                    if doc_ids_C_extra:
                        expansion_used = True
                        for did in doc_ids_C_extra:
                            doc_tier_map[did] = 2
                            doc_item_mode_map[did] = "C"

            matched_doc_ids = doc_ids_B + doc_ids_C_extra
            match_mode = "B" if doc_ids_B else ("C" if doc_ids_C_extra else "B")

        # 3. 排序与分桶统计 (跨类型先算分桶，再按 type_keys 切片，BLK-03 / R04)
        matched_docs_qs = PublishedSearchDocument.objects.filter(id__in=matched_doc_ids).prefetch_related(
            "search_tags", "chunks"
        )
        doc_dict = {d.id: d for d in matched_docs_qs}

        # 先在跨类型全集上计算 facets 与归档统计
        final_hit_qs = PublishedSearchDocument.objects.filter(id__in=matched_doc_ids)
        facets_data = (
            compute_facets(final_hit_qs, spec.facets, active_author_role=norm_author_role)
            if (spec.compute_facets_flag and spec.facets)
            else {}
        )
        archive_data = compute_archive_groups(final_hit_qs) if (not spec.include_listing_scope and spec.count_mode == "exact") else []

        # 过滤当前选中的类型
        if effective_type_keys:
            matched_doc_ids = [
                did for did in matched_doc_ids
                if doc_dict.get(did) and doc_dict[did].type_key in effective_type_keys
            ]
        elif spec.include_listing_scope:
            matched_doc_ids = []

        # 严格等级优先排序：match_tier ASC -> authored_on DESC -> page_id DESC
        sort_direction = -1 if spec.sort != "authored_asc" else 1

        def sort_key(doc_id: int):
            tier = doc_tier_map.get(doc_id, 0)
            doc = doc_dict.get(doc_id)
            if not doc:
                return (tier, 0, 0)
            return (tier, doc.authored_on.toordinal() * sort_direction, doc.page_id * sort_direction)

        sorted_doc_ids = sorted(matched_doc_ids, key=sort_key)
        total_count = len(sorted_doc_ids)
        count_kind = "exact"

        # 双向 Keyset / 浅页直跳 / 日期定位
        kw_mode = "shallow_page"
        kw_page: int | None = 1
        has_more = False
        has_prev = False

        if is_keyset and keyset_payload:
            kw_mode = "cursor"
            kw_page = None
            bound_tr = keyset_payload["tr"]
            bound_sk = keyset_payload["sk"]
            bound_ao = date.fromisoformat(keyset_payload["ao"])
            bound_pid = keyset_payload["pid"]
            ks_dir = keyset_payload.get("dir", "next")
            filtered_ids = []
            for did in sorted_doc_ids:
                doc = doc_dict.get(did)
                if not doc:
                    continue
                t_rank = MATCH_MODE_TO_TIER_RANK.get(doc_item_mode_map.get(did, "FILTER"), 3)
                s_key = 100 - doc_tier_map.get(did, 0) * 20
                row_tuple = (t_rank, s_key, doc.authored_on, doc.page_id)
                bound_tuple = (bound_tr, bound_sk, bound_ao, bound_pid)
                if compare_keyset_order(row_tuple, bound_tuple, sort=spec.sort, direction=ks_dir):
                    filtered_ids.append(did)
            if ks_dir == "prev":
                has_prev = len(filtered_ids) > page_size
                items_ids = filtered_ids[-page_size:]
                has_more = len(sorted_doc_ids) > len(filtered_ids)
            else:
                has_more = len(filtered_ids) > page_size
                items_ids = filtered_ids[:page_size]
                has_prev = len(sorted_doc_ids) > len(filtered_ids)
        elif not cursor_reset and spec.seek_direction == "oldest":
            kw_mode = "oldest"
            kw_page = None
            items_ids = sorted_doc_ids[-page_size:] if sorted_doc_ids else []
            has_prev = len(sorted_doc_ids) > len(items_ids)
            has_more = False
        elif not cursor_reset and spec.seek_date is not None:
            kw_mode = "seek_date"
            kw_page = None
            seek_ids = []
            for did in sorted_doc_ids:
                doc = doc_dict.get(did)
                if not doc:
                    continue
                if spec.sort == "authored_asc":
                    if doc.authored_on >= spec.seek_date:
                        seek_ids.append(did)
                else:
                    if doc.authored_on <= spec.seek_date:
                        seek_ids.append(did)
            items_ids = seek_ids[:page_size]
            has_more = len(seek_ids) > page_size
            has_prev = bool(items_ids) and sorted_doc_ids.index(items_ids[0]) > 0
        elif not cursor_reset and spec.page is not None:
            max_jump_page = compute_max_jump_page(page_size)
            if spec.page > max_jump_page:
                raise PageWindowExceededError(spec.page, max_jump_page)
            kw_mode = "shallow_page"
            kw_page = max(1, spec.page)
            kw_offset = (kw_page - 1) * page_size
            paged_ids = sorted_doc_ids[kw_offset : kw_offset + page_size + 1]
            has_more = len(paged_ids) > page_size
            items_ids = paged_ids[:page_size]
            has_prev = kw_page > 1
        else:
            kw_page = (offset // page_size) + 1 if offset >= 0 else 1
            paged_ids = sorted_doc_ids[offset : offset + page_size + 1]
            has_more = len(paged_ids) > page_size
            items_ids = paged_ids[:page_size]
            has_prev = offset > 0
        paged_docs = [doc_dict[did] for did in items_ids if did in doc_dict]

        # 4. 生成展示项与高亮
        authors_map, pv_map = _enrich_listing_cards_metadata(
            paged_docs,
            site_id=spec.site_id,
        )
        child_counts_map = count_public_direct_children_for_docs(
            paged_docs,
            site=resolved_query_site,
        )
        items: list[SearchResultItem] = []
        for doc in paged_docs:
            item_mode = doc_item_mode_map.get(doc.id, match_mode)
            chunks_list = list(doc.chunks.all())
            if spec.search_fields == "title":
                chunks_list = [c for c in chunks_list if c.field_name == "title"]
            first_chunk = chunks_list[0] if chunks_list else None
            chunk_text = first_chunk.normalized_text if first_chunk else doc.summary
            highlight_snippet = _extract_highlight(chunk_text, norm_q)

            items.append(
                SearchResultItem(
                    page_id=doc.page_id,
                    effective_revision_id=doc.effective_revision_id,
                    type_key=doc.type_key,
                    title=doc.title,
                    url=doc.url_path,
                    authored_on=doc.authored_on,
                    summary=doc.summary,
                    highlights=[{"snippet": highlight_snippet, "term": norm_q}],
                    match_mode=item_mode,
                    score_key=100 - doc_tier_map.get(doc.id, 0) * 20,
                    tags=[
                        {"id": t.tag_id, "name": t.tag_name, "slug": t.tag_slug}
                        for t in doc.search_tags.all()
                    ],
                    column_metadata=doc.extra_data,
                    cover_url=_resolve_cover_url(doc.extra_data),
                    authors=authors_map.get(doc.id, []),
                    view_count=pv_map.get(doc.page_id) if (pv_map is not None and doc.page_id in pv_map) else None,
                    direct_child_count=child_counts_map.get(doc.page_id, (0, ""))[0],
                    direct_child_count_label=child_counts_map.get(doc.page_id, (0, ""))[1],
                    type_label=get_type_display_label(doc.type_key),
                )
            )

        next_cursor = None
        previous_cursor = None
        if has_more and items:
            last_item = items[-1]
            last_mode = last_item.match_mode
            t_rank = MATCH_MODE_TO_TIER_RANK.get(last_mode, 3)
            if is_keyset or spec.include_listing_scope or spec.count_mode == "bounded" or spec.use_keyset:
                next_cursor = encode_keyset_cursor(
                    epoch=current_epoch,
                    direction="next",
                    tier_rank=t_rank,
                    score_key=last_item.score_key,
                    authored_on=last_item.authored_on,
                    page_id=last_item.page_id,
                    fingerprint=query_fp,
                )
            else:
                next_cursor = _encode_cursor(current_epoch, offset + page_size)

        if (is_keyset and keyset_payload) or offset > 0:
            pass
        if has_prev:
            if items:
                first_item = items[0]
                first_mode = first_item.match_mode
                f_tr = MATCH_MODE_TO_TIER_RANK.get(first_mode, 3)
                if is_keyset or spec.include_listing_scope or spec.count_mode == "bounded" or spec.use_keyset:
                    previous_cursor = encode_keyset_cursor(
                        epoch=current_epoch,
                        direction="prev",
                        tier_rank=f_tr,
                        score_key=first_item.score_key,
                        authored_on=first_item.authored_on,
                        page_id=first_item.page_id,
                        fingerprint=query_fp,
                    )
                else:
                    previous_cursor = _encode_cursor(current_epoch, max(0, offset - page_size))

        kw_pagination = build_pagination_payload(
            mode=kw_mode,
            current_page=kw_page,
            page_size=page_size,
            total_count=total_count,
            count_kind=count_kind,
            has_next=has_more,
            has_previous=has_prev,
            next_cursor=next_cursor,
            previous_cursor=previous_cursor,
        )
        kw_count_meta = build_count_meta(value=total_count, kind=count_kind)

        return QueryResult(
            items=items,
            total_count=total_count,
            facets=facets_data,
            archive_groups=archive_data,
            next_cursor=next_cursor,
            previous_cursor=previous_cursor,
            navigation_items=navigation_items,
            navigation_total_count=navigation_total_count,
            match_policy="tier_ranked",
            expansion_used=expansion_used,
            secondary_used=secondary_used,
            corpus_epoch=current_epoch,
            cursor_reset=cursor_reset,
            pagination=kw_pagination,
            count_meta=kw_count_meta,
        )

    @classmethod
    def _match_mode_b_doc_ids(cls, qs, terms: list[str], search_fields: str = "all") -> list[int]:
        """模式 B 匹配：所有必需词元组间严格 AND 命中"""
        if not terms:
            return list(qs.values_list("id", flat=True))

        current_matched_ids: set[int] | None = None

        for term in terms:
            t_norm = term.strip()
            if not t_norm:
                continue
            chunk_qs = PublishedSearchChunk.objects.filter(document__in=qs)
            if search_fields == "title":
                chunk_qs = chunk_qs.filter(field_name="title")

            chunk_q = Q(normalized_text__contains=t_norm)
            if connection.vendor == "postgresql":
                chunk_q = Q(search_vector=SearchQuery(t_norm, config="simple"))

            hit_doc_ids = set(
                chunk_qs.filter(chunk_q).values_list("document_id", flat=True).distinct()
            )

            if current_matched_ids is None:
                current_matched_ids = hit_doc_ids
            else:
                current_matched_ids &= hit_doc_ids

            if not current_matched_ids:
                return []

        return list(current_matched_ids or [])

    @classmethod
    def _match_mode_c_doc_ids(cls, qs, concept_groups: list[list[str]], search_fields: str = "all") -> list[int]:
        """模式 C 匹配：每个概念组内部为 OR，概念组之间为 AND"""
        if not concept_groups:
            return list(qs.values_list("id", flat=True))

        current_matched_ids: set[int] | None = None

        for group in concept_groups:
            group_q = Q()
            for word in group:
                w = word.strip()
                if not w:
                    continue
                term_q = Q(normalized_text__contains=w)
                if connection.vendor == "postgresql":
                    term_q = Q(search_vector=SearchQuery(w, config="simple"))
                group_q |= term_q

            chunk_qs = PublishedSearchChunk.objects.filter(document__in=qs)
            if search_fields == "title":
                chunk_qs = chunk_qs.filter(field_name="title")

            hit_doc_ids = set(
                chunk_qs.filter(group_q).values_list("document_id", flat=True).distinct()
            )

            if current_matched_ids is None:
                current_matched_ids = hit_doc_ids
            else:
                current_matched_ids &= hit_doc_ids

            if not current_matched_ids:
                return []

        return list(current_matched_ids or [])
