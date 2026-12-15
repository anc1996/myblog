from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from requests import ConnectionError, Response

from tools.markdown_import.cli import main
from tools.markdown_import.client import MarkdownImportClient
from tools.markdown_import.gui import validate_gui_html_embed_guardrails
from tools.markdown_import.scanner import scan_markdown_source


HTML_SOURCE = "\ufeff<!doctype html>\r\n<p>私有演示源码</p>\r\n"
FENCE = "```html-embed\n./demo.html\n```\n"
JOB_ID = "11111111-1111-4111-8111-111111111111"
REPLACEMENT_ID = "22222222-2222-4222-8222-222222222222"
JOB = {"job_id": JOB_ID, "status": "uploading", "created": True, "assets": [], "page_id": None}
DRAFT = {
    "job_id": JOB_ID,
    "status": "draft_created",
    "page_id": 4,
    "revision_id": 5,
    "edit_url": "/admin/pages/4/edit/",
}


def response(data, status=200):
    result = Response()
    result.status_code = status
    result.encoding = "utf-8"
    result._content = (data if isinstance(data, str) else json.dumps(data)).encode("utf-8")
    return result


class MarkdownHtmlEmbedClientTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.markdown = self.root / "note.md"
        self.html = self.root / "demo.html"
        self.html.write_bytes(HTML_SOURCE.encode("utf-8"))
        self.client = MarkdownImportClient("https://example.invalid")
        self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("real transport")))
        self.post = self.enterContext(patch("tools.markdown_import.client.requests.post"))
        self.get = self.enterContext(patch("tools.markdown_import.client.requests.get"))

    def import_markdown(self, text, **kwargs):
        self.markdown.write_text(text, encoding="utf-8")
        scanned = scan_markdown_source(self.markdown, offline_html_embeds=True)
        return self.client.import_source(type_key="blog_page", parent_id=1, scanned=scanned, **kwargs)

    def test_opt_in_sends_unchanged_unique_sources_and_counts_repeated_fences(self):
        markdown = FENCE + "\n```html-embed\nsecond.html\n```\n\n" + FENCE
        second = "<p>second</p>"
        (self.root / "second.html").write_text(second, encoding="utf-8")
        self.post.side_effect = [
            response({"errors": [], "html_embed_count": 3, "plan_token": "plan"}),
            response(JOB, 201),
            response(DRAFT),
        ]

        result = self.import_markdown(markdown, allow_html_embeds=True)

        preflight, create, commit = self.post.call_args_list
        self.assertTrue(preflight.args[0].endswith("/preflight/"))
        self.assertTrue(create.args[0].endswith("/jobs/"))
        self.assertTrue(commit.args[0].endswith(f"/jobs/{JOB_ID}/commit/"))
        for call in (preflight, create):
            payload = call.kwargs["json"]
            self.assertEqual(payload["markdown"], markdown)
            self.assertEqual(list(payload["html_sources"].items()), [("demo.html", HTML_SOURCE), ("second.html", second)])
            self.assertEqual(payload["assets"], [])
            self.assertNotIn(HTML_SOURCE, repr({k: v for k, v in payload.items() if k != "html_sources"}))
            self.assertFalse(call.kwargs["allow_redirects"])
        self.assertEqual(create.kwargs["json"]["plan_token"], "plan")
        self.assertNotIn("json", commit.kwargs)
        self.assertEqual(result["revision_id"], 5)
        checkpoint = (self.root / ".note.md.markdown-import-session.json").read_text(encoding="utf-8")
        self.assertNotIn("私有演示源码", checkpoint)
        self.assertNotIn("html_sources", checkpoint)

    def test_default_refuses_even_a_prepared_document(self):
        with self.assertRaisesRegex(RuntimeError, "html-embed"):
            self.import_markdown(FENCE)
        self.post.assert_not_called()

    def test_opt_in_requires_at_least_one_prepared_embed(self):
        self.post.return_value = response({"errors": [], "plan_token": "legacy"})
        with self.assertRaisesRegex(RuntimeError, "html-embed"):
            self.import_markdown("# 选错了文件\n", allow_html_embeds=True)
        self.post.assert_not_called()

    def test_opt_in_still_refuses_scan_errors_and_ordinary_path_blockers(self):
        for tail in ("```html-embed\nmissing.html\n```\n", "![blocked](../outside.png)\n", "![missing](missing.png)\n"):
            with self.subTest(tail=tail), self.assertRaises(RuntimeError):
                self.import_markdown(FENCE + "\n" + tail, allow_html_embeds=True)
        self.post.assert_not_called()

    def test_document_attachment_is_still_uploaded_in_ordinary_flow(self):
        ordinary_content = b"ordinary attachment bytes"
        (self.root / "ref.pdf").write_bytes(ordinary_content)
        uploads = []

        def reply(url, **kwargs):
            if url.endswith("/preflight/"):
                return response({"errors": [], "plan_token": "plan"})
            if url.endswith("/assets/"):
                filename, file = kwargs["files"]["file"]
                uploads.append((kwargs["data"]["asset_key"], filename, file.read()))
                self.assertNotIn("json", kwargs)
                return response({"asset_key": "ref.pdf"})
            if url.endswith("/jobs/"):
                self.assertEqual([a["asset_key"] for a in kwargs["json"]["assets"]], ["ref.pdf"])
                return response(JOB, 201)
            return response(DRAFT)

        self.post.side_effect = reply

        result = self.import_markdown("# 普通文章\n\n[下载](ref.pdf)\n")

        self.assertEqual(uploads, [("ref.pdf", "ref.pdf", ordinary_content)])
        self.assertEqual(result["page_id"], 4)

    def test_embed_source_cannot_also_be_an_ordinary_attachment(self):
        alias = self.root / "linked.png"
        alias.hardlink_to(self.html)
        with self.assertRaisesRegex(RuntimeError, "源码不可"):
            self.import_markdown(FENCE + "\n![图片](linked.png)\n", allow_html_embeds=True)
        self.post.assert_not_called()

    def test_mixed_html_import_refuses_non_image_before_any_request(self):
        (self.root / "ref.pdf").write_bytes(b"ordinary attachment bytes")
        (self.root / "ref.png").write_bytes(b"image bytes")
        markdown = FENCE + "\n![图片](ref.png)\n\n[下载](ref.pdf)\n"
        self.post.return_value = response({"errors": [{"message": "server-side rejection is too late"}]})
        with self.assertRaisesRegex(RuntimeError, "仅支持图片"):
            self.import_markdown(markdown, allow_html_embeds=True)
        self.post.assert_not_called()

    def test_legacy_or_malformed_acknowledgment_never_creates_a_job(self):
        for fields in ({}, *({"html_embed_count": value} for value in (None, 0, -1, True, 1.0, "1", 2))):
            with self.subTest(fields=fields):
                self.post.reset_mock()
                self.post.return_value = response({"errors": [], "plan_token": "plan", **fields})
                with self.assertRaisesRegex(RuntimeError, "html_embed_count"):
                    self.import_markdown(FENCE, allow_html_embeds=True)
                self.post.assert_called_once()
                self.assertTrue(self.post.call_args.args[0].endswith("/preflight/"))
                self.assertFalse((self.root / ".note.md.markdown-import-session.json").exists())

    def test_matching_count_does_not_override_preflight_errors_or_missing_plan(self):
        for errors, token in (([{"message": HTML_SOURCE}], "plan"), ([], "")):
            with self.subTest(has_errors=bool(errors)):
                self.post.reset_mock()
                self.post.return_value = response({"errors": errors, "html_embed_count": 1, "plan_token": token})
                with self.assertRaises(RuntimeError) as raised:
                    self.import_markdown(FENCE, allow_html_embeds=True)
                self.assertNotIn("私有演示源码", str(raised.exception))
                self.post.assert_called_once()

    def test_error_diagnostics_never_echo_response_or_transport_details(self):
        ack = response({"errors": [], "html_embed_count": 1, "plan_token": "plan"})
        for failure in (
            response(HTML_SOURCE, 500),
            response({"code": "invalid", "message": HTML_SOURCE}, 422),
            response(HTML_SOURCE, 200),
            response({"html_embed_count": 1, "plan_token": "plan"}, 307),
            ConnectionError(HTML_SOURCE),
        ):
            for stage in ([], [ack], [ack, response(JOB, 201)]):
                with self.subTest(status=getattr(failure, "status_code", None), completed=len(stage)):
                    (self.root / ".note.md.markdown-import-session.json").unlink(missing_ok=True)
                    self.post.reset_mock()
                    self.post.side_effect = [*stage, failure]
                    with self.assertRaises(RuntimeError) as raised:
                        self.import_markdown(FENCE, allow_html_embeds=True)
                    self.assertNotIn("私有演示源码", str(raised.exception))
                    self.assertIsNone(raised.exception.__context__)
                    self.assertEqual(self.post.call_count, len(stage) + 1)

    def test_ordinary_import_does_not_send_new_fields_or_require_acknowledgment(self):
        self.post.side_effect = [response({"errors": [], "plan_token": "legacy"}), response(JOB, 201), response(DRAFT)]

        result = self.import_markdown("# 普通文章\n")

        preflight, create, _ = self.post.call_args_list
        for call in (preflight, create):
            self.assertNotIn("html_sources", call.kwargs["json"])
            self.assertFalse(call.kwargs["allow_redirects"])
        self.assertEqual(create.kwargs["json"]["plan_token"], "legacy")
        self.assertEqual(result["status"], "draft_created")

    def run_cli(self, text, *flags, url="http://192.168.20.5:8123"):
        self.markdown.write_text(text, encoding="utf-8")
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                status = main([
                    "import", str(self.markdown), "--url", url, "--token", "test-token",
                    "--type", "blog_page", "--parent", "1", *flags,
                ])
            except SystemExit as exc:
                status = exc.code
        return status, stdout.getvalue(), stderr.getvalue()

    def test_ordinary_cli_still_uses_legacy_flow_and_ai(self):
        self.post.side_effect = [
            response({"suggestions": {"title": "AI title"}, "warnings": []}),
            response({"errors": [], "plan_token": "legacy"}),
            response(JOB, 201),
            response(DRAFT),
        ]
        status, out, _ = self.run_cli("# 普通文章\n", "--ai", url="https://example.invalid")
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out)["status"], "draft_created")
        ai, preflight, create, _ = self.post.call_args_list
        self.assertTrue(ai.args[0].endswith("/ai/suggest/"))
        for call in (preflight, create):
            self.assertNotIn("html_sources", call.kwargs["json"])
            self.assertEqual(call.kwargs["json"]["edits"]["title"], "AI title")

    def test_cli_refuses_non_lan_addresses_and_non_opted_in_lan_http(self):
        for url, extra in (
            ("https://myblog.example:8123", ()),
            ("http://8.8.8.8:8123", ("--allow-insecure-http",)),
            ("http://192.0.2.1:8123", ("--allow-insecure-http",)),
            ("http://127.0.0.1:8123", ("--allow-insecure-http",)),
            ("http://192.168.20.5", ("--allow-insecure-http",)),
            ("http://user@192.168.20.5:8123", ("--allow-insecure-http",)),
            ("http://192.168.20.5:8123", ()),
        ):
            with self.subTest(url=url, extra=extra):
                status, _, err = self.run_cli(FENCE, "--allow-html-embeds", *extra, url=url)
                self.assertNotEqual(status, 0)
                self.assertIn("内网", err)
        self.post.assert_not_called()

    def test_cli_html_opt_in_refuses_ai_before_any_request(self):
        status, _, err = self.run_cli(FENCE, "--allow-html-embeds", "--allow-insecure-http", "--ai")
        self.assertNotEqual(status, 0)
        self.assertIn("--ai", err)
        self.post.assert_not_called()

    def test_cli_html_opt_in_refuses_cover_flag_and_points_to_front_matter(self):
        status, _, err = self.run_cli(FENCE, "--allow-html-embeds", "--allow-insecure-http", "--cover", "missing.png")
        self.assertNotEqual(status, 0)
        self.assertIn("--cover", err)
        self.assertIn("Front Matter", err)
        self.post.assert_not_called()

    def test_front_matter_cover_remains_an_image_in_html_preflight(self):
        (self.root / "cover.png").write_bytes(b"image bytes")
        self.post.return_value = response({"errors": [{"message": "test rejects after preflight"}]})
        status, _, _ = self.run_cli(
            "---\ntitle: Test\ncover: cover.png\n---\n\n" + FENCE,
            "--allow-html-embeds", "--allow-insecure-http",
        )
        self.assertNotEqual(status, 0)
        self.post.assert_called_once()
        self.assertTrue(self.post.call_args.args[0].endswith("/preflight/"))
        self.assertEqual(
            [(asset["asset_key"], asset["media_type"]) for asset in self.post.call_args.kwargs["json"]["assets"]],
            [("cover.png", "image")],
        )

    def test_no_resume_can_only_be_used_with_html_opt_in(self):
        status, _, err = self.run_cli("# 普通文章\n", "--no-resume", url="https://example.invalid")
        self.assertNotEqual(status, 0)
        self.assertIn("--allow-html-embeds", err)
        self.post.assert_not_called()

    def test_legacy_html_checkpoint_with_job_id_resumes_without_creating_a_job(self):
        self.post.side_effect = [
            response({"errors": [], "html_embed_count": 1, "plan_token": "plan"}),
            response(JOB, 201),
            response(DRAFT),
        ]
        self.import_markdown(FENCE, allow_html_embeds=True)
        cp_path = self.root / ".note.md.markdown-import-session.json"
        cp = json.loads(cp_path.read_text(encoding="utf-8"))
        legacy_keys = {"html_input_digest", "job_id", "idempotency_key", "page_id", "type_key", "parent_id", "status"}
        cp_path.write_text(json.dumps({k: cp[k] for k in legacy_keys}), encoding="utf-8")
        self.get.return_value = response({**JOB, **DRAFT})
        self.post.reset_mock()
        self.post.side_effect = [response(DRAFT)]
        self.assertEqual(self.import_markdown(FENCE, allow_html_embeds=True)["page_id"], DRAFT["page_id"])
        self.assertTrue(self.post.call_args.args[0].endswith(f"/jobs/{JOB_ID}/commit/"))
        self.post.assert_called_once()
        self.get.assert_called_once()

    def test_cli_legacy_ack_never_creates_job(self):
        self.post.return_value = response({"errors": [], "plan_token": "legacy"})
        status, _, err = self.run_cli(FENCE, "--allow-html-embeds", "--allow-insecure-http")
        self.assertNotEqual(status, 0)
        self.assertIn("html_embed_count", err)
        self.post.assert_called_once()
        self.assertTrue(self.post.call_args.args[0].endswith("/preflight/"))
        self.assertFalse((self.root / ".note.md.markdown-import-session.json").exists())

    def test_mixed_cli_requires_literal_media_capability_and_clean_preflight(self):
        (self.root / "ref.png").write_bytes(b"image bytes")
        for extra in (
            {}, {"html_embed_media_supported": False}, {"html_embed_media_supported": 1},
            {"html_embed_media_supported": "true"},
            {"html_embed_media_supported": True, "errors": [{"message": HTML_SOURCE}]},
        ):
            with self.subTest(capability=extra.get("html_embed_media_supported")):
                self.post.reset_mock()
                self.post.return_value = response({"errors": [], "html_embed_count": 1, "plan_token": "plan", **extra})
                status, out, err = self.run_cli(
                    FENCE + "\n![image](ref.png)\n", "--allow-html-embeds", "--allow-insecure-http",
                )
                self.assertNotEqual(status, 0)
                self.assertIn("预检", err)
                self.assertNotIn("私有演示源码", out + err)
                self.post.assert_called_once()
                self.assertTrue(self.post.call_args.args[0].endswith("/preflight/"))
                self.assertFalse((self.root / ".note.md.markdown-import-session.json").exists())

    def test_python_opt_in_with_images_also_requires_media_capability(self):
        (self.root / "ref.png").write_bytes(b"image bytes")
        self.post.return_value = response({"errors": [], "html_embed_count": 1, "plan_token": "plan"})
        with self.assertRaisesRegex(RuntimeError, "html_embed_media_supported"):
            self.import_markdown(FENCE + "\n![image](ref.png)\n", allow_html_embeds=True)
        self.post.assert_called_once()

    def test_html_checkpoint_is_not_reused_for_changed_source_or_destination(self):
        keys = []
        for host, html in (
            ("192.168.20.5", HTML_SOURCE),
            ("192.168.20.5", "<p>Updated</p>"),
            ("192.168.20.6", "<p>Updated</p>"),
        ):
            self.html.write_bytes(html.encode("utf-8"))
            self.post.reset_mock()
            self.post.side_effect = [
                response({"errors": [], "html_embed_count": 1, "plan_token": "plan"}),
                response(JOB, 201),
                response(DRAFT),
            ]
            status, _, _ = self.run_cli(FENCE, "--allow-html-embeds", url=f"https://{host}:8123")
            self.assertEqual(status, 0)
            keys.append(self.post.call_args_list[1].kwargs["headers"]["Idempotency-Key"])
        self.assertEqual(len(set(keys)), 3)

    def test_cli_failed_resume_never_falls_back_without_explicit_no_resume(self):
        flags = ("--allow-html-embeds", "--allow-insecure-http")
        ack = response({"errors": [], "html_embed_count": 1, "plan_token": "plan"})
        self.post.side_effect = [ack, response(JOB, 201), response(DRAFT)]
        self.assertEqual(self.run_cli(FENCE, *flags)[0], 0)
        old_key = self.post.call_args_list[1].kwargs["headers"]["Idempotency-Key"]

        for error, http_status in (("job_expired", 409), ("job_aborted", 409), ("permission_denied", 403)):
            with self.subTest(error=error):
                self.post.reset_mock()
                self.get.reset_mock()
                self.get.return_value = response({**JOB, **DRAFT})
                self.post.side_effect = [response({"code": error}, http_status)]
                self.assertNotEqual(self.run_cli(FENCE, *flags)[0], 0)
                self.get.assert_called_once()
                self.post.assert_called_once()
                self.assertTrue(self.post.call_args.args[0].endswith(f"/jobs/{JOB_ID}/commit/"))
                checkpoint = json.loads((self.root / ".note.md.markdown-import-session.json").read_text(encoding="utf-8"))
                self.assertEqual(checkpoint["idempotency_key"], old_key)

        self.post.reset_mock()
        self.post.side_effect = [
            ack, response({**JOB, "job_id": REPLACEMENT_ID}, 201),
            response({**DRAFT, "job_id": REPLACEMENT_ID}),
        ]
        self.assertEqual(self.run_cli(FENCE, *flags, "--no-resume")[0], 0)
        new_key = self.post.call_args_list[1].kwargs["headers"]["Idempotency-Key"]
        self.assertNotEqual(new_key, old_key)
        self.assertTrue(self.post.call_args.args[0].endswith(f"/jobs/{REPLACEMENT_ID}/commit/"))
        checkpoint = json.loads((self.root / ".note.md.markdown-import-session.json").read_text(encoding="utf-8"))
        self.assertEqual(checkpoint["idempotency_key"], new_key)

    def test_cli_resumes_129_referenced_images_on_one_job_and_does_not_print_source(self):
        names = [f"ref-{i:03}.png" for i in range(129)]
        for name in [*names, "unreferenced.png"]:
            (self.root / name).write_bytes(name.encode())
        markdown = FENCE + "\n" + "\n\n".join(f"![image]({name})" for name in names)
        uploaded = []
        keys = []
        steps = []
        lost_upload = False

        def job_detail(url, **kwargs):
            self.assertTrue(url.endswith(f"/jobs/{JOB_ID}/"))
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(kwargs["proxies"], {"no_proxy": "*"})
            return response({**JOB, "assets": [{"asset_key": name, "uploaded": True} for name in uploaded]})

        def reply(url, **kwargs):
            nonlocal lost_upload
            step = url.split("/api/markdown-import/")[1]
            steps.append(step)
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(kwargs["proxies"], {"no_proxy": "*"})
            if step in ("preflight/", "jobs/"):
                payload = kwargs["json"]
                self.assertEqual(payload["html_sources"], {"demo.html": HTML_SOURCE})
                self.assertEqual([a["asset_key"] for a in payload["assets"]], names)
            if step == "preflight/":
                return response({
                    "errors": [], "html_embed_count": 1, "plan_token": "plan",
                    "html_embed_media_supported": True, "publish_blockers": [{"message": HTML_SOURCE}],
                })
            if step == "jobs/":
                self.assertEqual(payload["plan_token"], "plan")
                keys.append(kwargs["headers"]["Idempotency-Key"])
                return response({
                    **JOB,
                    "created": len(keys) == 1,
                    "assets": [{"asset_key": name, "uploaded": True} for name in uploaded],
                }, 201 if len(keys) == 1 else 200)
            if step == f"jobs/{JOB_ID}/assets/":
                name, stream = kwargs["files"]["file"]
                self.assertEqual(kwargs["data"], {"asset_key": name})
                self.assertEqual(stream.read(), name.encode())
                self.assertNotIn("json", kwargs)
                if not lost_upload and len(uploaded) == 2:
                    lost_upload = True
                    raise ConnectionError(HTML_SOURCE)
                uploaded.append(name)
                return response({"asset_key": name})
            self.assertEqual(step, f"jobs/{JOB_ID}/commit/")
            return response({**DRAFT, "html_sources": {"demo.html": HTML_SOURCE}})

        self.post.side_effect = reply
        self.get.side_effect = job_detail
        flags = ("--allow-html-embeds", "--allow-insecure-http")
        status, failed_out, failed_err = self.run_cli(markdown, *flags)
        self.assertNotEqual(status, 0)
        self.assertEqual(uploaded, names[:2])
        status, out, err = self.run_cli(markdown, *flags)
        self.assertEqual(status, 0)
        self.assertEqual(uploaded, names)
        self.assertEqual(len(keys), 1)
        self.get.assert_called_once()
        self.assertEqual(steps.count("preflight/"), 1)
        self.assertEqual(steps.count(f"jobs/{JOB_ID}/commit/"), 1)
        self.assertEqual(json.loads(out)["status"], "draft_created")
        self.assertEqual(json.loads(out)["edit_full_url"], "http://192.168.20.5:8123/admin/pages/4/edit/")
        checkpoint = (self.root / ".note.md.markdown-import-session.json").read_text(encoding="utf-8")
        for secret in ("私有演示源码", "html_sources", "test-token"):
            self.assertNotIn(secret, failed_out + failed_err + out + err + checkpoint)

    def test_preflight_opt_in_sends_html_sources_and_default_still_refuses(self):
        self.markdown.write_text(FENCE, encoding="utf-8")
        scanned = scan_markdown_source(self.markdown, offline_html_embeds=True)
        with self.assertRaisesRegex(RuntimeError, "html-embed"):
            self.client.preflight(type_key="blog_page", parent_id=1, scanned=scanned)
        self.post.assert_not_called()

        self.post.return_value = response({"errors": [], "html_embed_count": 1, "plan_token": "plan"})
        pre = self.client.preflight(type_key="blog_page", parent_id=1, scanned=scanned, allow_html_embeds=True)
        self.assertEqual(pre["html_embed_count"], 1)
        self.post.assert_called_once()
        call = self.post.call_args
        self.assertTrue(call.args[0].endswith("/preflight/"))
        self.assertFalse(call.kwargs["allow_redirects"])
        self.assertEqual(call.kwargs["proxies"], {"no_proxy": "*"})
        self.assertEqual(call.kwargs["json"]["html_sources"], {"demo.html": HTML_SOURCE})

    def test_gui_html_embed_guardrails_and_spec_hiddenimport(self):
        self.assertIsNone(validate_gui_html_embed_guardrails(allow_html_embeds=False, use_ai=True, has_cover_override=True))
        self.assertIsNotNone(validate_gui_html_embed_guardrails(allow_html_embeds=False, no_resume=True))
        self.assertIsNotNone(validate_gui_html_embed_guardrails(allow_html_embeds=True, use_ai=True))
        self.assertIsNotNone(validate_gui_html_embed_guardrails(allow_html_embeds=True, has_cover_override=True))
        self.assertIsNone(validate_gui_html_embed_guardrails(allow_html_embeds=True, no_resume=True))
        spec_text = Path("tools/markdown_import_gui.spec").read_text(encoding="utf-8")
        self.assertIn('"markdown_import.html_embed"', spec_text)
