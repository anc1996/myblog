"""
BlogPage 与 BlogIndexPage 核心业务模型。

落实第一阶段需求：
1. 继承 CustomBasePage（具备 document_uuid 与 is_recycled 回收隔离守卫）；
2. 必填成文日期 authored_on (PAGE-DATE-01，新建预填当天，与发布时间独立)；
3. 多人贡献角色 BlogPagePerson (Orderable，支持主要作者、共同作者、审校等角色与排序)；
4. 全站统一标签词库 BlogPageTag (ClusterTaggableManager)；
5. 可选封面大图 featured_image (指向 CustomImage，无封面不留白框)；
6. 页面独立图集 BlogPageGalleryImage (固定在文末展示，支持独立图注与拖拽排序)；
7. 简介与正文外置 StreamField (BlogIntroBlocks 与 BlogBodyBlocks)；
8. 严密页面树层级约束 parent_page_types / subpage_types。
"""

from contextlib import contextmanager
from contextvars import ContextVar

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import models, transaction
from django.utils import timezone
from django.utils.safestring import mark_safe
from modelcluster.fields import ParentalKey
from modelcluster.contrib.taggit import ClusterTaggableManager
from taggit.models import TaggedItemBase
from wagtail.models import Orderable, Page, Revision
from wagtail.fields import RichTextField, StreamField
from wagtail.admin.panels import FieldPanel, InlinePanel, MultiFieldPanel

from content_lifecycle.models import CustomBasePage
from content_blocks.blocks.interactive_html import (
    in_production_interactive_html_import_scope,
    interactive_html_dev_trial_enabled,
    interactive_html_public_enabled,
    interactive_html_trial_enabled,
    is_interactive_html_superuser,
    production_interactive_html_draft_enabled,
)
from content_blocks.blocks.rich_text import (
    DEFAULT_RICH_TEXT_FEATURES,
    extract_richtext_field_media_refs,
    render_richtext_field_html,
)
from media_library.models import CustomImage
from people.models import Person
from discovery.listing import HierarchicalListingMixin, ListingPolicy
from blog.blocks import (
    BlogIntroBlocks,
    BlogBodyBlocks,
    InteractiveHTMLUnavailable,
    has_interactive_html,
    interactive_html_values,
    reject_interactive_html,
)

_INTERACTIVE_HTML_ACTOR_CTX = ContextVar("interactive_html_actor_ctx", default=None)
from blog.forms import BlogTrialPageAdminForm


CONTRIBUTION_ROLE_CHOICES = [
    ("primary_author", "主要作者"),
    ("co_author", "共同作者"),
    ("reviewer", "审校人员"),
    ("translator", "翻译贡献"),
    ("editor", "责任编辑"),
]


class BlogPagePerson(Orderable):
    """文章与人员的多对多贡献关系（支持排序与贡献角色）"""
    page = ParentalKey("blog.BlogPage", on_delete=models.CASCADE, related_name="authors")
    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="+", verbose_name="人员")
    role = models.CharField(
        max_length=32,
        choices=CONTRIBUTION_ROLE_CHOICES,
        default="primary_author",
        verbose_name="贡献角色",
    )

    panels = [
        FieldPanel("person"),
        FieldPanel("role"),
    ]

    class Meta(Orderable.Meta):
        verbose_name = "贡献人员"
        verbose_name_plural = "贡献人员"


class BlogPageTag(TaggedItemBase):
    """文章与全站统一标签词库的关联项"""
    content_object = ParentalKey("blog.BlogPage", on_delete=models.CASCADE, related_name="tagged_items")


class BlogPageGalleryImage(Orderable):
    """文章独立图集图片项（位于正文后，由 Page 独立维护排序与图注）"""
    page = ParentalKey("blog.BlogPage", on_delete=models.CASCADE, related_name="gallery_images")
    image = models.ForeignKey(
        CustomImage,
        on_delete=models.CASCADE,
        related_name="+",
        verbose_name="图集图片",
    )
    caption = models.CharField(max_length=255, blank=True, verbose_name="独立图注说明")

    panels = [
        FieldPanel("image"),
        FieldPanel("caption"),
    ]

    class Meta(Orderable.Meta):
        verbose_name = "图集图片"
        verbose_name_plural = "图集图片"


