"""详情页「本文统计」服务端字数统计与右栏渲染定向测试。"""

from datetime import date
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase
from wagtail.models import Page, Site

from blog.models import BlogIndexPage, BlogPage
from content_blocks.rendering.detail import (
    WORD_COUNT_VERSION,
    _SinglePassTocHTMLRewriter,
    build_detail_presentation,
    count_reading_units,
)
from home.models import HomePage


def _measure_html(raw_html: str) -> int:
    rewriter = _SinglePassTocHTMLRewriter(safe_block_id="blk-1", used_ids=set())
    rewriter.feed(raw_html)
    rewriter.close()
    rewriter.render()
    return rewriter.word_count


class DetailWordCountUnitTests(TestCase):
    def test_count_reading_units_mixed_text_and_punctuation(self):
        self.assertEqual(count_reading_units(""), 0)
        self.assertEqual(count_reading_units("   ，。！？—…  "), 0)
        # 你 好(2) + build_detail_presentation(1) + 世 界(2) + PostgreSQL(1) + 18(1) = 7
        self.assertEqual(
            count_reading_units("你好，build_detail_presentation 世界！PostgreSQL 18。"),
            7,
        )

    def test_rewriter_counts_inline_code_details_and_skips_non_prose(self):
        raw_html = (
            '<h2>标题一</h2>'
            '<p>你好 <code>my_func</code> 世界。</p>'
            '<pre><code>print("should_not_count_123")</code></pre>'
            '<div class="cb-mermaid-header">流程图</div>'
            '<div class="cb-mermaid-source-wrapper">graph TD; A-->B</div>'
            '<div class="cb-table-toolbar"><button class="cb-table-copy-btn">复制 JSON</button></div>'
            '<span aria-hidden="true">隐藏修饰词</span>'
            '<details><summary>答案</summary><p>解析内容</p></details>'
            '<span class="cb-math cb-math-inline"><span class="katex-mathml">\\frac{a}{b}</span></span>'
            '<p>foo</p><p>bar</p>'
        )
        # 标题一(3) + 你好(2) + my_func(1) + 世界(2) + 答案(2) + 解析内容(4) + 公式(1) + foo(1) + bar(1) = 17
        self.assertEqual(_measure_html(raw_html), 17)

    def test_rewriter_keeps_toc_extraction_unchanged(self):
        raw_html = (
            '<h2>主标题</h2>'
            '<div class="tutorial-tip-card"><h3>提示内标题</h3><p>提示正文</p></div>'
        )
        rewriter = _SinglePassTocHTMLRewriter(safe_block_id="blk-2", used_ids=set())
        rewriter.feed(raw_html)
        rewriter.close()
        rewriter.render()
        self.assertEqual([item["text"] for item in rewriter.toc_items], ["主标题"])
        # TOC 跳过提示卡片标题，但正文阅读字数正常计入：主标题(3)+提示内标题(5)+提示正文(4)=12
        self.assertEqual(rewriter.word_count, 12)

    def test_rewriter_handles_entities_and_br_boundary(self):
        raw_html = "<p>alpha<br/>beta&amp;gamma&#x4E2D;</p>"
        # alpha(1) + beta(1) + gamma(1) + 中(1) = 4
        self.assertEqual(_measure_html(raw_html), 4)


class DetailWordCountIntegrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # 复用现有默认站点，避免新增第二站点导致其他测试的 Wagtail site_root_paths 缓存漂移。
        cls.site = Site.objects.filter(is_default_site=True).select_related("root_page").first()
        if cls.site is None:
            root = Page.get_first_root_node()
            cls.home = HomePage(title="WC Home", slug=f"wc-home-{uuid4().hex[:6]}")
            root.add_child(instance=cls.home)
            cls.home.save_revision().publish()
            cls.site = Site.objects.create(
                hostname=f"wc-{uuid4().hex[:6]}.test.local",
                port=80,
                root_page=cls.home,
                is_default_site=True,
            )
        else:
            cls.home = cls.site.root_page.specific
        cls.column = BlogIndexPage(title="WC Col", slug=f"wc-col-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.column)
        cls.column.save_revision().publish()
        cls.factory = RequestFactory()

    def test_body_stats_cached_and_renders_right_sidebar_card(self):
        cache.clear()
        page = BlogPage(
            title="字数统计测试",
            slug=f"wc-page-{uuid4().hex[:6]}",
            authored_on=date(2026, 12, 1),
        )
        self.column.add_child(instance=page)
        page.save_revision().publish()
        page.refresh_from_db()
        page.body = [("markdown", "你好世界 PostgreSQL 18。\n\n```python\nx = 123456\n```")]

        req = self.factory.get(page.url_path, HTTP_HOST=self.site.hostname)
        first = build_detail_presentation(page, req)
        self.assertEqual(
            first["body_stats"],
            {
                "ready": True,
                "total_units": 6,
                "total_display": "6",
                "version": WORD_COUNT_VERSION,
            },
        )
        self.assertTrue(first["has_right_sidebar"])

        # 第二次读取应直接命中缓存并返回同样 body_stats，不重复渲染积木
        with patch(
            "content_blocks.blocks.markdown.CustomMarkdownBlock.render",
            side_effect=AssertionError("应命中正文缓存而非重算"),
        ):
            second = build_detail_presentation(page, req)
        self.assertEqual(second["body_stats"], first["body_stats"])

        sidebar_html = render_to_string("detail/_detail_right_sidebar.html", {"detail": second})
        self.assertIn("data-word-count-card", sidebar_html)
        self.assertIn('data-total-units="6"', sidebar_html)
        self.assertIn("本文统计", sidebar_html)
        self.assertIn("划选正文可查看选中字数", sidebar_html)

    def test_render_failure_sets_ready_false_and_hides_card(self):
        cache.clear()
        page = BlogPage(
            title="失败降级测试",
            slug=f"wc-fail-{uuid4().hex[:6]}",
            authored_on=date(2026, 12, 1),
        )
        self.column.add_child(instance=page)
        page.save_revision().publish()
        page.refresh_from_db()
        page.body = [("markdown", "有效正文")]

        req = self.factory.get(page.url_path, HTTP_HOST=self.site.hostname)
        with patch(
            "content_blocks.blocks.markdown.CustomMarkdownBlock.render",
            side_effect=RuntimeError("boom"),
        ):
            detail = build_detail_presentation(page, req)
        self.assertFalse(detail["body_stats"]["ready"])
        self.assertEqual(detail["body_stats"]["total_units"], 0)
        sidebar_html = render_to_string("detail/_detail_right_sidebar.html", {"detail": detail})
        self.assertNotIn("data-word-count-card", sidebar_html)
