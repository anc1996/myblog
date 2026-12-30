import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core import signing
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from wagtail.models import Page, Site
from wagtail.models import GroupPagePermission

from analytics.models import PageAnalyticsDaily, PageAnalyticsTotal
from analytics.services import get_author_pages_analytics_list, get_site_dashboard_data
from blog.models import BlogIndexPage, BlogPage
from content_lifecycle.permissions import ensure_author_role_infrastructure
from home.models import HomePage


class AnalyticsPaginationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        root = Page.get_first_root_node()
        home = HomePage(title="Pagination Home", slug="pagination-home")
        root.add_child(instance=home)
        index = BlogIndexPage(title="Pagination Blog", slug="pagination-blog")
        home.add_child(instance=index)
        Site.objects.filter(is_default_site=True).update(is_default_site=False)
        cls.site = Site.objects.create(hostname="testserver", root_page=home, is_default_site=True)
        cls.other_site = Site.objects.create(hostname="other.test", root_page=home)

        users = get_user_model().objects
        cls.editor = users.create_superuser("pagination-editor", "pagination-editor@example.com")
        cls.author = users.create_user("pagination-author", is_staff=True)
        cls.other_author = users.create_user("other-pagination-author", is_staff=True)
        ensure_author_role_infrastructure()
        page_analytics_permission = Permission.objects.get(codename="view_page_analytics")
        cls.author.user_permissions.add(page_analytics_permission)
        cls.other_author.user_permissions.add(page_analytics_permission)
        authors = Group.objects.get(name="Authors")
        for codename in ("add_page", "publish_page"):
            permission = Permission.objects.get(
                content_type__app_label="wagtailcore", codename=codename,
            )
            GroupPagePermission.objects.get_or_create(
                group=authors, page=home, permission=permission,
            )
        cls.author.groups.add(authors)
        cls.other_author.groups.add(authors)

        cls.page_ids = []
        daily, totals = [], []
        for number in range(23):
            owner = cls.author if number < 21 else cls.other_author
            page = BlogPage(title=f"Pagination Post {number}", slug=f"pagination-post-{number}", owner=owner)
            index.add_child(instance=page)
            cls.page_ids.append(page.pk)
            daily.append(PageAnalyticsDaily(
                site=cls.site, page=page, stat_date=timezone.localdate() - timedelta(days=1),
                live_revision_id=1, type_key="blog_page", valid_views=10, completed_views=5, pv=20,
            ))
            totals.append(PageAnalyticsTotal(site=cls.site, page=page, total_pv=20))
        PageAnalyticsDaily.objects.bulk_create(daily)
        PageAnalyticsTotal.objects.bulk_create(totals)

    def site_dashboard(self, **params):
        return get_site_dashboard_data(
            self.editor, **{"site_id": self.site.pk, "sort": "latest", **params}
        )

    def request_dashboard(self, route, **params):
        response = self.client.get(reverse(route), params)
        self.assertEqual(response.status_code, 200)
        return response.context["dashboard"]

    def test_both_views_parse_canonical_and_legacy_page_numbers(self):
        for route, user in (
            ("analytics_admin_dashboard", self.editor),
            ("analytics_admin_my_pages", self.author),
        ):
            self.client.force_login(user)
            for params, expected, invalid in (
                ({"page": "2"}, 2, False),
                ({"p": "2"}, 2, False),
                ({"page": "1", "p": "2"}, 1, False),
                ({"page": "0", "p": "2"}, 1, False),
                ({"page": "-1"}, 1, False),
                ({"page": "abc", "p": "2"}, 1, True),
                ({"page": ""}, 1, True),
                ({"p": "1.5"}, 1, True),
            ):
                with self.subTest(route=route, params=params):
                    pagination = self.request_dashboard(route, sort="latest", **params)["pages_pagination"]
                    self.assertEqual(pagination["page"], expected)
                    self.assertEqual(bool(pagination["pagination_notice"]), invalid)

    def test_each_sort_keeps_numbered_links_when_following_cursors(self):
        newest_first = self.page_ids[::-1]
        for sort in ("latest", "total_pv", "window_valid"):
            with self.subTest(sort=sort):
                cursor = None
                for page_number, expected_ids, direction in (
                    (1, newest_first[:5], "next"),
                    (2, newest_first[5:10], "next"),
                    (3, newest_first[10:15], "previous"),
                    (2, newest_first[5:10], "previous"),
                ):
                    dashboard = self.site_dashboard(sort=sort, per_page=5, cursor=cursor)
                    pagination = dashboard["pages_pagination"]
                    self.assertEqual([row["page_id"] for row in dashboard["top_pages"]], expected_ids)
                    self.assertEqual(pagination["page"], page_number)
                    self.assertEqual(pagination["mode"], "keyset" if cursor else "shallow_page")
                    self.assertEqual(pagination["per_page"], 5)
                    self.assertEqual(pagination["total_count"], 23)
                    self.assertEqual(pagination["count_kind"], "exact")
                    self.assertEqual(pagination["last_page"], 5)
                    links = pagination["page_links"]
                    self.assertEqual([link["page"] for link in links if link["is_current"]], [page_number])
                    self.assertTrue(all(link["cursor"] is None for link in links))
                    self.assertIsNone(pagination["pagination_notice"])
                    cursor = pagination[f"{direction}_cursor"]
                    self.assertIsNotNone(cursor)
                self.assertEqual([link["page"] for link in links], [1, 2, 3, 4, 5])

    def test_changed_filters_reset_cursor_to_page_one(self):
        cursor = self.site_dashboard(per_page=5)["pages_pagination"]["next_cursor"]
        for changes in (
            {"q": "Pagination"}, {"sort": "total_pv"}, {"type_key": "blog_page"},
            {"days": 8}, {"include_today": False}, {"site_id": self.other_site.pk},
            {"quality_filter": "unpublished"}, {"from_term": "hot"},
        ):
            with self.subTest(changes=changes):
                params = {"per_page": 5, **changes}
                expected = self.site_dashboard(**params)["top_pages"]
                dashboard = self.site_dashboard(cursor=cursor, page_num=50000, **params)
                self.assertEqual(dashboard["top_pages"], expected)
                pagination = dashboard["pages_pagination"]
                self.assertEqual((pagination["mode"], pagination["page"]), ("shallow_page", 1))
                self.assertEqual(pagination["pagination_notice"], "筛选条件已变化，已重置到第 1 页。")

    def test_invalid_expired_or_malformed_cursor_resets_to_page_one(self):
        first = self.site_dashboard(per_page=5)
        valid_token = first["pages_pagination"]["next_cursor"]
        salt = "myblog.analytics.dashboard.cursor.v1"
        malformed = signing.dumps({"sort": "latest", "dir": "next", "k": []}, salt=salt)
        with patch("django.core.signing.time.time", return_value=1):
            expired = self.site_dashboard(per_page=5)["pages_pagination"]["next_cursor"]
        for cursor in ("not-a-cursor", valid_token + "x", malformed, expired):
            with self.subTest(cursor=cursor):
                dashboard = self.site_dashboard(per_page=5, page_num=50000, cursor=cursor)
                self.assertEqual(dashboard["top_pages"], first["top_pages"])
                pagination = dashboard["pages_pagination"]
                self.assertEqual(pagination["page"], 1)
                self.assertEqual(pagination["pagination_notice"], "分页游标已失效，已回到第 1 页。")

    def test_legacy_cursor_loads_its_slice_without_claiming_a_page_number(self):
        cursor = signing.dumps(
            {"sort": "latest", "dir": "next", "k": [self.page_ids[-5]]},
            salt="myblog.analytics.dashboard.cursor.v1",
        )
        dashboard = self.site_dashboard(per_page=5, cursor=cursor)
        self.assertEqual([row["page_id"] for row in dashboard["top_pages"]], self.page_ids[::-1][5:10])
        pagination = dashboard["pages_pagination"]
        self.assertEqual((pagination["mode"], pagination["page"]), ("keyset", None))
        self.assertEqual(pagination["page_links"], [])
        self.assertTrue(pagination["has_first"])
        self.assertEqual(
            pagination["pagination_notice"],
            "当前为旧版游标链接，暂无法确定绝对页码；点击第 1 页可启用页码导航。",
        )
        # Follow-up navigation from a legacy cursor must NOT fabricate a wrong page number.
        next_dashboard = self.site_dashboard(per_page=5, cursor=pagination["next_cursor"])
        self.assertEqual([row["page_id"] for row in next_dashboard["top_pages"]], self.page_ids[::-1][10:15])
        next_pg = next_dashboard["pages_pagination"]
        self.assertEqual((next_pg["mode"], next_pg["page"]), ("keyset", None))
        self.assertEqual(
            next_pg["pagination_notice"],
            "当前为旧版游标链接，暂无法确定绝对页码；点击第 1 页可启用页码导航。",
        )

    def test_count_lower_bound_and_unreachable_exact_last_page(self):
        with patch("analytics.services.COUNT_PROBE_LIMIT", 6):
            pagination = self.site_dashboard(q="Pagination", per_page=5)["pages_pagination"]
        self.assertEqual(pagination["count_kind"], "lower_bound")
        self.assertTrue(pagination["is_lower_bound"])
        self.assertEqual(pagination["min_total_pages"], 2)
        self.assertIsNone(pagination["total_pages"])
        self.assertIsNone(pagination["last_page"])
        with patch("discovery.pagination.MAX_SHALLOW_PAGE_CAP", 3):
            pagination = self.site_dashboard(per_page=5)["pages_pagination"]
        self.assertEqual(pagination["total_pages"], 5)
        self.assertTrue(pagination["is_window_capped"])
        self.assertIsNone(pagination["last_page"])

    def test_empty_results_have_one_numbered_page(self):
        pagination = self.site_dashboard(q="No matching pagination page")["pages_pagination"]
        self.assertEqual(pagination["total_pages"], 1)
        self.assertEqual(pagination["last_page"], 1)
        self.assertEqual(pagination["page_links"], [
            {"type": "page", "page": 1, "label": "1", "is_current": True, "cursor": None},
        ])

    def test_deep_keyset_links_use_neighbor_cursors_without_offset(self):
        with patch("discovery.pagination.MAX_SHALLOW_PAGE_CAP", 3):
            third = self.site_dashboard(per_page=5, page_num=3)["pages_pagination"]
            with CaptureQueriesContext(connection) as queries:
                fourth = self.site_dashboard(per_page=5, cursor=third["next_cursor"])["pages_pagination"]
            self.assertEqual((fourth["mode"], fourth["page"]), ("keyset", 4))
            self.assertEqual(
                [(link["page"], link["cursor"], link["is_current"]) for link in fourth["page_links"]],
                [(1, None, False), (None, None, False), (3, fourth["previous_cursor"], False),
                 (4, None, True), (5, fourth["next_cursor"], False)],
            )
            self.assertTrue(fourth["has_first"])
            self.assertFalse(any(re.search(r"\bOFFSET\b", q["sql"], re.I) for q in queries))
            self.assertFalse(any(re.search(r"\bCOUNT\(\*\)", q["sql"], re.I) for q in queries))

    def test_deep_direct_jump_still_returns_422_without_offset(self):
        for route, user in (
            ("analytics_admin_dashboard", self.editor),
            ("analytics_admin_my_pages", self.author),
        ):
            with self.subTest(route=route):
                self.client.force_login(user)
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(reverse(route), {"sort": "latest", "page": 101})
                self.assertEqual(response.status_code, 422)
                self.assertFalse(any(re.search(r"\bOFFSET\b", q["sql"], re.I) for q in queries))

    def test_author_cursors_are_isolated_from_other_authors_and_site_scope(self):
        site_data = self.site_dashboard(per_page=1)
        site_cursor = site_data["pages_pagination"]["next_cursor"]
        author_data = get_author_pages_analytics_list(self.author, per_page=1)
        author_cursor = author_data["pages_pagination"]["next_cursor"]
        self.assertTrue(site_cursor)
        self.assertTrue(author_cursor)
        from_site = get_author_pages_analytics_list(self.author, per_page=1, cursor=site_cursor)
        self.assertEqual(from_site["top_pages"], author_data["top_pages"])

        from_other_author = get_author_pages_analytics_list(self.other_author, cursor=author_cursor)
        self.assertEqual(
            [row["page_id"] for row in from_other_author["top_pages"]], self.page_ids[-2:][::-1],
        )
        from_author = self.site_dashboard(sort="latest", cursor=author_cursor)
        for dashboard in (from_site, from_other_author, from_author):
            pagination = dashboard["pages_pagination"]
            self.assertEqual((pagination["mode"], pagination["page"]), ("shallow_page", 1))
            self.assertEqual(pagination["pagination_notice"], "筛选条件已变化，已重置到第 1 页。")
