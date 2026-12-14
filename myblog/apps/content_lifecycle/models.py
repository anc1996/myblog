"""
全站统一业务页面抽象基类 (CustomBasePage)。

继承自 Wagtail 的 Page 模型，落实核心生命周期与回收安全契约：
1. document_uuid: 稳定的跨存储/跨版本业务文档唯一标识，与 Page ID 物理分离；
2. is_recycled: 原树占位回收状态标志，用于在所有视图与公共服务中隔离已回收页面；
3. publish() 守卫: 严格拦截自身或祖先处于已回收状态的非法发布尝试；
4. delete() 守卫: 拦截未经授权的直接物理删除，引导使用受控回收站服务；
5. copy() 守卫: 递归复制时排除已回收子节点，并在新副本中重新生成全新的 document_uuid；
6. update_aliases() 守卫: 排除已回收的 Alias 别名页面，防止源页面发布导致回收别名被动上线。
"""

import contextvars
import json
import uuid
from contextlib import contextmanager
from copy import deepcopy
from functools import cache, wraps
from django.db import models, transaction
from django.core.exceptions import PermissionDenied
from wagtail.models import Page


def guard_draft_trial_action(
    page, action, *, user=None, recursive=False, revision=None, include_history=False, include_live=False,
    recycled_paths=(),
):
    """Ask the concrete page's protection protocol; flags never disable it."""
    def check(node):
        seen = set()
        while node is not None:
            if recycled_paths and node.path.startswith(recycled_paths):
                raise PermissionDenied("已移入回收站的页面及其子树不能复制或创建别名。")
            if node.pk in seen:
                raise PermissionDenied("无法核对循环别名的交互式 HTML 状态。")
            seen.add(node.pk)
            if hasattr(node.specific_class, "has_protected_interactive_html"):
                specific = node.specific
                if specific.has_protected_interactive_html(
                    revision=revision, include_history=include_history, include_live=include_live,
                ):
                    if (
                        action == "publish"
                        and hasattr(specific, "can_publish_interactive_html")
                        and specific.can_publish_interactive_html(user, revision=revision)
                    ):
                        break
                    raise PermissionDenied(f"含交互式 HTML 的草稿或历史版本禁止执行此操作：{action}。")
            if revision is not None:
                break
            node = node.alias_of

    check(page)
    if recursive:
        for child in page.get_descendants().iterator():
            check(child)


@cache
def install_trial_page_action_guards():
    """Wagtail's native actions may be called without a Page override or admin hook."""
    from wagtail.actions.convert_alias import ConvertAliasPageAction
    from wagtail.actions.copy_page import CopyPageAction
    from wagtail.actions.create_alias import CreatePageAliasAction
    from wagtail.actions.publish_page_revision import PublishPageRevisionAction
    from wagtail.actions.unpublish_page import UnpublishPageAction
    from django.contrib.auth import get_user_model
    from wagtail.models import Revision, Workflow, WorkflowState
    from content_lifecycle.permissions import _get_recycled_path_prefixes
    from media_library.references import validate_page_image_refs

    @contextmanager
    def copy_external_fields(action):
        # Wagtail's CopyView and recursive copy call _copy_page, not the model's
        # copy(). Copy history per node so normal pages in a mixed tree keep it.
        original = action._copy_page
        requested_history = action.copy_revisions

        def copy_node(page, to=None, update_attrs=None, exclude_fields=None, _mpnode_attrs=None):
            previous_history = action.copy_revisions
            external = hasattr(page.specific_class, "hydrate_from_mongo")
            action.copy_revisions = requested_history and not external
            try:
                if external:
                    # Wagtail applies these again just before save_revision(), even
                    # for excluded fields. Only the copy form and translation keys are safe.
                    if set(update_attrs or ()) - {"title", "slug", "locale"}:
                        raise PermissionDenied("复制时只允许指定标题、路径和语言。")
                    # Recursive nodes are fresh specific instances from the locked tree.
                    if _mpnode_attrs is None:
                        page = page.specific_class.objects.get(pk=page.pk)
                    page = page.get_external_copy_snapshot()
                    # No source revision or UUID is carried into the new page.
                    exclude_fields = [*(exclude_fields or []), "document_uuid", "live_revision"]
                result = original(
                    page, to=to, update_attrs=update_attrs, exclude_fields=exclude_fields, _mpnode_attrs=_mpnode_attrs,
                )
                if external:
                    # Wagtail asked for the copy's snapshot before it had any
                    # revisions. Do not keep that hydration flag after a reload.
                    result.__dict__.pop("_hydrated_from_revision", None)
                return result
            finally:
                action.copy_revisions = previous_history

        action._copy_page = copy_node
        try:
            yield
        finally:
            del action._copy_page

    def protect_tree(action_class):
        original = action_class.execute

        @wraps(original)
        def execute(action, *args, **kwargs):
            with transaction.atomic():
                # Protect the entire source tree before Wagtail inserts the first copy.
                # Lock Page rows first, sharing the order with BlogPage.save_revision().
                rows = Page.objects.select_for_update()
                source = rows.get(pk=action.page.pk)
                if action.recursive:
                    list(source.get_descendants().select_for_update().order_by("path").values_list("pk", flat=True))
                copying = isinstance(action, CopyPageAction)
                destination = (action.to if copying else action.parent) or source.get_parent()
                # Treebeard already locks the destination to insert the copy.
                # Take that lock before reading recycle state, not after the check.
                destination_path = (
                    rows.values_list("path", flat=True).get(pk=destination.pk) if destination is not None else ""
                )
                recycled_paths = _get_recycled_path_prefixes()
                if destination_path.startswith(recycled_paths):
                    raise PermissionDenied("不能复制到已移入回收站的页面下。")
                guard_draft_trial_action(
                    source, action.action_name, recursive=action.recursive,
                    include_history=getattr(action, "copy_revisions", False), include_live=True,
                    recycled_paths=recycled_paths,
                )
                if copying:
                    with copy_external_fields(action):
                        return original(action, *args, **kwargs)
                # publish() saves a separate object; the caller's instance may
                # still point at a previous release, or have no live_revision yet.
                if hasattr(source.specific_class, "hydrate_from_mongo"):
                    action.page = source.specific
                    if source.live and source.live_revision_id:
                        action.page = action.page.get_external_copy_snapshot()
                return original(action, *args, **kwargs)

        action_class.execute = execute

    protect_tree(CopyPageAction)
    protect_tree(CreatePageAliasAction)

    original_convert = ConvertAliasPageAction._convert_alias

    @wraps(original_convert)
    def convert_alias(action, page, log_action, user):
        if not hasattr(page.specific_class, "hydrate_from_mongo"):
            return original_convert(action, page, log_action, user)
        # Native check() has already run. Read the persisted alias before Wagtail
        # clears alias_of, and roll back the conversion if the initial revision fails.
        with transaction.atomic():
            current = Page.objects.select_for_update().get(pk=page.pk).specific
            if not current.alias_of_id or current.alias_of_id != page.alias_of_id:
                raise PermissionDenied("别名关系已变化，不能转换。")
            guard_draft_trial_action(
                current, "convert_alias", include_live=True, recycled_paths=_get_recycled_path_prefixes(),
            )
            snapshot = current.get_external_copy_snapshot()
            for field in ("intro", "body"):
                if hasattr(snapshot, field):
                    setattr(current, field, getattr(snapshot, field))
            converted = original_convert(action, current, log_action, user)
            # The admin's after_convert_alias_page hook receives the original instance.
            page.refresh_from_db()
            return converted

    ConvertAliasPageAction._convert_alias = convert_alias

    original_publish_check = PublishPageRevisionAction.check
    original_publish_execute = PublishPageRevisionAction.execute

    @wraps(original_publish_check)
    def check_publish(action, *args, **kwargs):
        guard_draft_trial_action(action.object, "publish", user=action.user, revision=action.revision)
        return original_publish_check(action, *args, **kwargs)

    PublishPageRevisionAction.check = check_publish

    @wraps(original_publish_execute)
    def execute_publish(action, *args, **kwargs):
        if not isinstance(action.object, CustomBasePage):
            return original_publish_execute(action, *args, **kwargs)
        if not action.object.private_image_page_is_protected():
            validate_page_image_refs(action.object, action.object.collect_media_references())
            write_as = getattr(action.object, "interactive_html_write_as", None)
            if write_as is not None:
                with write_as(action.user):
                    return original_publish_execute(action, *args, **kwargs)
            return original_publish_execute(action, *args, **kwargs)
        # Do not take ContentMutationGuard here: import/recycle take it before
        # Page. Read the approved snapshot again only after taking the Page lock.
        with transaction.atomic():
            page = Page.objects.select_for_update().get(pk=action.object.pk).specific
            revision = Revision.objects.for_instance(page).filter(pk=action.revision.pk).first()
            if revision is None:
                raise PermissionDenied("待发布版本不存在或不属于当前页面。")
            from content_blocks.blocks.interactive_html import interactive_html_public_enabled

            action.user = get_user_model()._default_manager.filter(
                pk=getattr(action.user, "pk", None), is_active=True, is_superuser=True,
            ).first()
            if not interactive_html_public_enabled() or action.user is None:
                raise PermissionDenied("当前未授权发布受保护页面。")
            target = revision.as_object()
            if not target.private_image_page_is_protected():
                raise PermissionDenied("锁定后的待发布版本不再是已选受保护版本。")
            action.revision = revision
            action.object = target
            target._strict_publish_revision_id = revision.pk
            target.validate_for_publish(user=action.user, revision=revision)
            target.register_revision_media_references(revision)
            if page.live and page.live_revision_id == revision.pk:
                return None  # Concurrent replay: references repaired, no duplicate publish signals.
            with target.interactive_html_write_as(action.user):
                return original_publish_execute(action, *args, **kwargs)

    PublishPageRevisionAction.execute = execute_publish

    original_unpublish_commit = UnpublishPageAction._commit_unpublish

    @wraps(original_unpublish_commit)
    def commit_unpublish(action, obj):
        if hasattr(obj, "has_protected_interactive_html"):
            # Withdrawal must remain possible when the HTML switch is off or
            # Mongo is unavailable. Only persist Wagtail's downwards state.
            return obj.save(
                clean=False, update_fields=["live", "live_revision", "has_unpublished_changes", "expired"],
            )
        return original_unpublish_commit(action, obj)

    UnpublishPageAction._commit_unpublish = commit_unpublish

    original_start = Workflow.start
    original_resume = WorkflowState.resume

    @wraps(original_start)
    def start(workflow, obj, user):
        if isinstance(obj, Page):
            guard_draft_trial_action(obj, "submit")
        return original_start(workflow, obj, user)

    @wraps(original_resume)
    def resume(state, user=None):
        obj = state.content_object
        if isinstance(obj, Page):
            guard_draft_trial_action(obj, "restart_workflow")
        return original_resume(state, user=user)

    Workflow.start = start
    WorkflowState.resume = resume


