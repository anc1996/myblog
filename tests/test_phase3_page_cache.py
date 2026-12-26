"""Phase 3A/3C 后端端点、匿名 HTML 微缓存与 purge 通道隔离测试。"""

from __future__ import annotations

from datetime import date
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.db import connection, transaction
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.http import HttpResponse
from wagtail.models import Page, PageViewRestriction, Site

from analytics.models import AnalyticsSettings, PageAnalyticsDaily, PageAnalyticsTotal
from blog.models import BlogIndexPage, BlogPage
from content_lifecycle.cache_purge import schedule_nginx_cache_purge
from discovery.cache_middleware import AnonymousPageCacheMiddleware
from discovery.cache_middleware import _PAGE_CACHE_NONCE_KEY
from discovery.models import ContentDiscoveryEpoch
from home.models import HomePage


class Phase3PageFixtureMixin:
    def setUp(self):
        super().setUp()
        cache.clear()
        root = Page.get_first_root_node()
        self.home = HomePage.objects.filter(slug="phase3-home").first()
        if self.home is None:
            self.home = HomePage(title="Phase 3 Home", slug="phase3-home")
            root.add_child(instance=self.home)
            self.home.save_revision().publish()
        self.site = Site.objects.filter(is_default_site=True).first()
        if self.site is None:
            self.site = Site.objects.create(
                hostname="testserver",
                port=80,
                root_page=self.home,
                is_default_site=True,
            )
        else:
            self.site.hostname = "testserver"
            self.site.port = 80
            self.site.root_page = self.home
            self.site.is_default_site = True
            self.site.save(update_fields=["hostname", "port", "root_page", "is_default_site"])
        Site.clear_site_root_paths_cache()
        self.blog_index = BlogIndexPage(
            title="Phase 3 Blog Index",
            slug=f"phase3-blog-{uuid4().hex[:8]}",
        )
        self.home.add_child(instance=self.blog_index)
        self.blog_index.save_revision().publish()
        self.page = BlogPage(
            title="Phase 3 Public Page",
            slug=f"phase3-page-{uuid4().hex[:8]}",
            authored_on=date(2026, 12, 26),
            body=[("markdown", "Phase 3 public body")],
        )
        self.blog_index.add_child(instance=self.page)
        self.page.save_revision().publish()
        self.page.refresh_from_db()


