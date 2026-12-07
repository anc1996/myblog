from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from requests import Response

from tools.markdown_import.cli import main
from tools.markdown_import.client import MarkdownImportClient
from tools.markdown_import.gui import MarkdownImportWizardApp
from tools.markdown_import.scanner import scan_markdown_source


class MarkdownHtmlEmbedTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.root = Path(tmp)
        self.directory = self.root / "chapter"
        self.directory.mkdir()
        self.markdown = self.directory / "notes.md"

    def scan_offline(self, markdown):
        self.markdown.write_bytes(markdown.encode("utf-8"))
        return scan_markdown_source(
            self.markdown, root_dir=self.root, offline_html_embeds=True
        )

    def test_prepares_in_fence_order_with_original_lines_and_complete_source(self):
        first = "\ufeff<!doctype html>\r\n<p>圆锥</p>\r\n"
        second = "<!doctype html>\n<p>另一个演示</p>"
        (self.directory / "圆锥.html").write_bytes(first.encode("utf-8"))
        (self.directory / "second.html").write_bytes(second.encode("utf-8"))
        (self.directory / "unused.html").write_text("not referenced", encoding="utf-8")
        (self.root / "round.html").write_text("not a sibling", encoding="utf-8")
        (self.root / "notes.pdf").write_bytes(b"ordinary attachment")
        markdown = (
            "\ufeff---\n"
            "title: 圆锥\n"
            "...\n"
            "\n"
            "# 圆锥\n\n"
            "```html-embed\n圆锥.html\n```\n\n"
            "[下载](notes.pdf)\n\n"
            "```html-embed\n./second.html\n```\n\n"
            "```html-embed\n.\\圆锥.html\n```\n"
        ).replace("\n", "\r\n")

        result = self.scan_offline(markdown)

        self.assertEqual(
            [(item.source_path, item.line, item.source) for item in result.html_embeds],
            [("圆锥.html", 7, first), ("second.html", 13, second), ("圆锥.html", 17, first)],
        )
        self.assertEqual([item.source_path for item in result.assets], ["notes.pdf"])
        self.assertEqual(result.missing_assets, ())
        self.assertEqual(result.front_matter, {"title": "圆锥"})
        self.assertRegex(result.blocked_paths[0], r"第 7 行.*html-embed.*暂不支持")

    def test_ordinary_fences_quotes_lists_and_inline_code_do_not_trigger(self):
        (self.directory / "unreferenced.html").write_text("not referenced", encoding="utf-8")
        (self.directory / "linked.html").write_text("ordinary link", encoding="utf-8")
        self.markdown.write_text(
            "[普通链接](linked.html)\n\n"
            "```html\n<img src='not-an-asset.png'>\n```\n\n"
            "````markdown\n```html-embed\nignored.html\n```\n````\n\n"
            "<!--\n```html-embed\nignored.html\n```\n-->\n\n"
            "> ```html-embed\n> ignored.html\n> ```\n\n"
            "- ```html-embed\n  ignored.html\n  ```\n\n"
            "    ```html-embed\n    ignored.html\n    ```\n\n"
            "~~~html-embed\nignored.html\n~~~\n\n"
            "写作提示：`html-embed`。\n",
            encoding="utf-8",
        )

        result = scan_markdown_source(self.markdown)

        self.assertEqual(result.html_embeds, ())
        self.assertEqual(result.blocked_paths, ())
        self.assertEqual(result.missing_assets, ())
        self.assertEqual([item.source_path for item in result.assets], ["linked.html"])

    def test_default_scan_rejects_even_a_valid_embed(self):
        (self.directory / "one.html").write_text("<p>ok</p>", encoding="utf-8")
        self.markdown.write_text("\n```html-embed\none.html\n```\n", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, r"第 2 行.*html-embed.*暂不支持"):
            scan_markdown_source(self.markdown)

    def test_cli_with_ai_does_not_submit_embed_markdown(self):
        self.markdown.write_text("```html-embed\none.html\n```\n", encoding="utf-8")
        # Fail on any HTTP call, including AI before import_source checks blocked_paths.
        with patch("requests.sessions.Session.request", side_effect=AssertionError("unexpected HTTP")):
            with self.assertRaisesRegex(ValueError, r"第 1 行.*html-embed.*暂不支持"):
                main([
                    "import", str(self.markdown), "--url", "https://example.invalid",
                    "--token", "unused", "--type", "blog_page", "--parent", "1", "--ai",
                ])

    def test_malformed_embed_is_blocked_with_the_fence_line(self):
        bad_bodies = (
            "", "one.html\n\n", "one.html\ntwo.html\n", "one.html\n\none.html\n",
            "../one.html\n", ".\\..\\one.html\n", "nested/one.html\n",
            "././one.html\n", "/tmp/one.html\n", "C:\\one.html\n",
            "\\\\host\\one.html\n", "https://example.invalid/one.html\n",
            "one.htm\n", '"one.html"\n', "<one.html>\n", "[demo](one.html)\n",
            "one.html#fragment\n", "one.html?x=.html\n", "%2e%2e.html\n", "one\0.html\n",
        )
        (self.directory / "one.html").write_text("must not be read", encoding="utf-8")
        (self.directory / "one\ufffd.html").write_text("must not be read", encoding="utf-8")
        fences = [f"```html-embed\n{body}```\n" for body in bad_bodies]
        fences += ["```html-embed options\none.html\n```\n", "```html-embed\none.html\n"]
        for fence in fences:
            with self.subTest(fence=fence):
                result = self.scan_offline("---\ntitle: note\n---\n\n# Title\n\n" + fence)
                self.assertEqual(result.html_embeds, ())
                self.assertEqual(result.assets, ())
                self.assertEqual(result.missing_assets, ())
                self.assertRegex("\n".join(result.blocked_paths), r"第 7 行.*html-embed.*只允许")

    def test_rejects_unsafe_basenames_before_requesting_any_file(self):
        for name in (
            "./ one.html", ".\\one.html ", "./one.html\t", " one.html", "one.html ",
            "./\u00a0one.html", "./one.html\u00a0", ".hidden.html", "./.hidden.html",
            "NUL.html", "./cOm1.extra.html", ".\\LPT¹.html", "CON .html",
        ):
            with self.subTest(name=name):
                # Never stat or open a device name, even in the failing test.
                with patch("markdown_import.html_embed._read_source", side_effect=AssertionError("unexpected file")):
                    result = self.scan_offline(f"```html-embed\n{name}\n```\n")
                self.assertEqual(result.html_embeds, ())
                self.assertRegex("\n".join(result.blocked_paths), r"第 1 行.*只允许")

    def test_non_ascii_info_padding_is_rejected_before_requesting_a_file(self):
        for info in ("\u00a0html-embed", "html-embed\u00a0"):
            with self.subTest(info=info):
                with patch("markdown_import.html_embed._read_source", side_effect=AssertionError("unexpected file")):
                    result = self.scan_offline(f"```{info}\none.html\n```\n")
                self.assertEqual(result.html_embeds, ())
                self.assertRegex("\n".join(result.blocked_paths), r"第 1 行.*只允许")

    def test_long_backtick_fence_accepts_ascii_info_padding(self):
        (self.directory / "one.html").write_text("<p>ok</p>", encoding="utf-8")
        result = self.scan_offline("```` \thtml-embed\t \none.html\n`````\n")

        self.assertEqual([(item.source_path, item.line) for item in result.html_embeds], [("one.html", 1)])

    def test_preflight_rejects_prepared_and_invalid_offline_embeds_before_http(self):
        (self.directory / "one.html").write_text("<p>ok</p>", encoding="utf-8")
        client = MarkdownImportClient("https://example.invalid")
        for name in ("one.html", "missing.html"):
            with self.subTest(name=name):
                scanned = self.scan_offline(f"```html-embed\n{name}\n```\n")
                with patch("requests.sessions.Session.request", side_effect=AssertionError("unexpected HTTP")):
                    with self.assertRaisesRegex(RuntimeError, r"html-embed"):
                        client.preflight(type_key="blog_page", parent_id=1, scanned=scanned)
                self.assertTrue(scanned.has_html_embeds)
                self.assertEqual(bool(scanned.html_embeds), name == "one.html")
                self.assertEqual(bool(scanned.html_embed_errors), name == "missing.html")

    def test_preflight_still_sends_documents_with_missing_ordinary_assets(self):
        text = "![image](missing.png)\n"
        self.markdown.write_text(text, encoding="utf-8")
        scanned = scan_markdown_source(self.markdown)
        self.assertEqual(scanned.missing_assets, ("missing.png",))
        client = MarkdownImportClient("https://example.invalid")
        response = Response()
        response.status_code = 200
        response._content = b'{"errors":[{"code":"missing_asset"}]}'
        with patch("tools.markdown_import.client.requests.post", return_value=response) as post:
            result = client.preflight(type_key="blog_page", parent_id=1, scanned=scanned)

        self.assertEqual(result, {"errors": [{"code": "missing_asset"}]})
        self.assertEqual(post.call_args.kwargs["json"]["markdown"], text)
        self.assertEqual(post.call_args.kwargs["json"]["assets"], [])

    def test_gui_failed_scan_discards_previous_document(self):
        self.markdown.write_text("# Previous\n", encoding="utf-8")
        previous = scan_markdown_source(self.markdown)
        rejected = self.directory / "rejected.md"
        rejected.write_text("```html-embed\none.html\n```\n", encoding="utf-8")
        wizard = SimpleNamespace(scanned=previous, cover_override_path=None, client=object())

        with patch("tools.markdown_import.gui.messagebox.showerror") as show_error:
            MarkdownImportWizardApp._scan(wizard, rejected, self.directory)

        self.assertIsNone(wizard.scanned)
        self.assertIn("html-embed", show_error.call_args.args[1])
        with patch("tools.markdown_import.gui.messagebox.showwarning") as show_warning:
            MarkdownImportWizardApp.run_ai_suggest(wizard)
            MarkdownImportWizardApp.run_preflight(wizard)
            MarkdownImportWizardApp.run_import(wizard)
        self.assertEqual(show_warning.call_count, 3)

    def test_missing_and_non_regular_targets_are_blocked(self):
        (self.root / "outside.html").write_text("not a sibling", encoding="utf-8")
        (self.directory / "folder.html").mkdir()
        result = self.scan_offline(
            "```html-embed\noutside.html\n```\n\n```html-embed\nfolder.html\n```\n"
        )

        errors = "\n".join(result.blocked_paths)
        self.assertRegex(errors, r"第 1 行.*outside\.html.*不存在")
        self.assertRegex(errors, r"第 5 行.*folder\.html.*普通文件")
        self.assertEqual(result.html_embeds, ())
        self.assertEqual(result.missing_assets, ())

    def test_symlinks_are_blocked_even_when_the_destination_is_a_sibling(self):
        (self.root / "outside.html").write_text("not a sibling", encoding="utf-8")
        (self.directory / "sibling.html").write_text("real sibling", encoding="utf-8")
        (self.directory / "escape.html").symlink_to("../outside.html")
        (self.directory / "alias.html").symlink_to("sibling.html")
        (self.directory / "broken.html").symlink_to("missing.html")

        result = self.scan_offline(
            "```html-embed\nescape.html\n```\n\n"
            "```html-embed\nalias.html\n```\n\n"
            "```html-embed\nbroken.html\n```\n"
        )

        self.assertEqual(result.html_embeds, ())
        errors = "\n".join(result.blocked_paths)
        for line, name in ((1, "escape"), (5, "alias"), (9, "broken")):
            self.assertRegex(errors, rf"第 {line} 行.*{name}\.html.*符号链接")

    def test_validates_utf8_and_limits_size_in_bytes(self):
        at_limit = "圆" * 43690 + "\r\n"
        (self.directory / "limit.html").write_bytes(at_limit.encode("utf-8"))
        (self.directory / "too-big.html").write_bytes(at_limit.encode("utf-8") + b"!")
        (self.directory / "wrong-encoding.html").write_bytes(b"\xff")

        result = self.scan_offline(
            "```html-embed\nlimit.html\n```\n\n"
            "```html-embed\ntoo-big.html\n```\n\n"
            "```html-embed\nwrong-encoding.html\n```\n"
        )

        self.assertEqual([item.source for item in result.html_embeds], [at_limit])
        errors = "\n".join(result.blocked_paths)
        self.assertRegex(errors, r"第 5 行.*too-big\.html.*128 KiB")
        self.assertRegex(errors, r"第 9 行.*wrong-encoding\.html.*UTF-8")
