"""B2 semantic-mark contract tests for RichText, Draftail, and nh3 sanitising."""

import json

from django.test import SimpleTestCase
from wagtail.admin.rich_text.converters.contentstate import ContentstateConverter
from wagtail.rich_text import RichText
from wagtail.rich_text import features as feature_registry

from content_blocks.blocks.rich_text import (
    CUSTOM_RICH_TEXT_BLOCK_FEATURES,
    DEFAULT_RICH_TEXT_FEATURES,
    CustomRichTextBlock,
)
from content_blocks.sanitizer import sanitize_html
from content_blocks.semantic_marks import (
    SEMANTIC_MARK_CLASSES,
    SEMANTIC_MARK_CLASS_MAP,
    SEMANTIC_MARK_FEATURES,
    SEMANTIC_MARK_FEATURE_TO_CLASS,
    SEMANTIC_MARK_STYLE_TYPES,
)


class SemanticMarksContractTests(SimpleTestCase):
    def test_five_stored_classes_and_features_are_unique(self):
        self.assertEqual(len(SEMANTIC_MARK_CLASS_MAP), 5)
        self.assertEqual(len(SEMANTIC_MARK_CLASSES), 5)
        self.assertEqual(len(SEMANTIC_MARK_FEATURES), 5)
        self.assertEqual(len(set(SEMANTIC_MARK_FEATURES)), 5)
        self.assertEqual(set(SEMANTIC_MARK_CLASS_MAP.values()), SEMANTIC_MARK_CLASSES)
        self.assertEqual(set(SEMANTIC_MARK_FEATURE_TO_CLASS.values()), SEMANTIC_MARK_CLASSES)
        self.assertEqual(len(set(SEMANTIC_MARK_STYLE_TYPES.values())), 5)

    def test_draftail_features_register_and_round_trip_exact_span_classes(self):
        for feature_name, class_name in SEMANTIC_MARK_FEATURE_TO_CLASS.items():
            plugin = feature_registry.get_editor_plugin("draftail", feature_name)
            self.assertIsNotNone(plugin)
            self.assertEqual(plugin.data["type"], SEMANTIC_MARK_STYLE_TYPES[feature_name])

        converter = ContentstateConverter(features=list(SEMANTIC_MARK_FEATURES))
        for feature_name, class_name in SEMANTIC_MARK_FEATURE_TO_CLASS.items():
            style_type = SEMANTIC_MARK_STYLE_TYPES[feature_name]
            db_html = f'<p>前<span class="{class_name}">标记</span>后</p>'
            state_json = converter.from_database_format(db_html)
            state = json.loads(state_json)
            self.assertEqual(state["blocks"][0]["inlineStyleRanges"][0]["style"], style_type)

            roundtrip_html = converter.to_database_format(state_json)
            self.assertIn(f'<span class="{class_name}">标记</span>', roundtrip_html)
            self.assertNotIn("<mark", roundtrip_html)

    def test_draftail_semantic_styles_preview_with_tokens_only(self):
        converter = ContentstateConverter(features=list(SEMANTIC_MARK_FEATURES))
        for feature_name, class_name in SEMANTIC_MARK_FEATURE_TO_CLASS.items():
            color = class_name.removeprefix("cb-semantic-")
            plugin = feature_registry.get_editor_plugin("draftail", feature_name)
            style = plugin.data["style"]

            self.assertEqual(style["color"], f"var(--cb-semantic-{color}-fg)")
            self.assertEqual(
                style["backgroundColor"],
                f"var(--cb-semantic-{color}-bg)",
            )
            self.assertNotIn("#", style["color"])
            self.assertNotIn("#", style["backgroundColor"])

            state_json = converter.from_database_format(
                f'<p><span class="{class_name}">标记</span></p>'
            )
            roundtrip_html = converter.to_database_format(state_json)
            self.assertIn(f'<span class="{class_name}">标记</span>', roundtrip_html)
            self.assertNotIn("style=", roundtrip_html)

    def test_semantic_marks_are_only_added_to_custom_rich_text_block(self):
        self.assertTrue(set(SEMANTIC_MARK_FEATURES).isdisjoint(DEFAULT_RICH_TEXT_FEATURES))
        block = CustomRichTextBlock()
        self.assertTrue(set(SEMANTIC_MARK_FEATURES).issubset(block.features))
        self.assertTrue(set(DEFAULT_RICH_TEXT_FEATURES).issubset(block.features))
        self.assertEqual(
            block.features,
            CUSTOM_RICH_TEXT_BLOCK_FEATURES,
        )

    def test_sanitizer_preserves_legacy_span_classes_and_filters_semantic_namespace(self):
        raw = (
            '<span class="md-task-box is-checked">☑</span>'
            '<span class="token keyword hljs-keyword">if</span>'
            '<span class="code-title">标题</span>'
            '<span class="step-badge">1</span>'
            '<span class="faq-badge">Q</span>'
            '<span class="doc-ext-badge">PDF</span>'
            '<span class="cb-semantic-red cb-semantic-unknown keep-me">重点</span>'
        )
        cleaned = sanitize_html(raw)
        for expected in (
            'class="md-task-box is-checked"',
            'class="token keyword hljs-keyword"',
            'class="code-title"',
            'class="step-badge"',
            'class="faq-badge"',
            'class="doc-ext-badge"',
            'class="cb-semantic-red keep-me"',
        ):
            self.assertIn(expected, cleaned)
        self.assertNotIn("cb-semantic-unknown", cleaned)

    def test_sanitizer_removes_mark_and_span_style(self):
        cleaned = sanitize_html(
            '<mark class="cb-semantic-red">荧光</mark>'
            '<span class="cb-semantic-blue" style="color:red">参考</span>'
        )
        self.assertNotIn("<mark", cleaned)
        self.assertIn("荧光", cleaned)
        self.assertIn('<span class="cb-semantic-blue">参考</span>', cleaned)
        self.assertNotIn("style=", cleaned)

    def test_sanitizer_strips_case_variants_of_semantic_namespace(self):
        cleaned = sanitize_html(
            '<span class="CB-SEMANTIC-UNKNOWN">未知</span>'
            '<span class="CB-SEMANTIC-RED">大写</span>'
            '<span class="Cb-Semantic-Red">混合</span>'
        )
        self.assertNotIn("CB-SEMANTIC-UNKNOWN", cleaned)
        self.assertNotIn("CB-SEMANTIC-RED", cleaned)
        self.assertNotIn("Cb-Semantic-Red", cleaned)
        self.assertIn("未知", cleaned)
        self.assertIn("大写", cleaned)
        self.assertIn("混合", cleaned)

    def test_sanitizer_strips_deprecated_semantic_prefixes(self):
        cleaned = sanitize_html(
            '<span class="cb-semantic-bg-red">底色</span>'
            '<span class="cb-semantic-fg-blue">前景</span>'
            '<span class="cb-semantic-bg-yellow">旧类</span>'
        )
        self.assertNotIn("cb-semantic-bg-red", cleaned)
        self.assertNotIn("cb-semantic-fg-blue", cleaned)
        self.assertNotIn("cb-semantic-bg-yellow", cleaned)
        self.assertIn("底色", cleaned)
        self.assertIn("前景", cleaned)
        self.assertIn("旧类", cleaned)

    def test_sanitizer_keeps_valid_semantic_class_and_legacy_classes_only(self):
        cleaned = sanitize_html(
            '<span class="cb-semantic-red CB-SEMANTIC-FOO cb-semantic-bg-red '
            'hljs-keyword">重点</span>'
        )
        self.assertIn(
            '<span class="cb-semantic-red hljs-keyword">重点</span>',
            cleaned,
        )
        self.assertNotIn("CB-SEMANTIC-FOO", cleaned)
        self.assertNotIn("cb-semantic-bg-red", cleaned)

    def test_custom_rich_text_block_render_clean_applies_semantic_contract(self):
        raw = (
            '<p><mark class="cb-semantic-red">不保留标签</mark> '
            '<span class="cb-semantic-red">红</span> '
            '<span class="cb-semantic-orange">橙</span> '
            '<span class="cb-semantic-yellow">黄</span> '
            '<span class="cb-semantic-green">绿</span> '
            '<span class="cb-semantic-blue">蓝</span> '
            '<span class="cb-semantic-red" style="color:red">样式被删</span> '
            '<span class="CB-SEMANTIC-FOO cb-semantic-bg-red hljs-keyword">'
            "无效类</span></p>"
        )
        result = CustomRichTextBlock().render_clean(RichText(raw))
        self.assertTrue(result.is_safe)
        for class_name in SEMANTIC_MARK_CLASSES:
            self.assertIn(f'class="{class_name}"', result.html)
        self.assertNotIn("<mark", result.html)
        self.assertNotIn("style=", result.html)
        self.assertNotIn("CB-SEMANTIC-FOO", result.html)
        self.assertNotIn("cb-semantic-bg-red", result.html)
        self.assertIn("hljs-keyword", result.html)

    def test_draftail_multi_class_semantic_span_is_not_matched(self):
        converter = ContentstateConverter(features=list(SEMANTIC_MARK_FEATURES))
        state = json.loads(
            converter.from_database_format(
                '<p><span class="cb-semantic-red legacy-class">多类</span></p>'
            )
        )
        # Wagtail 8.1 only matches the exact selector
        # span[class="cb-semantic-red"]; multi-class spans are intentionally
        # outside the Draftail import contract.
        self.assertEqual(state["blocks"][0]["inlineStyleRanges"], [])


