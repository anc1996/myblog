"""UX-07: exercise the real Wagtail tree, projections and listing contract."""

from datetime import date, timedelta
from unittest.mock import patch

from django.test import RequestFactory, TestCase
from django.utils import timezone
from wagtail.models import Page, Site

from blog.models import BlogIndexPage, BlogPage
from discovery.detail_navigation import get_detail_navigation_and_recommendations
from discovery.listing.service import IndexListingService
from discovery.models import ContentDiscoveryEpoch, PublishedSearchDocument
from external_content.store import MongoContentStore
from home.models import HomePage
from portfolio.models import ProjectPage


class ListingModesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.home = cls.publish(Page.get_first_root_node(), HomePage, "ux07-home")
        cls.site = Site.objects.create(hostname="ux07.example.test", port=80, root_page=cls.home)
        Site.clear_site_root_paths_cache()
        cls.column = cls.publish(cls.home, BlogIndexPage, "reading")
        cls.first = cls.publish(cls.column, BlogPage, "first-tree", authored_on=date(2020, 2, 1))
        cls.second = cls.publish(cls.column, BlogPage, "second-tree", authored_on=date(2020, 1, 1))
        cls.third = cls.publish(cls.column, BlogPage, "third-tree", authored_on=date(2020, 3, 1))

    def setUp(self):
        self.addCleanup(Site.clear_site_root_paths_cache)

    @staticmethod
    def publish(parent, model, slug, **kwargs):
        parent.refresh_from_db()
        page = parent.add_child(instance=model(title=slug, slug=slug, live=False, **kwargs))
        page.save_revision().publish()
        page.refresh_from_db()
        return page

    def configure(self, mode, sort="auto"):
        self.column.listing_mode = mode
        self.column.default_sort_mode = sort
        self.column.save_revision().publish()
        self.column.refresh_from_db()

    def request(self, **params):
        return RequestFactory().get("/reading/", params, HTTP_HOST="ux07.example.test")

    def listing(self, **params):
        return IndexListingService.build(self.column, self.request(**params))

    def navigation(self, page):
        return get_detail_navigation_and_recommendations(page, self.request(), include_recommendations=False)

    def assert_items(self, view, *pages):
        self.assertEqual([item.page_id for item in view.items], [page.pk for page in pages])

    def test_existing_defaults_and_official_order_matrix(self):
        for mode, sort, default_sort, list_order, series_order in (
            ("standard", "auto", "authored_desc", (3, 1, 2), (2, 1, 3)),
            ("study_toc", "auto", "tree_asc", (1, 2, 3), (1, 2, 3)),
            ("reference_index", "auto", "authored_desc", (3, 1, 2), (3, 1, 2)),
            ("standard", "tree_asc", "tree_asc", (1, 2, 3), (1, 2, 3)),
            ("study_toc", "authored_asc", "authored_asc", (2, 1, 3), (2, 1, 3)),
            ("reference_index", "authored_desc", "authored_desc", (3, 1, 2), (3, 1, 2)),
        ):
            with self.subTest(mode=mode, sort=sort):
                self.configure(mode, sort)
                pages = {1: self.first, 2: self.second, 3: self.third}
                listing = self.listing()
                self.assertEqual((listing.listing_mode, listing.default_sort), (mode, default_sort))
                self.assert_items(listing, *(pages[i] for i in list_order))
                middle = pages[series_order[1]]
                nav = self.navigation(middle)
                series = nav["series"]
                self.assertEqual([row["page_id"] for row in series["items"]], [pages[i].pk for i in series_order])
                self.assertEqual(nav["prev_page"]["page_id"], pages[series_order[0]].pk)
                self.assertEqual(nav["next_page"]["page_id"], pages[series_order[2]].pk)
                self.assertEqual(series["allow_client_reverse"], mode != "study_toc")
                self.assertEqual(series["order_mode"], "legacy" if (mode, sort) == ("standard", "auto") else "official")

    def test_tree_keyset_both_directions_and_exact_sequence(self):
        self.configure("study_toc")
        first = self.listing(page_size=2)
        self.assert_items(first, self.first, self.second)
        self.assertEqual(first.sequence_start, 1)
        self.assertFalse(first.show_date_jump)
        self.assertEqual(first.preserved_params, [("page_size", "2")])
        second = self.listing(cursor=first.next_cursor, page_size=2)
        self.assert_items(second, self.third)
        self.assertEqual(second.sequence_start, 3)
        back = self.listing(cursor=second.previous_cursor, page_size=2)
        self.assert_items(back, self.first, self.second)
        self.assertEqual(back.sequence_start, 1)
        self.assertEqual(self.listing(page=2, page_size=2).sequence_start, 3)
        unnumbered = self.listing(page_size=2, sort="tree_asc")
        self.assertIsNone(self.listing(cursor=unnumbered.next_cursor, page_size=2).sequence_start)

    def test_filter_options_date_seek_and_sequence_overrides(self):
        self.configure("study_toc")
        first = self.listing(seek_date="2020-03-01", seek_direction="oldest", jump_date="2020-03-01")
        self.assert_items(first, self.first, self.second, self.third)
        self.assertIn({"value": "tree_asc", "label": "页面树顺序"}, first.sort_options)
        searched = self.listing(q="first-tree", sort="tree_asc", title_only=1, page_size=2)
        self.assert_items(searched, self.first)
        self.assertEqual(searched.active_filters["sort"], "relevance")
        self.assertNotIn("tree_asc", [option["value"] for option in searched.sort_options])
        self.assertTrue(searched.show_date_jump)
        self.assertIsNone(searched.sequence_start)
        self.assertEqual(dict(searched.preserved_params)["title_only"], "1")
        for params in ({"sort": "tree_asc"}, {"sort": "authored_desc"}, {"date_from": "2020-01-01"}, {"include_descendants": "1"}):
            with self.subTest(params=params):
                self.assertIsNone(self.listing(**params).sequence_start)

    def test_bad_signature_is_400_and_query_changes_reset(self):
        self.configure("study_toc")
        first = self.listing(page_size=2)
        tampered = self.listing(page_size=2, cursor=first.next_cursor + "x")
        self.assertEqual(tampered.http_status, 400)
        response = self.column.serve(self.request(page_size=2, cursor=first.next_cursor + "x", format="partial"))
        self.assertEqual(response.status_code, 400)
        for params in ({"sort": "authored_asc"}, {"date_from": "2020-01-01"}, {"page_size": 1}):
            with self.subTest(params=params):
                reset = self.listing(**({"page_size": 2, "cursor": first.next_cursor} | params))
                self.assertTrue(reset.cursor_reset)
                self.assertEqual(reset.pagination["page"], 1)

    def test_same_parent_reorder_updates_shifted_siblings_and_descendants(self):
        self.configure("study_toc")
        child = self.publish(self.first, BlogPage, "child", authored_on=date(2020, 2, 1))
        before = self.listing(page_size=2)
        epoch = ContentDiscoveryEpoch.get_current_epoch_readonly()
        with patch.object(MongoContentStore, "_get_db", side_effect=AssertionError("拖拽不应查询 MongoDB")) as mongo:
            self.third.move(self.first, pos="left")
        mongo.assert_not_called()
        for page in (self.first, self.second, self.third, child):
            page.refresh_from_db()
            doc = PublishedSearchDocument.objects.get(page_id=page.pk)
            self.assertEqual((doc.root_path, doc.depth), (page.path, page.depth))
        self.assertGreater(ContentDiscoveryEpoch.get_current_epoch_readonly(), epoch)
        after = self.listing(**dict(before.preserved_params), cursor=before.next_cursor)
        self.assertTrue(after.cursor_reset)
        self.assert_items(after, self.third, self.first)
        self.assertEqual(self.navigation(self.first)["prev_page"]["page_id"], self.third.pk)

    def test_cross_parent_move_updates_destination_siblings_and_moved_subtree(self):
        container = self.publish(self.home, BlogIndexPage, "container")
        destination = self.publish(container, BlogIndexPage, "destination", listing_mode="study_toc")
        existing = self.publish(destination, BlogPage, "existing", authored_on=date(2020, 1, 1))
        child = self.publish(self.first, BlogPage, "child", authored_on=date(2020, 1, 1))
        self.first.move(existing, pos="left")
        for page in (self.first, self.second, existing, child):
            page.refresh_from_db()
            doc = PublishedSearchDocument.objects.get(page_id=page.pk)
            self.assertEqual((doc.root_path, doc.depth), (page.path, page.depth))
        child_doc = PublishedSearchDocument.objects.get(page_id=child.pk)
        self.assertEqual(child_doc.url_path, "/container/destination/first-tree/child/")
        view = IndexListingService.build(destination, self.request())
        self.assert_items(view, self.first, existing)

    def test_official_members_exclude_future_and_disallowed_detail_types(self):
        self.configure("reference_index")
        self.publish(self.column, BlogPage, "future", authored_on=timezone.localdate() + timedelta(days=1))
        mixed = self.publish(self.column, ProjectPage, "other-type", authored_on=date(2020, 4, 1))
        self.assert_items(self.listing(), self.third, self.first, self.second)
        series = self.navigation(self.first)["series"]
        self.assertEqual([item["page_id"] for item in series["items"]], [self.third.pk, self.first.pk, self.second.pk])
        self.assertIsNone(self.navigation(mixed)["series"])
        self.assertIsNone(self.navigation(mixed)["next_page"])

    def test_large_series_neighbors_follow_tree_not_authored_date_or_pk(self):
        self.configure("study_toc")
        for idx in range(58):
            self.publish(self.column, BlogPage, f"extra-{idx}", authored_on=date(2020, 4, 1))
        self.third.move(self.first, pos="left")
        self.first.refresh_from_db()
        nav = self.navigation(self.first)
        self.assertIsNone(nav["series"])
        self.assertEqual(nav["prev_page"]["page_id"], self.third.pk)
        self.assertEqual(nav["next_page"]["page_id"], self.second.pk)

    def test_children_contract_stays_standard_and_preserves_view(self):
        view = IndexListingService.build(
            self.first, self.request(view="children", page_size=2), view_mode="children",
            policy_override=self.first.get_child_listing_policy(), readonly_tree_scope=(self.first.path, self.first.depth),
            site_override=self.site,
        )
        self.assertEqual((view.listing_mode, view.default_sort), ("standard", "authored_desc"))
        self.assertIsNone(view.sequence_start)
        self.assertEqual(dict(view.preserved_params), {"view": "children", "page_size": "2"})
