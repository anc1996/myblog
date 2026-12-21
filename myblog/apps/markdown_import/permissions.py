"""
Markdown 导入父栏目权限、树约束与工作区媒体集合校验。

严格对齐 content_lifecycle.permissions 与 content_lifecycle.views.OwnershipChooseParentView：
绝不绕过受限作者的 author_creatable / author_allow_child_creation / 回收隔离规则。
"""

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from wagtail.models import Collection, Page, Site
from wagtail.permissions import page_permission_policy, policy_registry

from content_lifecycle.permissions import (
    _exclude_recycled_subtrees_q,
    _get_recycled_path_prefixes,
    can_restricted_author_add_under_parent,
    get_author_allow_child_content_type_ids,
    get_author_allow_own_child_content_type_ids,
    is_page_or_ancestor_recycled,
    user_is_restricted_author_for_page,
)


def resolve_model_from_label(model_label: str):
    app_label, model_name = model_label.split(".", 1)
    return apps.get_model(app_label, model_name)


def _page_or_ancestors_recycled(page: Page) -> bool:
    return is_page_or_ancestor_recycled(page)


def validate_import_target_parent(actor, parent_id: int, target_model, site: Site) -> Page:
    """
    在 catalog / preflight / commit 三阶段共用的父栏目与树规则校验：
    1. 父页必须存在、归属目标站点、非别名页、自身与祖先均未移入回收站；
    2. 当前账号对父页具有 add_subpage 权限；
    3. target_model 满足 Wagtail parent_page_types / subpage_types 树规则；
    4. 若为受限作者，强制检验 parent.author_allow_child_creation 与 target_model.author_creatable。
    """
    parent_raw = Page.objects.filter(id=parent_id).first()
    if not parent_raw:
        raise PermissionDenied("目标父栏目不存在。")
    parent_page = parent_raw.specific
    if getattr(parent_page, "alias_of_id", None):
        raise PermissionDenied("不允许向别名页面下导入文章。")
    if is_page_or_ancestor_recycled(parent_page):
        raise PermissionDenied("目标父栏目或其祖先已移入回收站，禁止导入。")

    if site is not None:
        root_path = site.root_page.path
        if not parent_page.path.startswith(root_path):
            raise PermissionDenied("目标父栏目不属于当前站点。")

    perms = parent_page.permissions_for_user(actor)
    if not perms.can_add_subpage():
        raise PermissionDenied("当前账号没有在此栏目下创建子页面的权限。")

    if not target_model.can_create_at(parent_page) or target_model not in parent_page.specific_class.creatable_subpage_models():
        raise PermissionDenied(f"栏目“{parent_page.title}”不允许创建该类型的页面。")

    if user_is_restricted_author_for_page(actor, parent_page, policy=page_permission_policy):
        if not getattr(target_model, "author_creatable", False):
            raise PermissionDenied("受限作者无权导入创建此页面类型。")
        if not can_restricted_author_add_under_parent(actor, parent_page):
            raise PermissionDenied("受限作者无权在该父页面下直接创建子文章，请选择栏目页或本人名下的未回收文章。")

    return parent_page


def _is_container_page(page: Page) -> bool:
    """判断节点是否属于栏目容器页（IndexPage / HomePage），与具体文章页区分展示。"""
    cls_name = page.specific_class.__name__
    return cls_name.endswith("IndexPage") or cls_name == "HomePage"


def _allowed_child_types_for_parent(actor, parent_page: Page, all_adapters: list) -> list[dict[str, str]]:
    """遵循 Wagtail subpage_types 与受限作者规则，计算该父节点下允许导入哪些已注册页面类型。"""
    if is_page_or_ancestor_recycled(parent_page):
        return []
    creatable = set(parent_page.specific_class.creatable_subpage_models())
    is_restricted = user_is_restricted_author_for_page(actor, parent_page, policy=page_permission_policy)
    can_add_restricted = (
        can_restricted_author_add_under_parent(actor, parent_page) if is_restricted else True
    )
    allowed: list[dict[str, str]] = []
    for adp in all_adapters:
        model_cls = resolve_model_from_label(adp.model_label)
        if not model_cls.can_create_at(parent_page) or model_cls not in creatable:
            continue
        if is_restricted and (not can_add_restricted or not getattr(model_cls, "author_creatable", False)):
            continue
        schema = adp.describe(actor=actor)
        allowed.append({"type_key": adp.type_key, "label": schema.label})
    return allowed