_PURGE_AUTHORIZED = contextvars.ContextVar("is_purge_authorized", default=False)


@contextmanager
def authorize_physical_purge():
    """
    上下文管理器：授权执行受控的物理清空（Purge）。
    在受控清理（RecycleService.purge_page_or_subtree）期间生效，
    允许 CustomBasePage 以及通过外键级联删除的相关模型（如 Comment）执行真实的物理删除，
    同时阻止未经授权的代码通过常规 ORM 操作绕过回收站直接物理删除。
    """
    token = _PURGE_AUTHORIZED.set(True)
    try:
        yield
    finally:
        _PURGE_AUTHORIZED.reset(token)


def is_purge_authorized() -> bool:
    """返回当前执行上下文是否已获得物理清空授权。"""
    return _PURGE_AUTHORIZED.get()


MAX_RESTRICTED_AUTHOR_ROWS = 50


def validate_universal_author_attributions(
    author_entries,
    *,
    max_authors: int | None = MAX_RESTRICTED_AUTHOR_ROWS,
) -> list[dict]:
    """
    全角色通用作者署名纯校验逻辑（对超管、主编与受限作者一律生效）：
    1. 贡献者数量不得超过表单上限（默认 50 人）；
    2. 禁止引用不存在的人物或系统内置「佚名」名片 (is_system_anonymous=True)；
    3. 禁止在同一篇页面重复选择同一位公开人物；
    返回按 (sort_val, orig_idx, person_id) 排序后的归一化条目列表。
    """
    from django.core.exceptions import ValidationError

    normalized_rows: list[dict] = []
    for idx, entry in enumerate(author_entries or ()):
        if isinstance(entry, dict):
            raw_pid = entry.get("person_id")
            is_sys_anon = bool(entry.get("is_system_anonymous", False))
            raw_role = entry.get("role", "")
            raw_sort = entry.get("sort_order")
            orig_idx = entry.get("orig_idx", idx)
            exists = bool(entry.get("exists", True))
        else:
            raw_pid = getattr(entry, "person_id", None)
            is_sys_anon = bool(getattr(entry, "is_system_anonymous", False))
            raw_role = getattr(entry, "role", "")
            raw_sort = getattr(entry, "sort_order", None)
            orig_idx = getattr(entry, "orig_idx", idx)
            exists = bool(getattr(entry, "exists", True))

        if not exists or raw_pid is None:
            raise ValidationError("署名列表中包含不存在或无效的公开人物名片。")

        pid = int(raw_pid)
        sort_val = int(raw_sort) if raw_sort not in (None, "") else 10**9
        normalized_rows.append({
            "person_id": pid,
            "is_system_anonymous": is_sys_anon,
            "role": str(raw_role or ""),
            "sort_val": sort_val,
            "orig_idx": int(orig_idx),
        })

    if max_authors is not None and len(normalized_rows) > max_authors:
        raise ValidationError(f"单篇页面最多只能添加 {max_authors} 个贡献者。")

    seen_person_ids: set[int] = set()
    for row in normalized_rows:
        if row["is_system_anonymous"]:
            raise ValidationError("禁止手动选择系统内置「佚名」名片作为显式作者。")
        pid = row["person_id"]
        if pid in seen_person_ids:
            raise ValidationError("同一篇页面禁止重复选择同一位公开人物。")
        seen_person_ids.add(pid)

    normalized_rows.sort(key=lambda r: (r["sort_val"], r["orig_idx"], r["person_id"]))
    return normalized_rows


def validate_restricted_author_attributions(
    author_entries,
    *,
    linked_person_id: int | None,
    allow_empty_draft: bool = False,
    max_authors: int | None = MAX_RESTRICTED_AUTHOR_ROWS,
) -> None:
    """
    受限作者署名纯校验逻辑（叠加在通用校验之上，不触发数据库 IO）：
    1. 若署名为空：已绑定名片的受限作者禁止清空本人署名；未绑定者仅允许在保存草稿/预览阶段留空；
    2. 若署名非空：用户必须已绑定非系统名片，第一条有效署名必须是本人绑定名片且归一化角色
       属于 primary_author / core_dev，其余署名行不得设为 primary_author / core_dev。
    """
    from django.core.exceptions import ValidationError
    from people.author_identity import MAJOR_AUTHOR_ROLES, normalize_author_role

    normalized_rows = validate_universal_author_attributions(
        author_entries,
        max_authors=max_authors,
    )

    if not normalized_rows:
        if linked_person_id is not None:
            raise ValidationError("受限作者禁止清空本人已绑定的公开人物署名。")
        if allow_empty_draft:
            return
        raise ValidationError("当前账号尚未由管理员绑定公开人物名片，受限作者不可提交审核或发布无署名页面。")

    if linked_person_id is None:
        raise ValidationError("当前账号尚未由管理员绑定公开人物名片，受限作者不可擅自填写或冒用他人人物署名。")

    first_row = normalized_rows[0]
    if first_row["person_id"] != linked_person_id:
        raise ValidationError("受限作者保存或发布页面时，第一署名作者必须为您本人关联的公开人物名片。")

    first_canonical_role, _ = normalize_author_role(first_row["role"])
    if first_canonical_role not in MAJOR_AUTHOR_ROLES:
        raise ValidationError("受限作者本人的第一署名角色必须为主要角色（primary_author 或 core_dev）。")

    for row in normalized_rows[1:]:
        canonical_role, _ = normalize_author_role(row["role"])
        if canonical_role in MAJOR_AUTHOR_ROLES:
            raise ValidationError("受限作者禁止将其他人员设为主要角色（primary_author 或 core_dev）。")


