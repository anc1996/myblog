"""UX-02 引用折叠的服务端渲染、资产和前端接线契约。"""

import re
from pathlib import Path

from django.test import SimpleTestCase
from wagtail.rich_text import RichText

from content_blocks.blocks.markdown import CustomMarkdownBlock
from content_blocks.blocks.rich_text import CustomRichTextBlock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BLOCK_FILES = PROJECT_ROOT / "myblog/apps/content_blocks"
BLOCK_STATIC = BLOCK_FILES / "static/content_blocks"
BLOCK_INCLUDES = BLOCK_FILES / "templates/content_blocks/includes"
COLLAPSED_VIEWPORT = ".cb-bq-collapsible.is-collapsed .cb-bq-viewport"
COLLAPSE_SCRIPT = BLOCK_STATIC / "js/blockquote-collapse.js"


class BlockquoteCollapseTests(SimpleTestCase):
    def test_block_assets_register_blockquote_collapse_script_and_css(self):
        css_tpl = (BLOCK_INCLUDES / "_block_assets_css.html").read_text(encoding="utf-8")
        js_tpl = (BLOCK_INCLUDES / "_block_assets_js.html").read_text(encoding="utf-8")

        self.assertIn("content_blocks/css/structured-blocks.css", css_tpl)
        for script in ("blockquote-collapse", "content-images"):
            with self.subTest(script=script):
                self.assertRegex(js_tpl, rf"<script\b[^>]*content_blocks/js/{script}\.js[^>]*\bdefer\b")

    def test_structured_blocks_css_uses_tokens_and_hides_collapsed_content(self):
        css = self._structured_blocks_css()
        self.assertNotRegex(css, r"#[0-9a-fA-F]{3,8}\b")
        self.assertNotRegex(css, r"(?i)\btransition(?:-property)?\s*:[^;{}]*\ball\b")
        for selector in (".cb-bq-collapsible", ".cb-bq-header", ".cb-bq-toggle-pill", ".cb-bq-batch-bar"):
            with self.subTest(selector=selector):
                self.assertRegex(self._rule_body(css, selector), r"var\(--color-[\w-]+\)")
        self.assertRegex(self._rule_body(css, ".cb-bq-header"), r"font-size\s*:\s*var\(--text-[\w-]+\)")
        self.assertRegex(self._rule_body(css, COLLAPSED_VIEWPORT), r"\bdisplay\s*:\s*none\b")

    def test_mobile_header_uses_two_rows_at_600px(self):
        mobile = self._media_body(self._structured_blocks_css(), r"\(\s*max-width\s*:\s*600px\s*\)")
        header = self._rule_body(mobile, ".cb-bq-header")
        # 新布局可以使用纵向 flex、单列 grid，或折行且让标题独占一行。
        stacked = re.search(
            r"\b(?:flex-direction\s*:\s*column\b"
            r"|grid-template-columns\s*:\s*(?:1fr|minmax\([^()]+\))\s*(?:;|$)"
            r"""|grid-template-areas\s*:\s*"[^"]+"\s*"[^"]+")""",
            header,
        )
        if not stacked:
            self.assertRegex(header, r"\bflex-wrap\s*:\s*wrap\b")
            self.assertRegex(
                mobile,
                r"\.cb-bq-(?:title|header-right)\s*\{[^}]*\b(?:width|flex-basis|flex)\s*:[^;{}]*100%",
            )

    def test_styles_keep_focus_visible_reduce_motion_and_reveal_content_in_print(self):
        css = self._structured_blocks_css()
        self.assertRegex(
            self._rule_body(css, ".cb-bq-header:focus-visible"),
            r"\b(?:outline|box-shadow)\s*:[^;{}]*var\(--color-[\w-]+\)",
        )
        reduced_motion = self._media_body(css, r"\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)")
        self.assertRegex(self._rule_body(reduced_motion, ".cb-bq-header"), r"\btransition\s*:\s*none\b")

        print_css = self._media_body(css, r"print\b")
        self.assertRegex(self._rule_body(print_css, COLLAPSED_VIEWPORT), r"\bdisplay\s*:\s*block\b")
        self.assertRegex(self._rule_body(print_css, ".cb-bq-batch-bar"), r"\bdisplay\s*:\s*none\b")

    def test_blockquote_script_wires_classification_and_safe_summary_into_accessible_controls(self):
        # 纯函数的实际分类、标题和文案由 tests/js/ 下的 Node 测试负责。
        script = COLLAPSE_SCRIPT.read_text(encoding="utf-8")
        for needle in (
            ".detail-body-section blockquote",
            "data-cb-bq-kind",
            "is-collapsed",
            "expandForHashTarget",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, script)
        # 只找到函数定义或导出，不代表浏览器增强流程调用了它。
        for helper in ("classifyBlockquote", "buildSummaryTitle", "getActionLabels"):
            with self.subTest(helper=helper):
                self.assertRegex(script, rf"(?m)^[ \t]*(?![ \t]|function\b)[^\n]*\b{helper}\(")
        for pattern in (
            r"""createElement\(["']button["']\)""",
            r"""setAttribute\(["']aria-expanded["']\s*,\s*["']false["']\)""",
            r"""setAttribute\(["']aria-controls["']\s*,""",
        ):
            with self.subTest(pattern=pattern):
                self.assertRegex(script, pattern)

    def test_nested_quotes_are_checked_from_the_parent_not_the_quote_itself(self):
        script = COLLAPSE_SCRIPT.read_text(encoding="utf-8")
        # 支持直接沿 parentElement 查找，或把父元素存入局部变量再查找。
        self.assertRegex(
            script,
            r"""(?:\.parentElement|(\w+)\s*=\s*\w+\.parentElement\s*;[^{};]*?\b\1)"""
            r"""[^;{}]*?\.closest\(\s*["']blockquote["']\s*\)""",
        )

    def test_summary_bar_includes_a_spoiler_confirmation(self):
        script = COLLAPSE_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("cb-bq-batch-bar", script)
        self.assertRegex(script, r"\bconfirm\s*\([^;\n]*(?:提前看到答案|剧透)[^;\n]*\)")

    def test_lightbox_filters_closed_quote_images(self):
        script = (BLOCK_STATIC / "js/content-images.js").read_text(encoding="utf-8")
        # 检查打开灯箱时重新过滤，而不是在页面初始化时永久排除这些图片。
        self.assertRegex(
            script,
            r"""\.closest\(\s*["'][^"']*\.cb-bq-collapsible\.is-collapsed\b""",
        )
        self.assertRegex(
            script,
            r"\bfunction\s+openLightbox\([^)]*\)\s*\{[^{}]*\.filter\("
            r"[^{}]*\{\s*return\s+!isInsideCollapsedBlockquote\(",
        )

    def test_richtext_preserves_answer_heading_and_body_inside_the_quote(self):
        source = "<blockquote><p><strong>正确答案：C</strong></p><p>思路：一步步推导结论。</p></blockquote>"
        result = CustomRichTextBlock().render_clean(RichText(source))
        self.assertInHTML(source, result.html)

    def test_markdown_preserves_nested_quotes_and_author_controlled_details(self):
        md_src = (
            "> **思路（等价推出）：**\n"
            ">\n"
            "> 第一行条件\n"
            ">\n"
            "> > 第二行逆否命题\n\n"
            "<details><summary>点击展开手动补充</summary><p>扩展内容</p></details>"
        )
        md_res = CustomMarkdownBlock().render_clean(md_src)
        self.assertInHTML(
            "<blockquote><p><strong>思路（等价推出）：</strong></p><p>第一行条件</p>"
            "<blockquote><p>第二行逆否命题</p></blockquote></blockquote>",
            md_res.html,
        )
        self.assertInHTML(
            "<details><summary>点击展开手动补充</summary><p>扩展内容</p></details>",
            md_res.html,
        )

    @staticmethod
    def _structured_blocks_css():
        css = (BLOCK_STATIC / "css/structured-blocks.css").read_text(encoding="utf-8")
        return re.sub(r"/\*.*?\*/", "", css, flags=re.S)

    def _media_body(self, css, query):
        match = re.search(rf"@media\s+{query}\s*\{{((?:[^{{}}]|\{{[^{{}}]*\}})*)\}}", css)
        self.assertIsNotNone(match, f"Missing @media rule: {query}")
        return match.group(1)

    def _rule_body(self, css, selector):
        bodies = [
            body
            for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
            if selector in [item.strip() for item in selectors.split(",")]
        ]
        self.assertTrue(bodies, f"Missing CSS rule for {selector}")
        return "\n".join(bodies)