def _unique_page_models(*model_groups) -> tuple[type[Page], ...]:
    """按注册顺序去重页面模型，避免重复触发 ContentType 查询。"""
    unique: dict[type[Page], None] = {}
    for models in model_groups:
        for model in models:
            if model not in unique:
                unique[model] = None
    return tuple(unique)


def _page_count_by_parent_path(model_cls: type[Page]) -> dict[str, int]:
    """为声明了 max_count_per_parent 的页面类型一次性准备父路径计数。"""
    if getattr(model_cls, "max_count_per_parent", None) is None:
        return {}
    steplen = Page.steplen
    counts: dict[str, int] = {}
    for path in model_cls.objects.values_list("path", flat=True):
        parent_path = path[:-steplen]
        counts[parent_path] = counts.get(parent_path, 0) + 1
    return counts


def _model_can_create_at(
    model_cls: type[Page],
    parent_path: str,
    parent_content_type_id: int,
    parent_ct_ids: set[int],
    parent_counts: dict[str, int],
    global_count_available: bool,
) -> bool:
    """用已准备的数据复现 Page.can_create_at，避免父栏目循环内查询。"""
    if not getattr(model_cls, "is_creatable", False) or parent_content_type_id not in parent_ct_ids:
        return False
    if not global_count_available:
        return False
    max_per_parent = getattr(model_cls, "max_count_per_parent", None)
    return max_per_parent is None or parent_counts.get(parent_path, 0) < max_per_parent


def _permission_queryset_for_import_parent(actor, target_model, recycled_prefixes):
    """
    复用 OwnershipPagePermissionPolicy 的 add 子树 SQL。

    受限作者的 author_creatable 约束只作用于受限子树；拥有 change 子树的编辑者
    仍按 Wagtail 原生 add 权限工作，因此不能把 target_model.author_creatable
    直接套在所有非超管用户上。
    """
    if not getattr(actor, "is_active", False):
        return Page.objects.none(), ()
    if getattr(actor, "is_superuser", False):
        return Page.objects.all(), ()

    user_perms = list(page_permission_policy.get_cached_permissions_for_user(actor))
    add_codename = page_permission_policy._get_permission_codename("add")
    change_codename = page_permission_policy._get_permission_codename("change")
    editor_roots = page_permission_policy._deduplicate_roots(
        [permission.page for permission in user_perms if permission.permission.codename == change_codename]
    )
    change_paths = tuple(page.path for page in editor_roots)
    editor_matching_pages = page_permission_policy._deduplicate_roots(
        [
            permission.page
            for permission in user_perms
            if permission.permission.codename == add_codename
            and change_paths
            and permission.page.path.startswith(change_paths)
        ]
    )
    for permission in user_perms:
        if permission.permission.codename != add_codename:
            continue
        for editor_root in editor_roots:
            if editor_root.path.startswith(permission.page.path):
                editor_matching_pages.append(editor_root)
    editor_matching_pages = page_permission_policy._deduplicate_roots(editor_matching_pages)
    permission_q = page_permission_policy._descendants_q(editor_matching_pages)

    # 非 author_creatable 目标只允许拥有 change 子树的编辑者，受限作者分支不能放行。
    if not getattr(target_model, "author_creatable", False):
        if not editor_matching_pages:
            return Page.objects.none(), ()
        return Page.objects.filter(permission_q), change_paths

    restricted_add_roots = page_permission_policy._deduplicate_roots(
        [
            permission.page
            for permission in user_perms
            if permission.permission.codename == add_codename
            and not (change_paths and permission.page.path.startswith(change_paths))
        ]
    )
    if restricted_add_roots:
        allow_child_ct_ids = get_author_allow_child_content_type_ids()
        allow_own_child_ct_ids = get_author_allow_own_child_content_type_ids()
        not_recycled_q = _exclude_recycled_subtrees_q(recycled_prefixes)
        not_editor_q = (
            ~page_permission_policy._descendants_q(editor_roots)
            if editor_roots
            else Q()
        )
        add_scope_q = (
            page_permission_policy._descendants_q(restricted_add_roots)
            & not_editor_q
            & not_recycled_q
        )
        if allow_child_ct_ids:
            permission_q |= add_scope_q & Q(content_type_id__in=allow_child_ct_ids)
        if allow_own_child_ct_ids:
            permission_q |= (
                add_scope_q
                & Q(owner=actor, content_type_id__in=allow_own_child_ct_ids)
            )

    if not permission_q:
        return Page.objects.none(), change_paths
    return Page.objects.filter(permission_q), change_paths