def bind_linked_person_for_page_owner(page) -> bool:
    """
    为已绑定 linked_user 的页面所有者预填第一署名人物（供新建页与 Markdown 导入共用）：
    - 严禁按用户名/邮箱自动认领或新建 Person；
    - 仅在 page.authors 的 modelcluster 关系中 add() 一条记录，交由页面与 Revision 保存路径统一落库；
    - 兼容各页面作者中间表 role 字段：有 choices 时设为 primary_author，无 choices（如 ProjectPagePerson）时设为 core_dev；
    - 若页面已有有效 authors 行则不覆盖，重复调用不追加。
    """
    owner = getattr(page, "owner", None)
    if not owner or not getattr(owner, "is_authenticated", False):
        return False
    if not hasattr(page, "authors"):
        return False
    try:
        if any(
            getattr(rel, "person_id", None) is not None or getattr(rel, "person", None) is not None
            for rel in page.authors.all()
        ):
            return False
    except Exception:
        pass

    from people.models import Person

    person = Person.objects.filter(linked_user_id=owner.pk, is_system_anonymous=False).first()
    if not person:
        return False
    rel_descriptor = getattr(type(page), "authors", None)
    rel_model = getattr(getattr(rel_descriptor, "rel", None), "related_model", None)
    if rel_model is None:
        return False
    role_kwargs = {}
    try:
        role_field = rel_model._meta.get_field("role")
        role_kwargs["role"] = "primary_author" if role_field.choices else "core_dev"
    except Exception:
        pass
    page.authors.add(rel_model(person=person, sort_order=0, **role_kwargs))
    return True