class Phase3PublicEndpointTests(Phase3PageFixtureMixin, TestCase):
    def test_comments_csrf_endpoint_is_private_and_sets_token(self):
        response = self.client.get(reverse("api_v1:comments_csrf"))

        self.assertEqual(response.status_code, 200)
        self.assertRegex(response.json()["csrf_token"], r"^[A-Za-z0-9]+$")
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["Pragma"], "no-cache")
        self.assertNotIn("Access-Control-Allow-Origin", response.headers)

    def test_public_stats_rejects_non_detail_index_page(self):
        resp = self.client.get(reverse("api_v1:analytics:public_stats", args=[self.blog_index.id]))
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp["Cache-Control"], "private, no-store")

    def test_public_stats_reuses_public_qualification_and_fail_closed_404(self):
        today = date(2026, 12, 26)
        PageAnalyticsTotal.objects.create(site=self.site, page=self.page, total_pv=12)
        PageAnalyticsDaily.objects.create(
            site=self.site,
            page=self.page,
            stat_date=today,
            live_revision_id=self.page.live_revision_id,
            type_key="blog_page",
            pv=3,
        )

        response = self.client.get(reverse("api_v1:analytics:public_stats", args=[self.page.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "public, max-age=15")
        self.assertEqual(
            response.json(),
            {
                "enabled": True,
                "total_pv": 12,
                "today_pv": 3,
                "total_label": "12",
                "today_label": "3",
            },
        )

        draft = BlogPage(
            title="Phase 3 Draft",
            slug=f"phase3-draft-{uuid4().hex[:8]}",
            authored_on=today,
            body=[("markdown", "draft")],
        )
        self.blog_index.add_child(instance=draft)
        draft.save_revision()
        draft.refresh_from_db()
        draft_response = self.client.get(reverse("api_v1:analytics:public_stats", args=[draft.id]))
        self.assertEqual(draft_response.status_code, 404)
        self.assertEqual(draft_response["Cache-Control"], "private, no-store")

        PageViewRestriction.objects.create(page=self.page, restriction_type=PageViewRestriction.LOGIN)
        restricted_response = self.client.get(reverse("api_v1:analytics:public_stats", args=[self.page.id]))
        self.assertEqual(restricted_response.status_code, 404)
        self.assertEqual(restricted_response["Cache-Control"], "private, no-store")

    def test_public_stats_can_be_disabled_without_exposing_counts(self):
        AnalyticsSettings.objects.update_or_create(
            site=self.site,
            defaults={"public_pv_display_enabled": False},
        )

        response = self.client.get(reverse("api_v1:analytics:public_stats", args=[self.page.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"enabled": False})
        self.assertEqual(response["Cache-Control"], "public, max-age=15")


@override_settings(MYBLOG_ANON_PAGE_CACHE_ENABLED=True, MYBLOG_ANON_PAGE_CACHE_TTL=60)
class AnonymousPageCacheTests(Phase3PageFixtureMixin, TestCase):
    def test_second_anonymous_get_hits_without_sql_or_mongo(self):
        first = self.client.get(self.home.url)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first["X-Page-Cache"], "MISS")

        with CaptureQueriesContext(connection) as queries:
            second = self.client.get(self.home.url)

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second["X-Page-Cache"], "HIT")
        self.assertEqual(len(queries), 0)
        self.assertIn("X-Accel-Expires", second.headers)
        self.assertGreaterEqual(int(second["X-Accel-Expires"]), 0)

    def test_documents_prefix_is_bypassed(self):
        resp = self.client.get("/documents/1/sample.pdf")
        self.assertEqual(resp["X-Page-Cache"], "BYPASS")

    def test_comment_settings_change_invalidates_page_cache(self):
        from comments.models import PageCommentSettings
        from discovery.cache_middleware import _PAGE_CACHE_NONCE_KEY

        cache.set(_PAGE_CACHE_NONCE_KEY, "before-comment-change", timeout=None)
        with self.captureOnCommitCallbacks(execute=True):
            PageCommentSettings.objects.update_or_create(
                page=self.page,
                defaults={"allow_comments": False, "allow_guest_comments": False},
            )
        self.assertNotEqual(cache.get(_PAGE_CACHE_NONCE_KEY), "before-comment-change")

    def test_single_publish_schedules_single_nginx_purge(self):
        from content_lifecycle.public_access import bump_public_access_epoch

        with override_settings(
            MYBLOG_NGINX_PURGE_URL="http://127.0.0.1:1/internal-purge/",
            MYBLOG_NGINX_PURGE_TOKEN="test-token",
        ):
            with patch("discovery.signals.schedule_nginx_cache_purge") as sig_purge, patch(
                "content_lifecycle.cache_purge.request.urlopen"
            ) as urlopen:
                with self.captureOnCommitCallbacks(execute=True):
                    from wagtail.signals import page_published

                    page_published.send(sender=type(self.page), instance=self.page)
                self.assertEqual(sig_purge.call_count, 0)
                self.assertEqual(urlopen.call_count, 1)
                _ = bump_public_access_epoch

    def test_cache_key_includes_scheme(self):
        from discovery.cache_middleware import _build_cache_key

        http_req = RequestFactory().get("/", secure=False, HTTP_HOST="testserver")
        https_req = RequestFactory().get("/", secure=True, HTTP_HOST="testserver")
        http_key = _build_cache_key(http_req)
        https_key = _build_cache_key(https_req)
        self.assertIsNotNone(http_key)
        self.assertIsNotNone(https_key)
        self.assertNotEqual(http_key, https_key)
        self.assertIn(":schttp:", http_key)
        self.assertIn(":schttps:", https_key)

    def test_long_unicode_path_key_stays_under_250_chars(self):
        from discovery.cache_middleware import _build_cache_key

        long_path = "/公文材料/法律法规/" + ("机构编制监督检查工作办法" * 6) + "/"
        req = RequestFactory().get(long_path, HTTP_HOST="testserver")
        key = _build_cache_key(req)
        self.assertIsNotNone(key)
        self.assertLess(len(key), 250)

    def test_author_directory_and_detail_cache_html_but_bypass_ajax_and_lookup(self):
        from people.models import Person

        person = Person.objects.create(name="Phase3 Author", slug=f"phase3-author-{uuid4().hex[:8]}")
        dir_url = reverse("people:author_directory")
        detail_url = reverse("people:author_detail", kwargs={"slug": "anonymous"})
        lookup_url = reverse("people:author_lookup")

        r1 = self.client.get(dir_url)
        r2 = self.client.get(dir_url)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1["X-Page-Cache"], "MISS")
        self.assertEqual(r2["X-Page-Cache"], "HIT")
        self.assertEqual(r2["X-Anon-Cacheable"], "1")

        d1 = self.client.get(detail_url)
        d2 = self.client.get(detail_url)
        self.assertEqual(d1.status_code, 200)
        self.assertEqual(d1["X-Page-Cache"], "MISS")
        self.assertEqual(d2["X-Page-Cache"], "HIT")
        self.assertEqual(d2["X-Anon-Cacheable"], "1")

        # AJAX 分片与 lookup 仍严格 BYPASS 且禁止共享缓存
        ajax = self.client.get(detail_url, HTTP_X_LISTING_RESPONSE="fragment-v1")
        self.assertEqual(ajax["X-Page-Cache"], "BYPASS")
        self.assertEqual(ajax["Cache-Control"], "no-store")

        lookup = self.client.get(lookup_url, {"q": "Phase3"})
        self.assertEqual(lookup["X-Page-Cache"], "BYPASS")
        self.assertIn("no-store", lookup["Cache-Control"])

        # Person 变更后必须自动失效
        person.bio = "updated bio"
        with self.captureOnCommitCallbacks(execute=True):
            person.save(update_fields=["bio"])
        d3 = self.client.get(detail_url)
        self.assertEqual(d3["X-Page-Cache"], "MISS")

    def test_strict_bypass_conditions_never_read_or_write_page_cache(self):
        self.assertEqual(self.client.post(self.home.url).headers["X-Page-Cache"], "BYPASS")
        self.assertEqual(self.client.get(f"{self.home.url}?preview=1").headers["X-Page-Cache"], "BYPASS")
        self.assertEqual(self.client.get(f"{self.home.url}?token=secret").headers["X-Page-Cache"], "BYPASS")
        self.assertEqual(self.client.get("/does-not-exist/").headers["X-Page-Cache"], "BYPASS")

        self.client.cookies["csrftoken"] = "test-cookie"
        self.assertEqual(self.client.get(self.home.url).headers["X-Page-Cache"], "BYPASS")
        self.client.cookies.clear()

        self.assertEqual(
            self.client.get(self.home.url, HTTP_AUTHORIZATION="Bearer test").headers["X-Page-Cache"],
            "BYPASS",
        )

    def test_response_containing_csrf_token_is_not_cached(self):
        request = RequestFactory().get("/")
        request.user = type("Anonymous", (), {"is_authenticated": False})()
        middleware = AnonymousPageCacheMiddleware(
            lambda _request: HttpResponse(
                '<input name="csrfmiddlewaretoken" value="secret">',
                content_type="text/html",
            )
        )

        response = middleware(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Page-Cache"], "BYPASS")
        self.assertEqual(response["X-Accel-Expires"], "0")

    def test_redis_failure_degrades_to_origin(self):
        request = RequestFactory().get("/")
        request.user = type("Anonymous", (), {"is_authenticated": False})()
        middleware = AnonymousPageCacheMiddleware(lambda _request: HttpResponse("origin", content_type="text/html"))

        with patch("discovery.cache_middleware.cache.get", side_effect=RuntimeError("redis down")):
            response = middleware(request)

        self.assertEqual(response.content, b"origin")
        self.assertEqual(response["X-Page-Cache"], "BYPASS")

    def test_epoch_rollback_does_not_rotate_cross_worker_nonce(self):
        cache.set(_PAGE_CACHE_NONCE_KEY, "stable-nonce", timeout=None)

        try:
            with transaction.atomic():
                ContentDiscoveryEpoch.increment_epoch()
                raise RuntimeError("rollback probe")
        except RuntimeError:
            pass

        self.assertEqual(cache.get(_PAGE_CACHE_NONCE_KEY), "stable-nonce")


@override_settings(
    MYBLOG_NGINX_PURGE_URL="http://127.0.0.1:1/internal-purge/",
    MYBLOG_NGINX_PURGE_TOKEN="test-token",
)
class NginxPurgeTests(TestCase):
    def test_purge_is_dispatched_only_after_commit_and_failure_isolated(self):
        with patch("content_lifecycle.cache_purge.request.urlopen") as urlopen:
            with self.assertNumQueries(0):
                with self.captureOnCommitCallbacks(execute=False) as callbacks:
                    scheduled = schedule_nginx_cache_purge(reason="test", paths=["/phase3/"])
            self.assertTrue(scheduled)
            self.assertEqual(urlopen.call_count, 0)
            self.assertEqual(len(callbacks), 1)

            with patch(
                "content_lifecycle.cache_purge.request.urlopen",
                side_effect=OSError("purge endpoint unavailable"),
            ):
                callbacks[0]()