def list_allowed_parents(
    actor,
    target_model,
    site: Site,
    *,
    limit: int = 50,
    offset: int = 0,
    query: str = "",
    containers_only: bool = True,
    all_adapters: list | None = None,
    include_child_types: bool = True,
) -> tuple[list[dict], bool, int]:
    """
    列出当前用户有权限向其中导入指定页面类型的父栏目树节点：
    - 栏目容器页（IndexPage/HomePage）优先排在最前，防止 500 篇普通文章把后续栏目挤出分页；
    - 支持按标题、完整中文路径或 ID 关键词过滤；
    - containers_only=True 默认仅返回栏目容器页，传 False 时一并返回可挂子文章的文章页。
    """
    recycled_prefixes = _get_recycled_path_prefixes()
    root_path = site.root_page.path
    target_parent_models = tuple(target_model.allowed_parent_page_models())
    adapters_list = list(all_adapters or [])
    adapter_infos: list[dict] = []
    adapter_parent_models: list[type[Page]] = []

    # describe() 可能访问页面类型自己的选项数据；每个请求只做一次，父栏目循环只读内存。
    if include_child_types and adapters_list:
        for adapter in adapters_list:
            schema = adapter.describe(actor=actor)
            model_cls = resolve_model_from_label(adapter.model_label)
            parent_models = tuple(model_cls.allowed_parent_page_models())
            adapter_parent_models.extend(parent_models)
            adapter_infos.append(
                {
                    "type_key": adapter.type_key,
                    "label": schema.label,
                    "model_cls": model_cls,
                    "parent_models": parent_models,
                    "parent_counts": _page_count_by_parent_path(model_cls),
                    "global_count_available": (
                        getattr(model_cls, "max_count", None) is None
                        or model_cls.objects.count() < model_cls.max_count
                    ),
                }
            )

    container_models = tuple(
        model
        for model in apps.get_models()
        if isinstance(model, type)
        and issubclass(model, Page)
        and not model._meta.abstract
        and (model.__name__.endswith("IndexPage") or model.__name__ == "HomePage")
    )
    content_type_models = _unique_page_models(
        target_parent_models,
        adapter_parent_models,
        container_models,
    )
    content_type_map = ContentType.objects.get_for_models(*content_type_models)
    model_by_ct_id = {content_type.id: model for model, content_type in content_type_map.items()}
    target_parent_ct_ids = {
        content_type.id
        for model, content_type in content_type_map.items()
        if model in target_parent_models
    }
    container_ct_ids = {
        content_type.id
        for model, content_type in content_type_map.items()
        if model in container_models
    }
    for adapter_info in adapter_infos:
        adapter_info["parent_ct_ids"] = {
            content_type_map[model].id
            for model in adapter_info["parent_models"]
            if model in content_type_map
        }
    if not target_parent_ct_ids:
        return [], False, 0

    permission_qs, change_paths = _permission_queryset_for_import_parent(
        actor, target_model, recycled_prefixes
    )
    qs = (
        Page.objects.in_site(site)
        .filter(
            path__startswith=root_path,
            alias_of__isnull=True,
            content_type_id__in=target_parent_ct_ids,
            pk__in=permission_qs.values("pk"),
        )
        .order_by("path")
    )
    if containers_only:
        qs = qs.filter(content_type_id__in=container_ct_ids)
    if recycled_prefixes:
        qs = qs.filter(_exclude_recycled_subtrees_q(recycled_prefixes))

    q_norm = (query or "").strip()
    if q_norm:
        search_q = Q(title__icontains=q_norm) | Q(url_path__icontains=q_norm)
        if q_norm.isdigit():
            try:
                numeric_id = int(q_norm)
            except ValueError:
                numeric_id = None
            if numeric_id is not None and numeric_id <= 2_147_483_647:
                search_q |= Q(id=numeric_id)

        # 祖先标题命中也下推为 path 前缀；超过上限时放弃展开，避免恶意宽匹配生成超长 OR。
        ancestor_title_paths = list(
            Page.objects.filter(
                path__startswith=root_path,
                numchild__gt=0,
                title__icontains=q_norm,
            )
            .filter(_exclude_recycled_subtrees_q(recycled_prefixes))
            .values_list("path", flat=True)[:257]
        )
        if len(ancestor_title_paths) <= 256:
            for ancestor_path in ancestor_title_paths:
                search_q |= Q(path__startswith=ancestor_path)
        qs = qs.filter(search_q)

    rows = list(
        qs.values(
            "id",
            "title",
            "slug",
            "url_path",
            "path",
            "depth",
            "content_type_id",
            "live",
            "owner_id",
        )
    )

    target_parent_counts = _page_count_by_parent_path(target_model)
    target_global_count_available = (
        getattr(target_model, "max_count", None) is None
        or target_model.objects.count() < target_model.max_count
    )
    rows = [
        row
        for row in rows
        if _model_can_create_at(
            target_model,
            row["path"],
            row["content_type_id"],
            target_parent_ct_ids,
            target_parent_counts,
            target_global_count_available,
        )
    ]

    # 按 treebeard 固定步长批量取祖先标题，避免对每个候选页面调用 get_ancestors()。
    steplen = Page.steplen
    ancestor_paths = {
        row["path"][:position]
        for row in rows
        for position in range(len(root_path), len(row["path"]) + 1, steplen)
    }
    ancestor_titles = {
        row["path"]: row["title"]
        for row in Page.objects.filter(path__in=ancestor_paths).values("path", "title")
    }

    allowed: list[dict] = []
    for row in rows:
        is_container = row["content_type_id"] in container_ct_ids
        breadcrumb_titles = [
            ancestor_titles[row["path"][:position]]
            for position in range(len(root_path), len(row["path"]) + 1, steplen)
            if row["path"][:position] in ancestor_titles
        ]
        breadcrumb_path = " / ".join(breadcrumb_titles) if breadcrumb_titles else row["title"]

        allowed_child_types: list[dict[str, str]] = []
        if include_child_types and adapter_infos:
            is_restricted = bool(
                not getattr(actor, "is_superuser", False)
                and not any(row["path"].startswith(change_path) for change_path in change_paths)
            )
            parent_model = model_by_ct_id[row["content_type_id"]]
            can_add_restricted = (
                (
                    bool(getattr(parent_model, "author_allow_child_creation", False))
                    or (
                        bool(getattr(parent_model, "author_allow_own_child_creation", False))
                        and row["owner_id"] == getattr(actor, "pk", None)
                    )
                )
                if is_restricted
                else True
            )
            for adapter_info in adapter_infos:
                if not _model_can_create_at(
                    adapter_info["model_cls"],
                    row["path"],
                    row["content_type_id"],
                    adapter_info["parent_ct_ids"],
                    adapter_info["parent_counts"],
                    adapter_info["global_count_available"],
                ):
                    continue
                if is_restricted and (
                    not can_add_restricted
                    or not getattr(adapter_info["model_cls"], "author_creatable", False)
                ):
                    continue
                allowed_child_types.append(
                    {"type_key": adapter_info["type_key"], "label": adapter_info["label"]}
                )

        model_cls = model_by_ct_id[row["content_type_id"]]
        allowed.append(
            {
                "id": row["id"],
                "title": row["title"],
                "url_path": row["url_path"],
                "breadcrumb_path": breadcrumb_path,
                "content_type": f"{model_cls._meta.app_label}.{model_cls._meta.model_name}",
                "content_type_label": str(model_cls._meta.verbose_name),
                "is_container": is_container,
                "allowed_child_types": allowed_child_types,
            }
        )

    allowed.sort(key=lambda item: (0 if item["is_container"] else 1, item["breadcrumb_path"], item["id"]))
    total = len(allowed)
    sliced = allowed[offset:offset + limit]
    has_more = (offset + limit) < total
    return sliced, has_more, total


def resolve_upload_collection_for_actor(actor, model_cls) -> Collection:
    """
    解析当前作者有 add 权限的媒体集合：
    - 超管优先 Root Collection；
    - 受限作者强制放入非 Root 的“作者个人工作区”集合（否则作者自己无权查看或发布！）。
    """
    policy = policy_registry.get_by_type(model_cls)
    if not policy.user_has_permission(actor, "add"):
        raise PermissionDenied(f"当前账号没有上传 {model_cls._meta.verbose_name} 的权限。")

    collections = list(policy.collections_user_has_permission_for(actor, "add").order_by("id"))
    if not collections:
        raise PermissionDenied("当前账号没有可写入的媒体素材集合。")

    if getattr(actor, "is_superuser", False):
        root_col = Collection.get_first_root_node()
        if root_col and any(c.pk == root_col.pk for c in collections):
            return root_col
        return collections[0]

    non_root = [c for c in collections if c.depth > 1]
    return non_root[0] if non_root else collections[0]