class CustomBasePage(Page):
    """
    全站统一抽象页面基类 (CustomBasePage)。
    所有业务页面（如 BlogPage、GuidePage、ProjectPage）均继承本基类。
    """
    exclude_fields_in_copy = ["document_uuid"]

    # 1. 业务文档唯一身份标识 (document_uuid)
    # 【原理与作用】：
    # 为什么不能只用 Wagtail 自带的自增整数 id？
    # 因为在跨存储架构（PostgreSQL + MongoDB + S3 RustFS）中，自增 ID 会因跨库迁移、树重构或页面克隆而发生变化；
    # document_uuid 是文章与生俱来的“数字身份证号”，页面在树中改名、换父级或回收再恢复，该 UUID 永生不变，
    # 专门用于在 MongoDB 和媒体引用表中精确锚定属于本页面的历史版本。
    document_uuid = models.UUIDField(
        default=uuid.uuid4,  # 自动生成 128 位全局唯一的 UUIDv4 随机数
        editable=False,      # 页面出生即固定，绝不允许在管理后台人工篡改
        unique=True,         # 数据库级 UNIQUE 唯一性约束
        db_index=True,       # 建立 B-Tree 索引，毫秒级通过 UUID 反查页面
        verbose_name="业务文档唯一标识",
        help_text="跨 PostgreSQL、MongoDB 与媒体引用追踪使用的稳定不可变文档身份",
    )

    # 2. 原树占位回收标志 (is_recycled)
    # 【原理与作用】：
    # models.BooleanField 是 Django ORM 的布尔字段类，在 PostgreSQL 中映射为原生的 boolean 数据类型（TRUE/FALSE）。
    # 用于“原树软删除”状态机：当文章被删除时，不从数据表中物理擦除（物理擦除会破坏 treebeard 树结构），
    # 而是将本标记置为 True 原位占位。前台路由发现为 True 自动拦截为 404，管理后台树列表自动隐藏。
    is_recycled = models.BooleanField(
        default=False,       # 新建页面默认处于正常未回收状态 (False)
        editable=False,      # 禁止在编辑表单中人工勾选，必须通过回收站服务统一状态流转
        db_index=True,       # 建立 B-Tree 索引，极高频过滤条件（所有公开查询都要 WHERE is_recycled=false），加索引消除全表扫描
        verbose_name="是否已移入回收站",
        help_text="原树占位标记；已回收页面不可发布、对公网不可见且在管理后台普通目录隐藏",
    )

    # 3. 类级别评论准入策略开关 (allow_comments)
    # 【原理与作用】：
    # 遵循 RFC-020：抽象基类与聚合大厅默认不启用评论能力 (supports_comments=False)；
    # BlogPage、GuidePage、ProjectPage 显式声明 supports_comments = True。
    supports_comments = False
    allow_comments = True  # 向后兼容属性

    # 4. 声明式作者创作与子节点允许策略（零单页面硬编码）
    # - author_creatable: 是否允许受限作者（仅 add+publish，无 change）创建/编辑/发布/删除本人页面
    # - author_allow_child_creation: 是否允许受限作者在该页面下创建 author_creatable=True 的子页面
    # - author_allow_own_child_creation: 是否允许受限作者在“自己名下”的该页面下创建子页面
    # - child_listing_policy: 详情页下钻子列表 (?view=children) 的显式展示策略（ListingPolicy | None）
    author_creatable = False
    author_allow_child_creation = False
    author_allow_own_child_creation = False
    child_listing_policy = None

    def get_child_listing_policy(self, request=None):
        """获取详情页下钻子列表 (?view=children) 策略声明（默认读取类属性 child_listing_policy）。"""
        return getattr(self, "child_listing_policy", None)

    @classmethod
    def get_edit_handler(cls):
        handler = super().get_edit_handler()
        if getattr(cls, "supports_comments", False):
            tab_names = [getattr(c, "heading", "") for c in getattr(handler, "children", [])]
            if "💬 评论与互动" not in tab_names:
                try:
                    from comments.panels import PageCommentGovernancePanel
                    from wagtail.admin.panels import ObjectList, TabbedInterface

                    comment_tab = ObjectList([PageCommentGovernancePanel()], heading="💬 评论与互动")
                    children = list(handler.children) + [comment_tab]
                    model_form_class = getattr(cls, "base_form_class", None)
                    handler = TabbedInterface(children, base_form_class=model_form_class).bind_to_model(cls)
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception(
                        "Failed to attach PageCommentGovernancePanel to %s", cls.__name__
                    )
        return handler

    class Meta:
        abstract = True

    def permissions_for_user(self, user):
        from content_lifecycle.permissions import OwnershipPagePermissionTester
        return OwnershipPagePermissionTester(user, self)

    def collect_media_references(self) -> list:
        """
        通用媒体引用采集：
        自动扫描 featured_image、gallery_images 与所有 StreamField 积木提取 MediaReference。
        """
        from wagtail.fields import StreamField
        from content_blocks.contracts import MediaReference

        refs: list[MediaReference] = []
        featured_img = getattr(self, "featured_image", None)
        if featured_img is not None and getattr(featured_img, "public_id", None):
            refs.append(
                MediaReference(
                    asset_id=str(featured_img.public_id),
                    asset_type="image",
                    block_path="featured_image",
                    extra={"field_name": "featured_image"},
                )
            )

        if hasattr(self, "gallery_images"):
            for idx, item in enumerate(self.gallery_images.all()):
                img = getattr(item, "image", None)
                if img is not None and getattr(img, "public_id", None):
                    refs.append(
                        MediaReference(
                            asset_id=str(img.public_id),
                            asset_type="image",
                            block_path=f"gallery_images.{idx}",
                            extra={"field_name": "gallery_images"},
                        )
                    )

        for field in self._meta.get_fields():
            if isinstance(field, StreamField):
                stream_val = getattr(self, field.name, None)
                if not stream_val:
                    continue
                for idx, child in enumerate(stream_val):
                    block = getattr(child, "block", None)
                    if block and hasattr(block, "extract_media_refs"):
                        extracted = block.extract_media_refs(child.value, path=f"{field.name}.{idx}")
                        for ref in extracted:
                            extra = dict(ref.extra) if getattr(ref, "extra", None) else {}
                            extra.setdefault("field_name", field.name)
                            refs.append(
                                MediaReference(
                                    asset_id=ref.asset_id,
                                    asset_type=ref.asset_type,
                                    block_path=ref.block_path,
                                    extra=extra,
                                )
                            )
        return refs

    def private_image_page_is_protected(self):
        """Capability hook for page types supporting controlled private import."""
        return False

    def register_revision_media_references(self, revision, *, references=None) -> None:
        """在 Revision 生成时统一登记 MEDIA-REF-01 媒体引用记录。"""
        if not self.id or not getattr(revision, "id", None):
            return
        from media_library.references import MediaReferenceTracker

        MediaReferenceTracker.register_revision_references(
            page_id=self.id,
            revision_id=revision.id,
            references=self.collect_media_references() if references is None else references,
        )

    def prune_unpublished_draft_revisions(self, current_revision=None, keep: int = 20) -> None:
        """滑动窗口修剪从未发布过页面的多余草稿版本（白名单保护曾发布与排期页面）。"""
        if not self.id:
            return
        was_ever_published = bool(
            self.first_published_at
            or (self.live and getattr(self, "live_revision_id", None))
            or getattr(self, "approved_go_live_at", None)
        )
        if not was_ever_published:
            from django.db.models import Q
            was_ever_published = Page.objects.filter(id=self.id).filter(
                Q(first_published_at__isnull=False) | Q(live=True)
            ).exists()
        if not was_ever_published:
            from content_lifecycle.models import RecycleEntry
            if RecycleEntry.objects.filter(page_id=self.id, was_live=True).exists():
                was_ever_published = True
        if was_ever_published:
            return

        from wagtail.models import Revision
        from media_library.models import MediaReferenceRecord

        draft_revs = list(Revision.objects.for_instance(self).order_by("-created_at", "-id"))
        if len(draft_revs) <= keep:
            return
        current_id = getattr(current_revision, "id", None)
        for old_rev in draft_revs[keep:]:
            if old_rev.id != current_id and getattr(old_rev, "approved_go_live_at", None) is None:
                protect = getattr(self, "has_protected_interactive_html", None)
                if protect:
                    try:
                        if protect(revision=old_rev):
                            continue
                    except PermissionDenied:
                        # An unverifiable legacy snapshot must not be pruned.
                        continue
                MediaReferenceRecord.objects.filter(page_id=self.id, revision_id=old_rev.id).delete()
                old_rev.delete()

    def validate_for_publish(self, user=None, revision=None) -> None:
        """
        全站统一发布前门禁校验（供 CustomBasePage.publish 与 before_publish_page 钩子共同调用）：
        1. 自身或祖先处于回收站则拒绝发布；
        2. 若指定了操作人，重查用户激活状态与对象级发布权限；
        3. 核验所引用的受限媒体：严禁发布引用了他人名下仍为 RESTRICTED 媒体的页面。
        """
        from django.core.exceptions import ValidationError

        if self.is_recycled:
            raise PermissionDenied(f"页面 '{self.title}' 当前处于回收站中，禁止发布！")
        ancestor_ids = list(self.get_ancestors().values_list("id", flat=True))
        if ancestor_ids:
            from content_lifecycle.models import RecycleEntry
            if RecycleEntry.objects.filter(page_id__in=ancestor_ids, status__in=["recycled", "restoring"]).exists():
                raise PermissionDenied("父级页面或祖先页面处于回收站中，禁止发布子页面！")
        for ancestor in self.get_ancestors():
            if getattr(ancestor, "is_recycled", False):
                raise PermissionDenied(f"父级页面 '{ancestor.title}' 处于回收站中，禁止发布子页面！")

        from django.contrib.auth import get_user_model
        UserModel = get_user_model()
        fresh_user = None
        fresh_rev_user = None
        if user is not None:
            fresh_user = UserModel.objects.filter(pk=user.pk).first() if getattr(user, "pk", None) else user
            if fresh_user is None or not getattr(fresh_user, "is_active", False):
                raise PermissionDenied("当前账号已停用，禁止发布页面。")
            if not getattr(fresh_user, "is_superuser", False):
                if not self.permissions_for_user(fresh_user).can_publish():
                    raise PermissionDenied("当前用户无权发布此页面。")
        elif revision is not None and getattr(revision, "approved_go_live_at", None) is not None:
            rev_user = getattr(revision, "user", None)
            if rev_user is not None:
                fresh_rev_user = UserModel.objects.filter(pk=rev_user.pk).first() if getattr(rev_user, "pk", None) else rev_user
                if fresh_rev_user is None or not getattr(fresh_rev_user, "is_active", False):
                    raise PermissionDenied("排期发布人账号已停用，禁止自动发布。")
                if not getattr(fresh_rev_user, "is_superuser", False) and not self.permissions_for_user(fresh_rev_user).can_publish():
                    raise PermissionDenied("排期发布人已被撤权，禁止自动发布。")

        # 全角色作者署名门禁：
        # 1. 对所有用户禁止选入系统「佚名」或重复同一公开人物；
        # 2. 当发布人是受限作者，或待审批/排期 Revision 本身由受限作者提交时，按该原作者核验受限署名。
        from content_lifecycle.permissions import user_is_restricted_author_for_page

        if hasattr(self, "authors"):
            rev_content = getattr(revision, "content", None) if revision is not None else None
            if isinstance(rev_content, str):
                try:
                    rev_content = json.loads(rev_content)
                except Exception:
                    rev_content = None

            if isinstance(rev_content, dict) and "authors" in rev_content:
                raw_authors = rev_content.get("authors")
                if raw_authors is None:
                    raw_refs = []
                elif not isinstance(raw_authors, list):
                    raise ValidationError("待发布版本中的作者署名格式无效。")
                else:
                    raw_refs = []
                    for idx, item in enumerate(raw_authors):
                        if not isinstance(item, dict):
                            raise ValidationError("待发布版本中的作者署名条目格式无效。")
                        raw_pid = item.get("person") if item.get("person") is not None else item.get("person_id")
                        if raw_pid in (None, ""):
                            continue
                        try:
                            pid_int = int(raw_pid)
                        except (TypeError, ValueError) as exc:
                            raise ValidationError("待发布版本中的作者人物标识无效。") from exc
                        raw_refs.append({
                            "person_id": pid_int,
                            "role": item.get("role", ""),
                            "sort_order": item.get("sort_order"),
                            "_idx": idx,
                        })
            else:
                from people.attribution import extract_raw_author_refs_from_page
                raw_refs = extract_raw_author_refs_from_page(self)

            from people.models import Person

            person_ids = sorted({int(r["person_id"]) for r in raw_refs if r.get("person_id") is not None})
            persons_by_id = (
                {p.pk: p for p in Person.objects.filter(pk__in=person_ids)}
                if person_ids
                else {}
            )
            author_entries = []
            for idx, ref in enumerate(raw_refs):
                pid = ref.get("person_id")
                person = persons_by_id.get(pid) if pid is not None else None
                author_entries.append({
                    "person_id": pid,
                    "is_system_anonymous": bool(getattr(person, "is_system_anonymous", False)) if person is not None else False,
                    "role": ref.get("role", ""),
                    "sort_order": ref.get("sort_order"),
                    "orig_idx": ref.get("_idx", idx),
                    "exists": person is not None,
                })

            validate_universal_author_attributions(author_entries, max_authors=None)

            restricted_subject = None
            if fresh_user is not None and user_is_restricted_author_for_page(fresh_user, self):
                restricted_subject = fresh_user
            else:
                rev_author_user = getattr(revision, "user", None) if revision is not None else None
                if rev_author_user is not None and user_is_restricted_author_for_page(rev_author_user, self):
                    restricted_subject = rev_author_user
                elif user is None and fresh_rev_user is not None and user_is_restricted_author_for_page(fresh_rev_user, self):
                    restricted_subject = fresh_rev_user

            if restricted_subject is not None:
                linked_person = Person.objects.filter(
                    linked_user_id=restricted_subject.pk,
                    is_system_anonymous=False,
                ).first()
                validate_restricted_author_attributions(
                    author_entries,
                    linked_person_id=linked_person.pk if linked_person is not None else None,
                    allow_empty_draft=False,
                    max_authors=None,
                )

        # 核查受限媒体引用归属与公开页门禁：
        # 1. 合并 MediaReferenceRecord 与当前页面（及待发版本）采集结果的并集去重，避免历史未补录版本漏检；
        # 2. 对无访问限制的公开页面，任何发布后不会被自动转正为 PUBLIC 的受限资产一律阻止发布。
        from media_library.models import (
            CustomDocument,
            CustomImage,
            MediaReferenceRecord,
            VisibilityChoices,
        )

        from media_library.references import validate_page_image_refs

        ref_pair_set: set[tuple[str, str]] = set()
        rev_id = getattr(revision, "id", None)
        strict = rev_id is not None and getattr(self, "_strict_publish_revision_id", None) == rev_id
        if self.pk and rev_id and not strict:
            db_refs = (
                MediaReferenceRecord.objects.filter(page_id=self.pk, revision_id=rev_id)
                .values_list("asset_type", "asset_id")
            )
            for atype, aid in db_refs:
                if aid:
                    ref_pair_set.add((atype, str(aid)))

        # 当显式传入目标 revision 时，以该 revision 还原出的对象为唯一内容权威，
        # 避免未水合的 self（如 before_publish_page 钩子传入的旧数据库实例）残留已删除的受限引用导致误拦截。
        target_for_scan = self
        if revision is not None and not strict:
            target_for_scan = revision.as_object()
        references = target_for_scan.collect_media_references()
        protected = target_for_scan.private_image_page_is_protected()
        private_images = validate_page_image_refs(
            target_for_scan, references, protected=protected, revision=revision,
        )
        for ref in references:
            if ref.asset_id:
                ref_pair_set.add((ref.asset_type, str(ref.asset_id)))
        ref_pairs = sorted(ref_pair_set)

        has_self_or_ancestor_restriction = bool(self.pk and self.get_view_restrictions().exists())

        is_public_page = not has_self_or_ancestor_restriction
        if has_self_or_ancestor_restriction:
            try:
                # 别名闭包检查：若私密源页面存在任意公开（无访问限制）的别名页面，仍按公开页面阻断未转正受限资产
                aliases = list(self.aliases.all())
                if aliases:
                    from content_lifecycle.models import RecycleEntry
                    recycled_ids = set(
                        RecycleEntry.objects.filter(
                            page_id__in=[a.id for a in aliases],
                            status__in=["recycled", "restoring"],
                        ).values_list("page_id", flat=True)
                    )
                    for alias_page in aliases:
                        if alias_page.id in recycled_ids:
                            continue
                        if not alias_page.get_view_restrictions().exists():
                            is_public_page = True
                            break
            except Exception:
                is_public_page = True

        owner_is_superuser = bool(
            self.owner_id
            and UserModel.objects.filter(pk=self.owner_id, is_superuser=True).exists()
        )
        # 排期发布时 user=None，回退使用批准该排期 Revision 的人做超管权限核查
        effective_user = fresh_user if fresh_user is not None else fresh_rev_user

        image_ids = {aid for atype, aid in ref_pairs if atype == "image"}
        doc_ids = {aid for atype, aid in ref_pairs if atype == "document"}

        def _check_restricted_assets(model_cls, raw_ids):
            if not raw_ids:
                return
            uuid_vals = []
            pk_vals = []
            for raw in raw_ids:
                try:
                    uuid_vals.append(uuid.UUID(str(raw)))
                except Exception:
                    if str(raw).isdigit():
                        pk_vals.append(int(str(raw)))
            q = models.Q()
            if uuid_vals:
                q |= models.Q(public_id__in=uuid_vals)
            if pk_vals:
                q |= models.Q(pk__in=pk_vals)
            if not q:
                return
            allows_superuser_owner_promote = model_cls.__name__ in ("Audio", "Video")
            assets = model_cls.objects.filter(q)
            if model_cls is CustomImage:
                if assets.filter(file__startswith="p/").exclude(public_id__in=private_images).exists():
                    raise ValidationError("待发布版本包含未绑定的私有图片引用。")
                assets = assets.exclude(file__startswith="p/")
            for asset in assets.filter(visibility=VisibilityChoices.RESTRICTED):
                is_owner_upload = bool(self.owner_id is not None and asset.uploaded_by_user_id == self.owner_id)
                if not is_owner_upload:
                    if not (effective_user is not None and getattr(effective_user, "is_superuser", False)):
                        # 严禁回显他人受限资产真实 title，防止 IDOR 标题探测泄露
                        raise ValidationError("页面引用了无权使用的他人受限媒体资产，禁止直接发布！")
                if is_public_page:
                    # signals.py 仅在页面自身及祖先均无访问限制时才会自动转正；若有公开别名则不会转正，必须阻断
                    will_auto_promote = (not has_self_or_ancestor_restriction) and (
                        is_owner_upload or (allows_superuser_owner_promote and owner_is_superuser)
                    )
                    if not will_auto_promote:
                        hint_name = f"（{asset.title}）" if is_owner_upload else ""
                        raise ValidationError(
                            f"公开页面引用了不会在发布时自动公开的受限媒体资产{hint_name}，"
                            "请先在媒体库设为公开或更换公开素材后再发布！"
                        )

        _check_restricted_assets(CustomImage, image_ids)
        _check_restricted_assets(CustomDocument, doc_ids)

        from media_library.models import Audio, Video
        audio_ids = {aid for atype, aid in ref_pairs if atype == "audio"}
        video_ids = {aid for atype, aid in ref_pairs if atype == "video"}
        _check_restricted_assets(Audio, audio_ids)
        _check_restricted_assets(Video, video_ids)

    def save_revision(self, *args, **kwargs):
        from media_library.references import validate_page_image_refs

        with transaction.atomic():
            if self.pk:
                Page.objects.select_for_update().filter(pk=self.pk).exists()
            refs = self.collect_media_references()
            private_images = validate_page_image_refs(self, refs, protected=self.private_image_page_is_protected())
            revision = super().save_revision(*args, **kwargs)
            # Carry the validated bindings to the concrete revision serializer;
            # the live index can then be rebuilt even if its rows go missing.
            revision._validated_private_images = private_images
            self.register_revision_media_references(revision, references=refs)
            return revision

    def publish(self, revision=None, user=None, changed=True, log_action=True, previous_revision=None, **kwargs):
        """发布守卫：统一调用 validate_for_publish 执行回收隔离、权限与媒体归属门禁"""
        target_obj = revision.as_object() if revision else self
        target_obj.validate_for_publish(user=user, revision=revision)
        return super().publish(
            revision=revision,
            user=user,
            changed=changed,
            log_action=log_action,
            previous_revision=previous_revision,
            **kwargs,
        )

    def delete(self, *args, **kwargs):
        """删除守卫：普通业务入口禁止直接物理删除，必须通过 RecycleService 回收"""
        allow_physical_purge = kwargs.pop("allow_physical_purge", False) or is_purge_authorized()
        if not allow_physical_purge:
            raise PermissionDenied(
                f"禁止对页面 '{self.title}' (id={self.id}) 执行直接物理删除！"
                "请调用 content_lifecycle.RecycleService 移入受控回收站。"
            )
        try:
            from media_library.models import MediaReferenceRecord
            MediaReferenceRecord.objects.filter(page_id=self.id).delete()
        except Exception:
            pass
        try:
            from discovery.models import PublishedSearchDocument
            PublishedSearchDocument.objects.filter(page_id=self.id).delete()
        except Exception:
            pass
        return super().delete(*args, **kwargs)

    def _checked_copy_fields(self, content):
        """按实际源页校验指针；缺少哈希会让存储层跳过完整性检查。"""
        from wagtail.fields import StreamField

        pointers = content.get("_external_field_pointers", [])
        if not isinstance(pointers, list):
            raise PermissionDenied("复制所选版本的外置字段列表无效。")
        allowed = {f.name for f in self._meta.fields if isinstance(f, StreamField)}
        fields = set()
        for pointer in pointers:
            if not isinstance(pointer, dict) or (
                pointer.get("document_uuid") != str(self.document_uuid)
                or not pointer.get("content_hash") or not pointer.get("version_id")
                or pointer.get("field_name") not in allowed or pointer["field_name"] in fields
            ):
                raise PermissionDenied("外置字段归属或版本校验信息无效。")
            fields.add(pointer["field_name"])
        return fields

    def get_external_copy_snapshot(self):
        """封面、图集、正文必须来自同一份版本，不能拼接草稿和正式数据。"""
        revision = self.live_revision if self.live else self.latest_revision
        if revision is None or (self.alias_of_id and not self.live):
            raise PermissionDenied("页面没有可复制的版本。")
        if ((not self.alias_of_id and str(revision.object_id) != str(self.pk))
                or revision.content_type_id != self.content_type_id
                or (self.live and revision.approved_go_live_at is not None)):
            raise PermissionDenied("复制所选版本不属于源页面或尚未发布。")
        content = revision.content if isinstance(revision.content, dict) else json.loads(revision.content)
        # with_content_json verifies the persisted alias chain and its source pointers.
        if not self.alias_of_id:
            fields = self._checked_copy_fields(content)
        snapshot = self.with_content_json(content, for_copy=True)
        if self.alias_of_id:
            if snapshot.live_revision_id != revision.pk:
                raise PermissionDenied("别名与源页面的正式版本不一致。")
            fields = snapshot._alias_external_fields
            snapshot.slug = self.slug
        if any(not getattr(snapshot, name, None) for name in fields):
            raise PermissionDenied("外置字段未完整还原，不能复制。")
        # Revision JSON predates publication. Aliases need the current pointer;
        # ordinary copies explicitly exclude it and create their own revision.
        snapshot.live_revision_id = self.live_revision_id
        return snapshot

    def copy(self, *args, **kwargs):
        """复制守卫：排除已回收子页面，并确保新副本分配全新 document_uuid"""
        guard_draft_trial_action(self, "copy", include_live=True)
        exclude_fields = kwargs.get("exclude_fields") or []
        if "document_uuid" not in exclude_fields:
            exclude_fields = list(exclude_fields) + ["document_uuid"]
            kwargs["exclude_fields"] = exclude_fields
        # 默认不复制历史 Revision 链，防止新副本与源页面共享 MongoDB 指针在永久删除时产生连坐误删
        kwargs.setdefault("copy_revisions", False)
        return super().copy(*args, **kwargs)

    def create_alias(self, *args, **kwargs):
        """别名守卫：已回收页面禁止创建别名（别名新 UUID 由 full_clean/save 自动分配）"""
        if self.is_recycled:
            raise PermissionDenied(f"页面 '{self.title}' 当前处于回收站中，禁止创建别名！")
        kwargs.pop("exclude_fields", None)
        return super().create_alias(*args, **kwargs)

    def full_clean(self, *args, **kwargs):
        if self.pk is None and getattr(self, "alias_of_id", None) is not None:
            if type(self).objects.filter(document_uuid=self.document_uuid).exists():
                self.document_uuid = uuid.uuid4()
        return super().full_clean(*args, **kwargs)

    def save(self, *args, **kwargs):
        if self.pk is None and getattr(self, "alias_of_id", None) is not None:
            if not self.document_uuid or type(self).objects.filter(document_uuid=self.document_uuid).exists():
                self.document_uuid = uuid.uuid4()
        if not getattr(self, "_private_images_checked_before_dehydration", False):
            from media_library.references import validate_page_image_refs

            validate_page_image_refs(self, self.collect_media_references(), protected=self.private_image_page_is_protected())
        return super().save(*args, **kwargs)

    def _get_live_alias_revision(self):
        """沿数据库中的同类型别名链核对正式版本，拒绝回收节点和循环。"""
        from content_lifecycle.permissions import _get_recycled_path_prefixes
        from wagtail.models import Revision

        model = type(self)
        node = model.objects.filter(pk=self.pk, alias_of_id=self.alias_of_id).first()
        if node is None or node.alias_of_id is None:
            raise PermissionDenied("无法确认页面是有效的别名。")
        recycled_paths = _get_recycled_path_prefixes()
        seen = set()
        while node is not None and node.pk not in seen and not node.path.startswith(recycled_paths):
            seen.add(node.pk)
            if node.alias_of_id is None:
                if node.live and node.live_revision_id:
                    revision = Revision.objects.for_instance(node).filter(
                        pk=node.live_revision_id, content_type_id=node.content_type_id,
                        approved_go_live_at__isnull=True,
                    ).first()
                    if revision is not None:
                        return node, revision
                break
            node = model.objects.filter(pk=node.alias_of_id).first()
        raise PermissionDenied("无法确认别名源页的当前发布版本。")

    def update_aliases(self, *, revision=None, _content=None, _updated_ids=None):
        """别名同步守卫：未上线页面（如未来排期）不唤醒别名；排除处于回收站中的别名"""
        from wagtail.models import Revision

        # Wagtail passes an empty list and the pre-publication alias on recursion.
        _updated_ids = set(_updated_ids or ())
        if self.pk in _updated_ids:
            return []
        _updated_ids.add(self.pk)
        if self.alias_of_id and hasattr(self, "hydrate_from_mongo"):
            self = type(self).objects.get(pk=self.pk, alias_of_id=self.alias_of_id)
            if revision is None or self.live_revision_id != revision.pk:
                return []
        if not self.live:
            return []
        specific = self.specific
        has_aliases = self.aliases.exists()
        if (
            hasattr(specific, "can_publish_interactive_html")
            and hasattr(specific, "_resolve_interactive_html_actor")
            and not has_aliases
            and specific.can_publish_interactive_html(
                specific._resolve_interactive_html_actor(), revision=revision
            )
        ):
            return []
        guard_draft_trial_action(self, "update_aliases", revision=revision)
        if not has_aliases:
            return []
        if revision is not None and not self.alias_of_id and hasattr(self, "hydrate_from_mongo"):
            _content = Revision.objects.for_instance(self).get(pk=revision.pk).content
        recycled_alias_ids = set(
            RecycleEntry.objects.filter(status__in=["recycled", "restoring"]).values_list("page_id", flat=True)
        )
        _updated_ids.update(recycled_alias_ids)
        return super().update_aliases(revision=revision, _content=_content, _updated_ids=_updated_ids)

    def with_content_json(self, content):
        """
        Wagtail 官方反序列化入口基类守卫：
        从快照还原时强制保护实例级关键状态字段，防止历史 Revision 覆盖掉当前页面的 document_uuid 或 is_recycled。
        """
        if self.alias_of_id and hasattr(self, "hydrate_from_mongo"):
            source, revision = self._get_live_alias_revision()
            if content != revision.content:
                raise PermissionDenied("别名只能同步源页面的当前发布版本。")
            fields = source._checked_copy_fields(content)
            # Wagtail reuses this JSON for siblings. The stored live_revision
            # inside it predates publication and may still point to the old release.
            obj = super().with_content_json(deepcopy(content))
            obj.live_revision_id = revision.pk
            obj._alias_source_document_uuid = source.document_uuid
            obj._alias_external_fields = fields
        else:
            obj = super().with_content_json(content)
        obj.document_uuid = getattr(self, "document_uuid", getattr(obj, "document_uuid", None))
        obj.is_recycled = getattr(self, "is_recycled", getattr(obj, "is_recycled", False))
        return obj

    def serve(self, request, *args, **kwargs):
        """前台交付守卫：未发布草稿（非带权预览）与已回收页面统一返回 404"""
        is_preview = getattr(request, "is_preview", False) or getattr(request, "in_preview_panel", False)
        if (not self.live) and (not is_preview):
            from django.http import Http404
            raise Http404(f"页面 '{self.title}' 尚未发布或已被下架")
        if self.is_recycled:
            from django.http import Http404
            raise Http404(f"页面 '{self.title}' 当前处于回收站中")

        # 详情页纯只读下钻子列表视图 (?view=children)
        if (request.GET.get("view") or "").strip().lower() == "children":
            from discovery.listing.mixins import HierarchicalListingMixin

            if not isinstance(self, HierarchicalListingMixin):
                child_policy = self.get_child_listing_policy(request)
                if child_policy is not None:
                    return self._serve_children_listing_view(
                        request,
                        child_policy=child_policy,
                        is_preview=is_preview,
                    )

        return super().serve(request, *args, **kwargs)

    def _serve_children_listing_view(self, request, *, child_policy, is_preview: bool):
        """
        纯只读文章下钻子列表视图 (?view=children)：
        1. 严格父页先验（非别名、自身及祖先未回收、站点归属双核验、非预览受限访问树直接 404 防假空列表）；
        2. 传入 readonly_tree_scope=(self.path, self.depth) 彻底绕开写库投影分支，同时保留 root_page_id 绑定游标指纹；
        3. 不调用子类 get_context()，零 MongoDB 正文水合；双模交付 AJAX JSON 与共享列表模板，并附带 Vary 头。
        """
        from django.http import Http404, JsonResponse
        from django.template.loader import render_to_string
        from django.template.response import TemplateResponse
        from django.utils.cache import patch_vary_headers
        from django.utils.html import linebreaks
        from django.utils.safestring import mark_safe
        from wagtail.models import PageViewRestriction
        from discovery.detail_navigation import _get_nested_site_root_paths, resolve_site_readonly
        from discovery.listing.service import IndexListingService

        # 1. 非别名守卫
        if getattr(self, "alias_of_id", None) is not None:
            raise Http404("别名页面不支持子内容列表视图")

        # 2. 自身及全部祖先回收守卫（is_recycled 与 RecycleEntry 双核验）
        if self._is_self_or_ancestor_recycled():
            raise Http404(f"页面 '{self.title}' 或其祖先处于回收站中")
        ancestors = list(self.get_ancestors())
        if (not is_preview) and any(not anc.live for anc in ancestors if not anc.is_root()):
            raise Http404(f"页面 '{self.title}' 存在未发布祖先页面")
        ancestor_and_self_ids = [self.id, *(a.id for a in ancestors)] if self.id else []
        if ancestor_and_self_ids and RecycleEntry.objects.filter(
            page_id__in=ancestor_and_self_ids,
            status__in=["recycled", "restoring"],
        ).exists():
            raise Http404(f"页面 '{self.title}' 或其祖先处于回收站中")

        # 3. 站点归属双核验（含嵌套子站点排除）
        site = resolve_site_readonly(request, self)
        if site is None:
            raise Http404("当前页面不属于请求站点")
        page_path = getattr(self, "path", "") or ""
        if not page_path or any(page_path.startswith(np) for np in _get_nested_site_root_paths(site)):
            raise Http404("当前页面不属于请求站点")

        # 4. 受限访问树严格拒止（carbon P1-4，防“假空列表”）
        if not is_preview and ancestor_and_self_ids:
            if PageViewRestriction.objects.filter(page_id__in=ancestor_and_self_ids).exists():
                raise Http404("受限访问页面不支持公开子内容列表视图")

        request._is_children_listing_view = True
        request._wagtail_site = site

        view_model = IndexListingService.build(
            self,
            request,
            policy_override=child_policy,
            view_mode="children",
            readonly_tree_scope=(page_path, int(self.depth)),
            site_override=site,
        )
        request._listing_view_model = view_model

        vary_headers = ["Accept", "X-Listing-Response", "X-Requested-With"]
        is_ajax = bool(
            request.headers.get("X-Listing-Response") == "fragment-v1"
            or request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or request.GET.get("format") == "partial"
        )
        if is_ajax:
            html_fragment = render_to_string(
                "discovery/listing/_listing_results.html",
                {"view_model": view_model, "page": self, "request": request},
                request=request,
            )
            response = JsonResponse(
                {
                    "html": html_fragment,
                    "canonical_url": view_model.canonical_url,
                    "total_count": view_model.total_count,
                    "count_label": view_model.count_label,
                    "cursor_reset": view_model.cursor_reset,
                    "facets": view_model.facets,
                    "next_cursor": view_model.next_cursor,
                    "previous_cursor": view_model.previous_cursor,
                    "error_message": view_model.error_message,
                },
                status=view_model.http_status,
            )
            patch_vary_headers(response, vary_headers)
            return response

        # 仅读取轻量文本摘要，绝不水合 MongoDB 正文
        raw_intro = (getattr(self, "summary", "") or getattr(self, "search_description", "") or "").strip()
        intro_html = mark_safe(linebreaks(raw_intro, autoescape=True)) if raw_intro else ""
        header_presentation = {
            "layout": "compact_doc",
            "cover_url": "",
            "cover_alt": getattr(self, "title", "") or "",
            "focal_class": "is-focal-upper",
            "intro_html": intro_html,
            "is_long_intro": len(raw_intro) > 180,
            "has_visible_cover": False,
        }

        root_page = getattr(site, "root_page", None)
        root_page_id = getattr(site, "root_page_id", None)
        min_depth = int(getattr(root_page, "depth", 2) or 2) if root_page is not None else 2
        breadcrumbs = [
            {
                "id": anc.id,
                "title": getattr(anc, "title", ""),
                "url": anc.get_url(request) if hasattr(anc, "get_url") else getattr(anc, "url_path", ""),
            }
            for anc in ancestors
            if not anc.is_root()
            and not getattr(anc, "is_recycled", False)
            and int(getattr(anc, "depth", 0) or 0) > min_depth
            and (root_page_id is None or anc.id != root_page_id)
        ]

        article_detail_url = view_model.canonical_url
        context = {
            "page": self,
            "self": self,
            "request": request,
            "view_model": view_model,
            "breadcrumbs": breadcrumbs,
            "header_presentation": header_presentation,
            "is_children_listing_view": True,
            "article_detail_url": article_detail_url,
            "header_action_label": "阅读本文正文",
            "header_action_url": article_detail_url,
        }
        response = TemplateResponse(
            request,
            "discovery/listing/detail_children_listing.html",
            context,
            status=view_model.http_status,
        )
        patch_vary_headers(response, vary_headers)
        return response

    def _is_self_or_ancestor_recycled(self) -> bool:
        if getattr(self, "is_recycled", False):
            return True
        return any(getattr(a.specific_deferred, "is_recycled", False) for a in self.get_ancestors())

    def route(self, request, path_components):
        """已回收页面在具备查看权的工作人员访问原前台 URL 时交由 before_serve_page 展示恢复引导，其余返回 404。"""
        is_recycled = self._is_self_or_ancestor_recycled()
        if not path_components and is_recycled:
            from content_lifecycle.wagtail_hooks import can_user_view_recycled_notice

            if can_user_view_recycled_notice(getattr(request, "user", None), self):
                from wagtail.url_routing import RouteResult

                return RouteResult(self)
            from django.http import Http404

            raise Http404(f"页面 '{self.title}' 当前处于回收站中")
        try:
            return super().route(request, path_components)
        except Exception as exc:
            from django.http import Http404
            from wagtail.contrib.routable_page.models import RoutablePageMixin
            from wagtail.url_routing import RouteResult
            from content_lifecycle.wagtail_hooks import can_user_view_recycled_notice

            if isinstance(exc, Http404) and is_recycled and isinstance(self, RoutablePageMixin):
                if can_user_view_recycled_notice(getattr(request, "user", None), self):
                    return RouteResult(self)
            raise


