from urllib.parse import parse_qs, urlencode, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import TestCase
from django.urls import reverse
from django.utils.html import escape
from wagtail import hooks
from wagtail.admin.widgets import Button, ListingButton
from wagtail.models import GroupPagePermission, Page, Site

from blog.models import BlogIndexPage, BlogPage
from comments.models import Comment
from home.models import HomePage


class AdminPageShortcutTests(TestCase):
    safe_next = "/admin/pages/3/?p=2&ordering=-title"
    invalid_next_urls = (
        "https://evil.example/admin/",
        "//evil.example/admin/",
        "/not-admin/",
        "/admin/../not-admin/",
        "/admin/%2e%2e/not-admin/",
        "/admin/%5c..%5cnot-admin/",
    )

    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.admin = users.objects.create_superuser("shortcut-admin", "admin@example.test")
        cls.author = users.objects.create_user("shortcut-author")
        cls.author.user_permissions.add(
            Permission.objects.get(content_type__app_label="wagtailadmin", codename="access_admin"),
            Permission.objects.get(content_type__app_label="comments", codename="view_comment"),
        )
        root = Page.get_first_root_node()
        home = root.add_child(instance=HomePage(title="Shortcut home", slug="shortcut-home"))
        Site.objects.create(hostname="testserver", port=80, root_page=home)
        Site.clear_site_root_paths_cache()
        cls.addClassCleanup(Site.clear_site_root_paths_cache)
        cls.parent = home.add_child(instance=BlogIndexPage(title="Shortcut column", slug="shortcuts"))
        authors = Group.objects.create(name="Shortcut restricted authors")
        GroupPagePermission.objects.create(
            group=authors,
            page=cls.parent,
            permission=Permission.objects.get(content_type__app_label="wagtailcore", codename="add_page"),
        )
        cls.author.groups.add(authors)
        cls.live_page = cls.parent.add_child(
            instance=BlogPage(title="Other author's private test title", slug="shortcut-live", owner=cls.admin)
        )
        cls.draft = cls.parent.add_child(
            instance=BlogPage(title="My draft", slug="shortcut-draft", owner=cls.author, live=False)
        )
        cls.recycled_page = cls.parent.add_child(
            instance=BlogPage(title="Recycled test page", slug="shortcut-recycled", is_recycled=True)
        )
        Comment.objects.create(
            page=cls.live_page,
            page_document_uuid=cls.live_page.document_uuid,
            page_title_snapshot=cls.live_page.title,
            guest_name="Restricted comment marker",
        )

    def assert_link(self, response, url, label):
        self.assertContains(response, f'href="{escape(url)}"')
        self.assertContains(response, label)

    def test_more_hooks_use_native_buttons_and_only_pass_safe_next(self):
        page = Page.objects.get(pk=self.live_page.pk)
        comment_path = reverse("comments:index")
        analytics_path = reverse("analytics_admin_page_drawer", args=[page.pk])
        expected = {comment_path: ("评论管理", "comment"), analytics_path: ("数据分析", "site")}

        for next_url in (None, self.safe_next, *self.invalid_next_urls):
            with self.subTest(next_url=next_url):
                buttons = {
                    urlsplit(button.url).path: button
                    for hook in hooks.get_hooks("register_page_listing_more_buttons")
                    for button in hook(page, self.admin, next_url=next_url)
                    if button.url and urlsplit(button.url).path in expected
                }
                self.assertEqual(buttons.keys(), expected.keys())
                for path, (label, icon) in expected.items():
                    button = buttons[path]
                    self.assertIsInstance(button, Button)
                    self.assertNotIsInstance(button, ListingButton)
                    self.assertEqual((button.label, button.icon_name, button.classname), (label, icon, ""))
                    params = {"page_id": [str(page.pk)]} if path == comment_path else {}
                    if next_url == self.safe_next:
                        params["next"] = [self.safe_next]
                    self.assertEqual(parse_qs(urlsplit(button.url).query), params)

    def test_comment_lock_links_and_all_tabs_keep_safe_next(self):
        self.client.force_login(self.admin)
        page = self.live_page
        response = self.client.get(reverse("comments:index"), {"page_id": page.pk, "next": self.safe_next})
        self.assertContains(response, f"《{escape(page.title)}》(#{page.pk})")
        self.assert_link(response, self.safe_next, "返回页面列表")
        self.assert_link(response, reverse("wagtailadmin_pages:edit", args=[page.pk]), "编辑正文")
        self.assertContains(response, f'href="{page.url}" target="_blank" rel="noopener"')
        self.assert_link(
            response,
            reverse("analytics_admin_page_drawer", args=[page.pk]) + "?" + urlencode({"next": self.safe_next}),
            "数据分析",
        )
        for tab in ("page_type=all", "page_type=blog_page", "page_type=guide", "page_type=project", "pending_queue=1"):
            params = urlencode({"page_id": page.pk, "next": self.safe_next})
            self.assertContains(response, f'href="{escape(f"?{tab}&{params}")}"')
        self.assertContains(response, "清除单篇锁定")

    def test_comment_lock_invalid_next_falls_back_and_respects_page_state(self):
        self.client.force_login(self.admin)
        for page in (self.draft, self.recycled_page):
            with self.subTest(page=page.pk):
                response = self.client.get(reverse("comments:index"), {"page_id": page.pk, "next": self.invalid_next_urls[1]})
                self.assert_link(response, reverse("wagtailadmin_explore", args=[self.parent.pk]), "返回页面列表")
                self.assertNotContains(response, "查看前台")
                if page.is_recycled:
                    self.assertNotContains(response, "编辑正文")
                else:
                    self.assert_link(response, reverse("wagtailadmin_pages:edit", args=[page.pk]), "编辑正文")
                self.assertNotContains(response, "evil.example")

    def test_comment_lock_hides_inaccessible_or_missing_page_metadata_and_rows(self):
        self.client.force_login(self.author)
        for pk in (self.live_page.pk, 2_000_000_000):
            with self.subTest(pk=pk):
                response = self.client.get(reverse("comments:index"), {"page_id": pk})
                self.assertContains(response, f"Page ID #{pk}")
                self.assertContains(response, "清除单篇锁定")
                for text in (self.live_page.title, "Restricted comment marker", "返回页面列表", "编辑正文", "查看前台"):
                    self.assertNotContains(response, text)
                self.assertEqual(response.context["tab_counts"]["all"], 0)
                self.assertNotContains(response, reverse("analytics_admin_page_drawer", args=[pk]))

    def test_comment_lock_own_page_remains_visible_to_restricted_author(self):
        self.client.force_login(self.author)
        response = self.client.get(reverse("comments:index"), {"page_id": self.draft.pk})
        self.assertContains(response, f"《{self.draft.title}》(#{self.draft.pk})")
        self.assert_link(response, reverse("wagtailadmin_pages:edit", args=[self.draft.pk]), "编辑正文")

    def test_analytics_full_and_partial_actions(self):
        self.client.force_login(self.admin)
        page = self.live_page
        drawer = reverse("analytics_admin_page_drawer", args=[page.pk])
        for partial in ("0", "1"):
            with self.subTest(partial=partial):
                response = self.client.get(drawer, {"partial": partial, "next": self.safe_next})
                if partial == "0":
                    self.assert_link(response, self.safe_next, "返回页面列表")
                    self.assertContains(response, "返回全站大盘")
                else:
                    self.assertNotContains(response, "返回页面列表")
                    self.assertNotContains(response, "返回全站大盘")
                self.assert_link(response, reverse("wagtailadmin_pages:edit", args=[page.pk]), "编辑正文")
                self.assertContains(response, f'href="{page.url}" target="_blank" rel="noopener"')
                query = urlencode({"page_id": page.pk, "next": self.safe_next})
                self.assert_link(response, reverse("comments:index") + "?" + query, "评论管理")

    def test_analytics_invalid_next_and_recycled_actions(self):
        self.client.force_login(self.admin)
        page = self.recycled_page
        drawer = reverse("analytics_admin_page_drawer", args=[page.pk])
        response = self.client.get(drawer, {"next": self.invalid_next_urls[4]})
        self.assert_link(response, reverse("wagtailadmin_explore", args=[self.parent.pk]), "返回页面列表")
        self.assert_link(response, reverse("comments:index") + f"?page_id={page.pk}", "评论管理")
        self.assertNotContains(response, "编辑正文")
        self.assertNotContains(response, "查看前台")
        self.assertNotContains(response, "not-admin")

    def test_analytics_author_without_moderate_permission_and_cross_author_denial(self):
        self.client.force_login(self.author)
        response = self.client.get(reverse("analytics_admin_page_drawer", args=[self.draft.pk]))
        self.assertContains(response, "返回我的页面")
        self.assert_link(response, reverse("wagtailadmin_pages:edit", args=[self.draft.pk]), "编辑正文")
        self.assertNotContains(response, "查看前台")
        self.assertNotContains(response, "评论管理")
        denied = self.client.get(reverse("analytics_admin_page_drawer", args=[self.live_page.pk]))
        self.assertEqual(denied.status_code, 403)
