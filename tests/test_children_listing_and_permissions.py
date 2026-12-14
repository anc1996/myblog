"""
层级列表平层默认、文章下钻子列表 (?view=children)、跨族页面树与受限作者嵌套权限回归测试。

覆盖定稿方案（说明书/层级列表平层默认与文章下钻子列表设计方案.md）的全部核心验收项：
1. 栏目默认平层、包含下级全部内容开关与平层搜索一键切换提示；
2. 卡片直接子级公开计数 (direct_child_count) 与公开资格/未来成文日期口径一致及空 type_keys 失败关闭；
3. 文章 ?view=children 100% 纯只读（缺失投影绝不写库）、父页草稿/回收/受限(PageViewRestriction) 404 防假空列表、
   noindex/零 PV 污染与正文页双入口；
4. 跨族页面树规则（GuidePage/ProjectPage 可挂 BlogPage，栏目层不可直接挂 BlogPage）与多类型混排标识；
5. C 级受限作者权限隔离矩阵（本人文章 vs 他人文章 vs 无 add 权子树、P1-1 祖先回收树、
   P1-2 跨子树混合权限复制双侧封堵、P1-3 探索树防断链、跨所有者子树回收保护、共享层零硬编码）。
"""

import ast
import json
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import connection
from django.http import Http404
from django.test import Client, RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from wagtail.actions.copy_page import CopyPageAction
from wagtail.actions.create_alias import CreatePageAliasAction
from wagtail.models import GroupPagePermission, Page, PageViewRestriction, Site
from wagtail.permissions import policy_registry

from blog.models import BlogIndexPage, BlogPage, BlogPagePerson
from content_ai.services import authorize_page_ai_action
from content_lifecycle.access import AccessContext, AccessMode
from content_lifecycle.models import RecycleEntry
from content_lifecycle.recycle import RecycleService
from discovery.contracts import QuerySpec
from discovery.models import PublishedSearchDocument
from discovery.query import ContentQuery
from guides.models import GuideIndexPage, GuidePage, GuideTopic
from home.models import HomePage
from markdown_import.permissions import list_allowed_parents, validate_import_target_parent
from people.models import Person
from portfolio.models import PortfolioIndexPage, ProjectPage
from taxonomy.models import TagIndexPage

User = get_user_model()


