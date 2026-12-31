"""公共列表标题与简介的安全展示格式化测试。"""

from django.test import SimpleTestCase

from discovery.rendering.listing_text import render_listing_summary, render_listing_title


class ListingTextRenderingTests(SimpleTestCase):
    def test_title_renders_inline_code_and_emphasis_without_block_markup(self):
        html = str(render_listing_title("七、并发控制（`Depends`）与 **重点**"))
        self.assertIn("<code>Depends</code>", html)
        self.assertIn("<strong>重点</strong>", html)
        self.assertNotIn("<h", html)
        self.assertNotIn("<a ", html)

    def test_summary_renders_lightweight_markdown_and_rejects_html(self):
        html = str(
            render_listing_summary(
                "通过 **yield** 管理 `lifespan`。<script>alert(1)</script><img src=x>"
            )
        )
        self.assertIn("<strong>yield</strong>", html)
        self.assertIn("<code>lifespan</code>", html)
        self.assertNotIn("<script", html)
        self.assertNotIn("<img", html)

    def test_summary_has_a_plain_text_length_bound(self):
        html = str(render_listing_summary("`" + ("x" * 400) + "`", limit=40))
        self.assertLessEqual(len("".join(html.split())), 80)

    def test_multi_paragraph_summary_does_not_leave_unbalanced_paragraph_tags(self):
        html = str(render_listing_summary("第一段\n\n第二段"))
        self.assertNotIn("<p>", html)
        self.assertNotIn("</p>", html)
        self.assertIn("<br>", html)
