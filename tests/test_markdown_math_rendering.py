import unittest

from content_blocks.rendering.markdown_engine import render_markdown_to_html
from content_blocks.rendering.math import protect_math_in_markdown, restore_math_in_html
from content_blocks.sanitizer import sanitize_html


def render_math_markdown(source):
    prepared, items = protect_math_in_markdown(source, "TEST")
    return restore_math_in_html(sanitize_html(render_markdown_to_html(prepared)), items)


class MarkdownMathRenderingTests(unittest.TestCase):
    def test_extended_tex_reaches_shared_renderer_without_enabling_guest_math(self):
        from comments.sanitizer import sanitize_comment_html
        from content_blocks.blocks.markdown import CustomMarkdownBlock
        from content_blocks.blocks.table import CustomTableBlock

        tex = r"\bbox[4px]{\boxed{E=mc^2}}"
        source = f"${tex}$"
        for html in (
            CustomMarkdownBlock().render_clean(source).html,
            CustomMarkdownBlock().render_clean(f"$$\n{tex}\n$$").html,
            CustomTableBlock().render_clean({"table_data": {"rows": [["公式"], [source]]}}).html,
            sanitize_comment_html(source, allow_rich_embeds=True),
        ):
            self.assertEqual(html.count(f'data-tex="{tex}"'), 1)
            self.assertNotIn("<svg", html)
        self.assertNotIn("data-tex=", sanitize_comment_html(source, allow_rich_embeds=False))

    def test_fenced_and_indented_code_keeps_dollars(self):
        sql_cases = (
            "~~~sql\nDELIMITER $$\nSELECT 1$$\n~~~",
            "````sql\n```\nDELIMITER $$\nSELECT 1$$\n````",
            "> ~~~sql\n> DELIMITER $$\n> SELECT 1$$\n> ~~~",
            "- ~~~sql\n  DELIMITER $$\n  SELECT 1$$\n  ~~~",
            "~~~sql\r\nDELIMITER $$\r\nSELECT 1$$",
            "    DELIMITER $$\n    SELECT 1$$",
        )
        for source, expected in (
            *((source, "DELIMITER $$\nSELECT 1$$") for source in sql_cases),
            ("    $$\n    x+1\n    $$", "$$\nx+1\n$$"),
        ):
            with self.subTest(source=source):
                rendered = render_math_markdown(source)
                self.assertIn("<pre><code", rendered)
                self.assertIn(expected, rendered)
                self.assertNotIn("data-cb-math", rendered)

    def test_multibacktick_code_keeps_dollars_and_inner_backticks(self):
        rendered = render_math_markdown("`$single$` and `` ` $x$ `\n$$y$$ `` and $z+1$")
        self.assertIn("<code>$single$</code>", rendered)
        self.assertIn("<code>` $x$ ` $$y$$</code>", rendered)
        self.assertEqual(rendered.count("data-tex="), 1)
        self.assertIn('data-tex="z+1"', rendered)

    def test_escaped_tick_does_not_prevent_following_tick_from_opening_code(self):
        rendered = render_math_markdown(r"\``$literal$` and $z+1$")
        self.assertIn("<code>$literal$</code>", rendered)
        self.assertEqual(rendered.count("data-tex="), 1)
        self.assertIn('data-tex="z+1"', rendered)

    def test_inline_code_cannot_pair_backticks_across_block_boundaries(self):
        rendered = render_math_markdown("`unclosed\n# $x+1$`")
        self.assertNotIn("<code>", rendered)
        self.assertIn('data-tex="x+1"', rendered)

    def test_code_is_a_hard_boundary_for_all_math_delimiters(self):
        cases = (
            "$x+`code`+1$",
            "$$x+`code`+1$$",
            r"\(x+`code`+1\)",
            r"\[x+`code`+1\]",
            "$$x\n\n~~~sql\nSELECT 1\n~~~\n\n+1$$",
            "$$\n\n    x+1\n\n~~~sql\nSELECT 1\n~~~\n\n$$",
            "$$x\n\n    SELECT 1\n\n+1$$",
            "$x+<code>$literal$</code>+1$",
            "$$x+CBTBLCODE_TEST_0_X+1$$",
            "$$x\n\nCBMERMAID_TEST_0_X\n\n+1$$",
        )
        for source in cases:
            with self.subTest(source=source):
                prepared, items = protect_math_in_markdown(source, "TEST")
                self.assertEqual(items, [])
                self.assertEqual(prepared, source)

    def test_empty_and_orphan_delimiters_do_not_render(self):
        cases = ("$$", "$x", "$x$$", "$$$$$", "$$$x$$$", "$$ \n $$", r"\[ \]", r"\( \)")
        for source in cases:
            with self.subTest(source=source):
                prepared, items = protect_math_in_markdown(source, "TEST")
                self.assertEqual(items, [])
                self.assertEqual(prepared, source)

        for source in ("$$\n\n$$x+1$$", "$$ $$\n\nordinary text\n\n$$x+1$$"):
            with self.subTest(source=source):
                rendered = render_math_markdown(source)
                self.assertEqual(rendered.count("data-tex="), 1)
                self.assertIn('data-tex="x+1"', rendered)

    def test_currency_and_single_dollar_spacing_are_unchanged(self):
        for source in ("$120", "$100 或 $200", "$ x+1 $", "$50$", "$80 - 75$", "$x\n+1$"):
            with self.subTest(source=source):
                self.assertEqual(protect_math_in_markdown(source, "TEST"), (source, []))
        rendered = render_math_markdown(r"\$120 与 $x+1$ 和 \(50\)")
        self.assertIn("$120 与", rendered)
        self.assertIn('data-tex="x+1"', rendered)
        self.assertIn('data-tex="50"', rendered)
        self.assertEqual(rendered.count("data-tex="), 2)

    def test_display_math_preserves_block_and_inline_context(self):
        rendered = render_math_markdown(
            "~~~sql\nSELECT 1$$\n~~~\n$$\nx+1\n$$\n\n`code` $$y+1$$"
        )
        self.assertIn('<div class="cb-math cb-math-block"', rendered)
        self.assertIn('data-tex="x+1"', rendered)
        self.assertIn('<code>code</code> <span class="cb-math cb-math-display"', rendered)
        self.assertIn('data-tex="y+1"', rendered)

    def test_standalone_display_math_preserves_indented_tex(self):
        cases = (
            "    x+1\\\\\n    y=2",
            "\n    x+1\\\\\n    y=2",
            "    x+1\\\\\n\n    y=2",
        )
        for body in cases:
            with self.subTest(body=body):
                prepared, items = protect_math_in_markdown(f"$$\n{body}\n$$", "TEST")
                self.assertEqual(len(items), 1)
                self.assertTrue(items[0]["is_display"])
                self.assertEqual(items[0]["tex"], body.strip())
                self.assertNotIn("$$", prepared)

    def test_formula_output_keeps_table_quote_and_html_escaping(self):
        rendered = render_math_markdown(
            '| Formula | Text |\n|---|---|\n| $$|x| < "y" & z$$ | tail |\n\n> $q+1$'
        )
        self.assertIn('<td><span class="cb-math cb-math-display"', rendered)
        self.assertIn('data-tex="|x| &lt; &quot;y&quot; &amp; z"', rendered)
        self.assertIn('<td>tail</td>', rendered)
        self.assertIn('<blockquote>\n<p><span class="cb-math cb-math-inline"', rendered)
        self.assertIn('data-tex="q+1"', rendered)
