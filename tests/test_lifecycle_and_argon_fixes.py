"""
Wagtail 8.1 生命周期审核与剩余未测核心流程回归测试。
覆盖页面复制/别名转换水合、live 版本对比隔离、RoutablePage/子树回收路由、
回收站冲突弹窗与全字段还原、评论 5 分钟编辑前端契约、音视频发布门禁、
导航栏死链过滤与常驻搜索订阅、媒体网关缓存头及超期自动清理冷却触发。
"""

from datetime import date, timedelta
from io import BytesIO
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image as PILImage
from wagtail.actions.convert_alias import ConvertAliasPageAction
from wagtail.actions.copy_page import CopyPageAction
from wagtail.actions.create_alias import CreatePageAliasAction
from wagtail.coreutils import get_supported_content_language_variant
from wagtail.models import Collection, Locale, Page, Site
from wagtail.rich_text import RichText

from blog.models import BlogIndexPage, BlogPage, BlogPageGalleryImage, BlogPagePerson
from comments.models import Comment
from comments.services import CommentService
from content_lifecycle.models import RecycleBatch
from content_lifecycle.permissions import ensure_author_role_infrastructure
from content_lifecycle.recycle import RecycleService
from external_content.contracts import VersionNotFoundError
from guides.models import GuideIndexPage, GuidePage, GuidePageAuthor, GuideRelatedPage, GuideTopic
from home.models import HomePage
from media_library.models import Audio, CustomDocument, CustomImage, MediaReferenceRecord, Video, VisibilityChoices
from people.models import Person
from portfolio.models import PortfolioIndexPage, ProjectPage, ProjectPagePerson
from site_settings.models import NavigationSettings
from taxonomy.models import TagIndexPage

User = get_user_model()


