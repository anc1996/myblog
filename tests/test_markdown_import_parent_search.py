"""Markdown 导入父栏目搜索的权限、过滤、轻量接口与查询次数矩阵。"""

from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from wagtail.models import GroupPagePermission, Page, Site

from blog.models import BlogIndexPage, BlogPage
from content_lifecycle.permissions import ensure_author_role_infrastructure
from guides.models import GuideIndexPage, GuidePage
from home.models import HomePage
from portfolio.models import PortfolioIndexPage, ProjectPage
from tools.markdown_import.client import MarkdownImportClient
from markdown_import.auth import issue_pair_code


User = get_user_model()


@override_settings(ALLOWED_HOSTS=["parent-search.test", "testserver"])
class MarkdownImportParentSearchTests(TestCase):
    """覆盖父栏目候选集合的安全边界与大致固定查询预算。"""

    @classmethod
    def _add_page(cls, parent, model, title, slug, **kwargs):
        parent.refresh_from_db()
        return parent.add_child(instance=model(title=title, slug=slug, live=False, **kwargs))

    @classmethod
    def setUpTestData(cls):
        ensure_author_role_infrastructure()
        root = Page.get_first_root_node()
        cls.home = cls._add_page(root, HomePage, "父搜索测试首页", "parent-search-home")
        cls.site = Site.objects.create(hostname="parent-search.test", port=80, root_page=cls.home)

        cls.admin = User.objects.create_superuser(
            username="parent_search_admin",
            password="PassWord12345!",
            email="parent-search-admin@example.test",
        )
        cls.author = User.objects.create_user(
            username="parent_search_author",
            password="PassWord12345!",
        )
        cls.other_owner = User.objects.create_user(
            username="parent_search_other",
            password="PassWord12345!",
        )

        # 多级、多类型页面树：BlogPage 是本测试请求的目标类型，其合法父类型
        # 包括首页、博客栏目、BlogPage、GuidePage 与 ProjectPage。
        cls.blog_index = cls._add_page(cls.home, BlogIndexPage, "多级技术栏目", "parent-search-blog")
        cls.nested_blog_index = cls._add_page(
            cls.blog_index, BlogIndexPage, "二级栏目入口", "parent-search-blog-child"
        )
        cls.blog_parent = cls._add_page(
            cls.blog_index,
            BlogPage,
            "父文章精确测试",
            "parent-search-parent-article",
            owner=cls.author,
        )
        cls.blog_child = cls._add_page(
            cls.blog_parent,
            BlogPage,
            "正文子文章",
            "parent-search-child-article",
            owner=cls.author,
        )
        cls.nested_blog_parent = cls._add_page(
            cls.nested_blog_index,
            BlogPage,
            "嵌套层父文章",
            "parent-search-nested-article",
            owner=cls.author,
        )
        cls.nested_blog_child = cls._add_page(
            cls.nested_blog_parent,
            BlogPage,
            "嵌套层子文章",
            "parent-search-nested-child",
            owner=cls.author,
        )
        cls.foreign_blog_parent = cls._add_page(
            cls.blog_index,
            BlogPage,
            "其他作者文章",
            "parent-search-foreign-article",
            owner=cls.other_owner,
        )

        cls.guide_index = cls._add_page(cls.home, GuideIndexPage, "实战指南栏目", "parent-search-guide")
        cls.guide_parent = cls._add_page(
            cls.guide_index,
            GuidePage,
            "指南可挂博客",
            "parent-search-guide-parent",
            owner=cls.admin,
        )
        cls.guide_child = cls._add_page(
            cls.guide_parent,
            BlogPage,
            "指南下的博客子页",
            "parent-search-guide-child",
            owner=cls.admin,
        )

        cls.portfolio_index = cls._add_page(
            cls.home, PortfolioIndexPage, "开源项目栏目", "parent-search-portfolio"
        )
        cls.project_parent = cls._add_page(
            cls.portfolio_index,
            ProjectPage,
            "项目可挂博客",
            "parent-search-project-parent",
            owner=cls.admin,
        )
        cls.project_child = cls._add_page(
            cls.project_parent,
            BlogPage,
            "项目下的博客子页",
            "parent-search-project-child",
            owner=cls.admin,
        )

        # 自身回收、回收祖先及别名页面都必须从候选集合中消失。
        cls.recycled_parent = cls._add_page(
            cls.blog_index,
            BlogPage,
            "自身回收的父文章",
            "parent-search-recycled-parent",
            owner=cls.admin,
            is_recycled=True,
        )
        cls.recycled_index = cls._add_page(
            cls.home,
            BlogIndexPage,
            "回收的栏目",
            "parent-search-recycled-index",
            is_recycled=True,
        )
        cls.recycled_descendant = cls._add_page(
            cls.recycled_index,
            BlogPage,
            "回收栏目下的子文章",
            "parent-search-recycled-child",
            owner=cls.admin,
        )
        cls.alias_parent = cls._add_page(
            cls.blog_index,
            BlogPage,
            "别名父文章",
            "parent-search-alias-parent",
            owner=cls.admin,
        )
        Page.objects.filter(pk=cls.alias_parent.pk).update(alias_of_id=cls.blog_parent.pk)

        cls.valid_blog_parents = [
            cls.home,
            cls.blog_index,
            cls.nested_blog_index,
            cls.blog_parent,
            cls.blog_child,
            cls.nested_blog_parent,
            cls.nested_blog_child,
            cls.foreign_blog_parent,
            cls.guide_parent,
            cls.guide_child,
            cls.project_parent,
            cls.project_child,
        ]

        # 只给普通作者授予指定栏目子树的 add_page；不授予首页或其他栏目。
        author_group = Group.objects.create(name="Parent Search Authors")
        access_admin = Permission.objects.get(
            content_type__app_label="wagtailadmin",
            codename="access_admin",
        )
        add_page = Permission.objects.get(
            content_type__app_label="wagtailcore",
            codename="add_page",
        )
        author_group.permissions.add(access_admin)
        GroupPagePermission.objects.create(
            group=author_group,
            page=cls.blog_index,
            permission=add_page,
        )
        cls.author.groups.add(author_group)

        no_access_group = Group.objects.create(name="Parent Search No Access")
        no_access_group.permissions.add(access_admin)
        cls.no_access_user = User.objects.create_user(
            username="parent_search_no_access",
            password="PassWord12345!",
        )
        cls.no_access_user.groups.add(no_access_group)

    def _request(self, user, query=""):
        _, raw_code = issue_pair_code(user=user, site=self.site)
        client = Client()
        exchange = client.post(
            "/api/markdown-import/pair/exchange/",
            data={"pair_code": raw_code},
            content_type="application/json",
            HTTP_HOST="parent-search.test",
        )
        self.assertEqual(exchange.status_code, 200, exchange.content)
        return client, {"HTTP_AUTHORIZATION": f"Bearer {exchange.json()['token']}"}, query

    def _catalog(self, user, **params):
        client, auth, _ = self._request(user)
        response = client.get(
            "/api/markdown-import/catalog/",
            data={"type_key": "blog_page", **params},
            HTTP_HOST="parent-search.test",
            **auth,
        )
        self.assertIn(response.status_code, (200, 403), response.content)
        return response

    def test_permission_isolation_matrix(self):
        admin_payload = self._catalog(self.admin, containers_only=0).json()
        admin_ids = {item["id"] for item in admin_payload["parents"]}
        self.assertEqual(admin_ids, {page.id for page in self.valid_blog_parents})
        self.assertNotIn(self.recycled_parent.id, admin_ids)
        self.assertNotIn(self.recycled_descendant.id, admin_ids)
        self.assertNotIn(self.alias_parent.id, admin_ids)

        author_response = self._catalog(self.author, containers_only=0)
        self.assertEqual(author_response.status_code, 200, author_response.content)
        author_ids = {item["id"] for item in author_response.json()["parents"]}
        self.assertEqual(
            author_ids,
            {
                self.blog_index.id,
                self.nested_blog_index.id,
                self.blog_parent.id,
                self.blog_child.id,
                self.nested_blog_parent.id,
                self.nested_blog_child.id,
            },
            f"unexpected author parents: {Page.objects.filter(id__in=author_ids).values_list('id', 'title')}",
        )
        self.assertNotIn(self.home.id, author_ids)
        self.assertNotIn(self.foreign_blog_parent.id, author_ids)
        self.assertNotIn(self.guide_parent.id, author_ids)
        self.assertNotIn(self.project_parent.id, author_ids)

        no_access_response = self._catalog(self.no_access_user, containers_only=0)
        if no_access_response.status_code == 200:
            self.assertEqual(no_access_response.json()["parents"], [])

    def test_recycle_alias_and_container_filters(self):
        containers = self._catalog(self.admin, containers_only=1).json()
        container_ids = {item["id"] for item in containers["parents"]}
        self.assertEqual(
            container_ids,
            {self.home.id, self.blog_index.id, self.nested_blog_index.id},
        )
        self.assertNotIn(self.blog_parent.id, container_ids)
        self.assertNotIn(self.recycled_index.id, container_ids)
        self.assertNotIn(self.recycled_descendant.id, container_ids)
        self.assertNotIn(self.alias_parent.id, container_ids)

        all_parents = self._catalog(self.admin, containers_only=0).json()
        all_ids = {item["id"] for item in all_parents["parents"]}
        self.assertIn(self.blog_parent.id, all_ids)
        self.assertIn(self.guide_parent.id, all_ids)
        self.assertIn(self.project_parent.id, all_ids)
        self.assertNotIn(self.recycled_parent.id, all_ids)
        self.assertNotIn(self.recycled_descendant.id, all_ids)
        self.assertNotIn(self.alias_parent.id, all_ids)

    def test_search_breadcrumb_and_pagination_semantics(self):
        by_id = self._catalog(self.admin, containers_only=0, q=str(self.blog_parent.id)).json()
        self.assertEqual([item["id"] for item in by_id["parents"]], [self.blog_parent.id])

        by_title = self._catalog(self.admin, containers_only=0, q="其他作者文章").json()
        self.assertEqual([item["id"] for item in by_title["parents"]], [self.foreign_blog_parent.id])

        by_url = self._catalog(self.admin, containers_only=0, q="parent-search-nested-article").json()
        self.assertEqual(
            {item["id"] for item in by_url["parents"]},
            {self.nested_blog_parent.id, self.nested_blog_child.id},
        )

        by_ancestor = self._catalog(self.admin, containers_only=0, q="多级技术栏目").json()
        ancestor_ids = {item["id"] for item in by_ancestor["parents"]}
        self.assertTrue(
            {
                self.blog_index.id,
                self.nested_blog_index.id,
                self.nested_blog_parent.id,
                self.nested_blog_child.id,
            }.issubset(ancestor_ids)
        )
        self.assertNotIn(self.guide_parent.id, ancestor_ids)

        nested = next(
            item for item in by_ancestor["parents"] if item["id"] == self.nested_blog_parent.id
        )
        self.assertEqual(
            nested["breadcrumb_path"],
            "父搜索测试首页 / 多级技术栏目 / 二级栏目入口 / 嵌套层父文章",
        )

        full = self._catalog(self.admin, containers_only=0, limit=200).json()
        page = self._catalog(self.admin, containers_only=0, limit=2, offset=1).json()
        full_ids = [item["id"] for item in full["parents"]]
        self.assertEqual(page["parents_total"], len(full_ids))
        self.assertEqual(
            [item["id"] for item in page["parents"]],
            full_ids[1:3],
        )
        self.assertTrue(page["parents_has_more"])
        last = self._catalog(
            self.admin,
            containers_only=0,
            limit=200,
            offset=full["parents_total"],
        ).json()
        self.assertEqual(last["parents"], [])
        self.assertFalse(last["parents_has_more"])

    def test_parents_lightweight_mode_and_default_compatibility(self):
        light = self._catalog(
            self.admin,
            mode="parents",
            include_child_types=0,
            containers_only=1,
        )
        self.assertEqual(light.status_code, 200, light.content)
        payload = light.json()
        self.assertEqual(
            set(payload),
            {"api_version", "mode", "parents", "parents_has_more", "parents_total"},
        )
        self.assertEqual(payload["api_version"], 1)
        self.assertEqual(payload["mode"], "parents")
        self.assertTrue(payload["parents"])
        self.assertTrue(all(item["allowed_child_types"] == [] for item in payload["parents"]))

        full = self._catalog(self.admin)
        self.assertEqual(full.status_code, 200, full.content)
        full_payload = full.json()
        for key in ("api_version", "actor", "types", "parents", "parents_has_more", "parents_total", "ai_enabled", "limits"):
            self.assertIn(key, full_payload)
        self.assertNotIn("mode", full_payload)

    def test_catalog_query_budget_and_light_mode_does_not_scale_with_page_count(self):
        # 15+ 页面、多类型和回收分支已经在 setUpTestData 建好。先用同一个请求
        # 入口捕获完整 SQL，避免把配对码兑换的查询混入目录预算。
        client, auth, _ = self._request(self.admin)

        def capture(**params):
            with CaptureQueriesContext(connection) as queries:
                response = client.get(
                    "/api/markdown-import/catalog/",
                    data={"type_key": "blog_page", **params},
                    HTTP_HOST="parent-search.test",
                    **auth,
                )
            self.assertEqual(response.status_code, 200, response.content)
            return len(queries)

        containers_queries = capture(containers_only=1)
        all_queries = capture(containers_only=0)
        light_queries = capture(
            containers_only=1,
            mode="parents",
            include_child_types=0,
        )
        self.assertLessEqual(containers_queries, 20)
        self.assertLessEqual(all_queries, 30)
        self.assertLess(light_queries, containers_queries)

        before_more_pages = capture(
            containers_only=1,
            mode="parents",
            include_child_types=0,
            limit=200,
        )
        for index in range(8):
            self._add_page(
                self.blog_index,
                BlogPage,
                f"性能预算追加页面 {index}",
                f"parent-search-extra-{index}",
                owner=self.admin,
            )
        after_more_pages = capture(
            containers_only=1,
            mode="parents",
            include_child_types=0,
            limit=200,
        )
        self.assertLessEqual(after_more_pages, before_more_pages + 2)


class MarkdownImportCatalogClientTests(SimpleTestCase):
    def test_fetch_catalog_sends_parent_mode_parameters(self):
        client = MarkdownImportClient("https://example.com", token="mdimp_test")
        with mock.patch.object(client, "_request", return_value={}) as request:
            client.fetch_catalog(
                "blog_page",
                q="  技术  ",
                containers_only=False,
                limit=20,
                offset=5,
                mode="  parents ",
                include_child_types=False,
            )

        params = request.call_args.kwargs["params"]
        self.assertEqual(
            params,
            {
                "limit": 20,
                "offset": 5,
                "containers_only": "0",
                "q": "技术",
                "type_key": "blog_page",
                "mode": "parents",
                "include_child_types": "0",
            },
        )

    def test_fetch_catalog_default_does_not_send_new_parameters(self):
        client = MarkdownImportClient("https://example.com", token="mdimp_test")
        with mock.patch.object(client, "_request", return_value={}) as request:
            client.fetch_catalog()

        params = request.call_args.kwargs["params"]
        self.assertNotIn("mode", params)
        self.assertNotIn("include_child_types", params)
        self.assertEqual(
            params,
            {"limit": 100, "offset": 0, "containers_only": "1"},
        )
