"""批量公开文章资格回归：真实 Wagtail 页面与 PostgreSQL 投影。"""

from dataclasses import FrozenInstanceError
from datetime import timedelta
from unittest.mock import patch

from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from wagtail.models import Page, PageViewRestriction, Site

from blog.models import BlogIndexPage, BlogPage
from content_lifecycle.models import RecycleBatch, RecycleEntry
from discovery.models import PublishedSearchDocument
from discovery.public_articles import PublicArticleDTO, public_article_candidates, resolve_public_articles
from home.models import HomePage


@override_settings(ALLOWED_HOSTS=["reading.example.test", "nested.example.test", "unknown.example.test"])
class PublicArticleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.home = cls.add_page(Page.get_first_root_node(), HomePage, "reading-home")
        cls.site = Site.objects.create(hostname="reading.example.test", port=80, root_page=cls.home)
        cls.column = cls.add_page(cls.home, BlogIndexPage, "articles")
        cls.article = cls.chapter("public")

    @staticmethod
    def add_page(parent, model, slug, *, publish=True, **fields):
        parent.refresh_from_db()
        page = parent.add_child(instance=model(title=slug, slug=slug, live=False, **fields))
        revision = page.save_revision()
        if publish:
            revision.publish()
        page.refresh_from_db()
        return page

    @classmethod
    def chapter(cls, slug, *, parent=None, **fields):
        fields.setdefault("authored_on", cls.today)
        return cls.add_page(parent or cls.column, BlogPage, slug, **fields)

    def setUp(self):
        Site.clear_site_root_paths_cache()
        self.addCleanup(Site.clear_site_root_paths_cache)

    def request(self, host="reading.example.test"):
        return RequestFactory().get("/?site_id=999999", HTTP_HOST=host)

    def resolve(self, *page_ids, host="reading.example.test"):
        return resolve_public_articles(request=self.request(host), page_ids=page_ids)

    def test_public_dto_returns_current_live_version_not_draft_or_projection_url(self):
        page = self.article
        live_revision = page.live_revision_id
        page.title = "Unpublished title"
        page.authored_on = self.today + timedelta(days=7)
        draft = page.save_revision()
        self.assertNotEqual(draft.pk, live_revision)
        PublishedSearchDocument.objects.filter(page_id=page.pk).update(url_path="//wrong.example.test/")

        actual = self.resolve(page.pk)[page.pk]
        self.assertEqual(actual, PublicArticleDTO(
            page_id=page.pk,
            revision_id=live_revision,
            title="public",
            url="/articles/public/",
            authored_on=self.today,
        ))
        with self.assertRaises(FrozenInstanceError):
            actual.title = "not mutable"

    def test_current_wagtail_state_wins_over_stale_projections(self):
        unpublished = self.chapter("down")
        alias = self.chapter("alias")
        no_revision = self.chapter("no-revision")
        draft = self.chapter("draft", publish=False)
        Page.objects.filter(pk=unpublished.pk).update(live=False)
        Page.objects.filter(pk=alias.pk).update(alias_of_id=self.article.pk)
        Page.objects.filter(pk=no_revision.pk).update(live_revision_id=None)

        ids = (self.article.pk, unpublished.pk, alias.pk, no_revision.pk, draft.pk)
        candidates = public_article_candidates(site=self.site, today=self.today).filter(page_id__in=ids)
        self.assertEqual(set(candidates.values_list("page_id", flat=True)), {self.article.pk})
        self.assertEqual(set(self.resolve(*ids)), {self.article.pk})

    def test_projection_requires_matching_revision_path_depth_site_and_public_type(self):
        for index, change in enumerate((
            {"effective_revision_id": self.article.live_revision_id},
            {"root_path": f"{self.column.path}ZZZZ"},
            {"depth": self.article.depth + 1},
            {"site_id": None},
            {"index_generation": 2},
            {"type_key": "unregistered"},
            {"type_key": "blog_index"},
            {"is_live": False},
            {"is_recycled": True},
            {"authored_on": self.today + timedelta(days=1)},
        )):
            with self.subTest(change=change):
                page = self.chapter(f"projection-{index}")
                self.assertEqual(PublishedSearchDocument.objects.filter(page_id=page.pk).update(**change), 1)
                self.assertEqual(self.resolve(page.pk), {})

    def test_restrictions_and_recycle_state_block_the_page_and_its_descendants(self):
        restricted = self.chapter("restricted")
        parent = self.chapter("blocked-parent")
        child = self.chapter("blocked-child", parent=parent)
        flagged = self.chapter("flagged")
        PageViewRestriction.objects.create(page=restricted, restriction_type=PageViewRestriction.LOGIN)
        BlogPage.objects.filter(pk=flagged.pk).update(is_recycled=True)
        self.assertEqual(set(self.resolve(self.article.pk, restricted.pk, flagged.pk)), {self.article.pk})

        for node in (parent, self.column):
            with self.subTest(ancestor=node.pk):
                restriction = PageViewRestriction.objects.create(page=node, restriction_type=PageViewRestriction.LOGIN)
                self.assertEqual(self.resolve(child.pk), {})
                restriction.delete()

        Page.objects.filter(pk=parent.pk).update(live=False)
        self.assertEqual(self.resolve(child.pk), {})
        Page.objects.filter(pk=parent.pk).update(live=True)
        self.assertIn(child.pk, self.resolve(child.pk))

        batch = RecycleBatch.objects.create(root_page_id=parent.pk)
        entry = RecycleEntry.objects.create(
            batch=batch, page_id=parent.pk, parent_id=self.column.pk,
            original_slug=parent.slug, original_path=parent.path,
            original_depth=parent.depth, original_url_path=parent.url_path,
            status="recycled",
        )
        for status in ("recycled", "restoring"):
            with self.subTest(status=status):
                RecycleEntry.objects.filter(pk=entry.pk).update(status=status)
                self.assertEqual(self.resolve(parent.pk, child.pk), {})

    def test_host_port_cross_site_and_nested_root_are_checked_even_with_stale_site_id(self):
        nested = self.chapter("nested")
        child = self.chapter("nested-child", parent=nested)
        nested_site = Site.objects.create(hostname="nested.example.test", port=80, root_page=nested)
        Site.clear_site_root_paths_cache()

        self.assertEqual(set(self.resolve(self.article.pk, nested.pk, child.pk)), {self.article.pk})
        PublishedSearchDocument.objects.filter(page_id=child.pk).update(site_id=nested_site.pk)
        self.assertEqual(set(self.resolve(self.article.pk, child.pk, host="nested.example.test")), {child.pk})
        for host in ("unknown.example.test", "reading.example.test:8080", "rejected.example.test"):
            with self.subTest(host=host):
                self.assertEqual(self.resolve(self.article.pk, host=host), {})
        self.assertEqual(resolve_public_articles(request=None, page_ids=[self.article.pk]), {})

    def test_does_not_return_invalid_canonical_url(self):
        for path in ("//other.example.test/", "/%2Fother.example.test/", "/foo/../bar/", "/a/?from=x"):
            with self.subTest(path=path), patch.object(
                Page, "get_url_parts", return_value=(self.site.pk, self.site.root_url, path)
            ):
                self.assertEqual(self.resolve(self.article.pk), {})

    def test_only_first_fifty_distinct_positive_integer_ids_are_examined(self):
        other = self.chapter("over-the-limit")
        with self.assertNumQueries(0):
            self.assertEqual(self.resolve(True, 0, -1, str(self.article.pk), 1.0, 2**31), {})
        # 有效但不存在的 ID 也占额度；重复和非法项不消耗额度。
        ids = [*range(100_000, 100_049), 100_000, False, -1, self.article.pk, other.pk]
        self.assertEqual(set(self.resolve(*ids)), {self.article.pk})