class ChildrenListingAndFlatDefaultTests(TestCase):
    """覆盖平层默认、直接子级计数、纯只读 ?view=children、SEO/PV 防护与跨族挂靠。"""

    def setUp(self):
        Site.clear_site_root_paths_cache()
        self.factory = RequestFactory()
        self.site = Site.objects.filter(is_default_site=True).select_related("root_page").first()
        self.home = self.site.root_page.specific if self.site else HomePage.objects.first()
        self.topic, _ = GuideTopic.objects.get_or_create(
            slug=f"topic-{uuid4().hex[:6]}",
            defaults={"name": "系统专题"},
        )
        self.admin_user = User.objects.create_superuser(
            username=f"su_child_{uuid4().hex[:6]}",
            email="su_child@example.com",
            password="StrongPassword123!",
        )

    def _publish_blog_index(self, parent, title):
        idx = BlogIndexPage(title=title, slug=f"bi-{uuid4().hex[:6]}", intro=f"{title} 简介")
        parent.add_child(instance=idx)
        idx.save_revision().publish()
        idx.refresh_from_db()
        return idx

    def _publish_blog(self, parent, title, *, live=True, authored_on=None, summary="", owner=None):
        page = BlogPage(
            title=title,
            slug=f"bp-{uuid4().hex[:6]}",
            authored_on=authored_on or timezone.localdate(),
            search_description=summary or f"{title} 摘要",
            owner=owner or self.admin_user,
            live=live,
            intro=[("rich_text", f"<p>{title} 导语</p>")],
            body=[("rich_text", f"<p>{title} 正文内容，包含关键检索词。</p>")],
        )
        parent.add_child(instance=page)
        rev = page.save_revision()
        if live:
            rev.publish()
        page.refresh_from_db()
        return page

    def _publish_guide_index(self, parent, title):
        idx = GuideIndexPage(title=title, slug=f"gi-{uuid4().hex[:6]}", intro=f"{title} 导语")
        parent.add_child(instance=idx)
        idx.save_revision().publish()
        idx.refresh_from_db()
        return idx

    def _publish_guide(self, parent, title, *, live=True, owner=None):
        page = GuidePage(
            title=title,
            slug=f"gp-{uuid4().hex[:6]}",
            authored_on=timezone.localdate(),
            topic=self.topic,
            difficulty="intermediate",
            summary=f"{title} 简介",
            owner=owner or self.admin_user,
            live=live,
            body=[("step", {"step_number": "1", "title": "步骤一", "content": "执行操作"})],
        )
        parent.add_child(instance=page)
        rev = page.save_revision()
        if live:
            rev.publish()
        page.refresh_from_db()
        return page

    def _publish_portfolio_index(self, parent, title):
        idx = PortfolioIndexPage(title=title, slug=f"pi-{uuid4().hex[:6]}", intro=f"{title} 介绍")
        parent.add_child(instance=idx)
        idx.save_revision().publish()
        idx.refresh_from_db()
        return idx

    def _publish_project(self, parent, title, *, live=True, owner=None):
        page = ProjectPage(
            title=title,
            slug=f"pp-{uuid4().hex[:6]}",
            authored_on=timezone.localdate(),
            summary=f"{title} 项目摘要",
            owner=owner or self.admin_user,
            live=live,
            body=[("rich_text", f"<p>{title} 项目说明</p>")],
        )
        parent.add_child(instance=page)
        rev = page.save_revision()
        if live:
            rev.publish()
        page.refresh_from_db()
        return page

    def test_01_index_flat_default_toggle_and_scope_banner(self):
        """栏目默认平层，勾选包含下级展开，平层搜索展示一键含下级切换提示，AJAX 同步 count_label。"""
        col = self._publish_blog_index(self.home, "言语理解与表达")
        ch9 = self._publish_blog(col, "第九章 逻辑填空题")
        self._publish_blog(ch9, "逻辑填空题-小心求证")
        self._publish_blog(ch9, "逻辑填空题-找对应")

        # 1. 默认访问栏目：仅 1 项直接子文章，不混入 2 篇子文章
        req_default = self.factory.get(col.url)
        resp_default = col.serve(req_default)
        resp_default.render()
        vm = resp_default.context_data["view_model"]
        html = resp_default.content.decode("utf-8")
        self.assertFalse(vm.active_filters["include_descendants"])
        self.assertFalse(vm.descendants_default)
        self.assertEqual(vm.total_count, 1)
        self.assertEqual(vm.items[0].page_id, ch9.id)
        self.assertEqual(vm.items[0].direct_child_count, 2)
        self.assertIn('data-descendants-default="0"', html)
        self.assertIn("包含下级全部内容", html)
        self.assertIn(f"{ch9.url}?view=children", html)

        # 2. 平层搜索子文章独有关键词：本层 0 命中，渲染一键切换含下级提示
        req_flat_q = self.factory.get(f"{col.url}?q=小心求证")
        resp_flat_q = col.serve(req_flat_q)
        resp_flat_q.render()
        vm_flat_q = resp_flat_q.context_data["view_model"]
        html_flat_q = resp_flat_q.content.decode("utf-8")
        self.assertEqual(vm_flat_q.total_count, 0)
        self.assertTrue(vm_flat_q.expand_descendants_url)
        self.assertIn("include_descendants=1", vm_flat_q.expand_descendants_url)
        self.assertIn("listing-expand-descendants-btn", html_flat_q)

        # 3. 显式含下级搜索：命中子文章，且不再提示切换
        req_desc_q = self.factory.get(f"{col.url}?q=小心求证&include_descendants=1")
        resp_desc_q = col.serve(req_desc_q)
        resp_desc_q.render()
        vm_desc_q = resp_desc_q.context_data["view_model"]
        self.assertEqual(vm_desc_q.total_count, 1)
        self.assertEqual(vm_desc_q.expand_descendants_url, "")

        # 4. AJAX 局部刷新返回 count_label
        req_ajax = self.factory.get(f"{col.url}?include_descendants=1", HTTP_X_LISTING_RESPONSE="fragment-v1")
        resp_ajax = col.serve(req_ajax)
        self.assertEqual(resp_ajax.status_code, 200)
        payload = json.loads(resp_ajax.content.decode("utf-8"))
        self.assertEqual(payload["total_count"], 3)
        self.assertEqual(payload["count_label"], "共 3 项内容")

    def test_02_direct_child_count_isolation_future_date_and_empty_types_fail_closed(self):
        """direct_child_count 排除草稿/回收/别名/受限/孙辈，包含未来成文日期已发布子页；空 type_keys 失败关闭。"""
        col = self._publish_blog_index(self.home, "计数隔离栏目")
        parent_post = self._publish_blog(col, "主章节文章")
        leaf_post = self._publish_blog(col, "普通叶子文章")

        # 有效直接子文章 1：普通已发布
        c1 = self._publish_blog(parent_post, "有效子文章1")
        # 有效直接子文章 2：未来成文日期但已正式发布（须与 ContentQuery / ?view=children 一致）
        c2 = self._publish_blog(
            parent_post,
            "未来日期已发布子文章",
            authored_on=timezone.localdate() + timedelta(days=10),
        )
        # 孙文章：不计入主章节的直接子级计数
        self._publish_blog(c1, "孙级文章")
        # 草稿子文章：不计入
        self._publish_blog(parent_post, "草稿子文章", live=False)
        # 回收站子文章：不计入
        recycled_child = self._publish_blog(parent_post, "待回收子文章")
        RecycleService.recycle_page_or_subtree(recycled_child, self.admin_user)
        # 受限访问子文章：不计入
        restricted_child = self._publish_blog(parent_post, "密码受限子文章")
        PageViewRestriction.objects.create(
            page=restricted_child,
            restriction_type=PageViewRestriction.LOGIN,
        )
        # 别名子文章：不计入
        c1.create_alias(parent=parent_post, update_slug=f"alias-{uuid4().hex[:6]}")

        # 验证外层卡片计数与无筛选 ?view=children 严格一致（均为 2）
        resp_col = col.serve(self.factory.get(col.url))
        resp_col.render()
        vm_col = resp_col.context_data["view_model"]
        by_id = {item.page_id: item for item in vm_col.items}
        self.assertEqual(by_id[parent_post.id].direct_child_count, 2)
        self.assertEqual(by_id[parent_post.id].direct_child_count_label, "2")
        self.assertEqual(by_id[leaf_post.id].direct_child_count, 0)

        # 确认叶子文章卡片不渲染下钻按钮，而有子文章的卡片渲染
        html_col = resp_col.content.decode("utf-8")
        self.assertIn(f"{parent_post.url}?view=children", html_col)
        self.assertNotIn(f"{leaf_post.url}?view=children", html_col)

        # 与 ?view=children 数量一致
        resp_children = parent_post.serve(self.factory.get(f"{parent_post.url}?view=children"))
        resp_children.render()
        vm_children = resp_children.context_data["view_model"]
        self.assertEqual(vm_children.total_count, 2)
        self.assertEqual({it.page_id for it in vm_children.items}, {c1.id, c2.id})

        # 严格列表模式空 type_keys 失败关闭（无关键词与带搜索词双分支）
        res_empty_filter = ContentQuery.execute(
            QuerySpec(
                include_listing_scope=True,
                type_keys=[],
                root_page_id=col.id,
                root_tree_path=col.path,
                root_tree_depth=col.depth,
                allow_root_auto_project=False,
            ),
            AccessContext(mode=AccessMode.PUBLIC),
        )
        self.assertEqual(res_empty_filter.total_count, 0)
        self.assertEqual(res_empty_filter.items, [])

        res_empty_search = ContentQuery.execute(
            QuerySpec(
                q="文章",
                include_listing_scope=True,
                type_keys=[],
                root_page_id=col.id,
                root_tree_path=col.path,
                root_tree_depth=col.depth,
                allow_root_auto_project=False,
            ),
            AccessContext(mode=AccessMode.PUBLIC),
        )
        self.assertEqual(res_empty_search.total_count, 0)
        self.assertEqual(res_empty_search.items, [])

    def test_03_children_listing_readonly_seo_pv_restrictions_and_detail_entries(self):
        """?view=children 100% 纯只读、防 PV/Article SEO 污染、受限/回收/草稿 404 及正文双入口。"""
        col = self._publish_blog_index(self.home, "只读与安全栏目")
        parent_post = self._publish_blog(col, "可下钻父文章", summary="父文章轻量摘要")
        child_post = self._publish_blog(parent_post, "下级子文章A")
        leaf_post = self._publish_blog(col, "无子文章页")

        # 1. 删除父文章的 PublishedSearchDocument 后访问 ?view=children：仍正常 200 且绝不重建写库
        PublishedSearchDocument.objects.filter(page_id=parent_post.id).delete()
        self.assertFalse(PublishedSearchDocument.objects.filter(page_id=parent_post.id).exists())

        resp = parent_post.serve(self.factory.get(f"{parent_post.url}?view=children"))
        resp.render()
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(
            PublishedSearchDocument.objects.filter(page_id=parent_post.id).exists(),
            "?view=children 必须 100% 纯只读，严禁自动重建父页投影写库",
        )
        html = resp.content.decode("utf-8")
        self.assertIn(child_post.title, html)
        self.assertIn("阅读本文正文", html)
        self.assertIn('name="view" value="children"', html)
        self.assertIn('<meta name="robots" content="noindex, follow"', html)
        self.assertNotIn("data-analytics-page-id", html)
        self.assertNotIn('"@type": "Article"', html)
        self.assertIn("Vary", resp)

        # 2. 无子文章的公开页访问 ?view=children：返回 200 清爽空列表 + 阅读正文按钮
        resp_empty = leaf_post.serve(self.factory.get(f"{leaf_post.url}?view=children"))
        resp_empty.render()
        self.assertEqual(resp_empty.status_code, 200)
        html_empty = resp_empty.content.decode("utf-8")
        self.assertIn("暂无公开下级内容", html_empty)
        self.assertIn("阅读本文正文", html_empty)

        # 3. 正文详情页双处入口（顶部元信息按钮 + 文末入口条）
        resp_detail = parent_post.serve(self.factory.get(parent_post.url))
        resp_detail.render()
        detail_html = resp_detail.content.decode("utf-8")
        self.assertIn("detail-children-meta-btn", detail_html)
        self.assertIn("detail-children-banner", detail_html)
        self.assertIn(f"{parent_post.url}?view=children", detail_html)

        resp_leaf_detail = leaf_post.serve(self.factory.get(leaf_post.url))
        resp_leaf_detail.render()
        leaf_html = resp_leaf_detail.content.decode("utf-8")
        self.assertNotIn("detail-children-meta-btn", leaf_html)
        self.assertNotIn("detail-children-banner", leaf_html)

        # 4. 受限访问父页（PageViewRestriction）访问 ?view=children 直接 404 防假空列表
        PageViewRestriction.objects.create(
            page=parent_post,
            restriction_type=PageViewRestriction.LOGIN,
        )
        with self.assertRaises(Http404):
            parent_post.serve(self.factory.get(f"{parent_post.url}?view=children"))
        # 经由完整 HTTP 路由访问受限页 ?view=children 必须在 before_serve_page 阶段直接 404（不走登录重定向）
        http_client = Client()
        res_http_restricted = http_client.get(f"{parent_post.url}?view=children")
        self.assertEqual(res_http_restricted.status_code, 404)

        # 受限父页正文也不再渲染下级入口
        resp_restricted_detail = parent_post.serve(self.factory.get(parent_post.url))
        resp_restricted_detail.render()
        self.assertNotIn("detail-children-meta-btn", resp_restricted_detail.content.decode("utf-8"))

        # 5. 草稿、未发布祖先与祖先回收页访问 ?view=children 直接 404
        draft_post = self._publish_blog(col, "草稿父页", live=False)
        with self.assertRaises(Http404):
            draft_post.serve(self.factory.get(f"{draft_post.url}?view=children"))

        unpub_col = self._publish_blog_index(self.home, "将下架栏目")
        under_unpub = self._publish_blog(unpub_col, "未发布祖先下的已发布页")
        Page.objects.filter(pk=unpub_col.id).update(live=False)
        under_unpub.refresh_from_db()
        with self.assertRaises(Http404):
            under_unpub.serve(self.factory.get(f"{under_unpub.url}?view=children"))

        recycled_parent = self._publish_blog(col, "待回收父页")
        inner_child = self._publish_blog(recycled_parent, "回收子树内子页")
        RecycleService.recycle_page_or_subtree(recycled_parent, self.admin_user)
        inner_child.refresh_from_db()
        with self.assertRaises(Http404):
            inner_child.serve(self.factory.get(f"{inner_child.url}?view=children"))

    def test_04_cross_family_tree_and_multi_type_badge(self):
        """跨族树规则（GuidePage/ProjectPage 可挂 BlogPage，栏目不可直接挂 BlogPage）与多类型混排标识。"""
        # 1. 模型树约束校验
        self.assertNotIn("blog.BlogPage", GuideIndexPage.subpage_types)
        self.assertNotIn("blog.BlogPage", PortfolioIndexPage.subpage_types)
        self.assertIn("portfolio.PortfolioIndexPage", PortfolioIndexPage.subpage_types)
        self.assertIn("guides.GuidePage", GuidePage.subpage_types)
        self.assertIn("blog.BlogPage", GuidePage.subpage_types)
        self.assertIn("portfolio.ProjectPage", ProjectPage.subpage_types)
        self.assertIn("blog.BlogPage", ProjectPage.subpage_types)

        # 2. Guide 家族跨族挂靠 BlogPage
        g_idx = self._publish_guide_index(self.home, "指南总栏目")
        g_main = self._publish_guide(g_idx, "PostgreSQL 运维指南")
        g_sub = self._publish_guide(g_main, "PostgreSQL 备份子指南")
        g_blog = self._publish_blog(g_main, "PostgreSQL 慢查询排查随笔")

        # 指南栏目默认平层仅 1 篇 GuidePage（单类型不显示类型徽章）
        resp_g_flat = g_idx.serve(self.factory.get(g_idx.url))
        vm_g_flat = resp_g_flat.context_data["view_model"]
        self.assertEqual(vm_g_flat.total_count, 1)
        self.assertFalse(vm_g_flat.show_type_badge)
        self.assertEqual(vm_g_flat.items[0].direct_child_count, 2)

        # 指南栏目开启包含下级：召回 GuidePage + 跨族 BlogPage，且 show_type_badge=True
        resp_g_desc = g_idx.serve(self.factory.get(f"{g_idx.url}?include_descendants=1"))
        resp_g_desc.render()
        vm_g_desc = resp_g_desc.context_data["view_model"]
        self.assertEqual(vm_g_desc.total_count, 3)
        self.assertTrue(vm_g_desc.show_type_badge)
        self.assertEqual({it.page_id for it in vm_g_desc.items}, {g_main.id, g_sub.id, g_blog.id})
        self.assertIn("listing-type-badge", resp_g_desc.content.decode("utf-8"))

        # GuidePage ?view=children 直接列出 GuidePage + BlogPage
        resp_g_children = g_main.serve(self.factory.get(f"{g_main.url}?view=children"))
        vm_g_children = resp_g_children.context_data["view_model"]
        self.assertEqual(vm_g_children.total_count, 2)
        self.assertTrue(vm_g_children.show_type_badge)

        # 3. Portfolio 家族嵌套子栏目与 ProjectPage 跨族挂 BlogPage
        p_idx = self._publish_portfolio_index(self.home, "作品集总厅")
        p_sub_idx = self._publish_portfolio_index(p_idx, "开源工具子厅")
        p_main = self._publish_project(p_sub_idx, "myblog 开源项目")
        p_blog = self._publish_blog(p_main, "myblog 架构演进复盘")

        resp_p_flat = p_idx.serve(self.factory.get(p_idx.url))
        vm_p_flat = resp_p_flat.context_data["view_model"]
        self.assertEqual(vm_p_flat.total_count, 0)
        self.assertEqual(len(vm_p_flat.navigation_items), 1)

        resp_p_desc = p_idx.serve(self.factory.get(f"{p_idx.url}?include_descendants=1"))
        vm_p_desc = resp_p_desc.context_data["view_model"]
        self.assertEqual(vm_p_desc.total_count, 2)
        self.assertTrue(vm_p_desc.show_type_badge)
        self.assertEqual({it.page_id for it in vm_p_desc.items}, {p_main.id, p_blog.id})


