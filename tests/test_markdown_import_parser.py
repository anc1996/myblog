from datetime import date
import unittest

from markdown_import import (
    DraftSpec,
    ImportSchema,
    clear_import_adapters,
    get_import_adapter,
    list_import_adapters,
    register_import_adapter,
)
from markdown_import.parser import (
    align_tags_with_vocabulary,
    extract_local_media_refs,
    extract_title_and_strip_h1,
    fallback_title_from_filename,
    normalize_tags_input,
    parse_authored_date,
    parse_explicit_steps,
    parse_front_matter,
    rewrite_asset_links,
    validate_relative_asset_path,
)


class _DummyAdapter:
    type_key = "demo"
    model_label = "demo.DemoPage"
    schema_version = 1

    def describe(self, actor=None, parent=None):
        return ImportSchema(
            type_key="demo",
            label="Demo",
            model_label="demo.DemoPage",
            schema_version=1,
            fields=(),
            allowed_parent_models=("home.HomePage",),
        )

    def normalize(self, parsed_doc, edits, context):
        return DraftSpec(type_key="demo", title="t", slug_hint="t", authored_on=date.today())

    def build(self, draft_spec, resolved_assets):
        return None

    def publish_warnings(self, draft_spec):
        return []


class MarkdownImportParserAndRegistryTests(unittest.TestCase):
    def setUp(self):
        from markdown_import.registry import _IMPORT_ADAPTERS
        self._saved_adapters = dict(_IMPORT_ADAPTERS)

    def tearDown(self):
        from markdown_import.registry import _IMPORT_ADAPTERS
        _IMPORT_ADAPTERS.clear()
        _IMPORT_ADAPTERS.update(self._saved_adapters)

    def test_registry_prevents_empty_or_duplicate_keys(self):
        clear_import_adapters()
        adapter = _DummyAdapter()
        register_import_adapter(adapter)
        self.assertIs(get_import_adapter("demo"), adapter)
        self.assertEqual(len(list_import_adapters()), 1)
        with self.assertRaises(ValueError):
            register_import_adapter(adapter)

    def test_front_matter_separator_vs_unclosed_vs_duplicate_key(self):
        plain = "这是正文第一段\n\n---\n\n这是分隔线后面的段落"
        fm, body, issues = parse_front_matter(plain)
        self.assertEqual(fm, {})
        self.assertEqual(issues, [])
        self.assertIn("分隔线后面的段落", body)

        unclosed = "---\ntitle: 未闭合\n\n这里是重要正文"
        _, body2, issues2 = parse_front_matter(unclosed)
        self.assertEqual(issues2[0].code, "front_matter_unclosed")
        self.assertIn("这里是重要正文", body2)

        dup = "---\ntitle: A\ntitle: B\n---\n正文"
        _, _, issues3 = parse_front_matter(dup)
        self.assertEqual(issues3[0].code, "front_matter_duplicate_key")

    def test_title_h1_extraction_ignores_code_fence_and_preserves_mid_h1(self):
        md_code_first = "```python\n# 这是Python注释不是标题\nx = 1\n```\n\n正文内容"
        title, source, stripped = extract_title_and_strip_h1({}, md_code_first, "01-test-post.md")
        self.assertEqual(title, "")
        self.assertEqual(source, "missing")
        self.assertIn("# 这是Python注释不是标题", stripped)
        self.assertEqual(fallback_title_from_filename("2026-11-22-01-wagtail_guide.md"), "wagtail guide")

        md_multi_h1 = "# 总标题\n\n开篇段落。\n\n# 第二章 正文保留\n\n内容。"
        title2, source2, stripped2 = extract_title_and_strip_h1({}, md_multi_h1, "a.md")
        self.assertEqual(title2, "总标题")
        self.assertEqual(source2, "h1")
        self.assertNotIn("# 总标题", stripped2)
        self.assertIn("# 第二章 正文保留", stripped2)

    def test_date_and_tag_normalization(self):
        default_d = date(2026, 11, 22)
        self.assertEqual(parse_authored_date(None, default_d), (default_d, []))
        self.assertEqual(parse_authored_date("2026/11/05", default_d)[0], date(2026, 11, 5))
        self.assertEqual(parse_authored_date("2026.11.06", default_d)[0], date(2026, 11, 6))
        _, errs = parse_authored_date("2026-02-30", default_d)
        self.assertEqual(errs[0].code, "authored_date_invalid")

        tags = normalize_tags_input("PostgreSQL， wagtail、Python, postgresql")
        self.assertEqual(tags, ["PostgreSQL", "wagtail", "Python"])
        aligned, unmatched = align_tags_with_vocabulary(tags, ["Wagtail", "PostgreSQL", "Django"])
        self.assertEqual(aligned, ["PostgreSQL", "Wagtail"])
        self.assertEqual(unmatched, ["Python"])

    def test_explicit_step_blocks_and_ignored_h2(self):
        md = "## 普通二级标题\n\n说明\n\n:::step 安装依赖\npip install django\n:::\n\n```md\n:::step 代码块内忽略\n:::\n```"
        steps, rem, issues = parse_explicit_steps(md)
        self.assertEqual(issues, [])
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["step_number"], "1")
        self.assertEqual(steps[0]["title"], "安装依赖")
        self.assertIn("## 普通二级标题", rem)
        self.assertIn(":::step 代码块内忽略", rem)

    def test_asset_path_security_and_link_rewrite_skips_code(self):
        for bad in (
            "../secret.png",
            "images/%2e%2e/secret.png",
            "/etc/passwd",
            "C:\\Windows\\win.ini",
            "\\\\server\\share\\a.png",
            "file:///tmp/a.png",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_relative_asset_path(bad)

        md = (
            "![图1](images/arch.png)\n\n"
            "[下载课件](files/lab.zip)\n\n"
            "`![示例](images/arch.png)`\n\n"
            "```markdown\n![代码块内](images/arch.png)\n```\n"
        )
        refs, issues = extract_local_media_refs(md, {"cover": "images/cover.jpg"})
        self.assertEqual(issues, [])
        self.assertEqual([(r.source_path, r.media_type) for r in refs], [
            ("images/cover.jpg", "image"),
            ("images/arch.png", "image"),
            ("files/lab.zip", "document"),
        ])

        rewritten = rewrite_asset_links(
            md,
            {
                "images/arch.png": ("image", "11111111-1111-1111-1111-111111111111"),
                "files/lab.zip": ("document", "22222222-2222-2222-2222-222222222222"),
            },
        )
        self.assertIn("![图1](asset://image/11111111-1111-1111-1111-111111111111)", rewritten)
        self.assertIn("[下载课件](asset://document/22222222-2222-2222-2222-222222222222)", rewritten)
        self.assertIn("`![示例](images/arch.png)`", rewritten)
        self.assertIn("![代码块内](images/arch.png)", rewritten)

    def test_typora_html_img_title_preservation_cover_override_and_av_warning(self):
        md = (
            '![架构图|md,left,card](images/arch.png "核心架构")\n\n'
            '<img src="images/typora.png" alt="流程图" style="zoom: 50%;" title="缩放图" />\n\n'
            '<img src="images/fixed.jpg" width="320" />\n\n'
            '<img src="https://example.com/remote.png" alt="远程忽略" />\n\n'
            '[演示视频](media/demo.mp4)\n'
            '[歌词字幕](media/demo.srt)\n\n'
            '```html\n<img src="images/in-code.png" />\n```\n'
        )
        refs, issues = extract_local_media_refs(
            md,
            {"cover": "images/old-cover.png"},
            cover_override="_cover/gui_cover.webp",
        )
        self.assertEqual(
            [(r.source_path, r.media_type) for r in refs],
            [
                ("_cover/gui_cover.webp", "image"),
                ("images/arch.png", "image"),
                ("images/typora.png", "image"),
                ("images/fixed.jpg", "image"),
            ],
        )
        av_warns = [i for i in issues if i.code == "local_av_media_not_imported"]
        self.assertEqual(len(av_warns), 2)
        self.assertTrue(all(i.severity == "warning" for i in av_warns))

        rewritten = rewrite_asset_links(
            md,
            {
                "images/arch.png": ("image", "11111111-1111-1111-1111-111111111111"),
                "images/typora.png": ("image", "22222222-2222-2222-2222-222222222222"),
                "images/fixed.jpg": ("image", "33333333-3333-3333-3333-333333333333"),
            },
        )
        self.assertIn('![架构图|md,left,card](asset://image/11111111-1111-1111-1111-111111111111 "核心架构")', rewritten)
        self.assertIn('![流程图|50%](asset://image/22222222-2222-2222-2222-222222222222 "缩放图")', rewritten)
        self.assertIn('![|320](asset://image/33333333-3333-3333-3333-333333333333)', rewritten)
        self.assertIn('<img src="https://example.com/remote.png" alt="远程忽略" />', rewritten)
        self.assertIn('<img src="images/in-code.png" />', rewritten)

    def test_scanner_external_cover_override_and_non_sensitive_gui_config(self):
        from pathlib import Path
        import tempfile
        from tools.markdown_import.gui import load_non_sensitive_config, save_non_sensitive_config
        from tools.markdown_import.scanner import scan_markdown_source

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            doc_dir = tmp_path / "post"
            ext_dir = tmp_path / "desktop"
            doc_dir.mkdir()
            ext_dir.mkdir()
            md_file = doc_dir / "note.md"
            md_file.write_text("# 标题\n\n[视频](demo.mp4)\n", encoding="utf-8")
            ext_cover = ext_dir / "my banner.png"
            ext_cover.write_bytes(b"\x89PNG\r\n\x1a\n1234")

            scanned = scan_markdown_source(md_file, root_dir=doc_dir, cover_override_path=ext_cover)
            self.assertEqual(scanned.blocked_paths, ())
            self.assertEqual(scanned.missing_assets, ())
            self.assertEqual(len(scanned.warnings), 1)
            self.assertIn("音视频中心", scanned.warnings[0])
            self.assertEqual(scanned.cover_asset_key, "_cover/my_banner.png")
            self.assertEqual([a.asset_key for a in scanned.assets], ["_cover/my_banner.png"])

            cfg_file = tmp_path / "cfg.json"
            save_non_sensitive_config(
                {
                    "site_url": "http://192.168.20.5:8000",
                    "allow_insecure_http": True,
                    "token": "mdimp_secret_should_never_save",
                    "pair_code": "PAIR-SECRET",
                    "last_type_key": "guide_page",
                },
                config_path=cfg_file,
            )
            raw_text = cfg_file.read_text(encoding="utf-8")
            self.assertNotIn("mdimp_secret", raw_text)
            self.assertNotIn("PAIR-SECRET", raw_text)
            loaded = load_non_sensitive_config(cfg_file)
            self.assertEqual(loaded["site_url"], "http://192.168.20.5:8000")
            self.assertEqual(loaded["last_type_key"], "guide_page")
