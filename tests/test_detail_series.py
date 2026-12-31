"""详情页连读契约：真实 Wagtail 树、SQL 投影和公开资格，不依赖 Mongo 正文。"""

from datetime import date, timedelta
from unittest.mock import patch

from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from wagtail.models import Page, PageViewRestriction, Site

from blog.models import BlogIndexPage, BlogPage
from content_blocks.rendering.detail import build_detail_presentation
from content_lifecycle.models import RecycleBatch, RecycleEntry
from discovery.detail_navigation import get_detail_navigation_and_recommendations
from discovery.models import PublishedSearchDocument
from external_content.store import MongoContentStore
from home.models import HomePage
from portfolio.models import ProjectPage
from site_settings.models import SiteAnnouncementSettings


@override_settings(ALLOWED_HOSTS=["series.example.test", "nested.example.test", "unknown.example.test"])
class DetailSeriesTests(TestCase):
    authored_on = date(2026, 1, 1)

    def setUp(self):
        self.factory = RequestFactory()
        self.root = Page.get_first_root_node()
        self.home = self.add_page(self.root, HomePage, "series-home")
        self.site = Site.objects.create(hostname="series.example.test", port=80, root_page=self.home)
        Site.clear_site_root_paths_cache()
        self.addCleanup(Site.clear_site_root_paths_cache)
        self.column = self.add_page(self.home, BlogIndexPage, "series-column")

    def add_page(self, parent, model, slug, *, publish=True, **kwargs):
        parent.refresh_from_db()
        page = parent.add_child(instance=model(title=slug, slug=slug, live=False, **kwargs))
        revision = page.save_revision()
        if publish:
            revision.publish()
        page.refresh_from_db()
        return page

    def chapter(self, slug, *, parent=None, model=BlogPage, **kwargs):
        return self.add_page(
            parent or self.column,
            model,
            slug,
            authored_on=kwargs.pop("authored_on", self.authored_on),
            **kwargs,
        )

    def request(self, host="series.example.test"):
        return self.factory.get("/", HTTP_HOST=host)

    def nav(self, page, *, request=None):
        return get_detail_navigation_and_recommendations(
            page, request or self.request(), include_recommendations=False
        )

    def assert_series_members(self, page, *expected_pages):
        series = self.nav(page)["series"]
        self.assertIsNotNone(series)
        self.assertEqual(
            [item["page_id"] for item in series["items"]],
            [item.pk for item in expected_pages],
        )

    def test_boundaries_and_bounded_neighbors_even_after_the_first_61(self):
        first = self.chapter("chapter-01")
        self.assertIsNone(self.nav(first)["series"])
        second = self.chapter("chapter-02")
        self.assert_series_members(first, first, second)
        pages = [first, second, *(self.chapter(f"chapter-{i:02}") for i in range(3, 61))]
        self.assert_series_members(first, *pages)

        page_61 = self.chapter("chapter-61")
        nav = self.nav(first)
        self.assertIsNone(nav["series"])
        self.assertEqual(nav["next_page"]["page_id"], second.pk)
        last = self.chapter("chapter-62")
        nav = self.nav(last)
        self.assertIsNone(nav["series"])
        self.assertEqual(nav["prev_page"]["page_id"], page_61.pk)
        self.assertIsNone(nav["next_page"])

        for current, prev_target, next_target, extras in (
            (first, None, second, [last, page_61, pages[-1]]),
            (last, page_61, None, pages[-3:][::-1]),
        ):
            with self.subTest(page=current.slug):
                detail = build_detail_presentation(current, self.request())
                self.assertTrue(detail["is_anonymous_fallback"])
                self.assertIsNone(detail["series"])
                self.assertFalse(detail["has_left_sidebar"])
                self.assertTrue(detail["has_right_sidebar"])
                self.assertEqual(detail["recommendations"], [])
                card = detail["column_reading"]
                self.assertEqual(card["title"], "同栏阅读")
                self.assertEqual(
                    card["prev_page"]["page_id"] if card["prev_page"] else None,
                    prev_target.pk if prev_target else None,
                )
                self.assertEqual(
                    card["next_page"]["page_id"] if card["next_page"] else None,
                    next_target.pk if next_target else None,
                )
                self.assertEqual([item["page_id"] for item in card["items"]], [page.pk for page in extras])
                self.assertEqual([item["source"] for item in card["items"]], ["column"] * 3)

        # 公告关闭补充查询，但不取消已经算出的同父主跳转。
        SiteAnnouncementSettings.objects.create(site=self.site, is_enabled=True, title="Announcement")
        detail = build_detail_presentation(first, self.request())
        self.assertIsNotNone(detail["announcement"])
        self.assertIsNone(detail["series"])
        self.assertEqual(detail["recommendations"], [])
        card = detail["column_reading"]
        self.assertIsNone(card["prev_page"])
        self.assertEqual(card["next_page"]["page_id"], second.pk)
        self.assertEqual(card["items"], [])

    def test_mixed_types_same_day_sort_and_non_circular_neighbors(self):
        late = self.chapter("written-later", authored_on=self.authored_on + timedelta(days=1))
        first = self.chapter("written-first")
        second = self.chapter("written-same-day", model=ProjectPage)
        subcolumn = self.add_page(self.column, BlogIndexPage, "subcolumn")
        self.chapter("grandchild", parent=subcolumn)
        ordered = (first, second, late)
        for i, current in enumerate(ordered):
            with self.subTest(page=current.slug):
                nav = self.nav(current)
                series = nav["series"]
                self.assertEqual(series, {
                    "site_id": self.site.pk,
                    "parent_id": self.column.pk,
                    "parent_title": "series-column",
                    "parent_url": "/series-column/",
                    "parent_link_label": "返回栏目列表",
                    "series_label": "本栏连读",
                    "parent_is_index": True,
                    "current_page_id": current.pk,
                    "current_position": i + 1,
                    "total": 3,
                    "allow_client_reverse": True,
                    "order_mode": "legacy",
                    "items": [
                        {"page_id": p.pk, "title": p.title, "url": f"/series-column/{p.slug}/", "position": j}
                        for j, p in enumerate(ordered, 1)
                    ],
                })
                for field, neighbor in (
                    ("prev_page", series["items"][i - 1] if i else None),
                    ("next_page", series["items"][i + 1] if i + 1 < len(ordered) else None),
                ):
                    if neighbor is None:
                        self.assertIsNone(nav[field])
                    else:
                        self.assertEqual(
                            {key: nav[field][key] for key in ("page_id", "title", "url")},
                            {key: neighbor[key] for key in ("page_id", "title", "url")},
                        )

    def test_anonymous_series_right_card_uses_nearest_items_and_never_wraps(self):
        pages = [self.chapter(f"chapter-{i}") for i in range(1, 7)]
        for index, prev_idx, next_idx, extras in (
            (0, None, 1, (2, 3, 4)),
            (2, 1, 3, (0, 4, 5)),
            (5, 4, None, (3, 2, 1)),
        ):
            with self.subTest(page=pages[index].slug):
                detail = build_detail_presentation(pages[index], self.request())
                self.assertTrue(detail["is_anonymous_fallback"])
                self.assertIsNone(detail["author_card"])
                self.assertEqual(detail["recommendations"], [])
                self.assertTrue(detail["has_right_sidebar"])
                series = detail["series"]
                card = detail["column_reading"]
                self.assertEqual(card, {
                    "title": "同栏连读",
                    "prev_page": detail["prev_page"],
                    "next_page": detail["next_page"],
                    "items": [series["items"][i] for i in extras],
                    "parent_url": series["parent_url"],
                    "parent_label": series["parent_link_label"],
                })
                self.assertEqual(
                    card["prev_page"]["page_id"] if card["prev_page"] else None,
                    pages[prev_idx].pk if prev_idx is not None else None,
                )
                self.assertEqual(
                    card["next_page"]["page_id"] if card["next_page"] else None,
                    pages[next_idx].pk if next_idx is not None else None,
                )

    def test_column_only_navigation_runs_no_recommendation_queries_for_full_series(self):
        first = self.chapter("first")
        self.chapter("second")
        request = self.request()
        baseline = self.nav(first, request=request)
        with CaptureQueriesContext(connection) as without_recommendations:
            self.assertEqual(self.nav(first, request=request), baseline)
        with CaptureQueriesContext(connection) as column_only:
            actual = get_detail_navigation_and_recommendations(first, request, rec_limit=3, column_only=True)
        self.assertEqual(actual, baseline)
        self.assertEqual(len(column_only), len(without_recommendations))

    def test_article_parent_link_uses_child_policy_only_if_it_covers_all_series_types(self):
        parent = self.chapter("container")
        first = self.chapter("first", parent=parent)
        self.chapter("second", parent=parent)
        with patch.object(BlogPage, "serve", side_effect=AssertionError("不能调用父页 serve")):
            series = self.nav(first)["series"]
            self.assertFalse(series["parent_is_index"])
            self.assertEqual(series["series_label"], "本系列")
            self.assertEqual(series["parent_url"], "/series-column/container/?view=children")
            self.assertEqual(series["parent_link_label"], "返回上级列表")
            card = build_detail_presentation(first, self.request())["column_reading"]
            self.assertEqual(card["title"], "系列阅读")
            self.assertEqual(card["parent_url"], series["parent_url"])
            self.assertEqual(card["parent_label"], series["parent_link_label"])
            self.chapter("mixed", parent=parent, model=ProjectPage)
            series = self.nav(first)["series"]
            self.assertEqual(series["parent_url"], "/series-column/container/")
            self.assertEqual(series["parent_link_label"], "返回父页")

    def test_series_keeps_left_sidebar_without_toc_and_is_independent_of_announcement(self):
        first = self.chapter("first")
        self.chapter("second")
        SiteAnnouncementSettings.objects.create(site=self.site, is_enabled=True, title="Announcement")
        detail = build_detail_presentation(first, self.request())
        self.assertIsNotNone(detail["announcement"])
        self.assertEqual(detail["recommendations"], [])
        self.assertFalse(detail["has_toc"])
        self.assertTrue(detail["has_series"])
        self.assertTrue(detail["has_left_sidebar"])
        self.assertEqual(detail["column_reading"]["title"], "同栏连读")
        self.assertIsNone(detail["column_reading"]["prev_page"])
        self.assertEqual(detail["column_reading"]["next_page"], detail["next_page"])

    def test_preview_flags_skip_navigation_and_keep_toc_only(self):
        first = self.chapter("first")
        # 与后台预览一样使用内存中的正文，不保存外置字段。
        first.body = [("markdown", "## 示例标题\n正文")]
        self.chapter("second")
        for flag in ("is_preview", "in_preview_panel"):
            with self.subTest(flag=flag), CaptureQueriesContext(connection) as queries:
                request = self.request()
                setattr(request, flag, True)
                detail = build_detail_presentation(first, request)
                self.assertTrue(detail["has_toc"])
                self.assertTrue(detail["has_left_sidebar"])
                self.assertFalse(detail["has_series"])
                self.assertIsNone(detail["series"])
            self.assertFalse(any("LIMIT 61" in q["sql"].upper() for q in queries))

    def test_unpublished_draft_is_absent_and_a_live_page_keeps_its_public_version(self):
        first = self.chapter("first")
        second = self.chapter("second")
        draft = self.chapter("draft", publish=False)
        second.title = "DRAFT TITLE"
        second.authored_on = timezone.localdate() + timedelta(days=2)
        second.save_revision()
        second.refresh_from_db()
        self.assertIsNone(self.nav(draft)["series"])
        self.assert_series_members(first, first, second)
        self.assertEqual(self.nav(first)["series"]["items"][1]["title"], "second")

    def test_nonpublic_sibling_states_are_filtered_before_series_assembly(self):
        first = self.chapter("first")
        second = self.chapter("second")
        future = self.chapter("future", authored_on=timezone.localdate() + timedelta(days=2))
        down = self.chapter("taken-down")
        alias = self.chapter("alias")
        restricted = self.chapter("restricted")
        recycled = self.chapter("recycled-flag")
        old_revision = self.chapter("old-revision")
        drift = self.chapter("path-drift")
        stale_site = self.chapter("wrong-projection-site")
        wrong_generation = self.chapter("wrong-generation")
        entry_page = self.chapter("recycled-entry")

        # Intentionally leave projections stale to exercise the SQL checks against source tables.
        Page.objects.filter(pk=down.pk).update(live=False)
        Page.objects.filter(pk=alias.pk).update(alias_of_id=second.pk)
        PageViewRestriction.objects.create(page=restricted, restriction_type=PageViewRestriction.LOGIN)
        BlogPage.objects.filter(pk=recycled.pk).update(is_recycled=True)
        PublishedSearchDocument.objects.filter(page_id=old_revision.pk).update(
            effective_revision_id=second.live_revision_id
        )
        PublishedSearchDocument.objects.filter(page_id=drift.pk).update(
            root_path=f"{self.column.path}ZZZZ"
        )
        PublishedSearchDocument.objects.filter(page_id=stale_site.pk).update(site_id=None)
        PublishedSearchDocument.objects.filter(page_id=wrong_generation.pk).update(index_generation=2)
        batch = RecycleBatch.objects.create(root_page_id=entry_page.pk)
        RecycleEntry.objects.create(
            batch=batch, page_id=entry_page.pk, parent_id=self.column.pk,
            original_slug=entry_page.slug, original_path=entry_page.path,
            original_depth=entry_page.depth, original_url_path=entry_page.url_path,
            status="restoring",
        )
        self.assert_series_members(first, first, second)
        for candidate in (future, down, alias, restricted, recycled, old_revision, drift, stale_site, wrong_generation, entry_page):
            with self.subTest(page=candidate.slug):
                candidate.refresh_from_db()
                self.assertIsNone(self.nav(candidate)["series"])

    def test_nonpublic_parent_or_ancestor_hides_entire_series(self):
        parent = self.chapter("container")
        first = self.chapter("first", parent=parent)
        second = self.chapter("second", parent=parent)
        self.assert_series_members(first, first, second)

        for blocked in (parent, self.column):
            with self.subTest(restricted=blocked.slug):
                restriction = PageViewRestriction.objects.create(page=blocked, restriction_type=PageViewRestriction.LOGIN)
                self.assertIsNone(self.nav(first)["series"])
                restriction.delete()

        for blocked in (parent, self.column):
            with self.subTest(ancestor=blocked.slug):
                for change, undo in (
                    ({"live": False}, {"live": True}),
                    ({"alias_of_id": second.pk}, {"alias_of_id": None}),
                ):
                    Page.objects.filter(pk=blocked.pk).update(**change)
                    self.assertIsNone(self.nav(first)["series"])
                    Page.objects.filter(pk=blocked.pk).update(**undo)
                type(blocked).objects.filter(pk=blocked.pk).update(is_recycled=True)
                self.assertIsNone(self.nav(first)["series"])
                type(blocked).objects.filter(pk=blocked.pk).update(is_recycled=False)

        BlogPage.objects.filter(pk=parent.pk).update(authored_on=timezone.localdate() + timedelta(days=1))
        self.assertIsNone(self.nav(first)["series"])
        BlogPage.objects.filter(pk=parent.pk).update(authored_on=self.authored_on)
        batch = RecycleBatch.objects.create(root_page_id=self.column.pk)
        RecycleEntry.objects.create(
            batch=batch, page_id=self.column.pk, parent_id=self.home.pk,
            original_slug=self.column.slug, original_path=self.column.path,
            original_depth=self.column.depth, original_url_path=self.column.url_path,
        )
        self.assertIsNone(self.nav(first)["series"])

    def test_nested_site_root_is_excluded_and_wrong_host_does_not_fallback(self):
        first = self.chapter("first")
        second = self.chapter("second")
        nested_root = self.chapter("nested")
        nested_first = self.chapter("first", parent=nested_root)
        nested_second = self.chapter("second", parent=nested_root)
        nested_site = Site.objects.create(hostname="nested.example.test", port=80, root_page=nested_root)
        Site.clear_site_root_paths_cache()

        self.assert_series_members(first, first, second)
        self.assertIsNone(self.nav(nested_root)["series"])
        self.assertIsNone(self.nav(nested_first)["series"])
        PublishedSearchDocument.objects.filter(page_id__in=[nested_first.pk, nested_second.pk]).update(
            site_id=nested_site.pk
        )
        self.assertEqual(
            self.nav(nested_first, request=self.request("nested.example.test"))["series"]["site_id"],
            nested_site.pk,
        )
        for host in ("nested.example.test", "unknown.example.test", "rejected.example.test"):
            with self.subTest(host=host):
                self.assertIsNone(self.nav(first, request=self.request(host))["series"])

    def test_unsafe_member_url_hides_whole_series_but_unsafe_parent_link_is_blank(self):
        first = self.chapter("first")
        second = self.chapter("second")
        real_get_url_parts = Page.get_url_parts

        def unsafe_url(pk):
            def get_url_parts(page, request=None):
                if page.pk == pk:
                    return self.site.pk, "http://series.example.test", "//foreign.example.test/"
                return real_get_url_parts(page, request=request)
            return get_url_parts

        with patch.object(Page, "get_url_parts", unsafe_url(second.pk)):
            self.assertIsNone(self.nav(first)["series"])
        with patch.object(Page, "get_url_parts", unsafe_url(self.column.pk)):
            series = self.nav(first)["series"]
            self.assertEqual(series["parent_url"], "")
            self.assertEqual(series["parent_link_label"], "")

    def test_sql_filters_before_limit_and_query_count_does_not_grow_with_members(self):
        first = self.chapter("first")
        self.chapter("second")

        def capture(expected_total):
            # Warm the same site caches before each capture; SQL must not scale with the number of chapters.
            self.nav(first)
            with patch.object(MongoContentStore, "_get_db", side_effect=AssertionError("连读不应读 Mongo")) as mongo:
                with CaptureQueriesContext(connection) as queries:
                    self.assertEqual(self.nav(first)["series"]["total"], expected_total)
            mongo.assert_not_called()
            sql = [q["sql"].upper() for q in queries]
            self.assertFalse(any("COUNT(" in statement for statement in sql))
            bounded, = (statement for statement in sql if statement.endswith("LIMIT 61"))
            before_order = bounded.rsplit("ORDER BY", 1)[0]
            for term in (
                "AUTHORED_ON", "IS_LIVE", "IS_RECYCLED", "INDEX_GENERATION", "SITE_ID",
                "DEPTH", "ROOT_PATH", "LIVE_REVISION_ID", "NOT EXISTS",
                "WAGTAILCORE_PAGEVIEWRESTRICTION", "CONTENT_LIFECYCLE_RECYCLEENTRY", "WAGTAILCORE_SITE",
            ):
                self.assertIn(term, before_order.split(" WHERE ", 1)[1])
            return len(sql)

        small_query_count = capture(2)
        for i in range(58):
            self.chapter(f"extra-{i}")
        for slug in ("private-before-first", "also-private-before-first"):
            page = self.chapter(slug, authored_on=self.authored_on - timedelta(days=1))
            PageViewRestriction.objects.create(page=page, restriction_type=PageViewRestriction.LOGIN)
        self.assertEqual(capture(60), small_query_count)