class BlogIndexPage(HierarchicalListingMixin, CustomBasePage):
    """博客栏目 / 目录页面，可递归多层嵌套"""
    allow_comments = False
    listing_policy = ListingPolicy(
        type_keys=("blog_page",),
        navigation_type_keys=("blog_index",),
        facet_keys=("tags",),
    )
    authored_on = models.DateField(
        default=timezone.now,
        verbose_name="成文日期",
        help_text="必填成文日期，默认当天，与实际发布时间完全独立",
    )
    featured_image = models.ForeignKey(
        CustomImage,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name="栏目封面图",
        help_text="可选封面，无封面不留白框",
    )
    intro = RichTextField(
        blank=True,
        features=list(DEFAULT_RICH_TEXT_FEATURES),
        verbose_name="栏目简介",
    )

    # 页面树层级约束：只能在根首页或父栏目下创建
    parent_page_types = ["home.HomePage", "blog.BlogIndexPage"]
    # 子页面允许自嵌套栏目，或包含具体文章
    subpage_types = ["blog.BlogIndexPage", "blog.BlogPage"]

    content_panels = Page.content_panels + [
        FieldPanel("authored_on"),
        FieldPanel("featured_image"),
        FieldPanel("header_layout"),
        FieldPanel("listing_mode"),
        FieldPanel("default_sort_mode"),
        FieldPanel("intro"),
    ]

    class Meta:
        verbose_name = "博客栏目"
        verbose_name_plural = "博客栏目"

    def collect_media_references(self) -> list:
        """补充采集 RichTextField 栏目简介中的图片嵌入、文档链接与受控网关引用。"""
        refs = super().collect_media_references()
        raw_intro = (getattr(self, "intro", "") or "").strip()
        if raw_intro:
            refs.extend(
                extract_richtext_field_media_refs(
                    raw_intro,
                    path="intro",
                    field_name="intro",
                )
            )
        return refs

    def get_header_intro_html(self, request=None) -> str:
        raw_intro = (getattr(self, "intro", "") or "").strip()
        if not raw_intro:
            return ""
        is_preview = bool(
            request is not None and (getattr(request, "is_preview", False) or getattr(request, "in_preview_panel", False))
        )
        ctx = {"request": request, "page": self, "is_preview": is_preview}
        return mark_safe(render_richtext_field_html(raw_intro, context=ctx))

    def get_context(self, request, *args, **kwargs):
        context = super().get_context(request, *args, **kwargs)
        context["intro_html"] = context["header_presentation"]["intro_html"]
        return context


