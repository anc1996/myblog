"""
全站内容发现与列表公开资格核验服务 (Eligibility)。

落实 RFC 规范：
1. 单次 SQL 关联核验：通过 Exists(OuterRef) 校验 wagtailcore_page 是否为 live=True、非 alias、非回收；
2. 祖先路径穿透排除：若当前栏目子树下存在已回收 (RecycleEntry) 或受限 (PageViewRestriction) 的中间祖先，
   统一在数据库端以 ~Q(root_path__startswith=bad_path) 批量剔除，防止权限穿透或回收节点泄漏；
3. 纯只读 SQL 集合操作，绝不触发外部网络 IO 或实例化业务 Page 模型。
"""

from urllib.parse import unquote, urlsplit

from django.apps import apps
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.db.models.functions import Length
from django.urls import NoReverseMatch
from wagtail.models import Page, PageViewRestriction, Site

from content_lifecycle.models import CustomBasePage, RecycleEntry
from content_lifecycle.public_access import get_public_blocked_path_prefixes


def matching_live_projection_page() -> QuerySet:
    """关联正式发布投影，只接受与当前 Wagtail 页面版本和树位置一致的记录。"""
    return Page.objects.filter(
        pk=OuterRef("page_id"),
        live=True,
        alias_of_id__isnull=True,
        live_revision_id=OuterRef("effective_revision_id"),
        path=OuterRef("root_path"),
        depth=OuterRef("depth"),
    )


def get_safe_public_page_url(page: Page, site: Site, cache_object) -> str:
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


def _without_public_blockers(pages: QuerySet) -> QuerySet:
    """同时核验回收快照和具体页面表的回收标记，不实例化业务页面。"""
    pages = pages.filter(
        ~Exists(PageViewRestriction.objects.filter(page_id=OuterRef("pk"))),
        ~Exists(RecycleEntry.objects.filter(page_id=OuterRef("pk"), status__in=("recycled", "restoring"))),
    )
    for model in apps.get_models():
        if issubclass(model, CustomBasePage) and not model._meta.proxy:
            pages = pages.filter(~Exists(model.objects.filter(pk=OuterRef("pk"), is_recycled=True)))
    return pages


def apply_public_eligibility_filter(
    candidates: QuerySet,
    *,
    site: Site | None = None,
    direct_parent_path: str | None = None,
    request=None,
) -> QuerySet:
    """
    对 PublishedSearchDocument 候选集施加严格的公开资格过滤。
    仅保留当前在 PostgreSQL 中 live=True、非别名、路径与深度匹配的正式发布页面，
    并剔除被已回收、未发布祖先或私有受限祖先阻断的内容。
    传入 direct_parent_path 时，限定为 site 内同一父页的直接子页。
    """
    # 1. 联合校验当前 Wagtail Page 实体状态与生效版本 (BLK-02)
    valid_page_exists = matching_live_projection_page()
    qs = candidates.filter(index_generation=1)

    if direct_parent_path is not None:
        # 同父的候选共享一条祖先链；只查这几个精确路径，不扫描全站的权限、回收或别名表。
        step = Page.steplen
        site_root = site.root_page.path if site is not None else ""
        if not site_root or not direct_parent_path.startswith(site_root) or len(direct_parent_path) % step:
            return qs.none()
        ancestor_paths = tuple(direct_parent_path[:end] for end in range(step, len(direct_parent_path) + 1, step))
        public_ancestors = _without_public_blockers(Page.objects.filter(
            path__in=ancestor_paths, live=True, alias_of_id__isnull=True,
        )).order_by().values_list("path", flat=True)
        if set(public_ancestors) != set(ancestor_paths):
            return qs.none()

        # 子站根要么是共用祖先（比当前站根更深），要么恰好就是候选自身。
        nested_ancestor_paths = tuple(path for path in ancestor_paths if len(path) > len(site_root))
        nested_sites = Site.objects.exclude(pk=site.pk).filter(
            Q(root_page__path__in=nested_ancestor_paths) | Q(root_page__path=OuterRef("root_path"))
        )
        return qs.alias(tree_path_length=Length("root_path")).filter(
            Exists(_without_public_blockers(valid_page_exists)),
            ~Exists(nested_sites),
            site_id=site.pk,
            is_live=True,
            is_recycled=False,
            root_path__startswith=direct_parent_path,
            depth=len(ancestor_paths) + 1,
            tree_path_length=len(direct_parent_path) + step,
        )

    # 2. 统一复用 content_lifecycle.public_access 的去重阻断前缀（受限/回收/未发布祖先）
    qs = qs.filter(Exists(valid_page_exists))
    for bad_prefix in get_public_blocked_path_prefixes(site=site, request=request):
        qs = qs.exclude(root_path__startswith=bad_prefix)

    return qs