class ContentMutationGuard(models.Model):
    """
    PostgreSQL 单行协调排他锁模型。
    所有页面生命周期、发布与媒体权限写操作首先获取该记录的行级排他锁 (SELECT FOR UPDATE)，
    配合 lock_timeout = 3s 协调后台写操作串行排队，彻底消除死锁。
    """
    name = models.CharField(max_length=64, unique=True, default="global", verbose_name="锁标识")
    last_mutated_at = models.DateTimeField(auto_now=True, verbose_name="最后加锁时间")

    class Meta:
        verbose_name = "全局写协调锁"
        verbose_name_plural = "全局写协调锁"


class AliasPublicationBinding(models.Model):
    """
    别名页面 (Alias) 发布关联绑定表。
    记录别名页与源页面正式发布版本及发布序号的精准对应关系。
    """
    alias_page_id = models.IntegerField(unique=True, db_index=True, verbose_name="别名页面ID")
    source_page_id = models.IntegerField(db_index=True, verbose_name="源页面ID")
    source_revision_id = models.IntegerField(verbose_name="绑定的源发布Revision ID")
    source_document_uuid = models.UUIDField(verbose_name="绑定的源文档UUID")
    publication_generation = models.BigIntegerField(default=1, verbose_name="发布序号代次")
    synced_at = models.DateTimeField(auto_now=True, verbose_name="同步时间")

    class Meta:
        verbose_name = "别名发布绑定"
        verbose_name_plural = "别名发布绑定"


