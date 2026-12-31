"""
全站共享详情壳层 (detail_shell.html)、单次服务端 TOC 提取器与公共 UI 组件回归测试。
"""

from datetime import date
from pathlib import Path
import re
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.http import Http404
from django.test import RequestFactory, TestCase
from django.template.loader import render_to_string
from wagtail.models import Site
from wagtail.rich_text import RichText

from analytics.curation import nominate_recommendation
from blog.models import BlogIndexPage, BlogPage
from content_blocks.rendering.detail import build_detail_presentation
from content_lifecycle.recycle import RecycleService
from guides.models import GuideIndexPage, GuidePage, GuideTopic
from home.models import HomePage
from portfolio.models import PortfolioIndexPage, ProjectPage
from taxonomy.models import TagIndexPage

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class DetailShellAndTocTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.home = HomePage.objects.first()
        if not self.home:
            from wagtail.models import Page
            root = Page.get_first_root_node() or Page.add_root(title="Root")
            self.home = HomePage(title="Home", slug=f"home-{uuid4().hex[:6]}")
            root.add_child(instance=self.home)
            self.home.save_revision().publish()

        self.site = Site.objects.filter(is_default_site=True).first()
        if not self.site:
            self.site = Site.objects.create(
                hostname="localhost",
                port=80,
                root_page=self.home,
                is_default_site=True,
            )

        self.created_pages = []
        self.created_topics = []

    def tearDown(self):
        for p in reversed(self.created_pages):
            try:
                p.delete(allow_physical_purge=True)
            except Exception:
                pass
        for t in self.created_topics:
            try:
                t.delete()
            except Exception:
                pass

    def test_shortcuts_shared_markup_assets_and_detail_controls(self):
        """首页与详情页共享快捷键入口，详情控件及资源保持可访问和样式约束。"""
        blog = BlogPage(
            title="快捷键详情测试",
            slug=f"shortcuts-{uuid4().hex[:6]}",
            body=[("markdown", "## 测试章节\n正文")],
        )
        self.home.add_child(instance=blog)
        blog.tags.add("ShortcutsTag")
        blog.save_revision().publish()
        self.created_pages.append(blog)

        for page, path in ((self.home, "/"), (blog, blog.url_path)):
            with self.subTest(page=page.title):
                response = page.serve(self.factory.get(path))
                response.render()
                html = response.content.decode("utf-8")
                self.assertRegex(html, r'<button\b[^>]*class="[^"]*footer-shortcuts-btn[^>]*data-shortcuts-open')
                for hook in ('id="site-shortcuts-dialog"', 'data-shortcuts-single-toggle',
                             'data-shortcuts-toast', 'data-shortcuts-discover-hint'):
                    self.assertIn(hook, html)
                self.assertIn('js/shortcuts.js', html)
                self.assertIn('js/ui-components.js', html)
                self.assertLess(html.index('js/shortcuts.js'), html.index('js/ui-components.js'))
                if page == blog:
                    for hook, key in (("data-toc-collapse", "["), ("data-right-collapse", "]")):
                        button = re.search(r'<button\b[^>]*' + hook + r'[^>]*>', html, re.I | re.S)
                        self.assertIsNotNone(button, hook)
                        self.assertIn(f'aria-keyshortcuts="{key}"', button.group())
                        self.assertRegex(button.group(), r'title="[^"]*' + re.escape(key) + r'[^"]*"')

        # 上下篇按数据条件显示，单独渲染两侧均存在的真实模板。
        adjacent = {"url": "/example/", "title": "相邻文章", "type_label": "文章", "authored_on": date(2026, 12, 4)}
        navigation = render_to_string("detail/_detail_prev_next.html", {
            "detail": {"has_prev_next": True, "prev_page": adjacent, "next_page": adjacent},
        })
        for key, hint in (("Shift+ArrowLeft", "Shift+←"), ("Shift+ArrowRight", "Shift+→")):
            with self.subTest(key=key):
                link = re.search(r'<a\b[^>]*aria-keyshortcuts="' + re.escape(key) + r'"[^>]*>', navigation, re.I | re.S)
                self.assertIsNotNone(link)
                self.assertRegex(link.group(), r'title="[^"]*' + re.escape(hint) + r'[^"]*"')

        for path in ("myblog/templates/detail/detail_shell.html", "myblog/templates/detail/_detail_right_sidebar.html",
                     "myblog/templates/detail/_detail_prev_next.html"):
            with self.subTest(template=path):
                text = (PROJECT_ROOT / path).read_text(encoding="utf-8")
                self.assertNotRegex(text, r'(?i)\bstyle\s*=|<style\b')

        for path in ("myblog/static/css/myblog.css",
                     "myblog/apps/content_blocks/static/content_blocks/css/structured-blocks.css"):
            with self.subTest(stylesheet=path):
                css = (PROJECT_ROOT / path).read_text(encoding="utf-8")
                self.assertNotRegex(css, r'(?i)transition\s*:\s*all\b')
                self.assertNotRegex(css, r'#[0-9a-fA-F]{3,8}\b')

        for path in ("myblog/static/js/shortcuts.js", "myblog/static/js/detail-toc.js",
                     "myblog/apps/content_blocks/static/content_blocks/js/blockquote-collapse.js"):
            with self.subTest(script=path):
                self.assertIn("__myblogShortcuts", (PROJECT_ROOT / path).read_text(encoding="utf-8"))
        shortcuts = (PROJECT_ROOT / "myblog/static/js/shortcuts.js").read_text(encoding="utf-8")
        for guard in ("isComposing", "fullscreenElement", "myblog_single_key_shortcuts", "myblog_shortcuts_hint_seen"):
            with self.subTest(guard=guard):
                self.assertIn(guard, shortcuts)

    def test_template_hygiene_no_inline_style_blocks(self):
        """详情页与首页模板不得保留模板级 <style> 块，统一使用共享设计令牌 CSS"""
        targets = [
            PROJECT_ROOT / "myblog/apps/blog/templates/blog/blog_page.html",
            PROJECT_ROOT / "myblog/apps/guides/templates/guides/guide_page.html",
            PROJECT_ROOT / "myblog/apps/portfolio/templates/portfolio/project_page.html",
            PROJECT_ROOT / "myblog/apps/home/templates/home/home_page.html",
            PROJECT_ROOT / "myblog/templates/detail/detail_shell.html",
        ]
        for path in targets:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("<style", text.lower(), f"{path} 不应包含内联 <style> 块")

    def test_single_pass_toc_ignores_code_and_callout_headings_and_resolves_tags(self):
        """测试单遍 TOC 提取跳过代码块/提示卡无关标题，并按 TagIndexPage 反解标签路由"""
        tag_index = TagIndexPage.objects.live().filter(is_recycled=False).first()
        if not tag_index:
            tag_index = TagIndexPage(title="全站标签", slug=f"tags-{uuid4().hex[:6]}")
            self.home.add_child(instance=tag_index)
            tag_index.save_revision().publish()
            self.created_pages.append(tag_index)

        blog = BlogPage(
            title="详情页共享壳层测试文章",
            slug=f"detail-toc-{uuid4().hex[:6]}",
            authored_on=date(2026, 11, 22),
            body=[
                ("markdown", "## 第一章 总体架构\n正文内容。\n\n```python\n# <h2>代码块内伪标题</h2>\nprint(1)\n```\n\n### 1.1 子章节"),
                ("rich_text", RichText("<h2>第二章 富文本章节</h2><p>段落</p>")),
                ("tip", {"tip_type": "warning", "title": "提示卡标题不应进目录", "content": RichText("<p>提示内容</p>")}),
                ("mermaid", {"title": "架构图", "diagram_code": "graph TD;\nA-->B;", "theme": "default"}),
            ],
        )
        self.home.add_child(instance=blog)
        blog.tags.add("Wagtail")
        blog.save_revision().publish()
        self.created_pages.append(blog)

        req = self.factory.get(blog.url_path)
        resp = blog.serve(req)
        resp.render()
        html_text = resp.content.decode("utf-8")

        # 1. TOC 存在且渲染桌面侧栏与移动抽屉
        self.assertIn("has-toc", html_text)
        self.assertIn("detail-toc-aside", html_text)
        self.assertIn("detail-toc-dialog", html_text)
        self.assertIn("第一章 总体架构", html_text)
        self.assertIn("1.1 子章节", html_text)
        self.assertIn("第二章 富文本章节", html_text)
        self.assertNotIn("代码块内伪标题", html_text.split("detail-toc-scroll")[1].split("</aside>")[0])
        self.assertNotIn("提示卡标题不应进目录", html_text.split("detail-toc-scroll")[1].split("</aside>")[0])

        # 2. 每个积木均有受控根容器 data-cb-block
        self.assertIn('data-cb-block="markdown"', html_text)
        self.assertIn('data-cb-block="rich_text"', html_text)
        self.assertIn('data-cb-block="mermaid"', html_text)

        # 3. 评论区仅挂载一次
        self.assertEqual(html_text.count('id="comments-section"'), 1)

        # 4. 标签链接通过 TagIndexPage 反解，而不是跳去 /search/?tag=
        expected_tag_url = f"{tag_index.url.rstrip('/')}/{tag_index.reverse_subpage('detail', args=['wagtail']).lstrip('/')}"
        self.assertIn(expected_tag_url, html_text)
        self.assertNotIn('/search/?tag=', html_text)

    def test_no_toc_page_omits_sidebar_and_tag_fallback_without_tag_index(self):
        """无标题正文不渲染空侧栏；全站无可用 TagIndexPage 时标签安全降级为纯文本徽章"""
        # 暂时确保当前站点没有活跃 TagIndexPage
        existing_tags_pages = list(TagIndexPage.objects.live().filter(is_recycled=False))
        for tp in existing_tags_pages:
            tp.unpublish()

        try:
            blog = BlogPage(
                title="纯段落无标题文章",
                slug=f"no-toc-{uuid4().hex[:6]}",
                body=[("rich_text", RichText("<p>只有正文，没有任何标题。</p>"))],
            )
            self.home.add_child(instance=blog)
            blog.tags.add("PlainTag")
            blog.save_revision().publish()
            self.created_pages.append(blog)

            req = self.factory.get(blog.url_path)
            resp = blog.serve(req)
            resp.render()
            html_text = resp.content.decode("utf-8")

            self.assertIn("no-toc", html_text)
            self.assertNotIn("detail-toc-aside", html_text)
            self.assertNotIn("data-toc-open", html_text)
            self.assertNotIn("detail-toc-dialog", html_text)
            self.assertIn('<span class="tag-pill">#PlainTag</span>', html_text)
        finally:
            for tp in existing_tags_pages:
                tp.save_revision().publish()

    def test_reading_context_exposes_only_the_live_revision_on_a_public_request(self):
        blog = self.home.add_child(instance=BlogPage(title="Reading context", slug="reading-context", live=False))
        self.created_pages.append(blog)
        request = self.factory.get("/", HTTP_HOST=f"{self.site.hostname}:{self.site.port}")
        disabled = {"enabled": False, "site_id": None, "page_id": None, "revision_id": None}
        self.assertEqual(build_detail_presentation(blog, request)["reading"], disabled)

        live_revision = blog.save_revision()
        live_revision.publish()
        blog.refresh_from_db()
        blog.title = "Unpublished edit"
        draft_revision = blog.save_revision()
        blog.refresh_from_db()
        self.assertNotEqual(blog.latest_revision_id, blog.live_revision_id)
        reading_ctx = build_detail_presentation(blog, request)["reading"]
        self.assertEqual({
            "enabled": reading_ctx["enabled"],
            "site_id": reading_ctx["site_id"],
            "page_id": reading_ctx["page_id"],
            "revision_id": reading_ctx["revision_id"],
        }, {
            "enabled": True,
            "site_id": self.site.pk,
            "page_id": blog.pk,
            "revision_id": live_revision.pk,
        })
        self.assertFalse(reading_ctx["is_authenticated"])
        self.assertFalse(reading_ctx["is_bookmarked"])
        self.assertEqual(reading_ctx["reading_center_url"], "/reading/")

        for flag in ("is_preview", "in_preview_panel"):
            with self.subTest(flag=flag):
                preview = self.factory.get("/", HTTP_HOST=f"{self.site.hostname}:{self.site.port}")
                setattr(preview, flag, True)
                self.assertEqual(build_detail_presentation(draft_revision.as_object(), preview)["reading"], disabled)
        self.assertEqual(build_detail_presentation(blog, None)["reading"], disabled)
        wrong_host = self.factory.get("/", HTTP_HOST="unconfigured.example.test")
        self.assertEqual(build_detail_presentation(blog, wrong_host)["reading"], disabled)

    def test_left_sidebar_combinations_and_series_position_are_independent_of_read_progress(self):
        def publish(parent, model, slug):
            parent.refresh_from_db()
            page = parent.add_child(instance=model(title=slug, slug=slug))
            page.save_revision().publish()
            page.refresh_from_db()
            self.created_pages.append(page)
            return page

        series_column = publish(self.home, BlogIndexPage, "ux05-series")
        first = publish(series_column, BlogPage, "ux05-first")
        last = publish(series_column, BlogPage, "ux05-last")
        outline_column = publish(self.home, BlogIndexPage, "ux05-outline-column")
        outline = publish(outline_column, BlogPage, "ux05-outline")
        plain_column = publish(self.home, BlogIndexPage, "ux05-plain-column")
        plain = publish(plain_column, BlogPage, "ux05-plain")

        for page, has_toc, has_series, position in (
            (first, True, True, 1),
            (outline, True, False, None),
            (last, False, True, 2),
            (plain, False, False, None),
        ):
            with self.subTest(page=page.slug):
                # 正文在内存构造；发布投影与系列仍来自真实的 Wagtail 树。
                page.body = [("markdown", "## 示例小节\n示例正文" if has_toc else "示例正文")]
                response = page.serve(self.factory.get(page.url_path, HTTP_HOST=self.site.hostname))
                response.render()
                detail = response.context_data["detail"]
                self.assertEqual(detail["has_toc"], has_toc)
                self.assertEqual(detail["has_series"], has_series)
                self.assertEqual(detail["has_left_sidebar"], has_toc or has_series)

                for hook, visible in {
                    'id="detail-toc-aside"': has_toc or has_series,
                    'id="detail-toc-dialog"': has_toc or has_series,
                    'data-toc-open': has_toc or has_series,
                    'data-left-panel="toc"': has_toc,
                    'data-left-panel="series"': has_series,
                    'aria-label="本文大纲"': has_toc,
                    'data-left-tablist="desktop"': has_toc and has_series,
                    'data-left-tablist="drawer"': has_toc and has_series,
                    'id="detail-series-completion"': has_series,
                    "data-series-progressbar": has_series,
                }.items():
                    (self.assertContains if visible else self.assertNotContains)(response, hook)

                if has_series:
                    self.assertContains(response, f"第 {position} 篇，共 2 篇")
                    # 到了末篇也不表示前文都已读；服务端不按章节位置推断本地进度。
                    self.assertContains(response, "本系列已读 0/2 篇")
                    self.assertNotContains(response, "本系列已读 2/2 篇")
                    self.assertContains(response, "标记本篇已读")
                    self.assertNotContains(response, "已学")
                elif not has_toc:
                    # 非空正文现在会展示右栏「本文统计」卡片，但仍不得误渲染同栏阅读。
                    self.assertTrue(detail["has_right_sidebar"])
                    self.assertTrue(detail["body_stats"]["ready"])
                    self.assertGreater(detail["body_stats"]["total_units"], 0)
                    self.assertContains(response, "data-word-count-card")
                    self.assertNotContains(response, "detail-side-column-reading")

    def test_guide_step_compat_and_preview_target_self(self):
        """GuidePage 兼容 #step-<编号> 锚点（含重复编号去重），预览态目录链接显式 target="_self" """
        topic = GuideTopic.objects.create(name=f"Topic-{uuid4().hex[:6]}", slug=f"t-{uuid4().hex[:6]}")
        self.created_topics.append(topic)
        guide = GuidePage(
            title="指南共享壳层测试",
            slug=f"guide-shell-{uuid4().hex[:6]}",
            topic=topic,
            body=[
                ("step", {"step_number": "1", "title": "安装环境", "content": RichText("<p>第一步</p>")}),
                ("step", {"step_number": "1", "title": "重复编号步骤", "content": RichText("<p>第二步</p>")}),
                ("markdown", "## 进阶说明\n内容"),
            ],
        )
        self.home.add_child(instance=guide)
        guide.save_revision().publish()
        self.created_pages.append(guide)

        req = self.factory.get(guide.url_path)
        req.in_preview_panel = True
        detail = build_detail_presentation(guide, req)
        toc_ids = [item["id"] for item in detail["toc_items"]]
        self.assertIn("step-1", toc_ids)
        self.assertIn("step-1-2", toc_ids)
        self.assertEqual(len(toc_ids), 3)
        self.assertIn('id="step-1"', str(detail["rendered_body_html"]))
        self.assertIn('id="step-1-2"', str(detail["rendered_body_html"]))

        resp = guide.serve(req)
        resp.render()
        html_text = resp.content.decode("utf-8")
        self.assertIn('href="#step-1"', html_text)
        self.assertIn('target="_self"', html_text)
        self.assertIn('href="#page-top"', html_text)
        self.assertIn('href="#article-start"', html_text)

    def test_four_level_tree_toc_hierarchy_and_skip_level(self):
        """测试二/三/四级（及兼容 h1 四级）树形目录构建、跳级挂载、快捷定位锚点与无JS兜底"""
        blog = BlogPage(
            title="四级树形目录测试",
            slug=f"tree-toc-{uuid4().hex[:6]}",
            authored_on=date(2026, 11, 22),
            body=[
                (
                    "markdown",
                    "## 一级章节\n"
                    "### 二级小节\n"
                    "#### 三级子节\n"
                    "## 跳级章节\n"
                    "#### 直接跳到四级标题\n",
                ),
            ],
        )
        self.home.add_child(instance=blog)
        blog.save_revision().publish()
        self.created_pages.append(blog)

        req = self.factory.get(blog.url_path)
        detail = build_detail_presentation(blog, req)
        tree = detail["toc_tree"]
        self.assertEqual(len(tree), 2)
        self.assertEqual(tree[0]["text"], "一级章节")
        self.assertEqual(tree[0]["depth"], 0)
        self.assertEqual(tree[0]["children"][0]["text"], "二级小节")
        self.assertEqual(tree[0]["children"][0]["depth"], 1)
        self.assertEqual(tree[0]["children"][0]["children"][0]["text"], "三级子节")
        self.assertEqual(tree[0]["children"][0]["children"][0]["depth"], 2)
        # 跳级不补空层：h4 直接挂到 h2 下
        self.assertEqual(tree[1]["text"], "跳级章节")
        self.assertEqual(tree[1]["children"][0]["text"], "直接跳到四级标题")

        resp = blog.serve(req)
        resp.render()
        html_text = resp.content.decode("utf-8")
        self.assertIn('data-toc-branch-toggle', html_text)
        self.assertIn('data-toc-sublist', html_text)
        self.assertIn('id="page-top"', html_text)
        self.assertIn('id="article-start"', html_text)
        self.assertIn('detail-toc-nojs-details', html_text)

    def test_detail_body_section_asset_selectors_and_portfolio_blocks_no_dl(self):
        """回归防线：公共代码高亮/图片灯箱脚本与样式必须包含 .detail-body-section；ProjectPage 积木不输出 <dl>"""
        hl_js = (PROJECT_ROOT / "myblog/apps/content_blocks/static/content_blocks/js/code-highlighting.js").read_text(encoding="utf-8")
        img_js = (PROJECT_ROOT / "myblog/apps/content_blocks/static/content_blocks/js/content-images.js").read_text(encoding="utf-8")
        img_css = (PROJECT_ROOT / "myblog/apps/content_blocks/static/content_blocks/css/content-images.css").read_text(encoding="utf-8")
        self.assertIn(".detail-body-section pre > code", hl_js)
        self.assertIn(".detail-body-section img", img_js)
        self.assertIn(".detail-body-section::after", img_css)

        proj_idx = PortfolioIndexPage(title="作品集回归", slug=f"port-reg-{uuid4().hex[:6]}")
        self.home.add_child(instance=proj_idx)
        proj_idx.save_revision().publish()
        self.created_pages.append(proj_idx)

        related = BlogPage(title="配套解析博文", slug=f"rel-blog-{uuid4().hex[:6]}")
        self.home.add_child(instance=related)
        related.save_revision().publish()
        self.created_pages.append(related)

        project = ProjectPage(
            title="作品积木渲染检查",
            slug=f"proj-clean-{uuid4().hex[:6]}",
            body=[
                ("tech_stack", [{"category": "backend", "name": "Django", "version": "6.1", "description": "Web 框架"}]),
                ("repository", {"platform": "github", "repo_url": "https://github.com/example/demo", "license_type": "MIT", "star_count": 42}),
                ("featured_posts", {"heading": "关联博文", "description": "推荐阅读", "posts": [related]}),
                ("markdown", "## 架构细节\n正文内容"),
            ],
        )
        proj_idx.add_child(instance=project)
        project.save_revision().publish()
        self.created_pages.append(project)

        req = self.factory.get(project.url_path, HTTP_HOST="localhost")
        resp = project.serve(req)
        resp.render()
        html_text = resp.content.decode("utf-8")
        self.assertNotIn("<dl", html_text.lower())
        self.assertIn("portfolio-tech-item", html_text)
        self.assertIn("portfolio-repo-card", html_text)
        self.assertIn("featured-posts-widget", html_text)
        self.assertIn("配套解析博文", html_text)
        # 关联卡片内小标题不混入主 TOC 目录
        toc_fragment = html_text.split("detail-toc-tree")[1].split("</aside>")[0]
        self.assertIn("架构细节", toc_fragment)
        self.assertNotIn("关联博文", toc_fragment)
        self.assertNotIn("开源仓库与构建信息", toc_fragment)

    def test_project_page_detail_shell_and_recycled_isolation(self):
        """ProjectPage 接入共享壳层且保持回收站 404 隔离"""
        proj_idx = PortfolioIndexPage(title="作品集", slug=f"port-{uuid4().hex[:6]}")
        self.home.add_child(instance=proj_idx)
        proj_idx.save_revision().publish()
        self.created_pages.append(proj_idx)

        project = ProjectPage(
            title="项目详情共享壳层",
            slug=f"proj-shell-{uuid4().hex[:6]}",
            primary_language="Python",
            body=[("markdown", "## 项目背景\n高性能架构")],
        )
        proj_idx.add_child(instance=project)
        project.save_revision().publish()
        self.created_pages.append(project)

        req = self.factory.get(project.url_path)
        resp = project.serve(req)
        resp.render()
        html_text = resp.content.decode("utf-8")
        self.assertIn("detail-toc-aside", html_text)
        self.assertIn("项目背景", html_text)
        self.assertIn('data-theme-toggle', html_text)

        # 回收后仍严格 404
        RecycleService.recycle_page_or_subtree(project, system_authorized=True)
        project.refresh_from_db()
        with self.assertRaises(Http404):
            project.serve(req)

    def test_homepage_carousel_and_listing_ui_hooks(self):
        """首页仅在精选超过三条时挂载 Splide，列表筛选保留原有 UI 钩子。"""
        blog_idx = BlogIndexPage(title="技术专栏", slug=f"col-{uuid4().hex[:6]}")
        self.home.add_child(instance=blog_idx)
        blog_idx.save_revision().publish()
        self.created_pages.append(blog_idx)

        post = BlogPage(title="轮播展示文章", slug=f"car-{uuid4().hex[:6]}")
        blog_idx.add_child(instance=post)
        post.save_revision().publish()
        post.refresh_from_db()
        self.created_pages.append(post)

        # 未审批前，首页不得用普通最新文章冒充精选轮播
        home_req = self.factory.get("/")
        home_resp = self.home.serve(home_req)
        home_resp.render()
        home_html = home_resp.content.decode("utf-8")
        self.assertNotIn("精选内容导览", home_html)
        self.assertNotIn("data-ui-carousel", home_html)
        self.assertNotIn("splide__slide", home_html)

        # 单条已批准精选展示静态卡片，不挂载轮播。
        User = get_user_model()
        editor = User.objects.create_superuser(
            username=f"ed-{uuid4().hex[:6]}",
            email="ed@example.com",
            password="pw",
        )
        nominate_recommendation(self.site, post, "home_carousel", editor, auto_approve=True)
        home_resp2 = self.home.serve(home_req)
        home_resp2.render()
        home_html2 = home_resp2.content.decode("utf-8")
        self.assertNotIn("data-ui-carousel", home_html2)
        self.assertNotIn("splide__slide", home_html2)
        self.assertRegex(
            home_html2,
            r'(?s)<section\b[^>]*\bhome-featured-section\b[^>]*>'
            r'(?:(?!</section>).)*home-featured-grid--single(?:(?!</section>).)*轮播展示文章',
        )

        for i in range(3):
            next_post = BlogPage(title=f"轮播展示文章 {i + 2}", slug=f"car-{uuid4().hex[:6]}")
            blog_idx.add_child(instance=next_post)
            next_post.save_revision().publish()
            self.created_pages.append(next_post)
            next_post.refresh_from_db()
            nominate_recommendation(self.site, next_post, "home_carousel", editor, auto_approve=True)

        home_resp3 = self.home.serve(self.factory.get("/"))
        home_resp3.render()
        home_html3 = home_resp3.content.decode("utf-8")
        self.assertIn("data-ui-carousel", home_html3)
        self.assertEqual(len(re.findall(r'class="[^"]*\bsplide__slide\b[^"]*"', home_html3)), 4)

        idx_req = self.factory.get(blog_idx.url_path)
        idx_resp = blog_idx.serve(idx_req)
        idx_resp.render()
        idx_html = idx_resp.content.decode("utf-8")
        self.assertIn('id="listing-filter-form"', idx_html)
        self.assertIn('data-ui-select', idx_html)
        self.assertIn('data-ui-date="single"', idx_html)

    def test_detail_right_sidebar_collapsible_and_fullscreen_reading_hygiene(self):
        """全站详情页支持右侧信息栏收起、无目录页移动栏入口、双 SVG 切换与零内联样式/裸色值守卫"""
        blog_with_toc = BlogPage(
            title="右栏可收起测试文章",
            slug=f"right-col-toc-{uuid4().hex[:6]}",
            authored_on=date(2026, 11, 27),
            body=[("markdown", "## 第一节\n正文内容")],
        )
        self.home.add_child(instance=blog_with_toc)
        blog_with_toc.tags.add("ArchTag")
        blog_with_toc.save_revision().publish()
        self.created_pages.append(blog_with_toc)

        resp_toc = blog_with_toc.serve(self.factory.get(blog_with_toc.url_path))
        resp_toc.render()
        html_toc = resp_toc.content.decode("utf-8")
        self.assertIn("has-toc no-series has-right", html_toc)
        self.assertIn("detail-main-stage", html_toc)
        self.assertIn('data-toc-collapse', html_toc)
        self.assertIn('data-right-collapse', html_toc)
        self.assertIn('aria-controls="detail-right-body"', html_toc)
        self.assertIn('id="detail-right-aside"', html_toc)
        self.assertIn('id="detail-right-body"', html_toc)
        self.assertIn('data-right-sentinel', html_toc)
        self.assertIn('data-detail-edge-dock', html_toc)
        self.assertIn('data-dock-right-toggle', html_toc)
        self.assertIn('data-dock-back-top', html_toc)
        self.assertIn('id="detail-info-popover"', html_toc)
        self.assertIn('popover="auto"', html_toc)
        self.assertIn('data-right-popover-restore', html_toc)
        self.assertIn('data-right-popover-top', html_toc)
        self.assertIn('data-detail-live-region', html_toc)
        self.assertIn('data-right-mobile-jump', html_toc)
        self.assertIn('myblog_detail_right_collapsed', html_toc)
        self.assertNotIn("◧", html_toc)

        # 无目录但有右侧栏的页面仍保留移动快捷栏中的「信息」跳转入口与贴边胶囊/原地信息抽屉
        blog_no_toc = BlogPage(
            title="无目录右栏测试文章",
            slug=f"right-col-notoc-{uuid4().hex[:6]}",
            authored_on=date(2026, 11, 27),
            body=[("markdown", "没有标题的纯段落内容")],
        )
        # 两篇测试文章不能成为同父的连读系列，否则此用例不再是纯右栏场景。
        isolated_column = BlogIndexPage(title="仅右栏测试栏目", slug=f"right-only-{uuid4().hex[:6]}")
        self.home.add_child(instance=isolated_column)
        isolated_column.save_revision().publish()
        self.created_pages.append(isolated_column)
        isolated_column.add_child(instance=blog_no_toc)
        blog_no_toc.tags.add("RightOnlyTag")
        blog_no_toc.save_revision().publish()
        self.created_pages.append(blog_no_toc)

        resp_notoc = blog_no_toc.serve(self.factory.get(blog_no_toc.url_path))
        resp_notoc.render()
        html_notoc = resp_notoc.content.decode("utf-8")
        self.assertIn("no-left no-toc no-series has-right", html_notoc)
        self.assertIn("detail-main-stage", html_notoc)
        self.assertIn("detail-toc-mobile-bar", html_notoc)
        self.assertNotIn("data-toc-open", html_notoc)
        self.assertIn("data-right-mobile-jump", html_notoc)
        self.assertIn("data-detail-edge-dock", html_notoc)
        self.assertIn("data-dock-right-toggle", html_notoc)
        self.assertIn("data-dock-back-top", html_notoc)
        self.assertIn("data-right-sentinel", html_notoc)
        self.assertIn('id="detail-info-popover"', html_notoc)
        self.assertIn('popover="auto"', html_notoc)
        self.assertIn("data-right-popover-restore", html_notoc)
        self.assertIn("data-right-popover-top", html_notoc)

        # 模板零内联样式 & CSS 零 transition: all / 零裸 #hex
        for rel_tpl in (
            "myblog/templates/detail/detail_shell.html",
            "myblog/templates/detail/_detail_right_sidebar.html",
            "myblog/templates/includes/_ui_icon.html",
        ):
            tpl_txt = (PROJECT_ROOT / rel_tpl).read_text(encoding="utf-8")
            self.assertNotIn("style=", tpl_txt, rel_tpl)
            self.assertNotIn("<style", tpl_txt.lower(), rel_tpl)

        detail_css = (PROJECT_ROOT / "myblog/static/css/detail-layout.css").read_text(encoding="utf-8")
        self.assertNotIn("transition: all", detail_css)
        self.assertIsNone(
            re.search(r"#[0-9a-fA-F]{3,8}\b", detail_css),
            "detail-layout.css 不得包含裸 #hex 色值，须全部消费 tokens.css 变量",
        )
        self.assertIn("overscroll-behavior: contain", detail_css)
        self.assertIn("touch-action: manipulation", detail_css)
        self.assertIn(".detail-edge-dock", detail_css)
        self.assertIn(".detail-info-popover", detail_css)

        detail_js = (PROJECT_ROOT / "myblog/static/js/detail-toc.js").read_text(encoding="utf-8")
        self.assertIn("myblog_detail_right_collapsed", detail_js)
        self.assertIn("myblog_detail_right_dock_hint_seen", detail_js)
        self.assertIn("detail-info-popover", detail_js)
        self.assertIn("has-right", detail_js)

    def test_no_right_sidebar_page_omits_edge_dock_and_popover(self):
        """无右侧信息栏（no-right）的详情页不得渲染贴边双格胶囊或交互 A popover 面板"""
        blog_plain = BlogPage(
            title="无右侧栏纯净详情页",
            slug=f"no-right-plain-{uuid4().hex[:6]}",
            authored_on=date(2026, 12, 4),
            body=[],
        )
        self.home.add_child(instance=blog_plain)
        blog_plain.save_revision().publish()
        self.created_pages.append(blog_plain)

        resp = blog_plain.serve(self.factory.get(blog_plain.url_path))
        resp.render()
        html_text = resp.content.decode("utf-8")

        self.assertIn("no-right", html_text)
        self.assertIn("detail-main-stage", html_text)
        self.assertNotIn("data-word-count-card", html_text)
        self.assertNotIn("detail-edge-dock", html_text)
        self.assertNotIn("detail-info-popover", html_text)
        self.assertNotIn("data-right-sentinel", html_text)
