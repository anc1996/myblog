"""阅读中心的 HTTP、公开资格、分页及账号边界。"""

from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from wagtail.models import Locale, Page, PageViewRestriction, Site

from blog.models import BlogIndexPage, BlogPage
from content_blocks.rendering.detail import build_detail_presentation
from home.models import HomePage
from identity import reading_service
from identity.account_lifecycle import AccountLifecycleService
from identity.models import ReadingBookmark, User


class ReadingFixtures:
    host = "reading.example.test"
    other_host = "other-reading.example.test"

    @staticmethod
    def add_page(parent, model, slug, *, publish=True):
        parent.refresh_from_db()
        page = parent.add_child(instance=model(title=slug, slug=slug, live=False))
        revision = page.save_revision()
        if publish:
            revision.publish()
        page.refresh_from_db()
        return page

    @classmethod
    def add_site(cls, host, slug):
        locale, _ = Locale.objects.get_or_create(language_code=settings.LANGUAGE_CODE)
        root = Page.get_first_root_node() or Page.add_root(title="Root", locale=locale)
        home = cls.add_page(root, HomePage, slug)
        site = Site.objects.create(hostname=host, port=80, root_page=home)
        column = cls.add_page(home, BlogIndexPage, "articles")
        article = cls.add_page(column, BlogPage, "public-reading")
        return site, column, article

    def request(self, host=None, path="/reading/"):
        return RequestFactory().get(path, HTTP_HOST=host or self.host)

    def setUp(self):
        super().setUp()
        Site.clear_site_root_paths_cache()
        self.addCleanup(Site.clear_site_root_paths_cache)