class RecycleBatch(models.Model):
    """
    回收操作批次记录表。
    当删除一个单页或整棵子树时，作为一个原子批次记录操作人、回收时间与批次状态。
    """
    batch_id = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True, verbose_name="批次ID")
    actor_id = models.IntegerField(null=True, blank=True, verbose_name="操作人ID")
    actor_username = models.CharField(max_length=150, blank=True, verbose_name="操作人账号")
    recycled_at = models.DateTimeField(auto_now_add=True, verbose_name="回收时间")
    root_page_id = models.IntegerField(db_index=True, verbose_name="回收子树根页面ID")
    root_page_title = models.CharField(max_length=255, verbose_name="根页面标题")
    total_pages = models.IntegerField(default=1, verbose_name="包含页面总数")
    status = models.CharField(
        max_length=16,
        choices=[("recycled", "已回收"), ("restored", "已恢复"), ("purged", "已永久删除")],
        default="recycled",
        db_index=True,
        verbose_name="批次状态",
    )

    class Meta:
        verbose_name = "回收批次"
        verbose_name_plural = "回收批次"
        ordering = ["-recycled_at"]

    def actions(self):
        """
        状态摘要兜底方法（管理列表真实操作按钮已由感知 request.user 的 RecycleBatchActionsColumn 渲染，
        防止对非超管渲染“彻底销毁”链接）。
        """
        from django.utils.safestring import mark_safe
        if self.status == "recycled":
            return mark_safe('<span style="color:#d97706;font-weight:600;">已回收待处理</span>')
        elif self.status == "restored":
            return mark_safe('<span style="color:#16a34a;font-weight:600;">已恢复为草稿</span>')
        else:
            return mark_safe('<span style="color:#94a3b8;">已彻底销毁</span>')

    actions.short_description = "回收站操作"

    def retention_status(self):
        """
        【30 天保留期倒计时计算与动态视觉预警】

        【教学点与变量说明】：
        - elapsed_days (int): 已在回收站中滞留的天数（当前时区感知时间 timezone.now() 减去回收时间 self.recycled_at 的天数）；
        - remaining_days (int): 距离 30 天最终物理硬删除还剩下的天数，通过 max(0, 30 - elapsed_days) 保证不出现负数；
        - 临界保护逻辑：当剩余天数 <= 3 天时，动态注入内联红色加粗警示标签，提醒管理员数据即将永久灭失。
        """
        if self.status != "recycled":
            return "-"
        from django.utils import timezone
        from django.utils.safestring import mark_safe
        elapsed_days = (timezone.now() - self.recycled_at).days
        remaining_days = max(0, 30 - elapsed_days)
        if remaining_days <= 3:
            return mark_safe(f'<span style="color:#dc2626;font-weight:bold;">已滞留 {elapsed_days} 天 (剩余 {remaining_days} 天)</span>')
        return f"已滞留 {elapsed_days} 天 (剩余 {remaining_days} 天)"

    retention_status.short_description = "保留倒计时(30天)"

    def __str__(self):
        return f"RecycleBatch {self.batch_id} (root: {self.root_page_title}, count: {self.total_pages})"


