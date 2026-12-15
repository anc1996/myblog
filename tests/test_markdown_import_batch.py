from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from requests import Response, Timeout

from tools.markdown_import.batch import BatchItemResult, ImportBatch, ImportState
from tools.markdown_import.cli import main
from tools.markdown_import.client import MarkdownImportClient, sanitize_base_url, sanitize_text


JOB_ID = "4b3e71f6-0e7b-4d42-8f71-8beeb9939495"
JOB = {"job_id": JOB_ID, "status": "ready", "assets": [], "created": True}
RECEIPT = {"job_id": JOB_ID, "status": "draft_created", "page_id": 7, "revision_id": 3, "edit_url": "/admin/pages/7/edit/"}
PREFLIGHT = {"errors": [], "plan_token": "private-preflight"}
TARGET = {"type_key": "blog_page", "parent_id": 2}
SECRET = 'Bearer mdimp_private Cookie: cookie-secret PAIR-01020304-11223344 <p>html-source</p>'


def response(data, status=200):
    reply = Response()
    reply.status_code = status
    reply.encoding = "utf-8"
    reply._content = json.dumps(data).encode("utf-8")
    return reply


class MarkdownImportBatchTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "note.md"
        self.path.write_text("# Note\n\nOriginal body", encoding="utf-8")
        self.marker = root / ".note.md.markdown-import-session.json"
        self.client = MarkdownImportClient("https://EXAMPLE.invalid:443/", token="test-token")
        self.row = BatchItemResult(str(self.path), "Note")
        self.post = self.enterContext(patch("tools.markdown_import.client.requests.post"))
        self.get = self.enterContext(patch("tools.markdown_import.client.requests.get"))

    def test_summary_and_path_keyed_update(self):
        batch = ImportBatch(
            BatchItemResult(str(self.path.with_name(f"{state.value}.md")), state.value, state=state, retryable=True)
            for state in ImportState
        )
        self.assertEqual(batch.summary(), dict(total=5, pending=1, running=1, succeeded=1, failed=1, unknown=1, retryable_failed=1))
        self.assertEqual([i.display_name for i in batch.retry_targets()], ["failed"])
        self.assertEqual([i.display_name for i in batch.unknown_targets()], ["unknown"])
        old = self.path.with_name("unknown.md")
        alias = old.parent / "." / old.name
        updated = replace(batch.get(old), source_path=str(alias), state=ImportState.SUCCEEDED)
        self.assertIs(batch.update_result(updated), batch.get(old))
        self.assertEqual(batch.summary()["total"], 5)
        self.assertEqual(batch.summary()["succeeded"], 2)

    def test_atomic_checkpoint_before_create_and_commit(self):
        edits = {"title": "private title", "tags": ["important"]}

        def post(url, **kw):
            if url.endswith("/preflight/"):
                self.assertFalse(self.marker.exists())
                self.assertEqual(kw["json"]["edits"], edits)
                return response(PREFLIGHT)
            cp = json.loads(self.marker.read_text(encoding="utf-8"))
            if url.endswith("/jobs/"):
                self.assertEqual(cp["stage"], "create_job")
                self.assertNotIn("job_id", cp)
                self.assertEqual(cp["idempotency_key"], kw["headers"]["Idempotency-Key"])
                self.assertEqual(len(cp["input_digest"]), 64)
                return response(JOB, 201)
            self.assertEqual((cp["stage"], cp["job_id"]), ("commit", JOB_ID))
            return response(RECEIPT)

        self.post.side_effect = post
        result = self.client.import_item(self.row, **TARGET, edits=edits)
        self.assertEqual(result.state, ImportState.SUCCEEDED)
        self.assertEqual(result.draft_url, "https://example.invalid/admin/pages/7/edit/")
        cp_text = self.marker.read_text(encoding="utf-8")
        cp = json.loads(cp_text)
        self.assertEqual((cp["page_id"], cp["revision_id"], cp["draft_url"]), (7, 3, result.draft_url))
        for secret in ("private title", "private-preflight", "Original body", "test-token", "edits"):
            self.assertNotIn(secret, cp_text)
        edits["tags"].append("changed")
        self.assertEqual(result.frozen_edits["tags"], ["important"])

    def test_checkpoint_replace_failure_stops_before_create(self):
        self.post.return_value = response(PREFLIGHT)
        with patch("tools.markdown_import.client.os.replace", side_effect=OSError(SECRET)):
            result = self.client.import_item(self.row, **TARGET)
        self.assertEqual((result.state, result.error_code, result.retryable), (ImportState.FAILED, "checkpoint_write_failed", True))
        self.assertNotIn(SECRET, result.safe_reason)
        self.assertFalse(result.idempotency_key)
        self.post.assert_called_once()
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_create_without_receipt_reuses_frozen_input_and_key(self):
        edits = {"title": "AI first title", "tags": ["initial tag"]}
        self.post.side_effect = [response(PREFLIGHT), Timeout(SECRET)]
        result = self.client.import_item(self.row, **TARGET, edits=edits)
        self.assertEqual((result.state, result.stage, result.job_id), (ImportState.UNKNOWN, "create_job", ""))
        self.assertNotIn(SECRET, result.safe_reason)
        key = result.idempotency_key
        self.assertEqual(self.client.load_item(self.path).idempotency_key, key)
        edits["tags"].append("new")
        self.post.reset_mock()
        self.post.side_effect = [response(PREFLIGHT), response(JOB)]
        self.get.return_value = response(JOB)
        result = self.client.reconcile_item(result)
        self.assertEqual((result.state, result.retryable, result.job_id), (ImportState.FAILED, True, JOB_ID))
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.post.call_args.kwargs["headers"]["Idempotency-Key"], key)
        self.assertEqual(self.post.call_args.kwargs["json"]["edits"]["tags"], ["initial tag"])
        self.post.reset_mock()
        self.post.side_effect = [response(RECEIPT)]
        done = self.client.import_item(result, **TARGET)
        self.assertEqual((done.state, done.idempotency_key), (ImportState.SUCCEEDED, key))
        self.assertTrue(self.post.call_args.args[0].endswith("/commit/"))
        self.post.assert_called_once()

    def test_reconcile_changed_content_credential_or_server_conflict_never_rekeys(self):
        self.post.side_effect = [response(PREFLIGHT), Timeout()]
        unknown = self.client.import_item(self.row, **TARGET)
        self.post.reset_mock()
        self.path.write_text("Changed", encoding="utf-8")
        changed = self.client.reconcile_item(unknown)
        self.assertEqual((changed.state, changed.retryable, changed.error_code), (ImportState.FAILED, False, "input_changed"))
        self.path.write_text("# Note\n\nOriginal body", encoding="utf-8")
        other = MarkdownImportClient(self.client.site_url, token="other-credential")
        self.assertEqual(other.reconcile_item(unknown).state, ImportState.UNKNOWN)
        self.post.assert_not_called()
        self.get.assert_not_called()
        self.post.side_effect = [response(PREFLIGHT), response({"code": "idempotency_conflict", "message": SECRET}, 409)]
        conflict = self.client.reconcile_item(unknown)
        self.assertEqual((conflict.state, conflict.retryable, conflict.error_code), (ImportState.FAILED, False, "idempotency_conflict"))
        self.assertEqual(self.post.call_args.kwargs["headers"]["Idempotency-Key"], unknown.idempotency_key)

    def test_commit_ambiguity_and_reconcile_without_an_entry(self):
        for reply in (Timeout(SECRET), response({"message": SECRET}, 503), response({"status": "draft_created"})):
            with self.subTest(reply=type(reply).__name__):
                self.marker.unlink(missing_ok=True)
                self.post.side_effect = [response(PREFLIGHT), response(JOB, 201), reply]
                row = self.client.import_item(self.row, **TARGET)
                self.assertEqual((row.state, row.stage, row.job_id), (ImportState.UNKNOWN, "commit", JOB_ID))
        self.get.return_value = response({**JOB, **RECEIPT})
        self.post.reset_mock()
        self.post.side_effect = [response({"code": "permission_denied", "message": SECRET}, 403)]
        row = self.client.reconcile_item(row)
        self.assertEqual((row.state, row.page_id, row.revision_id, row.draft_url), (ImportState.SUCCEEDED, 7, 3, ""))
        self.assertIn("入口暂不可用", row.safe_hint)
        self.post.assert_called_once()
        self.assertTrue(self.post.call_args.args[0].endswith(f"/jobs/{JOB_ID}/commit/"))
        self.get.side_effect = Timeout()
        confirmed = self.client.reconcile_item(row)
        self.assertEqual((confirmed.state, confirmed.page_id, confirmed.revision_id), (ImportState.SUCCEEDED, 7, 3))

    def test_retry_rejects_changed_target_edits_or_attachment_without_requests(self):
        attachment = self.path.with_name("ref.pdf")
        attachment.write_bytes(b"first")
        self.path.write_text("# Note\n\n[PDF](ref.pdf)", encoding="utf-8")
        self.post.side_effect = [response(PREFLIGHT), response({**JOB, "status": "uploading"}, 201), Timeout()]
        failed = self.client.import_item(self.row, **TARGET, edits={"title": "Frozen"})
        self.assertEqual((failed.state, failed.retryable), (ImportState.FAILED, True))
        self.post.reset_mock()
        for options, edits in (({**TARGET, "parent_id": 3}, None), (TARGET, {"title": "Regenerated"})):
            blocked = self.client.import_item(failed, **options, edits=edits)
            self.assertEqual((blocked.state, blocked.retryable, blocked.error_code), (ImportState.FAILED, False, "input_changed"))
        attachment.write_bytes(b"other")  # Same length; the content digest must still change.
        blocked = self.client.import_item(failed, **TARGET)
        self.assertEqual((blocked.retryable, blocked.error_code, blocked.idempotency_key),
                         (False, "input_changed", failed.idempotency_key))
        self.post.assert_not_called()
        self.get.assert_not_called()

    def test_query_ambiguity_never_commits(self):
        row = replace(self.row, state=ImportState.UNKNOWN, job_id=JOB_ID)
        for reply in (
            response({**JOB, "status": "preparing"}),
            response({**JOB, "status": "draft_created", "page_id": True, "revision_id": 3}),
            response({}, 403), response({}, 404), Timeout(SECRET),
        ):
            with self.subTest(reply=type(reply).__name__):
                self.get.side_effect = [reply]
                result = self.client.reconcile_item(row)
                self.assertEqual((result.state, result.retryable, result.job_id), (ImportState.UNKNOWN, False, JOB_ID))
        self.post.assert_not_called()

    def test_preview_only_entry_and_query_string_rejection(self):
        row = replace(self.row, state=ImportState.UNKNOWN, job_id=JOB_ID)
        self.get.return_value = response({**JOB, **RECEIPT})
        preview = "/admin/pages/7/view_draft/"
        self.post.side_effect = [
            response({**RECEIPT, "edit_url": preview + "?token=private-query", "preview_url": preview}),
            response({**RECEIPT, "edit_url": preview, "preview_url": preview}),
        ]
        self.assertFalse(self.client.reconcile_item(row).draft_url)
        result = self.client.reconcile_item(row)
        self.assertEqual(result.draft_url, f"https://example.invalid{preview}")
        self.assertTrue(result.preview_only)

    def test_cli_diagnostics_and_opt_in_pair_token_delivery(self):
        out, err = StringIO(), StringIO()
        token = f"mdimp_{'A' * 43}"
        pair = ["pair", "--url", "https://example.invalid", "--code", "PAIR-01020304-11223344"]
        self.post.side_effect = [
            response({"code": SECRET, "message": SECRET}, 500),
            response({"token": token, "prefix": token[:16], "unrelated": SECRET}),
        ]
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["import", str(self.path), "--url", "https://example.invalid",
                                   "--token", token, "--type", "blog_page", "--parent", "2"]), 1)
            self.assertEqual(main(pair), 1)
            self.assertEqual(main([*pair, "--show-token"]), 0)
        self.assertEqual(json.loads(out.getvalue()), {"token": token})
        self.assertNotIn("mdimp_", err.getvalue())
        self.assertNotIn("PAIR-01020304", err.getvalue())
        self.assertNotIn("html-source", err.getvalue())
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(sanitize_base_url("https://user:pass@EXAMPLE.invalid:443?token=secret#anchor"), "https://example.invalid")
        self.assertNotIn("cookie-secret", sanitize_text(SECRET))