@override_settings(ALLOWED_HOSTS=[ReadingFixtures.host, ReadingFixtures.other_host, "unknown.example.test"])
class ReadingBookmarkTests(ReadingFixtures, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.site, cls.column, cls.article = cls.add_site(cls.host, "reading-one")
        cls.other_site, _, cls.other_article = cls.add_site(cls.other_host, "reading-two")
        cls.user = User.objects.create_user(username="bookmark-reader")
        cls.other_user = User.objects.create_user(username="other-bookmark-reader")
        cls.admin = User.objects.create_superuser(username="bookmark-admin")

    def post_json(self, name, data, *, page_id=None, host=None, client=None, **headers):
        url = reverse(f"api_v1:reading:{name}", args=[page_id] if page_id is not None else [])
        return (client or self.client).post(
            url, data=data, content_type="application/json", HTTP_HOST=host or self.host, **headers,
        )

    def assert_private(self, response):
        self.assertEqual(response.headers.get("Cache-Control"), "private, no-store")

    def test_anonymous_api_and_form_login_redirect(self):
        client = Client(enforce_csrf_checks=True)
        for name, page_id in [("bookmark_set", self.article.pk), ("bookmark_clear", None)]:
            response = self.post_json(name, {}, page_id=page_id, client=client)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["code"], "login_required")
            self.assert_private(response)
        response = client.post(
            reverse("identity:reading_bookmark_set", args=[self.article.pk]),
            data={"bookmarked": "1"}, HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 302)
        self.assert_private(response)
        location = urlsplit(response["Location"])
        self.assertEqual(location.path, reverse("identity:login"))
        self.assertEqual(parse_qs(location.query), {"next": ["/reading/?tab=bookmarks"]})

    def test_reading_page_tabs_login_link_and_server_rendered_bookmarks(self):
        url = reverse("identity:reading")
        response = self.client.get(url, HTTP_HOST=self.host)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "identity/reading.html")
        self.assertEqual(response.context["active_tab"], "continue")
        self.assertFalse(response.context["is_authenticated"])
        self.assert_private(response)

        response = self.client.get(url, {"tab": "bookmarks"}, HTTP_HOST=self.host)
        self.assertEqual(response.context["active_tab"], "bookmarks")
        self.assertEqual(response.context["reading_site_id"], self.site.pk)
        self.assertEqual(response.context["resolve_api_url"], "/api/v1/reading/resolve/")
        self.assertEqual(response.context["bookmark_clear_url"], "/reading/bookmarks/clear/")
        self.assertEqual(parse_qs(urlsplit(response.context["login_next_url"]).query), {
            "next": ["/reading/?tab=bookmarks"],
        })
        self.assertIn("csrftoken", response.cookies)

        self.client.force_login(self.user)
        self.post_json("bookmark_set", {"bookmarked": True}, page_id=self.article.pk)
        response = self.client.get(url, HTTP_HOST=self.host)
        self.assertEqual(response.context["active_tab"], "bookmarks")
        self.assertEqual([item["page_id"] for item in response.context["bookmarks_page"]["items"]], [self.article.pk])
        self.assertContains(response, self.article.title)
        self.assertContains(response, f"成文于 {self.article.authored_on:%Y-%m-%d}")
        self.assertNotContains(response, "发布于")
        self.assert_private(response)
        response = self.client.get(url, {"tab": "review"}, HTTP_HOST=self.host)
        self.assertEqual(response.context["active_tab"], "review")
        response = self.client.get(url, {"cursor": "tampered"}, HTTP_HOST=self.host)
        self.assertEqual(response.status_code, 400)
        self.assert_private(response)

    def test_set_and_cancel_are_explicit_idempotent_and_preserve_created_at(self):
        self.client.force_login(self.user)
        for invalid in ({}, {"bookmarked": 1}, {"bookmarked": "true"}, {"toggle": True}):
            response = self.post_json("bookmark_set", invalid, page_id=self.article.pk)
            self.assertEqual(response.status_code, 400)
            self.assert_private(response)
        for state in (True, False):
            for attempt in range(2):
                response = self.post_json("bookmark_set", {"bookmarked": state}, page_id=self.article.pk)
                self.assertEqual(response.status_code, 200)
                self.assert_private(response)
                self.assertEqual(response.json(), {"status": "ok", "page_id": self.article.pk, "bookmarked": state})
                if state:
                    bookmark = ReadingBookmark.objects.get()
                    if attempt == 0:
                        original = bookmark
                    self.assertEqual((bookmark.pk, bookmark.created_at), (original.pk, original.created_at))
                else:
                    self.assertFalse(ReadingBookmark.objects.exists())

    def test_csrf_is_required_for_anonymous_resolve_and_all_authenticated_writes(self):
        csrf_client = Client(enforce_csrf_checks=True)
        response = self.post_json("resolve", {"page_ids": []}, client=csrf_client)
        self.assertEqual(response.status_code, 403)
        self.assert_private(response)
        token = csrf_client.get(reverse("identity:reading"), HTTP_HOST=self.host).cookies["csrftoken"].value
        response = self.post_json(
            "resolve", {"page_ids": [self.article.pk]}, client=csrf_client, HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["items"][0]["page_id"], self.article.pk)
        csrf_client.force_login(self.user)
        set_form = reverse("identity:reading_bookmark_set", args=[self.article.pk])
        clear_form = reverse("identity:reading_bookmark_clear")
        responses = [
            self.post_json("bookmark_set", {"bookmarked": True}, page_id=self.article.pk, client=csrf_client),
            self.post_json("bookmark_clear", {}, client=csrf_client),
            csrf_client.post(set_form, {"bookmarked": "1"}, HTTP_HOST=self.host),
            csrf_client.post(clear_form, HTTP_HOST=self.host),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 403)
            self.assert_private(response)
        self.assertFalse(ReadingBookmark.objects.exists())
        token = csrf_client.get(reverse("identity:reading"), HTTP_HOST=self.host).cookies["csrftoken"].value
        response = self.post_json(
            "bookmark_set", {"bookmarked": True}, page_id=self.article.pk,
            client=csrf_client, HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 200)

    def test_resolve_returns_only_public_dtos_and_strictly_limits_body_and_ids(self):
        response = self.post_json("resolve", {"page_ids": [
            self.article.pk, self.other_article.pk, self.article.pk, *range(1_000_000, 1_000_047),
        ]})
        self.assertEqual(response.status_code, 200)
        self.assert_private(response)
        self.assertEqual(response.json(), {"status": "ok", "items": [{
            "page_id": self.article.pk, "revision_id": self.article.live_revision_id, "title": self.article.title,
            "url": "/articles/public-reading/", "authored_on": str(self.article.authored_on),
        }]})
        for invalid in (
            {"page_ids": [self.article.pk] * 51}, {"page_ids": None}, {"page_ids": self.article.pk},
            *({"page_ids": [value]} for value in (True, 1.0, 0, -1, "1", 2**31, None)),
            {"page_ids": [], "padding": " " * 4096}, '{"page_ids": [',
        ):
            with self.subTest(invalid=str(invalid)[:80]):
                response = self.post_json("resolve", invalid)
                self.assertEqual(response.status_code, 400)
                self.assert_private(response)

    def test_cross_site_and_cross_account_isolation(self):
        self.client.force_login(self.user)
        for host, page_id in (
            (self.host, self.other_article.pk), (self.other_host, self.article.pk),
            ("unknown.example.test", self.article.pk), (f"{self.host}:8080", self.article.pk),
        ):
            response = self.post_json("bookmark_set", {"bookmarked": True}, page_id=page_id, host=host)
            self.assertEqual(response.status_code, 404)
            self.assert_private(response)
        self.assertFalse(ReadingBookmark.objects.exists())
        self.post_json("bookmark_set", {"bookmarked": True}, page_id=self.article.pk)
        self.post_json("bookmark_set", {"bookmarked": True}, page_id=self.other_article.pk, host=self.other_host)
        ReadingBookmark.objects.create(user=self.other_user, site=self.site, page=self.article)
        self.assertEqual(self.post_json("bookmark_clear", {}).json(), {"status": "ok", "deleted": 1})
        self.assertSetEqual(set(ReadingBookmark.objects.values_list("user_id", "site_id")), {
            (self.user.pk, self.other_site.pk), (self.other_user.pk, self.site.pk),
        })

    def test_draft_unpublished_and_restricted_are_hidden_but_can_be_removed(self):
        draft = self.add_page(self.column, BlogPage, "draft", publish=False)
        restricted = self.add_page(self.column, BlogPage, "restricted")
        self.client.force_login(self.user)
        for page in (self.article, restricted):
            self.assertEqual(self.post_json("bookmark_set", {"bookmarked": True}, page_id=page.pk).status_code, 200)
        Page.objects.filter(pk=self.article.pk).update(live=False)
        PageViewRestriction.objects.create(page=restricted, restriction_type=PageViewRestriction.LOGIN)

        for page in (draft, self.article, restricted):
            response = self.post_json("bookmark_set", {"bookmarked": True}, page_id=page.pk)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn(page.title, response.content.decode())
        response = self.post_json("resolve", {"page_ids": [draft.pk, self.article.pk, restricted.pk]})
        self.assertEqual(response.json()["items"], [])
        response = self.client.get(reverse("identity:reading"), HTTP_HOST=self.host)
        self.assertEqual(response.context["bookmarks_page"]["items"], [])

        response = self.post_json("bookmark_set", {"bookmarked": False}, page_id=self.article.pk)
        self.assertEqual(response.json(), {"status": "ok", "page_id": self.article.pk, "bookmarked": False})
        self.assertFalse(ReadingBookmark.objects.filter(page=self.article).exists())

    def test_no_js_form_set_cancel_clear_and_validated_next(self):
        self.client.force_login(self.user)
        form_url = reverse("identity:reading_bookmark_set", args=[self.article.pk])
        article_url = "/articles/public-reading/"
        added = self.client.post(form_url, {"bookmarked": "1", "next": article_url}, HTTP_HOST=self.host)
        self.assertRedirects(added, article_url, fetch_redirect_response=False)
        self.assert_private(added)
        self.assertTrue(ReadingBookmark.objects.exists())
        removed = self.client.post(form_url, {"bookmarked": "0", "next": "//outside.test/"}, HTTP_HOST=self.host)
        self.assertRedirects(removed, "/reading/?tab=bookmarks", fetch_redirect_response=False)
        self.assertFalse(ReadingBookmark.objects.exists())
        self.client.post(form_url, {"bookmarked": "1"}, HTTP_HOST=self.host)
        self.assertEqual(
            self.client.post(form_url, {"bookmarked": "false"}, HTTP_HOST=self.host).status_code, 400,
        )
        cleared = self.client.post(reverse("identity:reading_bookmark_clear"), HTTP_HOST=self.host)
        self.assertRedirects(cleared, "/reading/?tab=bookmarks", fetch_redirect_response=False)
        self.assert_private(cleared)
        self.assertFalse(ReadingBookmark.objects.exists())

    def test_keyset_uses_id_to_break_ties_and_signs_scope(self):
        older = self.article
        middle = self.add_page(self.column, BlogPage, "middle")
        newer = self.add_page(self.column, BlogPage, "newer")
        ReadingBookmark.objects.bulk_create([
            ReadingBookmark(user=self.user, site=self.site, page=page) for page in (older, middle, newer)
        ])
        ReadingBookmark.objects.all().update(created_at=timezone.now())

        args = {"request": self.request(), "user": self.user, "site": self.site, "limit": 1}
        first = reading_service.list_bookmarks(**args)
        second = reading_service.list_bookmarks(**args, cursor=first["next_cursor"])
        last = reading_service.list_bookmarks(**args, cursor=second["next_cursor"])
        self.assertEqual([page["items"][0]["page_id"] for page in (first, second, last)], [newer.pk, middle.pk, older.pk])
        self.assertEqual(set(first["items"][0]), {"page_id", "title", "url", "authored_on", "created_at"})
        self.assertTrue(first["has_more"])
        self.assertFalse(last["has_more"])
        self.assertIsNone(last["next_cursor"])
        for changes in ({"user": self.other_user}, {"site": self.other_site}):
            with self.assertRaises(reading_service.InvalidBookmarkCursor):
                reading_service.list_bookmarks(**(args | changes), cursor=first["next_cursor"])

    def test_sparse_keyset_advances_after_three_batches_without_count(self):
        # 这些是历史收藏当前已不合格时的测试数据；批量造非公开 Page，不走文章发布。
        inactive = Page.objects.bulk_create([
            Page(title=f"Hidden {index}", slug=f"hidden-{index}", live=False,
                 path=f"ZZZZ{index:04d}", depth=2, url_path=f"/hidden-{index}/", locale_id=self.article.locale_id)
            for index in range(150)
        ])
        ReadingBookmark.objects.bulk_create([
            ReadingBookmark(user=self.user, site=self.site, page=page) for page in [self.article, *inactive]
        ])
        args = {"request": self.request(), "user": self.user, "site": self.site}
        with CaptureQueriesContext(connection) as queries:
            first = reading_service.list_bookmarks(**args)
        bookmark_queries = [row["sql"].upper() for row in queries if '"identity_readingbookmark"' in row["sql"]]
        self.assertEqual(len(bookmark_queries), 3)
        self.assertTrue(all("LIMIT 51" in sql and "COUNT(" not in sql and "OFFSET" not in sql for sql in bookmark_queries))
        self.assertEqual(first["items"], [])
        self.assertTrue(first["has_more"])

        second = reading_service.list_bookmarks(**args, cursor=first["next_cursor"])
        self.assertEqual([item["page_id"] for item in second["items"]], [self.article.pk])
        self.assertFalse(second["has_more"])

    def test_detail_context_contains_urls_and_personal_state_only_when_enabled(self):
        request = self.request(path="/articles/public-reading/")
        reading = build_detail_presentation(self.article, request)["reading"]
        self.assertTrue(reading["enabled"])
        self.assertFalse(reading["is_authenticated"])
        self.assertFalse(reading["is_bookmarked"])
        self.assertEqual(reading["bookmark_api_url"], f"/api/v1/reading/bookmarks/{self.article.pk}/")
        self.assertEqual(reading["bookmark_form_url"], f"/reading/bookmarks/{self.article.pk}/")
        self.assertEqual(reading["reading_center_url"], "/reading/")
        self.assertEqual(parse_qs(urlsplit(reading["login_next_url"]).query), {"next": [request.path]})
        ReadingBookmark.objects.create(user=self.user, site=self.site, page=self.article)
        request.user = self.user
        self.assertTrue(build_detail_presentation(self.article, request)["reading"]["is_bookmarked"])
        request.user = self.other_user
        self.assertFalse(build_detail_presentation(self.article, request)["reading"]["is_bookmarked"])
        request.is_preview = True
        self.assertNotIn("is_bookmarked", build_detail_presentation(self.article, request)["reading"])

    def test_rechecks_current_account_after_lock_and_cascades_on_controlled_delete(self):
        ReadingBookmark.objects.create(user=self.user, site=self.site, page=self.article)
        ReadingBookmark.objects.create(user=self.other_user, site=self.site, page=self.article)
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            reading_service.set_bookmark(request=self.request(), user=self.user, page_id=self.article.pk, bookmarked=False)
        with self.assertRaises(PermissionDenied):
            reading_service.clear_bookmarks(user=self.user, site=self.site)
        self.assertEqual(ReadingBookmark.objects.filter(user=self.user).count(), 1)
        AccountLifecycleService.hard_delete(actor=self.admin, target_user_id=self.user.pk, confirmed=True)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
        self.assertEqual(ReadingBookmark.objects.get().user_id, self.other_user.pk)
