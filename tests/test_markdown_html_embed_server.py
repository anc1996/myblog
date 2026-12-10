"""Offline DEV import contract: real parser/block and isolated persistence boundaries."""

import base64
from contextlib import contextmanager, nullcontext
from hashlib import sha256
import json
from types import MethodType, SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from wagtail import blocks

from blog.adapters import BlogPageAdapter
from blog.import_adapter import BlogPageImportAdapter
from blog.models import BlogPage
from content_blocks.blocks import CustomMarkdownBlock, interactive_html
from discovery.feeds import SafeAtom1Feed, SafeRss2Feed
from markdown_import import services, views
from markdown_import.models import ImportJobStatus


HTML = "<!doctype html>\n<html><head><title>Sample</title></head><body><p>纸片</p></body></html>\n"
FENCE = "```html-embed\n{filename}\n```\n"


@override_settings(
    DEBUG=True, MYBLOG_HTML_EMBED_IMPORT_ENABLED=True, MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED=False,
    STORAGES={
        "default": {"BACKEND": "media_library.storage.ControlledFileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
class MarkdownHtmlEmbedServerTests(SimpleTestCase):
    def setUp(self):
        self.actor = SimpleNamespace(pk=11, is_active=True, is_authenticated=True, is_superuser=True)
        self.site = SimpleNamespace(pk=21)
        self.parent = SimpleNamespace(id=31, path="00010002", depth=2)
        self.data = {
            "type_key": "blog_page",
            "parent_id": self.parent.id,
            "source_name": "synthetic.md",
            "markdown": "# Synthetic\n\n" + FENCE.format(filename="sample.html"),
            "html_sources": {"sample.html": HTML},
        }
        self.block = interactive_html.CustomInteractiveHTMLBlock()
        self.approve(HTML)
        self.enterContext(patch.object(BlogPageImportAdapter, "get_interactive_html_block", return_value=self.block, create=True))
        self.enterContext(patch.object(services, "validate_import_target_parent", return_value=self.parent))
        self.user_model = self.enterContext(patch.object(services, "get_user_model"))
        self.user_model.return_value._default_manager.filter.return_value.exists.return_value = True
        tag_query = SimpleNamespace(values_list=lambda *args, **kwargs: [])
        self.enterContext(patch.object(services.Tag.objects, "order_by", return_value=tag_query))
        self.enterContext(patch.object(services.Page.objects, "filter", return_value=SimpleNamespace(exists=lambda: False)))

    def approve(self, *sources):
        return self.enterContext(patch.object(
            interactive_html, "APPROVED_HTML_SHA256",
            frozenset(sha256(source.encode("utf-8")).hexdigest() for source in sources),
        ))

    def preflight(self, **changes):
        return services.build_preflight_payload(actor=self.actor, site=self.site, data={**self.data, **changes})

    def job_data(self):
        return {**self.data, "plan_token": self.preflight()["plan_token"]}

    def create(self, data):
        return services.create_or_get_import_job(actor=self.actor, site=self.site, data=data, idempotency_key="synthetic")

    def test_preflight_counts_repeated_references_without_exposing_sources(self):
        text = "---\ntitle: Synthetic\n---\n# Synthetic\n\nBefore\n\n"
        text += "\nMiddle\n\n".join(FENCE.format(filename=name) for name in ("sample.html", "./sample.html", ".\\sample.html"))
        text += "\nAfter\n"
        out = self.preflight(markdown=text.replace("\n", "\r\n"))
        self.assertEqual(out["html_embed_count"], 3)
        self.assertEqual(out["block_summary"], {
            "total_blocks": 7,
            "block_types": ["markdown", "interactive_html", "markdown", "interactive_html", "markdown", "interactive_html", "markdown"],
            "media_count": 0,
        })
        self.assertTrue(out["plan_token"])
        self.assertNotIn("html_sources", str(out))
        self.assertNotIn("纸片", str(out))
        self.assertNotIn("sample.html", str(out))

    def test_chapter_with_nineteen_small_embeds_is_within_limits(self):
        for count in (19, 32):
            with self.subTest(count=count):
                out = self.preflight(markdown=FENCE.format(filename="sample.html") * count)
                self.assertEqual(out["html_embed_count"], count)

    def test_expanded_utf8_limit_counts_every_reference(self):
        # Exactly 128 KiB, including multi-byte characters in the fixture.
        source = HTML + " " * (128 * 1024 - len(HTML.encode("utf-8")))
        self.approve(source)
        fences = FENCE.format(filename="sample.html")
        overrides = {"html_sources": {"sample.html": source}}
        self.assertEqual(self.preflight(markdown=fences * 16, **overrides)["html_embed_count"], 16)
        with self.assertRaises(services.ImportServiceError) as ctx:
            self.preflight(markdown=fences * 17, **overrides)
        self.assertEqual(ctx.exception.status, 413)
        self.assertIn("2 MiB", str(ctx.exception))

    def test_preflight_rejects_interactive_documents_and_edits_only_cover(self):
        manifest_item = {"asset_key": "notes.pdf", "size": 1, "sha256": "0" * 64}
        for changes in (
            {"assets": [manifest_item]},
            {"assets": {"unexpected": "shape"}},
            {"markdown": self.data["markdown"] + "\n[ordinary](notes.pdf)\n"},
            {"edits": {"cover": "cover.png"}},
        ):
            with self.subTest(fields=tuple(changes)), self.assertRaises(services.ImportServiceError) as ctx:
                self.preflight(**changes)
            self.assertEqual(ctx.exception.code, "html_embed_media_forbidden")

    def test_create_rejects_untyped_interactive_media_before_writing_job_or_assets(self):
        asset = {"asset_key": "image.png", "size": 1, "sha256": "0" * 64}
        with (
            patch.object(services.transaction, "atomic", side_effect=AssertionError("unexpected SQL write")),
            self.assertRaises(services.ImportServiceError) as ctx,
        ):
            self.create({**self.job_data(), "assets": [asset]})
        self.assertEqual(ctx.exception.code, "html_embed_media_forbidden")

    def test_ordinary_media_preflight_still_accepts_declared_attachment(self):
        ordinary = {key: value for key, value in self.data.items() if key != "html_sources"}
        ordinary["markdown"] = "![image](image.png)"
        ordinary["assets"] = [{"asset_key": "image.png", "size": 1, "sha256": "0" * 64}]
        out = services.build_preflight_payload(actor=self.actor, site=self.site, data=ordinary)
        self.assertTrue(out["plan_token"])
        self.assertEqual(out["block_summary"]["media_count"], 1)

    @staticmethod
    def image_asset(key, *, size=1, content=b"x"):
        return {"asset_key": key, "media_type": "image", "filename": key.rsplit("/", 1)[-1],
                "size": size, "sha256": sha256(content).hexdigest()}

    def mixed_data(self, count=1):
        assets = [self.image_asset(f"images/图-{index}.png") for index in range(count)]
        images = "\n\n".join(f"![图|50%](<{asset['asset_key']}>)" for asset in assets)
        return {"assets": assets, "markdown": self.data["markdown"] + "\n" + images}

    def production_fixture(self):
        sources = {f"{i}.html": HTML.replace("Sample", f"Sample {i}") for i in range(19)}
        self.approve(*sources.values())
        assets = self.mixed_data(129)["assets"]
        self.data.update(
            source_name="第九章.md",
            markdown="---\nslug: chapter-9\n---\n\n# 第九章\n\n"
            + "\n".join(FENCE.format(filename=name) for name in sources)
            + "\n\n".join(f"![图](<{a['asset_key']}>)" for a in assets),
            assets=assets,
            html_sources=sources,
        )
        self.enterContext(override_settings(
            DEBUG=False, MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED=True, S3_BUCKET="test-default",
            S3_PRIVATE_BUCKET="test-protected",
            STORAGES={
                "default": {
                    "BACKEND": "media_library.storage.ProtectedRustFSStorage",
                    "OPTIONS": {"bucket_name": "test-default", "endpoint_url": "http://unit-test.invalid"},
                },
            },
        ))
        self.enterContext(patch("media_library.storage._probe_private_bucket"))
        users = self.user_model.return_value._default_manager
        users.select_for_update.return_value = users
        return {
            "site_id": self.site.pk,
            "parent_id": self.parent.id,
            "title": "第九章",
            "slug": "chapter-9",
            "markdown_sha256": sha256(self.data["markdown"].encode()).hexdigest(),
            "assets_sha256": "178f8fc0238711bc4afa22f74bc5a989ec183fb2255d86a2c69722927c0333db",
        }

    def test_production_without_explicit_scope_rejects_even_approved_content(self):
        self.production_fixture()
        with override_settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE={}), self.assertRaises(services.ImportServiceError) as ctx:
            self.preflight()
        self.assertEqual(ctx.exception.code, "html_embed_production_scope_denied")

    def test_production_scope_binds_raw_text_manifest_and_source_mapping(self):
        scope = self.production_fixture()
        images = self.data["assets"]
        sources = self.data["html_sources"]
        with override_settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE=scope):
            plan = self.preflight(html_sources=dict(reversed(list(sources.items()))))
            self.assertTrue(plan["plan_token"])
            self.assertEqual(plan["html_embed_count"], 19)
            self.assertEqual(plan["block_summary"]["media_count"], 129)
            for changes in (
                {"markdown": self.data["markdown"].replace("\n", "\r\n")},
                {"assets": [images[1], images[0], *images[2:]]},
                {"assets": [{**images[0], "filename": "different.png"}, *images[1:]]},
                {"assets": [{**images[0], "size": 2}, *images[1:]]},
                {"assets": [{**images[0], "sha256": "0" * 64}, *images[1:]]},
                {"html_sources": {**sources, "0.html": sources["1.html"], "1.html": sources["0.html"]}},
                {"edits": {"intro": "not part of the approved draft"}},
                {"source_name": "renamed.md"},
            ):
                with self.subTest(fields=tuple(changes)), self.assertRaises(services.ImportServiceError) as ctx:
                    self.preflight(**changes)
                self.assertEqual(ctx.exception.status, 403)

    def test_production_scope_checks_destination_metadata_and_current_superuser(self):
        scope = self.production_fixture()
        for change in ({"site_id": self.site.pk + 1}, {"parent_id": self.parent.id + 1},
                       {"title": "other"}, {"slug": "a-different-slug"}):
            with self.subTest(change=change), override_settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE={**scope, **change}):
                with self.assertRaises(services.ImportServiceError):
                    self.preflight()
        self.user_model.return_value._default_manager.filter.return_value.exists.return_value = False
        with override_settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE=scope), self.assertRaises(services.ImportServiceError) as ctx:
            self.preflight()
        self.assertEqual(ctx.exception.code, "html_embed_disabled")

    def test_production_rejects_duplicate_siblings_instead_of_suffixing(self):
        scope = self.production_fixture()
        with (
            override_settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE=scope),
            patch.object(services.Page.objects, "filter", return_value=SimpleNamespace(exists=lambda: True)),
            self.assertRaises(services.ImportServiceError) as ctx,
        ):
            self.preflight()
        self.assertEqual(ctx.exception.code, "html_embed_production_duplicate")

    def test_production_job_refuses_a_second_key_and_checks_replay_payload(self):
        scope = self.production_fixture()
        with (
            override_settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE=scope),
            patch.object(services, "content_mutation_guard", return_value=nullcontext()),
            self.frozen_job() as job,
        ):
            data = self.job_data()
            with (
                patch.object(services.transaction, "atomic", return_value=nullcontext()),
                patch.object(services.ImportJob.objects, "select_for_update") as select,
                patch.object(services.ImportJob.objects, "filter") as jobs,
            ):
                jobs.return_value.exists.return_value = True
                existing = select.return_value.filter.return_value
                existing.first.return_value = None
                with self.assertRaises(services.ImportServiceError) as ctx:
                    services.create_or_get_import_job(actor=self.actor, site=self.site, data=data, idempotency_key="new-key")
                self.assertEqual(ctx.exception.code, "html_embed_production_duplicate")
                existing.first.return_value = job
                self.assertEqual(self.create(data), (job, False))
                job.payload_json["frozen_today"] = "2001-01-01"
                with self.assertRaises(services.ImportServiceError) as ctx:
                    self.create(data)
                self.assertEqual(ctx.exception.code, "plan_input_changed")

    def test_production_commit_and_upload_reject_scope_removal_and_frozen_downgrade(self):
        scope = self.production_fixture()
        with (
            override_settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE=scope),
            patch.object(services, "content_mutation_guard", return_value=nullcontext()),
            self.frozen_job() as job,
            patch.object(services, "MongoContentStore", side_effect=AssertionError("unexpected Mongo write")),
        ):
            original = job.payload_json.copy()
            downgraded = {**original, "markdown": "not the approved draft", "declared_assets": []}
            downgraded.pop("html_sources")
            no_marker = {key: value for key, value in downgraded.items() if key != "production_html_embed_scope"}
            for configured_scope, payload in (({}, original), (scope, downgraded), ({}, no_marker)):
                with override_settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE=configured_scope):
                    job.payload_json = payload
                    for operation in (
                        lambda: services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id),
                        lambda: services.ensure_import_job_accepts_media(actor=self.actor, site=self.site, job=job),
                    ):
                        with self.assertRaises(services.ImportServiceError) as ctx:
                            operation()
                        self.assertIn(ctx.exception.status, (403, 409))

    def test_production_commit_scopes_only_the_unpublished_tree_and_revision_writes(self):
        scope = self.production_fixture()
        observed_writes = []
        stream = blocks.StreamBlock([("markdown", CustomMarkdownBlock()), ("interactive_html", self.block)])

        def build(_adapter, spec, _assets):
            page = SimpleNamespace(id=81, title=spec.title, body=stream.to_python(spec.stream_blocks))
            page.interactive_html_write_as = MethodType(BlogPage.interactive_html_write_as, page)

            def record_write(kind):
                self.assertTrue(interactive_html.in_production_interactive_html_import_scope())
                observed_writes.append((kind, page.live, page.has_unpublished_changes, page.slug))
                return SimpleNamespace(id=82)

            page.save_revision = lambda **kwargs: record_write("revision")
            self.parent.add_child = lambda instance: record_write("tree")
            return page

        def mongo_write(**fields):
            self.assertFalse(interactive_html.in_production_interactive_html_import_scope())
            self.assertEqual(sum(b["type"] == "interactive_html" for b in fields["payload"]), 19)
            return SimpleNamespace()

        with (
            override_settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE=scope),
            patch.object(services, "content_mutation_guard", return_value=nullcontext()),
            self.frozen_job() as job,
            patch.object(services, "MongoContentStore") as store,
            patch.object(services.transaction, "atomic", return_value=nullcontext()),
            patch.object(services.ImportJob.objects, "select_for_update") as select,
            patch.object(services.ImportAsset.objects, "filter"),
            patch.object(services.OperationResult.objects, "get_or_create"),
            patch.object(services.CustomImage.objects, "filter") as images,
            patch.object(services.CustomDocument.objects, "filter", return_value=[]),
            patch.object(services.policy_registry, "get_by_type") as policy,
            patch.object(BlogPageImportAdapter, "build", build),
            patch("content_lifecycle.permissions.user_is_restricted_author_for_page", return_value=False),
        ):
            job.pk = 22
            job.status = ImportJobStatus.READY
            job.save = lambda **kwargs: None
            select.return_value.get.return_value = job
            store.return_value.save_field_version.side_effect = mongo_write
            policy.return_value.user_has_permission_for_instance.return_value = True
            rows = job.assets.all().order_by("id")
            for row in rows:
                row.target_public_id = uuid4()
                row.actual_size = row.expected_size
                row.actual_sha256 = row.expected_sha256
                row.object_key = f"p/o/{job.job_id.hex}/{row.target_public_id.hex}.png"
            images.return_value = [
                SimpleNamespace(public_id=row.target_public_id, file=SimpleNamespace(name=row.object_key),
                                uploaded_by_user_id=self.actor.pk, visibility=services.VisibilityChoices.RESTRICTED)
                for row in rows
            ]
            result = services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
            self.assertFalse(interactive_html.in_production_interactive_html_import_scope())
            draft_page = SimpleNamespace(
                live=False, alias_of_id=None, title=scope["title"], slug=scope["slug"],
                path=self.parent.path + "0001", depth=self.parent.depth + 1,
                specific=SimpleNamespace(permissions_for_user=lambda user: SimpleNamespace(can_edit=lambda: True)),
            )
            with patch.object(services.Page.objects, "filter", return_value=SimpleNamespace(first=lambda: draft_page)):
                replay = services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
            self.assertEqual(replay, result)
            store.return_value.save_field_version.assert_called_once()
        self.assertEqual((result["status"], result["page_id"], result["revision_id"]), ("draft_created", 81, 82))
        self.assertEqual(result["preview_url"], reverse("wagtailadmin_pages:view_draft", args=[81]))
        self.assertEqual(result.get("edit_url", result["preview_url"]), result["preview_url"])
        self.assertEqual(observed_writes, [("tree", False, True, "chapter-9"), ("revision", False, True, "chapter-9")])

    def test_mixed_preflight_signs_129_images_and_keeps_ordinary_limit(self):
        for count in (129, 160):
            out = self.preflight(**self.mixed_data(count))
            self.assertIs(out["html_embed_media_supported"], True)
            self.assertEqual(out["html_embed_count"], 1)
            self.assertEqual(out["block_summary"]["media_count"], count)
            self.assertTrue(out["plan_token"])
        self.assertNotIn("html_embed_media_supported", self.preflight())
        with self.assertRaises(services.ImportServiceError) as ctx:
            self.preflight(**self.mixed_data(161))
        self.assertEqual(ctx.exception.code, "too_many_assets")
        ordinary = {k: v for k, v in self.data.items() if k != "html_sources"}
        ordinary.update(self.mixed_data(51))
        ordinary["markdown"] = ordinary["markdown"].replace(FENCE.format(filename="sample.html"), "")
        with self.assertRaises(services.ImportServiceError) as ctx:
            services.build_preflight_payload(actor=self.actor, site=self.site, data=ordinary)
        self.assertEqual(ctx.exception.code, "too_many_assets")

    def test_mixed_preflight_rejects_assets_not_in_an_effective_markdown_reference(self):
        for image in ("unused", r"\![alt](unused.png)", "<!-- ![alt](unused.png) -->",
                      "> ```\n> ![alt](unused.png)\n> ```", "    ![alt](unused.png)",
                      "<script>![alt](unused.png)</script>"):
            with self.subTest(image=image):
                with self.assertRaises(services.ImportServiceError) as ctx:
                    self.preflight(markdown=self.data["markdown"] + "\n" + image,
                                   assets=[self.image_asset("unused.png")])
                self.assertEqual(ctx.exception.code, "html_embed_media_forbidden")

    def test_mixed_preflight_rejects_non_raster_disguises_and_existing_size_limits(self):
        for key in ("sample.html", "sample.pdf", "sample.svg"):
            with self.subTest(key=key), self.assertRaises(services.ImportServiceError) as ctx:
                self.preflight(markdown=self.data["markdown"] + f"\n![alt]({key})",
                               assets=[self.image_asset(key)])
            self.assertEqual(ctx.exception.code, "html_embed_media_forbidden")
        for count, size in ((1, 10 * 1024**2 + 1), (31, 10 * 1024**2)):
            with self.subTest(count=count), self.assertRaises(services.ImportServiceError) as ctx:
                mixed = self.mixed_data(count)
                for asset in mixed["assets"]:
                    asset["size"] = size
                self.preflight(**mixed)
            self.assertEqual(ctx.exception.status, 413)

    def test_mixed_preflight_cannot_signal_success_on_missing_or_unapproved_sources(self):
        mixed = self.mixed_data(2)
        mixed["assets"].pop()
        out = self.preflight(**mixed)
        self.assertEqual(out["plan_token"], "")
        self.assertNotIn("html_embed_media_supported", out)
        with patch.object(interactive_html, "APPROVED_HTML_SHA256", frozenset()), self.assertRaises(services.ImportServiceError) as ctx:
            self.preflight(**mixed)
        self.assertEqual(ctx.exception.code, "invalid_html_embed")

    def test_mixed_chunk_rechecks_revocation_after_reading_body_before_staging(self):
        self.data.update(self.mixed_data())
        with (
            self.frozen_job() as job,
            patch.object(views, "_enforce_auth_and_csrf", return_value=(self.actor, self.site, "bearer")),
            patch.object(views, "_check_session_csrf"),
            patch.object(services.transaction, "atomic", return_value=nullcontext()),
            patch.object(services.ImportJob.objects, "select_for_update") as select,
            patch.object(views, "tempfile") as scratch,
        ):
            select.return_value.filter.return_value.first.return_value = job

            def parse_then_revoke(_request):
                self.actor.is_superuser = False
                return {"asset_key": self.data["assets"][0]["asset_key"], "total_chunks": 2,
                        "content_base64": base64.b64encode(b"x").decode("ascii")}

            request = RequestFactory().post("/asset/", data={}, content_type="application/json")
            with patch.object(views, "_parse_json_body", side_effect=parse_then_revoke):
                response = views.job_asset_upload_view(request, job.job_id)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(json.loads(response.content)["code"], "html_embed_disabled")
            scratch.gettempdir.assert_not_called()

    def test_mixed_chunk_rejects_html_filename_before_staging_even_with_an_image_key(self):
        self.data.update(self.mixed_data())
        with (
            self.frozen_job() as job,
            patch.object(views, "_enforce_auth_and_csrf", return_value=(self.actor, self.site, "bearer")),
            patch.object(views, "_check_session_csrf"),
            patch.object(services.transaction, "atomic", return_value=nullcontext()),
            patch.object(services.ImportJob.objects, "select_for_update") as select,
            patch.object(services.ImportAsset.objects, "filter") as asset_lookup,
            patch.object(views, "tempfile", gettempdir=lambda: self.fail("must not stage .html")),
        ):
            select.return_value.filter.return_value.first.return_value = job
            asset_lookup.return_value.first.return_value = job.assets.all().order_by("id")[0]
            request = RequestFactory().post("/asset/", data={
                "asset_key": self.data["assets"][0]["asset_key"], "filename": "sample.html",
                "total_chunks": 2, "content_base64": "eA==",
            }, content_type="application/json")
            response = views.job_asset_upload_view(request, job.job_id)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(json.loads(response.content)["code"], "html_embed_media_forbidden")

    def test_mixed_whole_upload_uses_live_permissions_and_manifest_before_lookup(self):
        self.data.update(self.mixed_data())
        with (
            self.frozen_job() as job,
            patch.object(services.transaction, "atomic", return_value=nullcontext()),
            patch.object(services.ImportJob.objects, "select_for_update") as select,
            patch.object(services.ImportAsset.objects, "select_for_update", side_effect=AssertionError("asset lookup")),
        ):
            select.return_value.filter.return_value.first.return_value = job
            user_exists = self.user_model.return_value._default_manager.filter.return_value.exists
            file = SimpleUploadedFile("image.png", b"x", content_type="image/png")
            for revoked, key, code in (
                (False, "not-in-manifest.png", "asset_not_in_manifest"),
                (True, self.data["assets"][0]["asset_key"], "html_embed_disabled"),
            ):
                with self.subTest(code=code):
                    user_exists.return_value = not revoked
                    with self.assertRaises(services.ImportServiceError) as ctx:
                        services.upload_import_asset(
                            actor=self.actor, site=self.site, job_id=job.job_id, asset_key=key, uploaded_file=file,
                        )
                    self.assertEqual(ctx.exception.code, code)
            with patch.object(interactive_html, "APPROVED_HTML_SHA256", frozenset()):
                with self.assertRaises(services.ImportServiceError) as ctx:
                    services.upload_import_asset(
                        actor=self.actor, site=self.site, job_id=job.job_id,
                        asset_key=self.data["assets"][0]["asset_key"], uploaded_file=file,
                    )
                self.assertEqual(ctx.exception.code, "invalid_html_embed")

    def test_mixed_commit_rewrites_typora_and_markdown_images_before_mongo_and_rechecks_under_lock(self):
        self.data.update(
            markdown='<img src="a.png" alt="A" style="zoom:80%;" />\n\n'
            + FENCE.format(filename="sample.html") + "\n![B|50%](b.png)",
            assets=[self.image_asset("a.png"), self.image_asset("b.png")],
        )

        def build(_adapter, spec, _assets):
            stream = blocks.StreamBlock([("markdown", CustomMarkdownBlock()), ("interactive_html", self.block)])
            page = SimpleNamespace(body=stream.to_python(spec.stream_blocks))
            page.interactive_html_write_as = MethodType(BlogPage.interactive_html_write_as, page)
            return page

        @contextmanager
        def revoke_before_sql(**kwargs):
            with patch.object(interactive_html, "APPROVED_HTML_SHA256", frozenset()):
                yield

        with (
            self.frozen_job() as job,
            patch.object(BlogPageImportAdapter, "build", build),
            patch.object(services, "MongoContentStore") as store,
            patch.object(services, "content_mutation_guard", revoke_before_sql),
            patch.object(services.transaction, "atomic", return_value=nullcontext()),
            patch.object(services.ImportJob.objects, "select_for_update") as select,
            patch.object(services.CustomImage.objects, "filter") as images,
            patch.object(services.CustomDocument.objects, "filter", return_value=[]),
            patch.object(services.policy_registry, "get_by_type") as policy,
        ):
            job.pk = 22
            select.return_value.get.return_value = job
            rows = job.assets.all().order_by("id")
            for row in rows:
                row.target_public_id = uuid4()
                row.actual_size = row.expected_size
                row.actual_sha256 = row.expected_sha256
                row.object_key = f"p/o/{job.job_id.hex}/{row.target_public_id.hex}.png"
            images.return_value = [
                SimpleNamespace(public_id=row.target_public_id, file=SimpleNamespace(name=row.object_key)) for row in rows
            ]
            policy.return_value.user_has_permission_for_instance.return_value = True
            with self.assertRaises(services.ImportServiceError) as ctx:
                services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
            self.assertEqual(ctx.exception.code, "invalid_html_embed")
            stored = store.return_value.save_field_version.call_args.kwargs["payload"]
            self.assertEqual([entry["type"] for entry in stored], ["markdown", "interactive_html", "markdown"])
            self.assertIn(f"![A|80%](asset://image/{rows[0].target_public_id})", stored[0]["value"])
            self.assertIn(f"![B|50%](asset://image/{rows[1].target_public_id})", stored[2]["value"])

    def test_mixed_commit_rejects_dropped_markdown_blocks_before_mongo(self):
        self.data.update(self.mixed_data())

        def build(_adapter, spec, _assets):
            # Simulate an adapter that accidentally omits the Markdown block while preserving HTML.
            stream = blocks.StreamBlock([("interactive_html", self.block)])
            page = SimpleNamespace(body=stream.to_python(spec.stream_blocks))
            page.interactive_html_write_as = MethodType(BlogPage.interactive_html_write_as, page)
            return page

        with (
            self.frozen_job() as job,
            patch.object(BlogPageImportAdapter, "build", build),
            patch.object(services, "_resolve_job_media_objects", return_value=(
                {}, {self.data["assets"][0]["asset_key"]: ("image", str(uuid4()))},
            )),
            patch.object(services, "MongoContentStore", side_effect=AssertionError("must not store incomplete content")),
        ):
            with self.assertRaises(services.ImportServiceError) as ctx:
                services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
            self.assertEqual(ctx.exception.code, "html_embed_unsupported")

    def test_plain_markdown_and_non_directive_fences_unchanged(self):
        ordinary = {key: value for key, value in self.data.items() if key != "html_sources"}
        ordinary["markdown"] = "```html\n<p>ok</p>\n```\n\n> ```html-embed\n> sample.html\n> ```\n"
        with override_settings(DEBUG=False, MYBLOG_HTML_EMBED_IMPORT_ENABLED=False):
            out = services.build_preflight_payload(actor=self.actor, site=self.site, data=ordinary)
        self.assertNotIn("html_embed_count", out)
        self.assertEqual(out["block_summary"]["block_types"], ["markdown"])
        self.assertTrue(out["plan_token"])

    def test_requires_feature_debug_and_authenticated_active_superuser(self):
        for opts in (
            {"DEBUG": False},
            {"MYBLOG_HTML_EMBED_IMPORT_ENABLED": False},
            {"MYBLOG_HTML_EMBED_IMPORT_ENABLED": "false"},
        ):
            with self.subTest(opts=opts), override_settings(**opts), self.assertRaises(services.ImportServiceError):
                self.preflight()
        for flag in ("is_authenticated", "is_active", "is_superuser"):
            with self.subTest(flag=flag), patch.object(self.actor, flag, False), self.assertRaises(services.ImportServiceError):
                self.preflight()

    def test_requires_eligible_parent_and_an_adapter_with_a_real_block(self):
        with patch.object(services, "validate_import_target_parent", side_effect=PermissionDenied):
            with self.assertRaises(PermissionDenied):
                self.preflight()
        with patch.object(BlogPageImportAdapter, "get_interactive_html_block", return_value=None):
            with self.assertRaises(services.ImportServiceError):
                self.preflight()
        with self.assertRaises(services.ImportServiceError):
            self.preflight(type_key="guide_page")

    def test_rejects_bad_manifest_missing_unreferenced_unclosed_and_wrong_sources(self):
        for changes in (
            {"html_sources": None}, {"html_sources": []}, {"html_sources": {}},
            {"html_sources": {"./sample.html": HTML}},
            {"html_sources": {"sample.html": HTML, "extra.html": HTML}},
            {"html_sources": {"sample.html": 7}},
            {"html_sources": {"sample.html": HTML + "\ud800"}},
            {"html_sources": {"sample.html": HTML.replace("Sample", "Not approved")}},
            {"html_sources": {"sample.html": "纸" * 44000}},
            {"markdown": "plain text"},
            {"markdown": "```html-embed\nsample.html\n"},
            {"markdown": FENCE.format(filename="../sample.html")},
            {"markdown": FENCE.format(filename="https://example.invalid/sample.html")},
            {"markdown": FENCE.format(filename="sample.html") * 33},
        ):
            with self.subTest(fields=tuple(changes)):
                with self.assertRaises(services.ImportServiceError) as ctx:
                    self.preflight(**changes)
                self.assertNotIn("纸片", str(ctx.exception))
        with self.assertRaises(services.ImportServiceError):
            services.build_preflight_payload(actor=self.actor, site=self.site, data={
                key: value for key, value in self.data.items() if key != "html_sources"
            })

    def test_create_rechecks_digest_permission_and_approval_before_atomic(self):
        data = self.job_data()
        changed = HTML.replace("Sample", "Another sample")
        self.approve(HTML, changed)
        with (
            patch.object(services.transaction, "atomic", side_effect=AssertionError("unexpected SQL")),
            self.assertRaises(services.ImportServiceError) as ctx,
        ):
            self.create({**data, "html_sources": {"sample.html": changed}})
        self.assertEqual(ctx.exception.code, "plan_input_changed")
        with patch.object(services.transaction, "atomic", side_effect=AssertionError("unexpected SQL")):
            with patch.object(self.actor, "is_superuser", False), self.assertRaises(services.ImportServiceError):
                self.create(data)
            self.approve()
            with self.assertRaises(services.ImportServiceError):
                self.create(data)

    @contextmanager
    def frozen_job(self):
        data = self.job_data()
        with (
            patch.object(services.transaction, "atomic", return_value=nullcontext()),
            patch.object(services.ImportJob.objects, "select_for_update") as select,
            patch.object(services.ImportJob.objects, "create", side_effect=lambda **fields: SimpleNamespace(**fields)),
            patch.object(services.ImportAsset.objects, "create") as create_asset,
        ):
            select.return_value.filter.return_value.first.return_value = None
            with patch.object(services.ImportJob.objects, "filter") as pending_jobs:
                pending_jobs.return_value.exists.return_value = False
                job, created = self.create(data)
        self.assertTrue(created)
        self.assertEqual(job.payload_json["html_sources"], self.data["html_sources"])
        self.assertEqual(job.status, ImportJobStatus.UPLOADING if self.data.get("assets") else ImportJobStatus.READY)
        job.job_id = uuid4()
        job.document_uuid = uuid4()
        job.actor_id = self.actor.pk
        job.site_id = self.site.pk
        job.expires_at = timezone.now() + timezone.timedelta(minutes=10)
        rows = [SimpleNamespace(**call.kwargs) for call in create_asset.call_args_list]
        job.assets = SimpleNamespace(exists=lambda: bool(rows), all=lambda: SimpleNamespace(order_by=lambda *args: rows))
        with patch.object(services.ImportJob.objects, "filter", return_value=SimpleNamespace(first=lambda: job)):
            yield job

    def test_commit_revalidates_before_media_or_mongo(self):
        with (
            self.frozen_job() as job,
            patch.object(services, "_resolve_job_media_objects", side_effect=AssertionError("unexpected media read")),
            patch.object(services, "MongoContentStore", side_effect=AssertionError("unexpected Mongo")),
        ):
            with patch.object(self.actor, "is_superuser", False), self.assertRaises(services.ImportServiceError):
                services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
            with patch.object(services, "validate_import_target_parent", side_effect=PermissionDenied), self.assertRaises(PermissionDenied):
                services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
            with patch.object(interactive_html, "APPROVED_HTML_SHA256", frozenset()), self.assertRaises(services.ImportServiceError):
                services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
            changed = HTML.replace("Sample", "Another sample")
            self.approve(HTML, changed)
            job.payload_json["html_sources"]["sample.html"] = changed
            with self.assertRaises(services.ImportServiceError) as ctx:
                services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
            self.assertEqual(ctx.exception.code, "plan_input_changed")

    def test_commit_prep_value_preserves_order_before_mongo(self):
        self.data["markdown"] = "Before\n\n" + FENCE.format(filename="sample.html") + "\nAfter\n"

        def build(_adapter, spec, _assets):
            stream = blocks.StreamBlock([("markdown", CustomMarkdownBlock()), ("interactive_html", self.block)])
            page = SimpleNamespace(body=stream.to_python(spec.stream_blocks))
            page.interactive_html_write_as = MethodType(BlogPage.interactive_html_write_as, page)
            return page

        with (
            self.frozen_job() as job,
            patch.object(BlogPageImportAdapter, "build", build),
            patch.object(services, "MongoContentStore") as store,
            patch.object(services, "content_mutation_guard", side_effect=PermissionDenied("offline stop before SQL")),
        ):
            with self.assertRaisesMessage(PermissionDenied, "offline stop before SQL"):
                services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
            written = store.return_value.save_field_version.call_args.kwargs
        self.assertEqual(written["field_name"], "body")
        entries = written["payload"]
        self.assertEqual([entry["type"] for entry in entries], ["markdown", "interactive_html", "markdown"])
        self.assertEqual(entries[0]["value"].strip(), "Before")
        self.assertEqual(entries[1]["value"]["html_source"], HTML)
        self.assertEqual(entries[2]["value"].strip(), "After")

    def test_commit_rejects_an_unassembled_serialized_body_before_opening_mongo(self):
        empty_page = SimpleNamespace(body=blocks.StreamBlock([]).to_python([]))
        empty_page.interactive_html_write_as = MethodType(BlogPage.interactive_html_write_as, empty_page)
        with (
            self.frozen_job() as job,
            patch.object(services, "_resolve_job_media_objects", return_value=({}, {})),
            patch.object(BlogPageImportAdapter, "build", return_value=empty_page),
            patch.object(services, "MongoContentStore", side_effect=AssertionError("unexpected Mongo")),
        ):
            with self.assertRaises(services.ImportServiceError) as ctx:
                services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
            self.assertEqual(ctx.exception.code, "html_embed_unsupported")

    def test_commit_binds_authenticated_actor_to_tree_and_followup_save(self):
        self.data["edits"] = {"tags": ["test"], "allow_new_tags": True}
        observed = []
        stream_block = blocks.StreamBlock([("interactive_html", self.block)])

        def build(_adapter, spec, _assets):
            page = SimpleNamespace(id=22, title=spec.title, body=stream_block.to_python(spec.stream_blocks))
            page.interactive_html_write_as = MethodType(BlogPage.interactive_html_write_as, page)
            page.tags = SimpleNamespace(set=lambda tags: None)
            page.save = lambda **kwargs: observed.append(("save", getattr(page, "_interactive_html_actor", None)))
            page.save_revision = lambda **kwargs: SimpleNamespace(id=33)
            return page

        self.parent.add_child = lambda instance: observed.append(("tree", getattr(instance, "_interactive_html_actor", None)))
        with (
            self.frozen_job() as job,
            patch.object(services, "MongoContentStore"),
            patch.object(services, "content_mutation_guard", return_value=nullcontext()),
            patch.object(services.transaction, "atomic", return_value=nullcontext()),
            patch.object(services.ImportJob.objects, "select_for_update") as select,
            patch.object(services.ImportAsset.objects, "filter"),
            patch.object(services.OperationResult.objects, "get_or_create"),
            patch.object(services, "_generate_unique_child_slug", return_value="synthetic"),
            patch.object(BlogPageImportAdapter, "build", build),
            patch("content_lifecycle.permissions.user_is_restricted_author_for_page", return_value=False),
        ):
            job.pk = 22
            job.save = lambda **kwargs: None
            select.return_value.get.return_value = job
            result = services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
        self.assertEqual(result["status"], "draft_created")
        self.assertEqual(result["edit_url"], reverse("wagtailadmin_pages:edit", args=[22]))
        self.assertEqual(observed, [("tree", self.actor), ("save", self.actor)])

    def test_commit_requires_interactive_write_capability_before_mongo(self):
        def build(_adapter, spec, _assets):
            stream = blocks.StreamBlock([("interactive_html", self.block)])
            return SimpleNamespace(body=stream.to_python(spec.stream_blocks))

        with (
            self.frozen_job() as job,
            patch.object(BlogPageImportAdapter, "build", build),
            patch.object(services, "MongoContentStore", side_effect=AssertionError("unexpected Mongo write")),
            self.assertRaises(services.ImportServiceError) as ctx,
        ):
            services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
        self.assertEqual(ctx.exception.code, "html_embed_unsupported")

    def test_commit_rejects_legacy_interactive_job_with_persisted_asset(self):
        with (
            self.frozen_job() as job,
            patch.object(services, "MongoContentStore", side_effect=AssertionError("unexpected Mongo write")),
            self.assertRaises(services.ImportServiceError) as ctx,
        ):
            job.assets = SimpleNamespace(exists=lambda: True, all=lambda: SimpleNamespace(order_by=lambda *args: []))
            services.commit_import_job(actor=self.actor, site=self.site, job_id=job.job_id)
        self.assertEqual(ctx.exception.code, "html_embed_media_forbidden")

    def test_upload_service_rejects_interactive_job_before_asset_lookup(self):
        with (
            self.frozen_job() as job,
            patch.object(services.transaction, "atomic", return_value=nullcontext()),
            patch.object(services.ImportJob.objects, "select_for_update") as select,
            patch.object(services.ImportAsset.objects, "select_for_update", side_effect=AssertionError("unexpected asset lookup")),
            self.assertRaises(services.ImportServiceError) as ctx,
        ):
            select.return_value.filter.return_value.first.return_value = job
            file = SimpleNamespace(chunks=lambda: [b"data"])
            services.upload_import_asset(actor=self.actor, site=self.site, job_id=job.job_id, asset_key="a.png", uploaded_file=file)
        self.assertEqual(ctx.exception.code, "html_embed_media_forbidden")

    def test_upload_http_rejects_interactive_jobs_before_body_or_chunk_processing(self):
        with (
            self.frozen_job() as job,
            patch.object(views, "_enforce_auth_and_csrf", return_value=(self.actor, self.site, None)),
            patch.object(views, "_parse_json_body", side_effect=AssertionError("unexpected chunk body read")),
            patch.object(views, "tempfile") as tempfile,
        ):
            for content_type in ("application/json", "multipart/form-data"):
                with self.subTest(content_type=content_type):
                    request = RequestFactory().post("/asset/", data=b"unread", content_type=content_type)
                    response = views.job_asset_upload_view(request, job.job_id)
                    self.assertEqual(response.status_code, 422)
                    self.assertEqual(json.loads(response.content)["code"], "html_embed_media_forbidden")
                    self.assertFalse(request._read_started)
            tempfile.gettempdir.assert_not_called()

    def test_both_json_endpoints_reject_invalid_parent_id_before_target_lookup(self):
        base_data = self.job_data()
        with (
            patch.object(views, "_enforce_auth_and_csrf", return_value=(self.actor, self.site, None)),
            patch.object(services, "validate_import_target_parent", side_effect=AssertionError("unexpected target lookup")),
        ):
            for view in (views.preflight_view, views.jobs_create_view):
                for parent in (None, True, False, 0, -1, 31.0, 31.9, float("inf"), "31.0", "invalid", [], {}, 2**31, "2147483648"):
                    with self.subTest(view=view.__name__, parent=parent):
                        request = RequestFactory().post(
                            "/import/", data={**base_data, "parent_id": parent, "idempotency_key": "test"},
                            content_type="application/json",
                        )
                        response = view(request)
                        self.assertEqual(response.status_code, 422)
                        self.assertEqual(json.loads(response.content)["code"], "invalid_parent_id")

    def test_debug_json_boundaries_do_not_expose_unexpected_exception_content(self):
        for view, service, args in (
            (views.preflight_view, "build_preflight_payload", ()),
            (views.jobs_create_view, "create_or_get_import_job", ()),
            (views.job_commit_view, "commit_import_job", (uuid4(),)),
        ):
            with (
                self.subTest(view=view.__name__),
                patch.object(views, "_enforce_auth_and_csrf", return_value=(self.actor, self.site, None)),
                patch.object(views, service, side_effect=RuntimeError(HTML)),
                patch.object(views.ImportJob.objects, "filter", return_value=SimpleNamespace(exists=lambda: True)),
                self.assertLogs("markdown_import.views", level="ERROR") as captured,
            ):
                request = RequestFactory().post("/import/", data=self.data, content_type="application/json")
                response = view(request, *args)
                self.assertEqual(response.status_code, 500)
                body = json.loads(response.content)
                self.assertTrue(body["code"])
                self.assertEqual(body["fields"], {})
                for value in (str(body), "\n".join(captured.output)):
                    self.assertNotIn("纸片", value)
                    self.assertNotIn("Traceback", value)
                    self.assertNotIn("html_sources", value)

    def test_ordinary_commit_unexpected_failure_still_reaches_django(self):
        failure = RuntimeError("simulated SQL rollback")
        with (
            patch.object(views, "_enforce_auth_and_csrf", return_value=(self.actor, self.site, None)),
            patch.object(views, "commit_import_job", side_effect=failure),
            patch.object(views.ImportJob.objects, "filter", return_value=SimpleNamespace(exists=lambda: False)),
            self.assertRaises(RuntimeError) as caught,
        ):
            views.job_commit_view(RequestFactory().post("/commit/"), uuid4())
        self.assertIs(caught.exception, failure)

    def public_page(self, *children):
        stream = blocks.StreamBlock([("markdown", CustomMarkdownBlock()), ("interactive_html", self.block)])
        empty_relation = SimpleNamespace(all=lambda: [], select_related=lambda *args: empty_relation)
        return SimpleNamespace(
            id=1, title="Synthetic", slug="synthetic", url="/synthetic/", authored_on=None,
            featured_image=None, authors=empty_relation, tags=empty_relation, intro=[],
            body=stream.to_python(list(children) or [{
                "type": "interactive_html",
                "value": {"html_source": HTML, "show_source": True, "title": "A safe title", "caption": "A safe caption"},
            }]),
        )

    def test_blog_api_skips_interactive_render_and_serializes_only_static_projection(self):
        page = self.public_page()
        with patch.object(self.block, "render_clean", side_effect=AssertionError("must not render a frame for API")):
            result = BlogPageAdapter().serialize_api_detail(page)
        self.assertEqual(result["blocks"][0]["type"], "interactive_html")
        self.assertTrue(result["blocks"][0]["value"])
        self.assertTrue(result["safe_html"])
        for needle in ("html_source", "show_source", "纸片", "iframe", "srcdoc", "doctype"):
            self.assertNotIn(needle, str(result))

    def test_blog_search_and_feed_use_only_title_caption_not_interactive_source(self):
        projection = BlogPageAdapter().extract(self.public_page())
        self.assertEqual(projection.summary, "A safe title\nA safe caption")
        self.assertEqual(projection.text_segments[-1].text, projection.summary)
        for feed_type in (SafeRss2Feed, SafeAtom1Feed):
            feed = feed_type(title="Feed", link="/feed/", description="Synthetic")
            feed.add_item(title="Synthetic", link="/synthetic/", description=projection.summary)
            xml = feed.writeString("utf-8")
            self.assertIn("A safe title", xml)
            self.assertIn("A safe caption", xml)
            self.assertNotIn("纸片", xml)

    def test_blog_search_does_not_stringify_whole_stream_on_extractor_failure(self):
        page = self.public_page(
            {"type": "markdown", "value": "Ordinary"},
            {"type": "interactive_html", "value": {"html_source": HTML, "caption": "Static", "show_source": True}},
        )
        with patch.object(CustomMarkdownBlock, "extract_text", side_effect=ValueError("invalid neighboring block")):
            projection = BlogPageAdapter().extract(page)
        self.assertIn("Static", projection.summary)
        self.assertNotIn("纸片", projection.summary)
        self.assertNotIn("srcdoc", projection.summary)
