"""公开文章的批量资格查询；只读取 PostgreSQL，不加载外置正文。"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from django.core.exceptions import DisallowedHost
from django.db import DatabaseError
from django.db.models import Exists, QuerySet
from django.utils import timezone
from wagtail.models import Page, Site

from content_lifecycle.public_access import get_public_blocked_page_ids, resolve_public_site_for_request
from discovery.eligibility import get_safe_public_page_url, matching_live_projection_page
from discovery.models import PublishedSearchDocument
from discovery.registry import get_archive_enabled_type_keys

MAX_PUBLIC_ARTICLE_IDS = 50


@dataclass(frozen=True)
class PublicArticleDTO:
    page_id: int
    revision_id: int
    title: str
    url: str
    authored_on: date


def public_article_candidates(*, site: Site, today: date) -> QuerySet:
    """返回可继续组合的投影候选；使用前还必须批量核验祖先、权限和 URL。"""
    root_path = site.root_page.path
    if not root_path:
        return PublishedSearchDocument.objects.none()
    return PublishedSearchDocument.objects.filter(
        Exists(matching_live_projection_page()),
        site_id=site.pk,
        index_generation=1,
        is_live=True,
        is_recycled=False,
        root_path__startswith=root_path,
        authored_on__lte=today,
        type_key__in=get_archive_enabled_type_keys(),
    )


def _request_site(request, *, page=None) -> Site | None:
    if request is None:
        return None
    try:
        request.get_host()
        return resolve_public_site_for_request(request, page=page, exact_port=True)
    except DisallowedHost:
        return None


def _resolve_site_articles(*, request, site: Site, page_ids: Iterable[int]) -> dict[int, PublicArticleDTO]:
    try:
        rows = list(
            public_article_candidates(site=site, today=timezone.localdate())
            .filter(page_id__in=page_ids)
            .values_list("page_id", "effective_revision_id", "root_path", "depth", "authored_on")
        )
        if not rows:
            return {}
        blocked = get_public_blocked_page_ids(((pid, path) for pid, _, path, _, _ in rows), site=site)
        # 只取本批次通过资格核验的基础 Page；再比对版本与路径，避免使用已变化的路由。
        pages = Page.objects.filter(live=True, alias_of_id__isnull=True).in_bulk(
            [pid for pid, *_ in rows if pid not in blocked]
        )
        articles = {}
        for pid, revision_id, path, depth, authored_on in rows:
            page = pages.get(pid)
            if page is None or (page.live_revision_id, page.path, page.depth) != (revision_id, path, depth):
                continue
            url = get_safe_public_page_url(page, site, request)
            if url:
                articles[pid] = PublicArticleDTO(pid, page.live_revision_id, page.title, url, authored_on)
        return articles
    except DatabaseError:
        return {}


def resolve_public_articles(*, request, page_ids: Iterable[int]) -> dict[int, PublicArticleDTO]:
    """只检查按输入顺序去重后的前 50 个有效 ID；忽略无效或不可公开的 ID。"""
    ids = set()
    for page_id in page_ids:
        # page_id 对应 SQL IntegerField；排除 bool、字符串和超出字段范围的数字。
        if type(page_id) is int and 0 < page_id <= 2**31 - 1:
            ids.add(page_id)
            if len(ids) == MAX_PUBLIC_ARTICLE_IDS:
                break
    if not ids:
        return {}
    site = _request_site(request)
    return _resolve_site_articles(request=request, site=site, page_ids=ids) if site is not None else {}


def build_public_reading_context(page, request, *, is_preview: bool) -> dict:
    """仅为正常公开详情输出阅读存储所需的正式版本标识。"""
    disabled = {"enabled": False, "site_id": None, "page_id": None, "revision_id": None}
    if (
        is_preview
        or getattr(page, "is_preview", False)
        or not getattr(page, "pk", None)
        or not getattr(page, "live", False)
        or not getattr(page, "live_revision_id", None)
        or getattr(page, "is_recycled", False)
        or getattr(page, "alias_of_id", None) is not None
    ):
        return disabled
    site = _request_site(request, page=page)
    if site is None:
        return disabled
    article = _resolve_site_articles(request=request, site=site, page_ids=(page.pk,)).get(page.pk)
    if article is None or article.revision_id != page.live_revision_id:
        return disabled
    return {"enabled": True, "site_id": site.pk, "page_id": page.pk, "revision_id": page.live_revision_id}
