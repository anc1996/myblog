from hashlib import sha256
from importlib import import_module
from importlib.util import find_spec
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils.safestring import SafeData, mark_safe
from wagtail import blocks


MODULE = "content_blocks.blocks.interactive_html"
SAMPLE = (
    '<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n'
    '<title>纸片练习</title>\n<style>p { margin: 0 }</style>\n</head>\n'
    '<body><p>纸片</p><script>document.title = "纸片";</script></body>\n</html>\n'
)


@override_settings(DEBUG=True, MYBLOG_HTML_EMBED_IMPORT_ENABLED=True)
class InteractiveHTMLCoreTests(SimpleTestCase):
    def setUp(self):
        self.assertIsNotNone(find_spec(MODULE), "Interactive HTML block is not implemented")
        self.module = import_module(MODULE)
        self.block = self.module.CustomInteractiveHTMLBlock()

    def _value(self, source=SAMPLE, show_source=True):
        return self.block.to_python(
            {"title": "几何", "caption": "观察纸片", "html_source": source, "show_source": show_source}
        )

    def _approve(self, *sources):
        return patch.object(
            self.module,
            "APPROVED_HTML_SHA256",
            frozenset(sha256(source.encode("utf-8")).hexdigest() for source in sources),
        )

    def _preview_request(self):
        request = RequestFactory().get("/preview/")
        request.is_preview = True
        request.user = get_user_model()(pk=1, is_active=True, is_staff=True, is_superuser=True)
        return request

    def _render_context(self, value):
        # Capture the Python interface without depending on the other agent's template.
        # Authorize the preview so invalid-source assertions actually exercise source validation.
        with patch.object(self.module, "render_to_string", return_value="<figure></figure>") as render:
            result = self.block.render_clean(value, context={"request": self._preview_request()})
        self.assertTrue(result.is_safe)
        self.assertEqual(result.html, "<figure></figure>")
        render.assert_called_once()
        template, context = render.call_args.args
        self.assertEqual(template, "content_blocks/interactive_html.html")
        self.assertEqual(set(context), {"title", "caption", "frame_document", "source"})
        return context

    def test_unapproved_document_is_rejected_on_both_save_paths(self):
        for clean in (self.block.clean, self.block.clean_deferred):
            with self.subTest(clean=clean.__name__):
                with self.assertRaises(blocks.StructBlockValidationError) as error:
                    clean(self._value())
                self.assertIn("html_source", error.exception.block_errors)
        self.assertFalse(self.block.validate_value(self._value()).is_valid)

    def test_empty_source_is_rejected_even_for_drafts(self):
        with self.assertRaises(blocks.StructBlockValidationError) as error:
            self.block.clean_deferred(self._value(""))
        self.assertIn("html_source", error.exception.block_errors)

    def test_approved_source_normalizes_only_newlines_and_round_trips(self):
        mixed_newlines = SAMPLE.replace("\n", "\r\n", 2).replace("</head>\n", "</head>\r")
        stream = blocks.StreamBlock([("interactive_html", self.block)])
        raw_stream = [{"type": "interactive_html", "value": dict(self._value(mixed_newlines))}]
        with self._approve(SAMPLE):
            original = stream.to_python(raw_stream)
            clean = stream.clean_deferred(original)
            self.assertTrue(self.block.validate_value(clean[0].value).is_valid)
            self.assertEqual(clean[0].value["html_source"], SAMPLE)
            serialized = stream.get_prep_value(clean)
            self.assertEqual(serialized[0]["value"]["html_source"], SAMPLE)
            self.assertEqual(stream.to_python(serialized)[0].value["html_source"], SAMPLE)

    def test_byte_limit_applies_to_approved_documents_on_save_and_render(self):
        limit = 128 * 1024
        exact = SAMPLE + " " * (limit - len(SAMPLE.encode("utf-8")))
        # Same character count as the accepted source, but larger in UTF-8.
        oversized = exact.replace("纸", "🟦", 1)
        with self._approve(exact, oversized):
            self.assertEqual(self.block.clean(self._value(exact))["html_source"], exact)
            with self.assertRaises(blocks.StructBlockValidationError):
                self.block.clean_deferred(self._value(oversized))
            self.assertEqual(self._render_context(self._value(oversized))["frame_document"], "")

    def test_preview_counts_exact_normalized_bytes_including_very_large_source(self):
        limit = self.module.MAX_HTML_SOURCE_BYTES
        exact = SAMPLE + " " * (limit - len(SAMPLE.encode("utf-8")))
        with self._approve(exact):
            preview = self.module.build_approved_interactive_html_preview(exact.replace("\n", "\r\n"))
        self.assertEqual(preview.source, exact)
        self.assertEqual(preview.size_bytes, 131072)

        # Even well beyond the cap, report the actual UTF-8 size after newline conversion.
        oversized = "中\r\n" * limit
        with self.assertRaises(self.module.InteractiveHTMLSourceError) as error:
            self.module.build_approved_interactive_html_preview(oversized)
        self.assertEqual(error.exception.code, "source_too_large")
        self.assertEqual(error.exception.size_bytes, 4 * limit)

    def test_editor_widget_does_not_change_block_storage_contract(self):
        self.assertEqual(self.block.type_name, "interactive_html")
        self.assertEqual(self.block.schema_version, 1)
        _, _, options = self.block.child_blocks["html_source"].deconstruct()
        self.assertNotIn("widget", options)

    def test_fragment_is_not_a_full_document_even_when_its_digest_is_listed(self):
        fragment = "<p>纸片</p>"
        with self._approve(fragment):
            with self.assertRaises(blocks.StructBlockValidationError):
                self.block.clean(self._value(fragment))
            context = self._render_context(self._value(fragment))
        self.assertEqual(context["frame_document"], "")
        self.assertEqual(context["source"], "")

    def test_approved_render_inserts_policy_first_and_uses_plain_strings(self):
        with self._approve(SAMPLE):
            context = self._render_context(self._value(mark_safe(SAMPLE)))

        source = context["source"]
        document = context["frame_document"]
        self.assertIs(type(source), str)
        self.assertIs(type(document), str)
        self.assertEqual(source, SAMPLE)
        prefix, suffix = SAMPLE.split("<head>")
        prefix += "<head>"
        self.assertTrue(document.startswith(prefix + '<meta http-equiv="Content-Security-Policy" '))
        declaration, _, tail = document[len(prefix):].partition(">")
        for directive in (
            "default-src 'none'",
            "script-src 'unsafe-inline'",
            "script-src-attr 'none'",
            "style-src 'unsafe-inline'",
            "base-uri 'none'",
            "form-action 'none'",
        ):
            self.assertIn(directive + ";", declaration)
        self.assertNotIn("'unsafe-eval'", declaration)
        self.assertNotIn("https:", declaration)
        self.assertEqual(tail, suffix)

    def test_show_source_false_still_renders_the_approved_document(self):
        editor = self._preview_request()
        editor.user.is_superuser = False
        inactive = self._preview_request()
        inactive.user.is_active = False
        anonymous = self._preview_request()
        anonymous.user = AnonymousUser()
        public = self._preview_request()
        public.is_preview = False
        with self._approve(SAMPLE):
            context = self._render_context(self._value(show_source=False))
            self.assertTrue(context["frame_document"])
            self.assertEqual(context["source"], "")
            preview = self.block.render(self._value(show_source=False), context={"request": self._preview_request()})
            self.assertIn('sandbox="allow-scripts"', preview)
            self.assertIn("srcdoc=", preview)
            self.assertIn("纸片练习", preview)
            self.assertNotIn("cb-ih-source-code", preview)

            for name, denied_context in (
                ("staff", {"request": editor}),
                ("inactive superuser", {"request": inactive}),
                ("anonymous", {"request": anonymous}),
                ("public superuser", {"request": public}),
                ("no request", None),
            ):
                with self.subTest(request=name):
                    html = self.block.render(self._value(show_source=True), context=denied_context)
                    self.assertIn("data-cb-ih-degraded", html)
                    self.assertNotIn("srcdoc=", html)
                    self.assertNotIn("纸片练习", html)
                    self.assertNotIn("cb-ih-source-code", html)

    def test_render_rechecks_saved_document_and_falls_back_without_source(self):
        changed = SAMPLE.replace("纸片练习", "纸片说明")
        with self._approve(SAMPLE):
            previously_saved = self.block.clean(self._value())
            edited_context = self._render_context(self._value(changed))
        revoked_context = self._render_context(previously_saved)
        for context in (edited_context, revoked_context):
            self.assertEqual(
                context, {"title": "几何", "caption": "观察纸片", "frame_document": "", "source": ""}
            )

    def test_invalid_unicode_in_stored_source_only_renders_fallback(self):
        context = self._render_context(self._value(SAMPLE + "\ud800"))
        self.assertEqual(context["frame_document"], "")
        self.assertEqual(context["source"], "")

    def test_only_static_text_is_indexed_and_picker_preview_is_disabled(self):
        value = self._value()
        extracted = self.block.extract_text(value)
        self.assertEqual(extracted.plain_text, "几何\n观察纸片")
        self.assertEqual(extracted.logical_segments, ["几何", "观察纸片"])
        self.assertNotIn("纸片练习", " ".join(self.block.get_searchable_content(value)))
        self.assertEqual(self.block.extract_media_refs(value), [])
        self.assertIs(self.block.is_previewable, False)

    def test_wagtail_render_basic_marks_only_the_rendered_template_safe(self):
        with patch.object(self.module, "render_to_string", return_value="<figure></figure>"):
            output = self.block.render(self._value())
        self.assertEqual(output, "<figure></figure>")
        self.assertIsInstance(output, SafeData)

    def test_runtime_prefix_extends_csp_without_weakening_isolation_and_rejects_injection(self):
        with self._approve(SAMPLE), override_settings(MYBLOG_HTML_EMBED_RUNTIME_URL="/embed-runtime/"):
            ctx = self._render_context(self._value())
        doc = ctx["frame_document"]
        self.assertIn("script-src 'unsafe-inline' http://testserver/embed-runtime/;", doc)
        self.assertIn("style-src 'unsafe-inline' http://testserver/embed-runtime/;", doc)
        self.assertIn("connect-src 'none';", doc)
        self.assertIn("base-uri 'none'; form-action 'none';", doc)

        # Malformed or injection-like values fail closed to the strict default CSP.
        for bad in (
            "https://evil.example/a; script-src *",
            "javascript:alert(1)",
            "//evil.example/embed-runtime/",
            "http://192.168.20.5:6060/embed-runtime/?x=1",
        ):
            with self._approve(SAMPLE), override_settings(MYBLOG_HTML_EMBED_RUNTIME_URL=bad):
                ctx = self._render_context(self._value())
            self.assertIn(self.module._CSP_META, ctx["frame_document"])