class BlogPage(CustomBasePage):
    """核心博客文章页面"""
    supports_comments = True
    author_creatable = True
    author_allow_own_child_creation = True
    child_listing_policy = ListingPolicy(
        type_keys=("blog_page",),
        descendants_default=False,
        descendants_toggle=True,
        facet_keys=("tags",),
    )

    authored_on = models.DateField(
        default=timezone.now,
        verbose_name="成文日期",
        help_text="必填成文日期，默认当天，与实际发布时间完全独立",
    )
    featured_image = models.ForeignKey(
        CustomImage,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name="封面大图",
        help_text="可选封面，居中置于标题上方，无封面不留白框",
    )
    tags = ClusterTaggableManager(through=BlogPageTag, blank=True, verbose_name="全站标签")
    intro = StreamField(BlogIntroBlocks(), use_json_field=True, blank=True, verbose_name="文章简介")
    body = StreamField(BlogBodyBlocks(), use_json_field=True, blank=True, verbose_name="正文积木")

    base_form_class = BlogTrialPageAdminForm

    # 页面树层级约束：可在首页、栏目页或作为子文章系列在其他文章下创建
    parent_page_types = [
        "home.HomePage",
        "blog.BlogIndexPage",
        "blog.BlogPage",
        "guides.GuidePage",
        "portfolio.ProjectPage",
    ]
    subpage_types = ["blog.BlogPage"]

    content_panels = Page.content_panels + [
        FieldPanel("authored_on"),
        FieldPanel("featured_image"),
        InlinePanel("authors", label="人员与贡献角色"),
        FieldPanel("tags"),
        FieldPanel("intro"),
        FieldPanel("body"),
        InlinePanel("gallery_images", label="页面独立图集（文末展示）"),
    ]

    class Meta:
        verbose_name = "博客文章"
        verbose_name_plural = "博客文章"

    @contextmanager
    def interactive_html_write_as(self, user):
        """Bind the authenticated action, not the page's owner, to plain save()."""
        previous = getattr(self, "_interactive_html_actor", None)
        self._interactive_html_actor = user
        token = _INTERACTIVE_HTML_ACTOR_CTX.set((getattr(self, "pk", None), user))
        try:
            yield
        finally:
            self._interactive_html_actor = previous
            _INTERACTIVE_HTML_ACTOR_CTX.reset(token)

    def _resolve_interactive_html_actor(self):
        actor = getattr(self, "_interactive_html_actor", None)
        if actor is not None:
            return actor
        scoped = _INTERACTIVE_HTML_ACTOR_CTX.get()
        page_pk = getattr(self, "pk", None)
        if scoped is not None and scoped[0] is not None and scoped[0] == page_pk:
            return scoped[1]
        return None

    def _revision_has_interactive_html(self, revision):
        """Classify the selected snapshot, not the dehydrated page row."""
        from json import loads

        try:
            content = revision.content if isinstance(revision.content, dict) else loads(revision.content)
            if (content.get("_contains_interactive_html") is True
                    or has_interactive_html(content.get("body"))
                    or has_interactive_html(content.get("intro"))):
                return True
            if content.get("_contains_interactive_html") is False:
                return False  # Written only together with the verified immutable pointers.
            # Revisions created before the marker must be classified from MongoDB.
            if "_external_field_pointers" in content:
                return has_interactive_html(self.with_content_json(content).body)
            return False
        except Exception as exc:
            raise InteractiveHTMLUnavailable("无法核对历史版本的交互式 HTML，已拒绝操作。") from exc

    def has_protected_interactive_html(self, *, revision=None, include_history=False, include_live=False):
        if revision is not None:
            return self._revision_has_interactive_html(revision)
        if has_interactive_html(self.body) or has_interactive_html(self.intro):
            return True
        if self._state.adding:
            return False

        revisions = Revision.objects.for_instance(self).only("id", "content")
        # A stale Page instance must not be allowed to overwrite a newer protected draft.
        state = Page.objects.filter(pk=self.pk).values_list(
            "latest_revision_id", "live_revision_id", "alias_of_id",
        ).first()
        if state is None:
            raise InteractiveHTMLUnavailable("无法核对页面的当前版本，已拒绝操作。")
        latest_id, live_id, alias_id = state
        if alias_id and live_id and (include_live or include_history):
            source, live = self._get_live_alias_revision()
            if live.pk != live_id or latest_id:
                raise InteractiveHTMLUnavailable("别名持有无效的版本指针。")
            return source._revision_has_interactive_html(live)
        if include_history:
            return any(self._revision_has_interactive_html(item) for item in revisions.iterator())
        ids = {item for item in (latest_id, live_id if include_live else None) if item is not None}
        if not ids:
            return False
        selected = list(revisions.filter(pk__in=ids))
        if len(selected) != len(ids):
            raise InteractiveHTMLUnavailable("无法核对页面的当前版本，已拒绝操作。")
        return any(self._revision_has_interactive_html(item) for item in selected)

    def _guard_interactive_html_write(self, user, *, approved_go_live_at=None):
        reject_interactive_html(self.intro)
        values = list(interactive_html_values(self.body))
        if not values and not self.has_protected_interactive_html():
            return
        public_enabled = interactive_html_public_enabled()
        if not (interactive_html_dev_trial_enabled() or (
            production_interactive_html_draft_enabled() and in_production_interactive_html_import_scope()
        ) or public_enabled):
            raise InteractiveHTMLUnavailable("只允许在已授权的导入中保存交互式 HTML 草稿。")
        if not (
            is_interactive_html_superuser(user)
            and get_user_model()._default_manager.filter(
                pk=user.pk, is_active=True, is_superuser=True,
            ).exists()
        ):
            raise InteractiveHTMLUnavailable("只有已登录且仍有效的超级用户可以保存交互式 HTML 草稿。")
        if self.alias_of_id or self.go_live_at or approved_go_live_at or (
            not public_enabled and (self.live or self.live_revision_id)
        ):
            raise InteractiveHTMLUnavailable("交互式 HTML 仅允许保存为独立、未排期的草稿。")
        block = self._meta.get_field("body").stream_block.child_blocks["interactive_html"]
        if any(not block.validate_value(value).is_valid for value in values):
            raise InteractiveHTMLUnavailable("交互式 HTML 正文未通过审核。")

    def private_image_page_is_protected(self):
        # Only the content of this snapshot authorizes a private image binding.
        return has_interactive_html(self.body)

    def can_publish_interactive_html(self, user, *, revision=None) -> bool:
        """Controlled public release: only an active superuser with approved HTML blocks."""
        if not interactive_html_public_enabled() or self.alias_of_id:
            return False
        if not (
            is_interactive_html_superuser(user)
            and get_user_model()._default_manager.filter(
                pk=user.pk, is_active=True, is_superuser=True,
            ).exists()
        ):
            return False
        target = self
        if revision is not None:
            if getattr(revision, "approved_go_live_at", None) is not None:
                return False
            if getattr(self, "_strict_publish_revision_id", None) != revision.pk:
                try:
                    target = revision.as_object()
                except Exception:
                    return False
        elif self.go_live_at is not None:
            return False
        if target.go_live_at is not None or has_interactive_html(target.intro):
            return False
        block = self._meta.get_field("body").stream_block.child_blocks["interactive_html"]
        values = list(interactive_html_values(target.body))
        if not values:
            return False
        if any(not block.validate_value(value).is_valid for value in values):
            return False
        return True

    def guard_draft_trial_read(self, user, *, editing=False):
        if (getattr(self, "_protected_interactive_html_revision", False)
                or has_interactive_html(self.body) or has_interactive_html(self.intro)) and not (
            (
                (interactive_html_dev_trial_enabled() or interactive_html_public_enabled())
                if editing
                else (interactive_html_trial_enabled() or interactive_html_public_enabled())
            )
            and is_interactive_html_superuser(user)
        ):
            raise InteractiveHTMLUnavailable("交互式 HTML 草稿仅允许有效的超级用户在开启预览时查看；生产仅可导入。")

    def serve_preview(self, request, mode_name):
        self.guard_draft_trial_read(getattr(request, "user", None))
        return super().serve_preview(request, mode_name)

    def validate_for_publish(self, user=None, revision=None):
        if self.has_protected_interactive_html(revision=revision):
            if not self.can_publish_interactive_html(user, revision=revision):
                raise InteractiveHTMLUnavailable("含交互式 HTML 的版本禁止发布或排期。")
        return super().validate_for_publish(user=user, revision=revision)

    def hydrate_from_mongo(self, access_context=None):
        """
        方案 A【彻底脱水模式】：从 MongoDB 按生效版本指针精准水合恢复 intro 与 body 积木。
        PostgreSQL 物理行仅存 [] 空占位（2字节），彻底免除千万级长文导致的 TOAST 表膨胀！
        """
        from external_content.revision import get_effective_page_content
        from blog.blocks import BlogIntroBlocks, BlogBodyBlocks
        from external_content.store import MongoContentStore
        store = None
        try:
            if self.alias_of_id:
                # An alias has no drafts or own field versions. Never hydrate
                # through an unchecked alias.live_revision foreign key.
                if self.live and self.live_revision_id:
                    source, revision = self._get_live_alias_revision()
                    if self.live_revision_id == revision.pk:
                        snapshot = source.with_content_json(revision.content)
                        if snapshot.private_image_page_is_protected():
                            raise InteractiveHTMLUnavailable("别名不可读取交互式 HTML。")
                        self.intro, self.body = snapshot.intro, snapshot.body
                return
            store = MongoContentStore()
            data = get_effective_page_content(self, access_context=access_context, store=store)
            if data and not data.get("error"):
                if data.get("intro"):
                    intro_block = BlogIntroBlocks()
                    self.intro = intro_block.to_python(data["intro"])
                if data.get("body"):
                    body_block = BlogBodyBlocks()
                    self.body = body_block.to_python(data["body"])
        except PermissionDenied:
            # Do not let an editor save an empty replacement for an unsupported body.
            raise
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to hydrate page %s from MongoDB: %s", self.id, exc)
        finally:
            if store:
                store.close()

    def get_latest_revision_as_object(self):
        """后台编辑或预览时，从最新草稿版本指针中水合正文"""
        page = super().get_latest_revision_as_object()
        if not getattr(page, "_hydrated_from_revision", False) and hasattr(page, "hydrate_from_mongo"):
            from content_lifecycle.access import AccessContext, AccessMode
            is_clean_live = bool(getattr(page, "live", False) and not getattr(page, "has_unpublished_changes", False))
            mode = AccessMode.PUBLIC if is_clean_live else AccessMode.PREVIEW_DRAFT
            page.hydrate_from_mongo(access_context=AccessContext(mode=mode))
            page._hydrated_from_revision = True
        return page

    def save(self, clean=True, *args, **kwargs):
        """
        保存页面模型物理行时的写前脱水守卫：
        先在完整内存正文上执行校验（full_clean / minimal_clean），再于写入 PostgreSQL 前临时清空
        intro / body 为 []，避免 10 万字超长文产生无效 TOAST 写入，并在 finally 中恢复内存正文。
        """
        raw_intro = self.intro
        raw_body = self.body
        actor = self._resolve_interactive_html_actor()
        from media_library.references import validate_page_image_refs

        revoking = (
            not self._state.adding and not self.live and self.live_revision_id is None
            and set(kwargs.get("update_fields") or ()) == {"live", "live_revision", "has_unpublished_changes", "expired"}
        )
        if self._state.adding:
            self._guard_interactive_html_write(actor)
        with transaction.atomic():
            if not self._state.adding:
                Page.objects.select_for_update().filter(pk=self.pk).exists()
                if not revoking:
                    self._guard_interactive_html_write(actor)
            if not revoking:
                validate_page_image_refs(self, self.collect_media_references(), protected=self.private_image_page_is_protected())
            if clean:
                if self.live:
                    self.full_clean()
                else:
                    self.minimal_clean()
            try:
                self._private_images_checked_before_dehydration = True
                self.intro = []
                self.body = []
                return super().save(clean=False, *args, **kwargs)
            finally:
                self._private_images_checked_before_dehydration = False
                self.intro = raw_intro
                self.body = raw_body

    def serializable_data(self):
        """Revision 序列化前即执行脱水，防止大正文进入 wagtailcore_revision.content 首次写入。"""
        data = super().serializable_data()
        data["intro"] = []
        data["body"] = []
        pending = getattr(self, "_pending_external_pointers", None)
        if pending:
            data["_external_field_pointers"] = pending
        return data

    def with_content_json(self, content, *, for_copy=False):
        """
        Wagtail 8.1 官方反序列化入口重写：
        从 Revision content 字典中解析 _external_field_pointers，精准从 MongoDB 还原正文积木。
        完美兼容 Wagtail 原生的历史预览 (RevisionsView)、历史对比 (RevisionsCompareView) 与版本还原 (RevisionsRevertView)！
        """
        import json
        from uuid import UUID
        from external_content.store import MongoContentStore
        from blog.blocks import BlogIntroBlocks, BlogBodyBlocks

        content_dict = content if isinstance(content, dict) else json.loads(content)
        obj = super().with_content_json(content_dict)
        document_uuid = obj._alias_source_document_uuid if self.alias_of_id else obj.document_uuid

        pointers_list = content_dict.get("_external_field_pointers", [])
        reject_interactive_html(content_dict.get("intro"))
        if not isinstance(pointers_list, list):
            raise InteractiveHTMLUnavailable("交互式 HTML 保护检查：外置版本指针无效。")
        if pointers_list:
            store = None
            try:
                store = MongoContentStore()
                seen_fields = set()
                batch_pointers = []
                from external_content.contracts import FieldVersionPointer
                for item in pointers_list:
                    doc_uuid = UUID(item["document_uuid"])
                    field_name = item["field_name"]
                    version_id = item["version_id"]
                    expected_hash = item.get("content_hash")
                    if (
                        doc_uuid != document_uuid or field_name not in {"intro", "body"}
                        or field_name in seen_fields or not expected_hash
                    ):
                        raise InteractiveHTMLUnavailable("外置版本指针不属于当前页面或存在重复字段。")
                    seen_fields.add(field_name)
                    batch_pointers.append(
                        FieldVersionPointer(
                            document_uuid=doc_uuid,
                            field_name=field_name,
                            version_id=version_id,
                            schema_version=int(item.get("schema_version") or 1),
                            content_hash=expected_hash,
                        )
                    )
                payloads = store.get_field_versions_batch(batch_pointers)
                for item in pointers_list:
                    field_name = item["field_name"]
                    res = payloads[field_name]
                    if field_name in {"intro", "body"}:
                        if not isinstance(res.payload, list):
                            raise InteractiveHTMLUnavailable("无法核对试导草稿的外置正文。")
                        if field_name == "intro":
                            reject_interactive_html(res.payload)
                    if field_name == "intro" and res.payload:
                        obj.intro = BlogIntroBlocks().to_python(res.payload)
                    elif field_name == "body" and res.payload:
                        obj.body = BlogBodyBlocks().to_python(res.payload)
            finally:
                if store:
                    store.close()

        marker = content_dict.get("_contains_interactive_html")
        if marker is not None and marker is not obj.private_image_page_is_protected():
            raise InteractiveHTMLUnavailable("交互式 HTML 版本标记与已水合的正文不一致。")
        obj._protected_interactive_html_revision = obj.private_image_page_is_protected()
        if (for_copy or self.alias_of_id) and obj._protected_interactive_html_revision:
            raise InteractiveHTMLUnavailable("不可复制或同步交互式 HTML。")
        obj._hydrated_from_revision = True
        return obj

    def get_admin_display_title(self):
        title = super().get_admin_display_title()
        # 修复 Wagtail 8.1 RevisionsCompareView 在比较 "live" 正式版时直接拿 self.object 的盲区
        if self.live and (not getattr(self, "body", None) or len(getattr(self, "body", [])) == 0):
            from content_lifecycle.access import AccessContext, AccessMode
            self.hydrate_from_mongo(access_context=AccessContext(mode=AccessMode.PUBLIC))
        return title

    def save_revision(self, user=None, approved_go_live_at=None, changed=True, log_action=True, previous_revision=None, clean=True, overwrite_revision=None, **kwargs):
        """
        方案 A【彻底脱水模式】保存管线：
        1. 在 MongoDB 集合 content_field_versions 中生成带有 SHA-256 哈希的不可变快照；
        2. 在当前 Revision content 中绑定 _external_field_pointers 版本指针；
        3. 彻底清空 PostgreSQL 的 Revision 与 blog_blogpage 中的正文字符串，仅留 [] 占位。
        """
        raw_intro = self.intro
        raw_body = self.body
        contains_interactive_html = has_interactive_html(raw_body)
        # Reject unauthorized unsaved objects before opening a database transaction.
        if self._state.adding:
            self._guard_interactive_html_write(user, approved_go_live_at=approved_go_live_at)

        # 安全防线：严禁原地覆写已上线的正式版本或排期发布版本
        if overwrite_revision:
            if (contains_interactive_html
                    or overwrite_revision.id == self.live_revision_id
                    or overwrite_revision.approved_go_live_at is not None
                    or self._revision_has_interactive_html(overwrite_revision)):
                overwrite_revision = None

        with transaction.atomic():
            # Serialize the persisted protection check with latest_revision updates.
            if not self._state.adding:
                Page.objects.select_for_update().filter(pk=self.pk).exists()
                self._guard_interactive_html_write(user, approved_go_live_at=approved_go_live_at)
            old_latest_rev = getattr(self, "latest_revision", None)
            old_latest_rev_id = getattr(self, "latest_revision_id", None)
            old_latest_rev_time = getattr(self, "latest_revision_created_at", None)
            old_has_changes = getattr(self, "has_unpublished_changes", False)
            old_draft_title = getattr(self, "draft_title", None)
            store = None

            try:
                import json
                import uuid
                from external_content.store import MongoContentStore
                from external_content.revision import bind_pointers_to_revision_content

                doc_uuid = self.document_uuid
                pointers = []
                prepared = getattr(self, "_prepared_external_pointers", None)
                # An empty ETL list means no reusable snapshots. For protected drafts,
                # an explicitly supplied list must still account for every nonempty field.
                if not prepared and not contains_interactive_html:
                    prepared = None
                if prepared is not None:
                    candidates = {"intro": raw_intro, "body": raw_body}
                    if contains_interactive_html:
                        expected_fields = sorted(name for name, body in candidates.items() if body)
                        if sorted(ptr.field_name for ptr in prepared) != expected_fields:
                            raise InteractiveHTMLUnavailable("准备好的外置字段与当前草稿不一致。")
                    store = MongoContentStore()
                    for ptr in prepared:
                        if str(ptr.document_uuid) != str(doc_uuid):
                            raise ValueError("Prepared pointer document_uuid mismatch for BlogPage")
                        payload = store.get_field_version(
                            document_uuid=doc_uuid,
                            field_name=ptr.field_name,
                            version_id=ptr.version_id,
                            expected_hash=ptr.content_hash,
                        ).payload
                        if not isinstance(payload, list):
                            raise InteractiveHTMLUnavailable("准备好的外置正文与当前草稿不一致。")
                        if contains_interactive_html:
                            # Compare before Wagtail expands defaults during revision validation.
                            if payload != candidates[ptr.field_name].get_prep_value():
                                raise InteractiveHTMLUnavailable("准备好的外置正文与当前草稿不一致。")
                        else:
                            # Legacy ETL snapshots need not match Wagtail's generated IDs/defaults,
                            # but a prepared pointer must never hide HTML from the revision marker.
                            reject_interactive_html(payload)

                with self.interactive_html_write_as(user):
                    revision = super().save_revision(
                        user=user,
                        approved_go_live_at=approved_go_live_at,
                        changed=changed,
                        log_action=log_action,
                        previous_revision=previous_revision,
                        clean=clean,
                        overwrite_revision=overwrite_revision,
                        **kwargs,
                    )
                if store is None:
                    store = MongoContentStore()
                if prepared is not None:
                    for ptr in prepared:
                        if str(ptr.document_uuid) != str(doc_uuid):
                            raise ValueError("Prepared pointer document_uuid mismatch for BlogPage")
                        pointers.append(ptr)
                else:
                    op_id = f"op_rev_{revision.id}_{uuid.uuid4().hex[:8]}"

                    # 1. 将 intro 积木流全量外置保存到 MongoDB
                    if raw_intro:
                        intro_val = raw_intro.get_prep_value() if hasattr(raw_intro, "get_prep_value") else list(raw_intro)
                        ptr_intro = store.save_field_version(
                            document_uuid=doc_uuid,
                            field_name="intro",
                            payload=intro_val,
                            model_label="blog.BlogPage",
                            operation_id=f"{op_id}_intro",
                        )
                        pointers.append(ptr_intro)

                    # 2. 将 body 积木流全量外置保存到 MongoDB
                    if raw_body:
                        body_val = raw_body.get_prep_value() if hasattr(raw_body, "get_prep_value") else list(raw_body)
                        ptr_body = store.save_field_version(
                            document_uuid=doc_uuid,
                            field_name="body",
                            payload=body_val,
                            model_label="blog.BlogPage",
                            operation_id=f"{op_id}_body",
                        )
                        pointers.append(ptr_body)

                # 3. 在 Revision 中无条件记录外置版本指针，并彻底清空 Revision 字典中的正文大文本
                content_dict = revision.content if isinstance(revision.content, dict) else json.loads(revision.content)
                bind_pointers_to_revision_content(content_dict, pointers)
                # 彻底脱水：PostgreSQL Revision 仅存指针，不存大 JSON
                content_dict["intro"] = []
                content_dict["body"] = []
                content_dict["_contains_interactive_html"] = contains_interactive_html
                if private_images := getattr(revision, "_validated_private_images", ()):
                    content_dict["_private_image_bindings"] = {
                        "page": self.pk, "document": str(self.document_uuid),
                        "images": sorted(str(uid) for uid in private_images),
                    }
                else:
                    content_dict.pop("_private_image_bindings", None)
                revision.content = content_dict
                revision.save(update_fields=["content"])

                # 4. 彻底脱水：将 PostgreSQL 主表 blog_blogpage 的物理列清空为 []
                BlogPage.objects.filter(id=self.id).update(intro=[], body=[])

                # 保持内存对象状态，供后续信号与搜索投影直接使用
                self.intro = raw_intro
                self.body = raw_body

                # 5. 草稿版本滑动窗口修剪契约 (RECYCLE-RETENTION-03)
                self.prune_unpublished_draft_revisions(current_revision=revision)

            except Exception:
                self.latest_revision = old_latest_rev
                self.latest_revision_id = old_latest_rev_id
                self.latest_revision_created_at = old_latest_rev_time
                self.has_unpublished_changes = old_has_changes
                self.draft_title = old_draft_title
                raise
            finally:
                if store:
                    try:
                        store.close()
                    except Exception:
                        pass

        return revision

    def get_context(self, request, *args, **kwargs):
        # 方案 A【彻底脱水模式】：仅在尚未从特定 Revision 水合时，从 MongoDB 精准水合生效版本的正文积木
        if not getattr(self, "_hydrated_from_revision", False) and (not getattr(self, "body", None) or len(getattr(self, "body", [])) == 0):
            from content_lifecycle.access import AccessContext, AccessMode
            is_preview = getattr(request, "is_preview", False) or getattr(request, "in_preview_panel", False)
            mode = AccessMode.PREVIEW_DRAFT if is_preview else AccessMode.PUBLIC
            ctx = AccessContext(user=getattr(request, "user", None), mode=mode)
            self.hydrate_from_mongo(access_context=ctx)

        if getattr(request, "is_preview", False):
            self.guard_draft_trial_read(getattr(request, "user", None))

        context = super().get_context(request, *args, **kwargs)
        # 1. 真实有效面包屑导航 (过滤回收节点与根节点)
        ancestors = []
        for ancestor in self.get_ancestors():
            if ancestor.is_root():
                continue
            if getattr(ancestor, "is_recycled", False):
                continue
            ancestors.append(ancestor)
        context["breadcrumbs"] = ancestors

        # 2. 贡献人员列表 (按 sort_order 排序并加载关联 person)
        context["authors"] = self.authors.select_related("person").all()

        # 3. 独立图集 (文末展示，按 sort_order 排序并加载关联 image)
        context["gallery_images"] = self.gallery_images.select_related("image").all()

        # 4. 标签列表
        context["tags"] = self.tags.all()

        # 5. 草稿预览与版本判定
        in_preview = getattr(request, "is_preview", False) or getattr(request, "in_preview_panel", False)
        context["is_preview"] = in_preview

        # 6. 全站共享详情壳层与单次服务端 TOC 数据
        from content_blocks.rendering.detail import build_detail_presentation
        context["detail"] = build_detail_presentation(self, request)
        return context