class RestrictedAuthorNestedPermissionsTests(TestCase):
    """C 级受限作者嵌套权限隔离全链路回归测试（含 P1-1 / P1-2 / P1-3 与零硬编码守卫）。"""

    def setUp(self):
        Site.clear_site_root_paths_cache()
        self.site = Site.objects.filter(is_default_site=True).select_related("root_page").first()
        self.home = self.site.root_page.specific if self.site else HomePage.objects.first()
        self.topic, _ = GuideTopic.objects.get_or_create(
            slug=f"perm-topic-{uuid4().hex[:6]}",
            defaults={"name": "权限专题"},
        )
        self.superuser = User.objects.create_superuser(
            username=f"su_perm_{uuid4().hex[:6]}",
            email="su_perm@example.com",
            password="StrongPassword123!",
        )

        # 创建两个独立栏目：栏目 1（供作者 A/B 与混合账号 M 拥有全量编辑权）与栏目 2（供受限 add 权）
        self.col_1 = BlogIndexPage(title="专栏一", slug=f"col1-{uuid4().hex[:6]}")
        self.home.add_child(instance=self.col_1)
        self.col_1.save_revision().publish()
        self.col_1.refresh_from_db()

        self.col_2 = BlogIndexPage(title="专栏二", slug=f"col2-{uuid4().hex[:6]}")
        self.home.add_child(instance=self.col_2)
        self.col_2.save_revision().publish()
        self.col_2.refresh_from_db()

        self.col_unauth = BlogIndexPage(title="未授权专栏", slug=f"colu-{uuid4().hex[:6]}")
        self.home.add_child(instance=self.col_unauth)
        self.col_unauth.save_revision().publish()
        self.col_unauth.refresh_from_db()

        self.guide_col = GuideIndexPage(title="指南大厅", slug=f"gcol-{uuid4().hex[:6]}")
        self.home.add_child(instance=self.guide_col)
        self.guide_col.save_revision().publish()
        self.guide_col.refresh_from_db()

        self.proj_col = PortfolioIndexPage(title="项目大厅", slug=f"pcol-{uuid4().hex[:6]}")
        self.home.add_child(instance=self.proj_col)
        self.proj_col.save_revision().publish()
        self.proj_col.refresh_from_db()

        call_command("setup_author_roles")
        admin_perm = Permission.objects.get(codename="access_admin")
        add_perm = Permission.objects.get(content_type__app_label="wagtailcore", codename="add_page")
        change_perm = Permission.objects.get(content_type__app_label="wagtailcore", codename="change_page")
        pub_perm = Permission.objects.get(content_type__app_label="wagtailcore", codename="publish_page")
        ai_perm = Permission.objects.get(content_type__app_label="content_ai", codename="use_ai_assistant")

        # 受限作者组（仅在 col_1 / guide_col / proj_col 拥有 add + publish，无 change，且对 col_unauth 无权）
        self.author_group = Group.objects.create(name=f"RestrictedNested_{uuid4().hex[:6]}")
        self.author_group.permissions.add(admin_perm, ai_perm)
        for hall in (self.col_1, self.guide_col, self.proj_col):
            GroupPagePermission.objects.create(group=self.author_group, page=hall, permission=add_perm)
            GroupPagePermission.objects.create(group=self.author_group, page=hall, permission=pub_perm)

        self.author_a = User.objects.create_user(
            username=f"author_a_{uuid4().hex[:6]}", email="a@example.com", password="StrongPassword123!"
        )
        self.author_a.groups.add(self.author_group)

        self.author_b = User.objects.create_user(
            username=f"author_b_{uuid4().hex[:6]}", email="b@example.com", password="StrongPassword123!"
        )
        self.author_b.groups.add(self.author_group)

        # 混合权限账号 M：在 col_1 拥有 full editor (add+change+publish)，在 col_2 仅有受限作者 add 权限
        self.mixed_group = Group.objects.create(name=f"MixedPerms_{uuid4().hex[:6]}")
        self.mixed_group.permissions.add(admin_perm)
        for perm in (add_perm, change_perm, pub_perm):
            GroupPagePermission.objects.create(group=self.mixed_group, page=self.col_1, permission=perm)
        GroupPagePermission.objects.create(group=self.mixed_group, page=self.col_2, permission=add_perm)

        self.mixed_user = User.objects.create_user(
            username=f"mixed_m_{uuid4().hex[:6]}", email="m@example.com", password="StrongPassword123!"
        )
        self.mixed_user.groups.add(self.mixed_group)

        self.person_a = Person.objects.create(name=f"作者A_{uuid4().hex[:4]}", linked_user=self.author_a)
        self.person_b = Person.objects.create(name=f"作者B_{uuid4().hex[:4]}", linked_user=self.author_b)
        self.person_m = Person.objects.create(name=f"混合M_{uuid4().hex[:4]}", linked_user=self.mixed_user)

    def _make_blog(self, parent, title, owner, *, live=False):
        page = BlogPage(
            title=title,
            slug=f"b-{uuid4().hex[:6]}",
            authored_on=timezone.localdate(),
            owner=owner,
            live=live,
        )
        parent.add_child(instance=page)
        if live:
            linked_person = Person.objects.filter(linked_user=owner).first()
            if linked_person is not None:
                page.authors.add(BlogPagePerson(page=page, person=linked_person))
        rev = page.save_revision(user=owner)
        if live:
            rev.publish()
        page.refresh_from_db()
        return page

    def test_editor_and_superuser_can_copy_only_the_parent_or_its_entire_tree(self):
        source = self._make_blog(self.col_1, "复制父页", self.mixed_user)
        child = self._make_blog(source, "复制子页", self.author_b)
        leaf = self._make_blog(self.col_1, "复制叶页", self.author_b)
        for actor, prefix in ((self.mixed_user, "editor"), (self.superuser, "admin")):
            self.client.force_login(actor)
            for page, suffix, recursive in (
                (leaf, "leaf", False), (source, "parent", False), (source, "tree", True),
            ):
                with self.subTest(actor=prefix, copy=suffix):
                    url = reverse("wagtailadmin_pages:copy", args=[page.pk])
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual("copy_subpages" in response.context["form"].fields, page == source)
                    slug = f"{prefix}-{suffix}"
                    data = {"new_title": slug, "new_slug": slug, "new_parent_page": self.col_1.pk}
                    if recursive:
                        data["copy_subpages"] = "on"
                    self.assertRedirects(
                        self.client.post(url, data),
                        reverse("wagtailadmin_explore", args=[self.col_1.pk]),
                        fetch_redirect_response=False,
                    )
                    copied = Page.objects.get(slug=slug)
                    self.assertFalse(copied.live)
                    self.assertEqual(
                        list(copied.get_children().values_list("slug", flat=True)),
                        [child.slug] if recursive else [],
                    )

    def test_recursive_copy_reads_recycle_entries_once_per_check(self):
        source = self._make_blog(self.col_1, "复制权限查询范围", self.mixed_user)
        child = self._make_blog(source, "子文章", self.author_a)
        grandchild = self._make_blog(child, "孙文章", self.author_b)
        perms = source.permissions_for_user(self.mixed_user)
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(perms.can_copy(recursive=True))
        reads = [q["sql"] for q in queries if RecycleEntry._meta.db_table in q["sql"]]
        self.assertEqual(len(reads), 1, reads)

        # 同一个 tester 重新鉴权也必须看到刚发生的回收。
        RecycleService.recycle_page_or_subtree(grandchild, self.superuser)
        self.assertFalse(perms.can_copy(recursive=True))
        self.assertTrue(perms.can_copy())

    def test_model_copy_veto_applies_to_the_page_and_its_ancestors(self):
        tag_index = TagIndexPage(title="不可复制的标签页", slug="copy-veto")
        self.home.add_child(instance=tag_index)
        perms = Page.objects.get(pk=tag_index.pk).permissions_for_user(self.superuser)
        self.assertTrue(perms.can_edit())
        self.assertFalse(perms.can_copy())
        self.assertFalse(self.home.permissions_for_user(self.superuser).can_copy(recursive=True))

    def test_editor_cannot_force_hidden_recursive_option_or_downgrade_to_single_copy(self):
        source = self._make_blog(self.col_1, "不能递归的父页", self.mixed_user)
        child = self._make_blog(source, "回收的子页", self.author_b)
        RecycleService.recycle_page_or_subtree(child, self.superuser)
        self.client.force_login(self.mixed_user)
        url = reverse("wagtailadmin_pages:copy", args=[source.pk])
        data = {
            "new_title": "不得降级", "new_slug": "blocked-recursive",
            "new_parent_page": self.col_1.pk, "copy_subpages": "on",
        }
        for extra in ({}, {"alias": "on"}):
            with self.subTest(extra=extra):
                response = self.client.post(url, {**data, **extra}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertEqual(response.status_code, 403)
                self.assertFalse(Page.objects.filter(slug=data["new_slug"]).exists())

    def test_recursive_permissions_block_recycled_descendant_for_editor_and_superuser(self):
        source = self._make_blog(self.col_1, "带回收子页的父页", self.mixed_user)
        child = self._make_blog(source, "已回收子页", self.author_b)
        RecycleService.recycle_page_or_subtree(child, self.superuser)

        for actor in (self.mixed_user, self.superuser):
            with self.subTest(actor=actor.pk):
                perms = source.permissions_for_user(actor)
                self.assertTrue(perms.can_copy(recursive=False))
                self.assertTrue(perms.can_copy_to(self.col_1))
                self.assertFalse(perms.can_copy(recursive=True))
                self.assertFalse(perms.can_copy_to(self.col_1, recursive=True))
                with self.assertRaises(PermissionDenied):
                    CopyPageAction(
                        source, user=actor, to=self.col_1, recursive=True, keep_live=False,
                        update_attrs={"slug": "blocked-recycled-copy"},
                    ).execute()
                with self.assertRaises(PermissionDenied):
                    CreatePageAliasAction(
                        source, user=actor, parent=self.col_1, recursive=True,
                        update_slug="blocked-recycled-alias",
                    ).execute()
        self.assertFalse(Page.objects.filter(slug__in=["blocked-recycled-copy", "blocked-recycled-alias"]).exists())

    def test_recursive_copy_checks_the_original_page_behind_a_descendant_alias(self):
        source = self._make_blog(self.col_1, "带别名的父页", self.mixed_user)
        original = self._make_blog(self.col_unauth, "未授权原页", self.author_b)
        alias = original.create_alias(parent=source, update_slug="nested-alias", user=self.superuser)

        self.assertTrue(alias.permissions_for_user(self.mixed_user).can_edit())
        self.assertFalse(original.permissions_for_user(self.mixed_user).can_edit())
        self.assertFalse(source.permissions_for_user(self.mixed_user).can_copy_to(self.col_1, recursive=True))
        self.assertTrue(source.permissions_for_user(self.superuser).can_copy_to(self.col_1, recursive=True))

        RecycleService.recycle_page_or_subtree(original, self.superuser)
        alias.refresh_from_db()
        self.assertFalse(alias.permissions_for_user(self.superuser).can_copy())
        self.assertFalse(source.permissions_for_user(self.superuser).can_copy_to(self.col_1, recursive=True))

    def test_restricted_author_form_hides_recursive_and_alias_options(self):
        source = self._make_blog(self.col_1, "受限作者父页", self.author_a)
        self._make_blog(source, "受限作者本人子页", self.author_a)
        perms = source.permissions_for_user(self.author_a)
        self.assertTrue(perms.can_copy(recursive=False))
        self.assertFalse(perms.can_copy(recursive=True))
        self.assertFalse(perms.can_copy_to(self.col_1, recursive=True))

        self.client.force_login(self.author_a)
        url = reverse("wagtailadmin_pages:copy", args=[source.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue({"copy_subpages", "alias", "publish_copies"}.isdisjoint(response.context["form"].fields))
        data = {"new_title": "受限作者副本", "new_slug": "restricted-copy", "new_parent_page": self.col_1.pk}
        for option in ("copy_subpages", "alias"):
            with self.subTest(option=option):
                response = self.client.post(url, {**data, option: "on"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertEqual(response.status_code, 403)
                self.assertFalse(Page.objects.filter(slug="restricted-copy").exists())

    def test_05_restricted_author_own_vs_other_article_and_import_ai_guards(self):
        """受限作者可在本人名下文章建子页/导入/AI 新建，严禁在他人文章或无 add 权子树本人文章下操作。"""
        own_blog = self._make_blog(self.col_1, "A的博客主文", self.author_a)
        other_blog = self._make_blog(self.col_1, "B的博客主文", self.author_b)
        unauth_own_blog = self._make_blog(self.col_unauth, "A在未授权栏目的文章", self.author_a)

        own_guide = GuidePage(
            title="A的指南", slug=f"g-{uuid4().hex[:6]}", topic=self.topic, difficulty="beginner", owner=self.author_a, live=False
        )
        self.guide_col.add_child(instance=own_guide)
        own_guide.save_revision(user=self.author_a)

        own_proj = ProjectPage(title="A的项目", slug=f"p-{uuid4().hex[:6]}", owner=self.author_a, live=False)
        self.proj_col.add_child(instance=own_proj)
        own_proj.save_revision(user=self.author_a)

        # 1. 对象级权限：本人授权子树文章 True，他人文章与未授权子树文章 False
        self.assertTrue(own_blog.permissions_for_user(self.author_a).can_add_subpage())
        self.assertTrue(own_guide.permissions_for_user(self.author_a).can_add_subpage())
        self.assertTrue(own_proj.permissions_for_user(self.author_a).can_add_subpage())
        self.assertFalse(other_blog.permissions_for_user(self.author_a).can_add_subpage())
        self.assertFalse(unauth_own_blog.permissions_for_user(self.author_a).can_add_subpage())

        # 2. HTTP 真实写入（POST 建子页）与选父页/预览建页隔离
        client = Client()
        client.force_login(self.author_a)

        # ChooseParent 包含本人文章，绝不包含他人文章和未授权栏目文章
        choose_url = reverse("wagtailadmin_pages:choose_parent", args=["blog", "blogpage"])
        res_choose = client.get(choose_url)
        self.assertEqual(res_choose.status_code, 200)
        valid_parent_ids = set(
            res_choose.context["view"].get_valid_parent_pages(self.author_a).values_list("id", flat=True)
        )
        self.assertIn(own_blog.id, valid_parent_ids)
        self.assertIn(own_guide.id, valid_parent_ids)
        self.assertIn(own_proj.id, valid_parent_ids)
        self.assertNotIn(other_blog.id, valid_parent_ids)
        self.assertNotIn(unauth_own_blog.id, valid_parent_ids)
        # POST 提交合法父页重定向至新建页，提交他人文章被表单拒绝
        res_choose_ok = client.post(choose_url, {"parent_page": own_blog.id})
        self.assertEqual(res_choose_ok.status_code, 302)
        res_choose_bad = client.post(choose_url, {"parent_page": other_blog.id})
        self.assertEqual(res_choose_bad.status_code, 200)
        self.assertTrue(res_choose_bad.context["form"].errors)
        res_choose_unauth = client.post(choose_url, {"parent_page": unauth_own_blog.id})
        self.assertEqual(res_choose_unauth.status_code, 200)
        self.assertTrue(res_choose_unauth.context["form"].errors)

        # 在本人文章下真实 POST 创建子文章成功
        add_own_url = reverse("wagtailadmin_pages:add", args=["blog", "blogpage", own_blog.id])
        res_post_own = client.post(
            add_own_url,
            {
                "title": "A的子文章一",
                "slug": f"sub-a-{uuid4().hex[:6]}",
                "authored_on": timezone.localdate().isoformat(),
                "intro-count": "0",
                "body-count": "0",
                "authors-TOTAL_FORMS": "1",
                "authors-INITIAL_FORMS": "0",
                "authors-MIN_NUM_FORMS": "0",
                "authors-MAX_NUM_FORMS": "1000",
                "authors-0-id": "",
                "authors-0-role": "primary_author",
                "authors-0-ORDER": "0",
                "authors-0-DELETE": "",
                "authors-0-person": str(self.person_a.id),
                "gallery_images-TOTAL_FORMS": "0",
                "gallery_images-INITIAL_FORMS": "0",
                "gallery_images-MIN_NUM_FORMS": "0",
                "gallery_images-MAX_NUM_FORMS": "1000",
            },
        )
        form_errors = res_post_own.context["form"].errors if res_post_own.context and "form" in res_post_own.context else None
        self.assertEqual(res_post_own.status_code, 302, f"POST add failed with form errors: {form_errors}")
        created_child = BlogPage.objects.filter(title="A的子文章一").first()
        self.assertIsNotNone(created_child)
        self.assertEqual(created_child.owner_id, self.author_a.id)
        self.assertEqual(created_child.get_parent().id, own_blog.id)

        # 在他人文章和未授权本人文章下 POST/预览均返回 403
        for blocked_parent in (other_blog, unauth_own_blog):
            self.assertEqual(
                client.get(
                    reverse("wagtailadmin_pages:add", args=["blog", "blogpage", blocked_parent.id]),
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                ).status_code,
                403,
            )
            self.assertEqual(
                client.get(
                    reverse("wagtailadmin_pages:preview_on_add", args=["blog", "blogpage", blocked_parent.id]),
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                ).status_code,
                403,
            )

        # 3. Markdown 导入与 AI 建页鉴权：本人文章允许（含跨族 GuidePage -> BlogPage），他人文章拒绝
        self.assertEqual(
            validate_import_target_parent(self.author_a, own_guide.id, BlogPage, self.site).id,
            own_guide.id,
        )
        with self.assertRaises(PermissionDenied):
            validate_import_target_parent(self.author_a, other_blog.id, BlogPage, self.site)

        listed_parents, _, _ = list_allowed_parents(
            self.author_a, BlogPage, self.site, containers_only=False, limit=100
        )
        listed_ids = {item["id"] for item in listed_parents}
        self.assertIn(own_blog.id, listed_ids)
        self.assertIn(own_guide.id, listed_ids)
        self.assertNotIn(other_blog.id, listed_ids)

        ai_ctx = authorize_page_ai_action(
            self.author_a, type_key="blog_page", parent_id=own_guide.id, site=self.site
        )
        self.assertEqual(ai_ctx.parent_page.id, own_guide.id)
        with self.assertRaises(PermissionDenied):
            authorize_page_ai_action(
                self.author_a, type_key="blog_page", parent_id=other_blog.id, site=self.site
            )

    def test_06_p1_ancestor_recycle_cross_subtree_copy_explorable_and_zero_hardcoding(self):
        """验证 P1-1 祖先回收封堵、P1-2 跨子树混合权限复制、P1-3 探索树防断链、跨所有者回收保护与零硬编码。"""
        # --- P1-1：祖先回收路径前缀统一排除 ---
        parent_p = self._make_blog(self.col_1, "P_将被回收", self.author_a, live=True)
        child_c = self._make_blog(parent_p, "C_祖先回收下子页", self.author_a, live=False)
        RecycleService.recycle_page_or_subtree(parent_p, self.superuser)
        child_c.refresh_from_db()

        self.assertFalse(child_c.permissions_for_user(self.author_a).can_add_subpage())
        page_policy = policy_registry.get_by_type(Page)
        self.assertFalse(page_policy.user_has_permission_for_instance(self.author_a, "add", child_c))
        self.assertNotIn(
            child_c.id,
            set(page_policy.instances_user_has_any_permission_for(self.author_a, {"add"}).values_list("id", flat=True)),
        )
        client_a = Client()
        client_a.force_login(self.author_a)
        self.assertEqual(
            client_a.get(
                reverse("wagtailadmin_pages:preview_on_add", args=["blog", "blogpage", child_c.id]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            ).status_code,
            403,
        )
        with self.assertRaises(PermissionDenied):
            validate_import_target_parent(self.author_a, child_c.id, BlogPage, self.site)
        with self.assertRaises(PermissionDenied):
            authorize_page_ai_action(
                self.author_a, type_key="blog_page", parent_id=child_c.id, site=self.site
            )

        # --- P1-2：跨子树混合权限复制（源编辑 col_1 -> 目标受限 col_2 本人文章 P2） ---
        src_editor_post = self._make_blog(self.col_1, "源编辑文章", self.mixed_user, live=True)
        self._make_blog(src_editor_post, "源子文章", self.mixed_user, live=True)
        dest_restricted_own = self._make_blog(self.col_2, "目标受限本人文章", self.mixed_user, live=False)
        dest_restricted_other = self._make_blog(self.col_2, "目标受限他人文章", self.author_b, live=False)

        src_perms = src_editor_post.permissions_for_user(self.mixed_user)
        self.assertFalse(src_perms.can_copy_to(dest_restricted_own, recursive=True))
        self.assertTrue(src_perms.can_copy_to(dest_restricted_own, recursive=False))
        self.assertFalse(src_perms.can_copy_to(dest_restricted_other, recursive=False))
        # P1-3: 混合权限账号禁止通过 move 绕过目标受限子树归属
        self.assertFalse(src_perms.can_move_to(dest_restricted_other))
        self.assertFalse(src_perms.can_move_to(dest_restricted_own))

        client_m = Client()
        client_m.force_login(self.mixed_user)
        copy_url = reverse("wagtailadmin_pages:copy", args=[src_editor_post.id])

        # 尝试勾选 alias / publish_copies / copy_subpages 跨向受限目标：服务端一律 403
        for dangerous_flag, flag_value in (
            ("alias", "on"), ("publish_copies", "true"), ("copy_subpages", "on"),
        ):
            bad_slug = f"bad-{dangerous_flag}-{uuid4().hex[:6]}"
            res_bad = client_m.post(
                copy_url,
                {
                    "new_title": f"违规复制_{dangerous_flag}",
                    "new_slug": bad_slug,
                    "new_parent_page": dest_restricted_own.id,
                    dangerous_flag: flag_value,
                },
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            with self.subTest(flag=dangerous_flag):
                self.assertEqual(res_bad.status_code, 403, f"跨向受限子树必须拒绝 {dangerous_flag}=True")
                self.assertFalse(Page.objects.filter(slug=bad_slug).exists())

        # 没有子页时 CopyForm 不会构造 copy_subpages 字段，仍须拒绝原始 POST。
        leaf = self._make_blog(self.col_1, "源叶页", self.mixed_user)
        bad_target_slug = f"blocked-copy-{uuid4().hex[:6]}"
        copy_data = {"new_title": "不得落库的副本", "new_slug": bad_target_slug}
        res_leaf = client_m.post(
            reverse("wagtailadmin_pages:copy", args=[leaf.id]),
            {**copy_data, "new_parent_page": dest_restricted_own.id, "copy_subpages": "on"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(res_leaf.status_code, 403)

        # 缺失、非法、不存在、无权以及位于回收子树的目标均拒绝，不回落到源父页。
        for target in (None, "not-a-page", 0, dest_restricted_other.pk, self.col_unauth.pk, child_c.pk):
            with self.subTest(target=target):
                post_data = copy_data.copy()
                if target is not None:
                    post_data["new_parent_page"] = target
                self.assertEqual(
                    client_m.post(copy_url, post_data, HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code,
                    403,
                )
        self.assertFalse(Page.objects.filter(slug=bad_target_slug).exists())

        # 纯单页草稿复制允许，且产物强制归属本人、未发布
        clean_slug = f"ok-copy-{uuid4().hex[:6]}"
        res_ok = client_m.post(
            copy_url,
            {
                "new_title": "合规单页草稿复制",
                "new_slug": clean_slug,
                "new_parent_page": dest_restricted_own.id,
            },
        )
        self.assertEqual(res_ok.status_code, 302)
        copied = BlogPage.objects.get(slug=clean_slug)
        self.assertEqual(copied.owner_id, self.mixed_user.id)
        self.assertFalse(copied.live)
        self.assertEqual(copied.get_parent().id, dest_restricted_own.id)

        # 两侧均为主编时保留正常复制和直接发布能力。
        editor_slug = f"editor-copy-{uuid4().hex[:6]}"
        self.assertEqual(
            client_m.post(copy_url, {
                "new_title": "主编发布副本",
                "new_slug": editor_slug,
                "new_parent_page": self.col_1.pk,
                "publish_copies": "on",
                "copy_subpages": "on",
            }).status_code,
            302,
        )
        editor_copy = Page.objects.get(slug=editor_slug)
        self.assertTrue(editor_copy.live)
        self.assertEqual(editor_copy.get_children().live().count(), 1)

        # --- P1-3：父文章改归属后探索树不链断，且不泄露他人兄弟页与父页写权 ---
        reassigned_parent = self._make_blog(self.col_1, "改归属父文", self.author_a, live=False)
        a_child = self._make_blog(reassigned_parent, "A的子页", self.author_a, live=False)
        b_sibling = self._make_blog(reassigned_parent, "B的兄弟子页", self.author_b, live=False)
        Page.objects.filter(pk=reassigned_parent.id).update(owner=self.author_b)
        reassigned_parent.refresh_from_db()

        explorable_ids = set(page_policy.explorable_instances(self.author_a).values_list("id", flat=True))
        self.assertIn(reassigned_parent.id, explorable_ids)
        self.assertIn(a_child.id, explorable_ids)
        self.assertNotIn(b_sibling.id, explorable_ids)
        parent_perms_for_a = reassigned_parent.permissions_for_user(self.author_a)
        self.assertFalse(parent_perms_for_a.can_edit())
        self.assertFalse(parent_perms_for_a.can_delete())
        self.assertFalse(parent_perms_for_a.can_add_subpage())

        # --- 跨所有者子树回收保护回归 ---
        a_parent = self._make_blog(self.col_1, "A的含他人子页父文", self.author_a, live=False)
        self._make_blog(a_parent, "B挂在A下的子页", self.author_b, live=False)
        self.assertFalse(a_parent.permissions_for_user(self.author_a).can_delete())

        # --- 共享层零具体业务页面硬编码 AST 守卫 ---
        repo_root = Path(__file__).resolve().parent.parent
        forbidden_names = {"BlogPage", "GuidePage", "ProjectPage", "BlogIndexPage", "GuideIndexPage", "PortfolioIndexPage"}
        shared_files = [
            "myblog/apps/discovery/contracts.py",
            "myblog/apps/discovery/query.py",
            "myblog/apps/discovery/listing/contracts.py",
            "myblog/apps/discovery/listing/params.py",
            "myblog/apps/discovery/listing/service.py",
            "myblog/apps/discovery/listing/mixins.py",
            "myblog/apps/content_lifecycle/models.py",
            "myblog/apps/content_lifecycle/permissions.py",
            "myblog/apps/content_lifecycle/views.py",
            "myblog/apps/content_lifecycle/wagtail_hooks.py",
            "myblog/apps/content_blocks/rendering/detail.py",
            "myblog/apps/markdown_import/permissions.py",
            "myblog/apps/content_ai/services.py",
        ]
        for rel in shared_files:
            tree = ast.parse((repo_root / rel).read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(
                        mod.startswith(("blog.", "guides.", "portfolio.")) or mod in {"blog", "guides", "portfolio"},
                        f"{rel} 违规直接导入业务模块 {mod}",
                    )
                    for alias in node.names:
                        self.assertNotIn(alias.name, forbidden_names, f"{rel} 违规导入 {alias.name}")
                elif isinstance(node, ast.Name):
                    self.assertNotIn(node.id, forbidden_names, f"{rel} 违规硬编码引用 {node.id}")