class RecycleEntry(models.Model):
    """
    单页面回收快照记录表 (RecycleEntry)。
    记录被回收页面当时的父节点、原兄弟顺序、原路径快照，为原树位置精准恢复提供数据支撑。
    """
    batch = models.ForeignKey(RecycleBatch, on_delete=models.CASCADE, related_name="entries", verbose_name="所属回收批次")
    page_id = models.IntegerField(db_index=True, verbose_name="页面ID")
    parent_id = models.IntegerField(db_index=True, verbose_name="原父页面ID")
    original_slug = models.CharField(max_length=255, verbose_name="原Slug")
    original_path = models.CharField(max_length=255, verbose_name="原树路径path")
    original_depth = models.IntegerField(verbose_name="原树深度depth")
    original_url_path = models.TextField(verbose_name="原URL路径")
    sibling_order = models.IntegerField(default=0, verbose_name="原同级顺序")
    was_live = models.BooleanField(default=False, verbose_name="回收前是否已发布")
    had_unpublished_changes = models.BooleanField(default=False, verbose_name="回收前是否有未发布草稿")
    snapshot_revision_id = models.IntegerField(null=True, blank=True, verbose_name="回收快照Revision ID")
    is_batch_root = models.BooleanField(default=False, verbose_name="是否为批次根节点")
    status = models.CharField(
        max_length=16,
        choices=[("recycled", "已回收"), ("restoring", "恢复中"), ("active", "正常活动")],
        default="recycled",
        db_index=True,
        verbose_name="条目状态",
    )

    class Meta:
        verbose_name = "回收页面条目"
        verbose_name_plural = "回收页面条目"
        indexes = [
            models.Index(fields=["page_id", "status"]),
            models.Index(fields=["parent_id", "status"]),
        ]

    def __str__(self):
        return f"RecycleEntry page={self.page_id} parent={self.parent_id} slug={self.original_slug}"