def _make_png(name: str = "img.png") -> SimpleUploadedFile:
    buf = BytesIO()
    PILImage.new("RGB", (20, 20), (15, 110, 200)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


class LifecycleAndArgonFixesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        Locale.objects.get_or_create(
            language_code=get_supported_content_language_variant(settings.LANGUAGE_CODE)
        )
        if Collection.get_first_root_node() is None:
            Collection.add_root(name="Root")
        root = Page.get_first_root_node() or Page.add_root(title="Root")
        cls.home = HomePage.objects.first()
        if cls.home is None:
            slug = "home" if not root.get_children().filter(slug="home").exists() else f"home-{uuid4().hex[:6]}"
            cls.home = HomePage(title="Home", slug=slug)
            root.add_child(instance=cls.home)
            cls.home.save_revision().publish()
        if not Site.objects.filter(hostname="localhost").exists():
            is_default = not Site.objects.filter(is_default_site=True).exists()
            Site.objects.create(hostname="localhost", port=80, root_page=cls.home, is_default_site=is_default)
        Site.clear_site_root_paths_cache()

        cls.infra = ensure_author_role_infrastructure()
        cls.authors_group = cls.infra["authors_group"]
        cls.superuser = User.objects.create_superuser(
            username=f"laf_su_{uuid4().hex[:6]}",
            email="laf_su@test.com",
            password="StrongAdminPassword!123",
        )
        cls.author_a = User.objects.create_user(
            username=f"laf_a_{uuid4().hex[:6]}",
            password="AuthorPassword!123",
            is_active=True,
        )
        cls.author_a.groups.add(cls.authors_group)
        cls.person_a = Person.objects.create(name="LAF Author A", linked_user=cls.author_a)

        cls.member = User.objects.create_user(
            username=f"laf_m_{uuid4().hex[:6]}",
            password="MemberPassword!123",
            is_active=True,
        )

        cls.blog_index = BlogIndexPage(title="LAF Blog", slug=f"laf-blog-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.blog_index)
        cls.blog_index.save_revision(user=cls.superuser).publish(user=cls.superuser)

        cls.guide_index = GuideIndexPage(title="LAF Guide", slug=f"laf-guide-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.guide_index)
        cls.guide_index.save_revision(user=cls.superuser).publish(user=cls.superuser)

        cls.portfolio_index = PortfolioIndexPage(title="LAF Port", slug=f"laf-port-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.portfolio_index)
        cls.portfolio_index.save_revision(user=cls.superuser).publish(user=cls.superuser)

        cls.topic_a = GuideTopic.objects.create(name=f"TopicA-{uuid4().hex[:4]}", slug=f"topa-{uuid4().hex[:4]}")
        cls.topic_b = GuideTopic.objects.create(name=f"TopicB-{uuid4().hex[:4]}", slug=f"topb-{uuid4().hex[:4]}")

    def test_01_copy_published_pages_without_draft_preserves_mongo_body(self):
        blog = BlogPage(title="Orig Blog", slug=f"ob-{uuid4().hex[:6]}", owner=self.author_a, authored_on=date(2026, 7, 1))
        image = CustomImage.objects.create(
            title="Copy body image", file=_make_png("copy-body.png"),
            uploaded_by_user=self.author_a, visibility=VisibilityChoices.PUBLIC,
        )
        blog.intro = [("rich_text", RichText("<p>COPY_INTRO_KEEP</p>"))]
        blog.body = [("markdown", "COPY_BODY_KEEP_BLOG"), ("image", {"image": image})]
        self.blog_index.add_child(instance=blog)
        BlogPagePerson.objects.create(page=blog, person=self.person_a, role="primary_author")
        blog.save_revision(user=self.author_a).publish(user=self.author_a)

        # 1. Python copy() API
        copied_api = blog.copy(
            to=self.blog_index,
            update_attrs={"title": "Copy Blog API", "slug": f"cb-api-{uuid4().hex[:6]}"},
            user=self.author_a,
        )
        copied_api.refresh_from_db()
        api_obj = copied_api.get_latest_revision_as_object()
        self.assertIn("COPY_BODY_KEEP_BLOG", str(api_obj.body))
        self.assertIn("COPY_INTRO_KEEP", str(api_obj.intro))

        # 2. Wagtail CopyView POST (UI 入口直接传 Page 基类给 CopyPageAction)
        client = Client()
        client.force_login(self.author_a)
        new_slug = f"cb-ui-{uuid4().hex[:6]}"
        res = client.post(
            reverse("wagtailadmin_pages:copy", args=[blog.id]),
            {"new_title": "Copy Blog UI", "new_slug": new_slug, "new_parent_page": self.blog_index.id},
        )
        self.assertIn(res.status_code, (302, 200))
        copied_ui = BlogPage.objects.get(slug=new_slug)
        ui_obj = copied_ui.get_latest_revision_as_object()
        self.assertIn("COPY_BODY_KEEP_BLOG", str(ui_obj.body))
        self.assertIn("COPY_INTRO_KEEP", str(ui_obj.intro))
        self.assertRedirects(res, reverse("wagtailadmin_explore", args=[self.blog_index.pk]), fetch_redirect_response=False)
        self.assertFalse(copied_ui.live)
        self.assertEqual(copied_ui.owner_id, self.author_a.pk)
        self.assertEqual(len({blog.document_uuid, copied_api.document_uuid, copied_ui.document_uuid}), 3)
        for copied in (copied_api, copied_ui):
            revision = copied.latest_revision
            self.assertEqual(copied.revisions.count(), 1)
            self.assertEqual(
                {ptr["document_uuid"] for ptr in revision.content["_external_field_pointers"]},
                {str(copied.document_uuid)},
            )
            self.assertTrue(MediaReferenceRecord.objects.filter(
                page_id=copied.pk, revision_id=revision.pk, asset_id=image.public_id, field_name="body",
            ).exists())

        # 3. ProjectPage copy()
        proj = ProjectPage(title="Orig Proj", slug=f"op-{uuid4().hex[:6]}", owner=self.author_a, authored_on=date(2026, 7, 1))
        proj.body = [("markdown", "COPY_PROJ_BODY_KEEP")]
        self.portfolio_index.add_child(instance=proj)
        ProjectPagePerson.objects.create(page=proj, person=self.person_a, role="负责人")
        proj.save_revision(user=self.author_a).publish(user=self.author_a)
        copied_proj = proj.copy(
            to=self.portfolio_index,
            update_attrs={"title": "Copy Proj", "slug": f"cp-{uuid4().hex[:6]}"},
            user=self.author_a,
        )
        self.assertIn("COPY_PROJ_BODY_KEEP", str(copied_proj.get_latest_revision_as_object().body))

    def test_copy_uses_one_snapshot_for_body_cover_and_gallery(self):
        old, new = [
            CustomImage.objects.create(
                title=name, file=_make_png(f"{name}.png"), uploaded_by_user=self.superuser,
                visibility=VisibilityChoices.PUBLIC,
            )
            for name in ("old-cover", "new-cover")
        ]
        page = BlogPage(title="Old title", slug="snapshot-source", live=False, featured_image=old)
        self.blog_index.add_child(instance=page)
        BlogPageGalleryImage.objects.create(page=page, image=old)
        page.title = "Snapshot title"
        page.featured_image = new
        page.gallery_images.set([BlogPageGalleryImage(page=page, image=new)])
        page.body = [("markdown", "SNAPSHOT_BODY")]
        revision = page.save_revision()
        for live in (False, True):
            if live:
                revision.publish()
                page.refresh_from_db()
                page.title = "Unapproved title"
                page.featured_image = old
                page.gallery_images.set([BlogPageGalleryImage(page=page, image=old)])
                page.body = [("markdown", "UNAPPROVED_BODY")]
                page.save_revision()
                BlogPage.objects.filter(pk=page.pk).update(featured_image=old)
                BlogPageGalleryImage.objects.filter(page=page).update(image=old)
            copied = page.copy(
                to=self.blog_index, keep_live=live, update_attrs={"slug": f"snapshot-copy-{int(live)}"},
            )
            snapshot = copied.latest_revision.as_object()
            self.assertEqual(snapshot.title, "Snapshot title")
            self.assertEqual(snapshot.featured_image_id, new.pk)
            self.assertEqual(snapshot.gallery_images.get().image_id, new.pk)
            self.assertIn("SNAPSHOT_BODY", str(snapshot.body))
            self.assertNotIn("UNAPPROVED_BODY", str(snapshot.body))
            refs = MediaReferenceRecord.objects.filter(page_id=copied.pk, revision_id=copied.latest_revision_id)
            self.assertEqual(set(refs.values_list("asset_id", flat=True)), {new.public_id})

    def test_copy_rejects_identity_overrides_even_when_skipping_permissions(self):
        page = BlogPage(title="Identity source", slug="identity-source", live=False)
        self.blog_index.add_child(instance=page)
        revision = page.save_revision()
        for field, value in (
            ("owner", self.author_a), ("owner_id", self.author_a.pk), ("document_uuid", uuid4()),
            ("alias_of_id", page.pk), ("latest_revision_id", revision.pk), ("live_revision_id", revision.pk),
            ("_prepared_external_pointers", []),
        ):
            with self.subTest(field=field), self.assertRaises(PermissionDenied):
                CopyPageAction(
                    page, to=self.blog_index, keep_live=False, user=self.superuser,
                    update_attrs={"slug": "forged-copy", field: value},
                ).execute(skip_permission_checks=True)
            self.assertFalse(Page.objects.filter(slug="forged-copy").exists())

    def test_missing_mongo_version_aborts_entire_recursive_copy(self):
        for parent, child in (
            (self.portfolio_index, ProjectPage(
                title="Project", slug="missing-project", live=False, body=[("markdown", "PROJECT_BODY")],
            )),
            (self.guide_index, GuidePage(
                title="Guide", slug="missing-guide", topic=self.topic_a, live=False,
                body=[("step", {"step_number": "1", "title": "Step", "content": RichText("<p>Guide</p>")})],
            )),
        ):
            parent.add_child(instance=child)
            revision = child.save_revision()
            pointer = revision.content["_external_field_pointers"][0]
            for key, invalid in (("document_uuid", str(uuid4())), ("content_hash", "")):
                original = pointer[key]
                pointer[key] = invalid
                revision.save(update_fields=["content"])
                with self.subTest(child=child.slug, key=key), self.assertRaises(PermissionDenied):
                    child.copy(to=parent, keep_live=False, update_attrs={"slug": "invalid-pointer"})
                self.assertFalse(Page.objects.filter(slug="invalid-pointer").exists())
                pointer[key] = original
            pointer["version_id"] = uuid4().hex
            revision.save(update_fields=["content"])
            with self.subTest(child=child.slug), self.assertRaises(VersionNotFoundError):
                parent.copy(recursive=True, to=self.home, keep_live=False, update_attrs={"slug": "failed-tree"})
            self.assertFalse(Page.objects.filter(slug="failed-tree").exists())

    def test_recursive_base_page_copy_hydrates_each_node_without_copying_external_history(self):
        parent = BlogIndexPage(title="Copy parent", slug="copy-parent")
        self.home.add_child(instance=parent)
        for title in ("Parent old", "Parent current"):
            parent.title = title
            parent.save_revision().publish()
        child = BlogPage(
            title="External child", slug="external-child", body=[("markdown", "CHILD_LIVE_BODY")],
        )
        parent.add_child(instance=child)
        child.save_revision().publish()
        child.body = [("markdown", "CHILD_PRIVATE_DRAFT")]
        child.save_revision()

        copied = Page.objects.get(pk=parent.pk).copy(
            recursive=True, to=self.home, update_attrs={"slug": "copied-parent"},
        )
        copied_child = copied.get_children().get(slug=child.slug).specific
        self.assertEqual(copied.revisions.count(), 3)  # Non-external page: two historical revisions and the new one.
        self.assertEqual(copied_child.revisions.count(), 1)
        self.assertNotEqual(copied_child.document_uuid, child.document_uuid)
        self.assertTrue(copied_child.live)
        copied_body = str(copied_child.live_revision.as_object().body)
        self.assertIn("CHILD_LIVE_BODY", copied_body)
        self.assertNotIn("CHILD_PRIVATE_DRAFT", copied_body)

    def test_recursive_copy_and_alias_cannot_bypass_recycled_child_guard(self):
        child = BlogPage(title="Recycled child", slug="recycled-copy-child")
        self.blog_index.add_child(instance=child)
        RecycleService.recycle_page_or_subtree(child, actor=self.superuser)
        # Test the entry alone as well as the model flag, including a stale generic Page instance.
        BlogPage.objects.filter(pk=child.pk).update(is_recycled=False)
        parent = Page.objects.get(pk=self.blog_index.pk)
        target = Page.objects.get(pk=self.home.pk)
        attempts = (
            lambda: parent.copy(
                recursive=True, to=target, update_attrs={"slug": "blocked-copy"},
            ),
            lambda: CopyPageAction(
                parent, recursive=True, to=target, update_attrs={"slug": "blocked-copy"},
            ).execute(skip_permission_checks=True),
            lambda: parent.create_alias(recursive=True, parent=target, update_slug="blocked-alias"),
            lambda: CreatePageAliasAction(
                parent, recursive=True, parent=target, update_slug="blocked-alias",
            ).execute(skip_permission_checks=True),
        )
        for attempt in attempts:
            with self.assertRaises(PermissionDenied):
                attempt()
            self.assertFalse(target.get_children().filter(slug__in=["blocked-copy", "blocked-alias"]).exists())

    def test_alias_publishes_only_the_current_source_revision(self):
        source = BlogPage(
            title="Alias source", slug="alias-source", live=False,
            body=[("markdown", "ALIAS_FIRST_DRAFT")],
        )
        self.blog_index.add_child(instance=source)
        first_draft = source.save_revision()
        alias = source.create_alias(parent=self.blog_index, update_slug="alias-live")
        chained = alias.create_alias(parent=self.blog_index, update_slug="alias-chained")
        with self.assertRaises(PermissionDenied):
            alias.copy(to=self.blog_index, keep_live=False, update_attrs={"slug": "empty-alias-copy"})
        self.assertFalse(Page.objects.filter(slug="empty-alias-copy").exists())
        self.client.force_login(self.superuser)
        self.assertEqual(self.client.post(
            reverse("wagtailadmin_pages:convert_alias", args=[alias.pk]), HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        ).status_code, 403)
        alias.refresh_from_db()
        self.assertEqual(alias.alias_of_id, source.pk)
        source.body = [("markdown", "ALIAS_PUBLIC_BODY")]
        published = source.save_revision()
        source.body = [("markdown", "ALIAS_LATER_PRIVATE_DRAFT")]
        later_draft = source.save_revision()
        published.publish()

        client = Client(HTTP_HOST="localhost")
        for item in (alias, chained):
            item.refresh_from_db()
            self.assertTrue(item.live)
            self.assertEqual(item.live_revision_id, published.pk)
            self.assertFalse(item.revisions.exists())
            self.assertNotEqual(item.document_uuid, source.document_uuid)
            response = client.get(item.get_url())
            self.assertContains(response, "ALIAS_PUBLIC_BODY")
            self.assertNotContains(response, "ALIAS_LATER_PRIVATE_DRAFT")
            for draft in (first_draft, later_draft):
                with self.assertRaises(PermissionDenied):
                    item.with_content_json(draft.content)

        other = BlogPage(title="Other source", slug="alias-other", body=[("markdown", "OTHER_PUBLIC_BODY")])
        self.blog_index.add_child(instance=other)
        foreign = other.save_revision()
        foreign.publish()
        for item in (alias, source, other):
            incompatible = published if item.pk == other.pk else foreign
            with self.assertRaises(PermissionDenied):
                item.with_content_json(incompatible.content)
        source.alias_of_id = other.pk  # An in-memory alias claim cannot authorize foreign pointers.
        with self.assertRaises(PermissionDenied):
            source.with_content_json(foreign.content)

        Page.objects.filter(pk=alias.pk).update(live_revision=foreign)
        response = client.get(alias.get_url())
        self.assertNotContains(response, "OTHER_PUBLIC_BODY")
        self.assertNotContains(response, "ALIAS_LATER_PRIVATE_DRAFT")

    def test_guide_and_project_alias_copy_tracks_republished_source(self):
        for parent, source in (
            (self.guide_index, GuidePage(title="Guide", slug="guide-source", topic=self.topic_a, live=False)),
            (self.portfolio_index, ProjectPage(title="Project", slug="project-source", live=False)),
        ):
            with self.subTest(model=type(source).__name__):
                parent.add_child(instance=source)
                for marker in ("FIRST_RELEASE", "SECOND_RELEASE", "PRIVATE_DRAFT"):
                    if isinstance(source, GuidePage):
                        source.body = [("step", {
                            "step_number": "1", "title": marker, "content": RichText("<p>Step</p>"),
                        })]
                    else:
                        source.body = [("markdown", marker)]
                    revision = source.save_revision(user=self.superuser)
                    if marker == "PRIVATE_DRAFT":
                        break
                    revision.publish(user=self.superuser)
                    source.refresh_from_db()
                    if marker == "FIRST_RELEASE":
                        alias = source.create_alias(parent=parent, update_slug="tracked-alias", user=self.superuser)

                alias.refresh_from_db()
                self.assertEqual(alias.live_revision_id, source.live_revision_id)
                self.assertFalse(alias.revisions.exists())
                copied = alias.copy(to=parent, keep_live=False, update_attrs={"slug": "tracked-copy"})
                body = str(copied.latest_revision.as_object().body.get_prep_value())
                self.assertIn("SECOND_RELEASE", body)
                self.assertNotIn("FIRST_RELEASE", body)
                self.assertNotIn("PRIVATE_DRAFT", body)

    def test_direct_convert_alias_action_hydrates_persisted_alias(self):
        source = BlogPage(title="Direct source", slug="direct-source", live=False)
        source.intro = [("rich_text", RichText("<p>DIRECT_PUBLIC_INTRO</p>"))]
        source.body = [("markdown", "DIRECT_PUBLIC_BODY")]
        self.blog_index.add_child(instance=source)
        source.save_revision(user=self.superuser).publish(user=self.superuser)
        source.refresh_from_db()
        alias = source.create_alias(parent=self.blog_index, update_slug="direct-alias", user=self.superuser)
        source.body = [("markdown", "DIRECT_PRIVATE_DRAFT")]
        source.save_revision(user=self.superuser)

        # No admin view or before_convert_alias_page hook runs on a direct action.
        row = BlogPage.objects.get(pk=alias.pk)
        self.assertFalse(row.body)
        ConvertAliasPageAction(row, user=self.superuser).execute(skip_permission_checks=True)
        row.refresh_from_db()
        self.assertIsNone(row.alias_of_id)
        self.assertEqual(row.document_uuid, alias.document_uuid)
        self.assertNotEqual(row.document_uuid, source.document_uuid)
        self.assertEqual(row.live_revision_id, row.latest_revision_id)
        snapshot = row.live_revision.as_object()
        self.assertIn("DIRECT_PUBLIC_BODY", str(snapshot.body))
        self.assertIn("DIRECT_PUBLIC_INTRO", str(snapshot.intro))
        self.assertNotIn("DIRECT_PRIVATE_DRAFT", str(snapshot.body))
        self.assertEqual(
            {p["document_uuid"] for p in row.live_revision.content["_external_field_pointers"]},
            {str(row.document_uuid)},
        )

    def test_02_convert_alias_view_preserves_source_body_in_mongo_revision(self):
        blog = BlogPage(title="Source For Alias", slug=f"sfa-{uuid4().hex[:6]}", owner=self.superuser, authored_on=date(2026, 7, 1))
        blog.body = [("markdown", "ALIAS_CONVERT_BODY_KEEP")]
        self.blog_index.add_child(instance=blog)
        blog.save_revision(user=self.superuser).publish(user=self.superuser)

        alias = blog.create_alias(parent=self.blog_index, update_slug=f"al-{uuid4().hex[:6]}", user=self.superuser)
        self.assertIsNotNone(alias.alias_of_id)
        blog.refresh_from_db()
        self.assertEqual(alias.live_revision_id, blog.live_revision_id)
        blog.body = [("markdown", "ALIAS_CONVERT_BODY_KEEP_SYNCED")]
        blog.save_revision(user=self.superuser).publish(user=self.superuser)
        alias.refresh_from_db()
        blog.body = [("markdown", "ALIAS_CONVERT_PRIVATE_DRAFT")]
        blog.save_revision(user=self.superuser)
        chained = alias.create_alias(parent=self.blog_index, update_slug="another-alias", user=self.superuser)
        self.assertEqual(chained.alias_of_id, alias.pk)
        copied = chained.copy(to=self.blog_index, keep_live=False, update_attrs={"slug": "ordinary-copy"})
        self.assertIn("ALIAS_CONVERT_BODY_KEEP_SYNCED", str(copied.latest_revision.as_object().body))
        self.assertIsNone(copied.alias_of_id)

        client = Client()
        client.force_login(self.superuser)
        res = client.post(reverse("wagtailadmin_pages:convert_alias", args=[alias.id]))
        self.assertEqual(res.status_code, 302)

        converted = BlogPage.objects.get(id=alias.id)
        self.assertIsNone(converted.alias_of_id)
        rev_obj = converted.live_revision.as_object()
        self.assertIn("ALIAS_CONVERT_BODY_KEEP", str(rev_obj.body))
        self.assertIn("ALIAS_CONVERT_BODY_KEEP_SYNCED", str(rev_obj.body))
        self.assertNotIn("ALIAS_CONVERT_PRIVATE_DRAFT", str(rev_obj.body))

    def test_03_revisions_compare_live_uses_live_revision_not_draft_scalars(self):
        blog = BlogPage(title="LIVE_TITLE_V1", slug=f"cmp-{uuid4().hex[:6]}", owner=self.author_a, authored_on=date(2026, 7, 1))
        blog.body = [("markdown", "LIVE_BODY_V1")]
        self.blog_index.add_child(instance=blog)
        BlogPagePerson.objects.create(page=blog, person=self.person_a, role="primary_author")
        blog.save_revision(user=self.author_a).publish(user=self.author_a)

        blog.title = "DRAFT_TITLE_V2"
        blog.body = [("markdown", "DRAFT_BODY_V2")]
        draft_rev = blog.save_revision(user=self.author_a)

        # 模拟主表 title 被写入草稿标题或脏写时，对比 live...draft 仍应以 live_revision 为准
        BlogPage.objects.filter(pk=blog.pk).update(title="DIRTY_SCALAR_TITLE", draft_title="DRAFT_TITLE_V2")

        client = Client()
        client.force_login(self.author_a)
        res = client.get(reverse("wagtailadmin_pages:revisions_compare", args=[blog.id, "live", draft_rev.id]))
        self.assertEqual(res.status_code, 200)
        html_text = res.content.decode("utf-8")
        self.assertIn('class="deletion">LIVE</span>', html_text)
        self.assertIn("LIVE_BODY_V1", html_text)
        self.assertIn("DRAFT_BODY_V2", html_text)
        self.assertNotIn("DIRTY_SCALAR_TITLE", html_text)

    def test_04_routable_recycled_tag_index_subroute_and_child_under_recycled_parent(self):
        tag_idx = TagIndexPage(title="Recycled Tags", slug=f"rtags-{uuid4().hex[:6]}")
        self.home.add_child(instance=tag_idx)
        tag_idx.save_revision(user=self.superuser).publish(user=self.superuser)
        RecycleService.recycle_page_or_subtree(tag_idx, actor=self.superuser)

        client_su = Client(HTTP_HOST="localhost")
        client_su.force_login(self.superuser)
        res_sub = client_su.get(f"{tag_idx.get_url()}python/")
        self.assertEqual(res_sub.status_code, 404)
        self.assertIn("受控回收站", res_sub.content.decode("utf-8"))
        self.assertNotIn("受控回收站", Client(HTTP_HOST="localhost").get(f"{tag_idx.get_url()}python/").content.decode("utf-8"))

        # 父栏目回收时，子页面访问原前台 URL 也应显示精确回收时间
        sub_idx = BlogIndexPage(title="Parent Index", slug=f"pidx-{uuid4().hex[:6]}")
        self.home.add_child(instance=sub_idx)
        sub_idx.save_revision(user=self.superuser).publish(user=self.superuser)
        child = BlogPage(title="Child Under Recycled", slug=f"cur-{uuid4().hex[:6]}", owner=self.author_a, authored_on=date(2026, 7, 1))
        child.body = [("markdown", "child body")]
        sub_idx.add_child(instance=child)
        BlogPagePerson.objects.create(page=child, person=self.person_a, role="primary_author")
        child.save_revision(user=self.author_a).publish(user=self.author_a)
        child_url = child.get_url()

        RecycleService.recycle_page_or_subtree(sub_idx, actor=self.superuser)
        res_child = client_su.get(child_url)
        self.assertEqual(res_child.status_code, 404)
        self.assertIn("受控回收站", res_child.content.decode("utf-8"))

    def test_05_recycle_restore_conflict_form_and_full_field_restoration(self):
        # 1. 创建并发布包含完整字段与子表的 GuidePage + BlogPage + ProjectPage
        ref_guide = GuidePage(
            title="Ref Guide",
            slug=f"rg-{uuid4().hex[:6]}",
            owner=self.author_a,
            topic=self.topic_a,
            authored_on=date(2026, 7, 1),
        )
        ref_guide.body = [("step", {"step_number": "1", "title": "S1", "content": RichText("<p>ref</p>")})]
        self.guide_index.add_child(instance=ref_guide)
        GuidePageAuthor.objects.create(page=ref_guide, person=self.person_a, role="主笔作者")
        ref_guide.save_revision(user=self.author_a).publish(user=self.author_a)

        guide = GuidePage(
            title="Guide Orig Title",
            slug=f"gcol-{uuid4().hex[:6]}",
            owner=self.author_a,
            topic=self.topic_a,
            difficulty="beginner",
            estimated_minutes=10,
            authored_on=date(2026, 7, 1),
        )
        guide.body = [("step", {"step_number": "1", "title": "Step1", "content": RichText("<p>guide</p>")})]
        self.guide_index.add_child(instance=guide)
        GuidePageAuthor.objects.create(page=guide, person=self.person_a, role="主笔作者")
        GuideRelatedPage.objects.create(page=guide, related_page=ref_guide)
        guide.save_revision(user=self.author_a).publish(user=self.author_a)

        # 在草稿中修改 GuidePage 专属字段（live 仍为旧值，修改仅在最新 Revision 中）
        guide.title = "Guide Draft Updated Title"
        guide.topic = self.topic_b
        guide.difficulty = "advanced"
        guide.estimated_minutes = 45
        guide.seo_title = "Guide SEO Restore"
        guide.save_revision(user=self.author_a)

        orig_slug = guide.slug
        guide_old_placeholder = f"{orig_slug}-archived"
        batch = RecycleService.recycle_page_or_subtree(guide, actor=self.author_a)
        GuidePage.objects.filter(id=guide.id).update(slug=guide_old_placeholder)
        entry = batch.entries.get(page_id=guide.id)
        entry.original_slug = orig_slug
        entry.save(update_fields=["original_slug"])
        # 制造同 slug 碰撞页面
        collider = GuidePage(
            title="Collider",
            slug=orig_slug,
            owner=self.author_a,
            topic=self.topic_a,
            authored_on=date(2026, 7, 1),
        )
        collider.body = [("step", {"step_number": "1", "title": "CS1", "content": RichText("<p>c</p>")})]
        self.guide_index.add_child(instance=collider)
        GuidePageAuthor.objects.create(page=collider, person=self.person_a, role="主笔作者")
        collider.save_revision(user=self.author_a).publish(user=self.author_a)

        # GET restore_view 必须渲染冲突改名表单，而不能直接重定向报错退出
        client = Client()
        client.force_login(self.author_a)
        restore_url = reverse("recycle_bin:restore", args=[batch.pk])
        res_get = client.get(restore_url)
        self.assertEqual(res_get.status_code, 200)
        get_html = res_get.content.decode("utf-8")
        self.assertIn(f"name='slug_{guide.id}'", get_html)

        # POST 提交新 slug 恢复，核验所有 GuidePage 字段恢复完整
        new_slug = f"{orig_slug}-restored"
        res_post = client.post(restore_url, {f"slug_{guide.id}": new_slug})
        self.assertEqual(res_post.status_code, 302)
        restored = GuidePage.objects.get(id=guide.id)
        self.assertEqual(restored.slug, new_slug)
        self.assertEqual(restored.title, "Guide Draft Updated Title")
        self.assertEqual(restored.topic_id, self.topic_b.id)
        self.assertEqual(restored.difficulty, "advanced")
        self.assertEqual(restored.estimated_minutes, 45)
        self.assertEqual(restored.seo_title, "Guide SEO Restore")
        self.assertEqual(restored.related_guides.count(), 1)

        # 2. BlogPage gallery_images & ProjectPage star_count
        img = CustomImage.objects.create(title="GImg", file=_make_png("g.png"), uploaded_by_user=self.author_a)
        blog = BlogPage(title="Blog Gallery", slug=f"bg-{uuid4().hex[:6]}", owner=self.author_a, authored_on=date(2026, 7, 1))
        blog.body = [("markdown", "b")]
        self.blog_index.add_child(instance=blog)
        BlogPagePerson.objects.create(page=blog, person=self.person_a, role="primary_author")
        BlogPageGalleryImage.objects.create(page=blog, image=img, caption="cap1")
        blog.save_revision(user=self.author_a).publish(user=self.author_a)
        b_batch = RecycleService.recycle_page_or_subtree(blog, actor=self.author_a)
        RecycleService.restore_page_or_subtree(b_batch.batch_id, actor=self.author_a)
        blog.refresh_from_db()
        self.assertEqual(blog.gallery_images.count(), 1)

        proj = ProjectPage(title="Proj Star", slug=f"ps-{uuid4().hex[:6]}", owner=self.author_a, authored_on=date(2026, 7, 1), star_count=77)
        proj.body = [("markdown", "p")]
        self.portfolio_index.add_child(instance=proj)
        ProjectPagePerson.objects.create(page=proj, person=self.person_a, role="负责人")
        proj.save_revision(user=self.author_a).publish(user=self.author_a)
        proj.star_count = 123
        proj.save_revision(user=self.author_a)
        p_batch = RecycleService.recycle_page_or_subtree(proj, actor=self.author_a)
        RecycleService.restore_page_or_subtree(p_batch.batch_id, actor=self.author_a)
        proj.refresh_from_db()
        self.assertEqual(proj.star_count, 123)

        # 3. 父栏目被回收时：受限作者无权恢复父栏目，不应显示“自动连带恢复上级栏目”勾选框
        parent_col = BlogIndexPage(title="Recycled Parent Col", slug=f"rpc-{uuid4().hex[:6]}", owner=self.superuser)
        self.home.add_child(instance=parent_col)
        parent_col.save_revision(user=self.superuser).publish(user=self.superuser)
        sub_post = BlogPage(title="Sub Post", slug=f"sp-{uuid4().hex[:6]}", owner=self.author_a, authored_on=date(2026, 7, 1))
        sub_post.body = [("markdown", "sub")]
        parent_col.add_child(instance=sub_post)
        BlogPagePerson.objects.create(page=sub_post, person=self.person_a, role="primary_author")
        sub_post.save_revision(user=self.author_a).publish(user=self.author_a)

        child_batch = RecycleService.recycle_page_or_subtree(sub_post, actor=self.author_a)
        RecycleService.recycle_page_or_subtree(parent_col, actor=self.superuser)
        res_author = client.get(reverse("recycle_bin:restore", args=[child_batch.pk]))
        self.assertEqual(res_author.status_code, 200)
        self.assertNotIn("name='restore_parent_batch'", res_author.content.decode("utf-8"))
        self.assertIn("name='target_parent_id'", res_author.content.decode("utf-8"))

    def test_06_comment_edit_api_exposure_and_frontend_edit_contract(self):
        blog = BlogPage(title="Comment Edit Page", slug=f"ce-{uuid4().hex[:6]}", owner=self.author_a, authored_on=date(2026, 7, 1))
        blog.body = [("markdown", "comment edit body")]
        self.blog_index.add_child(instance=blog)
        BlogPagePerson.objects.create(page=blog, person=self.person_a, role="primary_author")
        blog.save_revision(user=self.author_a).publish(user=self.author_a)

        c = CommentService.post_comment(page=blog, author=self.member, raw_content="初始版本 V1", ip_address="127.0.0.1")
        CommentService.moderate_comment(c.id, "approve", reviewer=self.superuser)
        CommentService.edit_comment(c.id, self.member, "待审新版 V2")

        # 作者本人查询列表时返回 editable_raw_content 与 has_pending_edit=True；游客看不到
        client_m = Client(HTTP_HOST="localhost")
        client_m.force_login(self.member)
        res_m = client_m.get(reverse("api_v1:list_comments", args=[blog.id]))
        self.assertEqual(res_m.status_code, 200)
        item_m = res_m.json()["items"][0]
        self.assertTrue(item_m["is_editable"])
        self.assertTrue(item_m["has_pending_edit"])
        self.assertEqual(item_m["editable_raw_content"], "待审新版 V2")

        res_g = Client(HTTP_HOST="localhost").get(reverse("api_v1:list_comments", args=[blog.id]))
        item_g = res_g.json()["items"][0]
        self.assertFalse(item_g["is_editable"])
        self.assertFalse(item_g.get("has_pending_edit", False))
        self.assertNotIn("editable_raw_content", item_g)

        # 前端模板与 JS 具备编辑入口
        page_html = client_m.get(blog.get_url()).content.decode("utf-8")
        self.assertIn("data-edit-url-tpl=", page_html)
        from pathlib import Path
        js_text = (Path(__file__).resolve().parents[1] / "myblog" / "static" / "comments" / "js" / "comments_widget.js").read_text(encoding="utf-8")
        self.assertIn("edit-comment-btn", js_text)
        self.assertIn("has_pending_edit", js_text)

    def test_07_audio_video_publish_gate_blocks_restricted_for_non_superuser(self):
        aud = Audio.objects.create(
            title="Restricted Audio",
            file=ContentFile(b"fake-audio", name="test.mp3"),
            visibility=VisibilityChoices.RESTRICTED,
        )
        vid = Video.objects.create(
            title="Restricted Video",
            file=ContentFile(b"fake-video", name="test.mp4"),
            visibility=VisibilityChoices.RESTRICTED,
        )
        blog = BlogPage(title="AV Gate Page", slug=f"av-{uuid4().hex[:6]}", owner=self.author_a, authored_on=date(2026, 7, 1))
        blog.body = [
            ("audio", {"audio": aud, "title_override": "a"}),
            ("video", {"video": vid, "title_override": "v"}),
        ]
        self.blog_index.add_child(instance=blog)
        BlogPagePerson.objects.create(page=blog, person=self.person_a, role="primary_author")
        rev = blog.save_revision(user=self.author_a)
        with self.assertRaises(ValidationError):
            rev.publish(user=self.author_a)

        # 超级管理员发布本人的页面时自动转公开并放行
        blog.owner = self.superuser
        blog.save(clean=False)
        rev2 = blog.save_revision(user=self.superuser)
        rev2.publish(user=self.superuser)
        aud.refresh_from_db()
        vid.refresh_from_db()
        self.assertEqual(aud.visibility, VisibilityChoices.PUBLIC)
        self.assertEqual(vid.visibility, VisibilityChoices.PUBLIC)

    def test_08_base_html_filters_recycled_and_empty_nav_items_and_keeps_search_feeds(self):
        recycled_page = BlogPage(title="Nav Recycled", slug=f"nrec-{uuid4().hex[:6]}", owner=self.superuser, authored_on=date(2026, 7, 1))
        recycled_page.body = [("markdown", "nav")]
        self.blog_index.add_child(instance=recycled_page)
        recycled_page.save_revision(user=self.superuser).publish(user=self.superuser)
        RecycleService.recycle_page_or_subtree(recycled_page, actor=self.superuser)

        live_page = BlogPage(title="Nav Live", slug=f"nlive-{uuid4().hex[:6]}", owner=self.superuser, authored_on=date(2026, 7, 1))
        live_page.body = [("markdown", "nav live")]
        self.blog_index.add_child(instance=live_page)
        live_page.save_revision(user=self.superuser).publish(user=self.superuser)

        nav, _ = NavigationSettings.objects.get_or_create(singleton_key=1)
        nav.nav_items = [
            ("menu_item", {"label": "有效文章", "target_page": live_page, "external_url": "", "badge": "", "is_external": False}),
            ("menu_item", {"label": "死链占位", "target_page": None, "external_url": "", "badge": "", "is_external": False}),
            ("menu_item", {"label": "已回收入口", "target_page": recycled_page, "external_url": "", "badge": "", "is_external": False}),
        ]
        nav.save()

        html_text = Client(HTTP_HOST="localhost").get(self.blog_index.get_url()).content.decode("utf-8")
        self.assertIn("有效文章", html_text)
        self.assertNotIn("死链占位", html_text)
        self.assertNotIn("已回收入口", html_text)
        self.assertIn('href="/search/"', html_text)
        self.assertIn('href="/feeds/"', html_text)

    def test_09_rendition_cache_header_and_auto_purge_cooldown(self):
        col = self.infra["workspace_collection"]
        img = CustomImage.objects.create(
            title="Cache Img",
            file=_make_png("cache.png"),
            uploaded_by_user=self.author_a,
            collection=col,
            visibility=VisibilityChoices.RESTRICTED,
        )
        rendition = img.get_rendition("original")
        client_a = Client()
        client_a.force_login(self.author_a)
        res = client_a.get(rendition.url)
        self.assertEqual(res.status_code, 200)
        self.assertIn("private", res.get("Cache-Control", ""))

        # 30 天超期冷却触发：超过 30 天的批次自动销毁，未超期的保留，冷却期内不重复扫描
        from content_lifecycle.recycle import maybe_trigger_expired_recycle_purge

        old_page = BlogPage(title="Expired 35d", slug=f"exp-{uuid4().hex[:6]}", owner=self.author_a, authored_on=date(2026, 7, 1))
        old_page.body = [("markdown", "old")]
        self.blog_index.add_child(instance=old_page)
        BlogPagePerson.objects.create(page=old_page, person=self.person_a, role="primary_author")
        old_page.save_revision(user=self.author_a).publish(user=self.author_a)
        old_batch = RecycleService.recycle_page_or_subtree(old_page, actor=self.author_a)
        RecycleBatch.objects.filter(pk=old_batch.pk).update(recycled_at=timezone.now() - timedelta(days=35))

        fresh_page = BlogPage(title="Fresh 1d", slug=f"fr-{uuid4().hex[:6]}", owner=self.author_a, authored_on=date(2026, 7, 1))
        fresh_page.body = [("markdown", "fresh")]
        self.blog_index.add_child(instance=fresh_page)
        BlogPagePerson.objects.create(page=fresh_page, person=self.person_a, role="primary_author")
        fresh_page.save_revision(user=self.author_a).publish(user=self.author_a)
        fresh_batch = RecycleService.recycle_page_or_subtree(fresh_page, actor=self.author_a)

        cache.delete("recycle:auto_purge_cooldown")
        purged = maybe_trigger_expired_recycle_purge(force=False)
        self.assertEqual(purged, 1)
        old_batch.refresh_from_db()
        fresh_batch.refresh_from_db()
        self.assertEqual(old_batch.status, "purged")
        self.assertEqual(fresh_batch.status, "recycled")
        self.assertFalse(Page.objects.filter(id=old_page.id).exists())

    def test_10_custom_document_gateway_and_wagtaildocs_serve_enforce_visibility(self):
        col = self.infra["workspace_collection"]
        doc = CustomDocument.objects.create(
            title="Secret Doc",
            file=SimpleUploadedFile("secret.txt", b"top-secret-doc-bytes", content_type="text/plain"),
            uploaded_by_user=self.author_a,
            collection=col,
            visibility=VisibilityChoices.RESTRICTED,
        )
        self.assertTrue(doc.url.startswith("/media-gateway/document/"))
        self.assertNotIn(":9000", doc.url)

        wagtail_doc_url = reverse("wagtaildocs_serve", args=[doc.id, doc.filename])
        # 匿名与普通会员访问受限文档（无论是网关还是原生 /documents/）必须被 403 拦截，且绝不能 302 到 RustFS
        self.assertEqual(Client().get(doc.url).status_code, 403)
        self.assertEqual(Client().get(wagtail_doc_url).status_code, 403)
        client_m = Client()
        client_m.force_login(self.member)
        self.assertEqual(client_m.get(wagtail_doc_url).status_code, 403)

        # 作者本人可下载，且不暴露 :9000 重定向
        client_a = Client()
        client_a.force_login(self.author_a)
        res_a = client_a.get(wagtail_doc_url)
        self.assertEqual(res_a.status_code, 200)
        self.assertEqual(b"".join(res_a.streaming_content), b"top-secret-doc-bytes")
