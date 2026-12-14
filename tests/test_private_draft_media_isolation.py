import io
import json
import tempfile
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from botocore.exceptions import ClientError
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, SuspiciousFileOperation, ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.db import connection, connections
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from PIL import Image
from wagtail.images.forms import get_image_form
from wagtail.models import Collection, Locale, Page, PageViewRestriction, Revision, Site
from wagtail.signals import page_published

from blog.adapters import BlogPageAdapter
from blog.models import BlogIndexPage, BlogPage
from content_blocks.blocks import interactive_html
from content_lifecycle.workflows import publish_approved_revision
from identity.account_lifecycle import AccountLifecycleService
from markdown_import.models import ImportAsset, ImportJob, ImportJobStatus
from media_library.delivery import serve_media_asset, serve_rendition_asset
from media_library.models import CustomImage, CustomRendition, MediaReferenceRecord, VisibilityChoices
from media_library.references import bind_private_import_images
from media_library.storage import (
    ControlledFileSystemStorage, ProtectedRustFSStorage, is_private_media_key, require_private_media_storage,
)
from people.models import Person
from tests.test_blog_interactive_html_guard import DEMO, InteractiveHTMLFixture, SOURCE


class PrivateStorageTests(SimpleTestCase):
    def test_reserved_namespace_never_falls_through(self):
        with tempfile.TemporaryDirectory() as temp:
            public = Path(temp) / "media"
            private = Path(temp) / "private"
            key = f"p/o/{uuid4().hex}/{uuid4().hex}.png"
            rendition_key = f"p/r/{uuid4().hex}/{'0' * 24}.webp"
            backend = ControlledFileSystemStorage(location=public)
            with override_settings(MEDIA_ROOT=public, PRIVATE_MEDIA_ROOT=private):
                self.assertTrue(is_private_media_key(key))
                self.assertFalse(is_private_media_key(f"{key}\n"))
                self.assertEqual(backend.save(key, ContentFile(b"original")), key)
                for _ in range(2):
                    self.assertEqual(backend.save(rendition_key, ContentFile(b"thumb")), rendition_key)
                self.assertFalse((public / "p").exists())
                self.assertEqual((private / key).read_bytes(), b"original")
                self.assertEqual(len(list((private / rendition_key).parent.iterdir())), 1)
                with self.assertRaises(SuspiciousFileOperation):
                    backend.url(key)
                with self.assertRaises(SuspiciousFileOperation):
                    backend.save("p/o/../unsafe.png", ContentFile(b"unsafe"))
                with self.assertRaises(SuspiciousFileOperation):
                    backend._controlled_physical_delete(key)
            with override_settings(MEDIA_ROOT=public, PRIVATE_MEDIA_ROOT=public / "private"):
                with self.assertRaises(ImproperlyConfigured):
                    backend.save(key, ContentFile(b"unsafe"))
                with self.assertRaises(ImproperlyConfigured):
                    backend.open(key)

    @override_settings(S3_PRIVATE_BUCKET="")
    def test_missing_or_same_bucket_cannot_read_or_write_reserved_keys(self):
        key = f"p/o/{uuid4().hex}/{uuid4().hex}.png"
        backend = ProtectedRustFSStorage(bucket_name="test-default")
        with patch("media_library.storage.S3Storage._save") as default_write:
            for bucket in ("", "test-default"):
                with self.subTest(bucket=bucket), override_settings(S3_PRIVATE_BUCKET=bucket):
                    for operation in (
                        lambda: backend.save(key, ContentFile(b"bytes")),
                        lambda: backend.open(key),
                        lambda: require_private_media_storage(backend, production=True),
                    ):
                        with self.assertRaises(ImproperlyConfigured):
                            operation()
            default_write.assert_not_called()

    def test_sentinel_reads_once_in_ttl_and_rechecks_signed_and_unsigned_on_commit(self):
        backend = ProtectedRustFSStorage(bucket_name="test-default", access_key="fallback", secret_key="fallback")
        denied = ClientError({"ResponseMetadata": {"HTTPStatusCode": 403}}, "GetObject")
        signed, anonymous, session = Mock(), Mock(), Mock()
        session.client.side_effect = [signed, anonymous, signed, anonymous]
        signed.get_object.return_value = {"Body": Mock()}
        anonymous.get_object.side_effect = denied
        anonymous.head_object.side_effect = denied
        with (
            override_settings(S3_PRIVATE_BUCKET="test-private", S3_PRIVATE_ACCESS_KEY_ID="",
                              S3_PRIVATE_SECRET_ACCESS_KEY=""),
            patch("media_library.storage._probe_cache", None),
            patch("media_library.storage._PrivateS3Storage._create_session", return_value=session),
        ):
            self.assertEqual(backend.private_backend().access_key, "fallback")
            require_private_media_storage(backend, production=True)
            require_private_media_storage(backend, production=True)
            anonymous.head_object.assert_called_once()
            require_private_media_storage(backend, production=True, force_probe=True)
            self.assertEqual(anonymous.get_object.call_count, 2)
            self.assertEqual(anonymous.head_object.call_count, 2)
            self.assertEqual(signed.get_object.return_value["Body"].close.call_count, 2)
            self.assertEqual(signed.close.call_count, 2)
            self.assertEqual(anonymous.close.call_count, 2)
            signed.put_object.assert_not_called()
            anonymous.put_object.assert_not_called()

    def test_unsigned_get_or_head_readability_is_rejected(self):
        backend = ProtectedRustFSStorage(bucket_name="test-default")
        denied = ClientError({"ResponseMetadata": {"HTTPStatusCode": 403}}, "GetObject")
        for method in ("get_object", "head_object"):
            signed, anonymous = Mock(), Mock()
            signed.get_object.return_value = {"Body": Mock()}
            anonymous.get_object.side_effect = denied
            anonymous.head_object.side_effect = denied
            public_operation = getattr(anonymous, method)
            public_operation.side_effect = None
            public_operation.return_value = {"Body": Mock()} if method == "get_object" else {}
            session = Mock()
            session.client.side_effect = [signed, anonymous]
            with (
                self.subTest(method=method), override_settings(S3_PRIVATE_BUCKET="test-private"),
                patch("media_library.storage._probe_cache", None),
                patch("media_library.storage._PrivateS3Storage._create_session", return_value=session),
                patch("media_library.storage.S3Storage._save") as public_write,
            ):
                with self.assertRaisesMessage(ImproperlyConfigured, "without an S3 signature"):
                    require_private_media_storage(backend, production=True)
                public_write.assert_not_called()


def png(filename="photo.png"):
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(buffer, format="PNG")
    return ContentFile(buffer.getvalue(), name=filename)


class PrivateImageFixture(InteractiveHTMLFixture):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(
            DEBUG=False, MYBLOG_HTML_EMBED_PUBLIC_ENABLED=True, USE_X_ACCEL_REDIRECT=True,
            MEDIA_ROOT=self.directory / "default", PRIVATE_MEDIA_ROOT=self.directory / "private",
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": f"private-media-{uuid4().hex}",
                }
            },
            STORAGES={
                "default": {"BACKEND": "media_library.storage.ControlledFileSystemStorage"},
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            },
        ))
        if not Page.get_first_root_node():
            Locale.objects.get_or_create(language_code=settings.LANGUAGE_CODE)
            Page.add_root(title="Root", slug="root")
        self.collection = Collection.get_first_root_node() or Collection.add_root(name="Root")
        super().setUp()
        self.site = Site.objects.create(hostname="private.test", port=80, root_page=self.section)
        Site.clear_site_root_paths_cache()
        self.factory = RequestFactory()

    def make_image(self, *, job_id=None, filename="photo.png"):
        image = CustomImage(
            title="photo", file=png(filename), collection=self.collection,
            uploaded_by_user=self.admin, visibility=VisibilityChoices.RESTRICTED,
        )
        if job_id is not None:
            image._private_upload_key = f"p/o/{job_id.hex}/{image.public_id.hex}.png"
        image._set_image_file_metadata()
        image.save()
        return CustomImage.objects.get(pk=image.pk)

    def private_draft(self):
        job_id = uuid4()
        image = self.make_image(job_id=job_id)
        page = self._new_page(body=[DEMO, {"type": "markdown", "value": f"![private](asset://image/{image.public_id})"}],
                              featured_image=image)
        with bind_private_import_images(page, job_id, [image]), page.interactive_html_write_as(self.admin):
            self.section.add_child(instance=page)
            revision = page.save_revision(user=self.admin)
        return page, revision, image

    def request(self, user=None, *, method="GET", host="private.test", **headers):
        request = self.factory.generic(method, "/media-gateway/", HTTP_HOST=host, **headers)
        request.user = user if user is not None else AnonymousUser()
        return request

    def image_response(self, image, user=None, **kwargs):
        return serve_media_asset(self.request(user, **kwargs), "image", image.public_id)

    def drain_response(self, response):
        # Drain streaming_content so file handles close without calling HttpResponse.close(),
        # which fires request_finished and closes TestCase's atomic DB connection.
        return b"".join(response.streaming_content) if getattr(response, "streaming", False) else response.content

    def assertDenied(self, response):
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertNotIn("X-Accel-Redirect", response)


class PrivateImageLifecycleTests(PrivateImageFixture, TestCase):
    def test_private_original_and_single_and_bulk_renditions_use_only_canonical_keys(self):
        _page, _revision, image = self.private_draft()
        self.assertTrue((self.directory / "private" / image.file.name).is_file())
        with self.assertRaises(SuspiciousFileOperation):
            image.file.url
        public = self.make_image(filename=image.file.name)
        self.assertTrue(public.file.name.startswith("original_images/"))
        self.assertFalse((self.directory / "default" / "p").exists())
        single = image.get_rendition("width-8")
        bulk = image.get_renditions("width-12", "width-16")
        for rendition in [single, *bulk.values()]:
            digest = sha256(f"{image.file_hash}:{rendition.filter_spec}:{rendition.focal_point_key}".encode()).hexdigest()[:24]
            self.assertEqual(rendition.file.name, f"p/r/{image.public_id.hex}/{digest}.png")
            self.assertIsNotNone(rendition.pk)
            self.assertTrue((self.directory / "private" / rendition.file.name).exists())
        # Native bulk creation can race and return stateless objects. A repeat uses the same rows and keys.
        self.assertEqual({r.pk for r in bulk.values()}, {r.pk for r in image.get_renditions("width-12", "width-16").values()})

    def test_draft_then_publish_revalidate_and_revoke(self):
        page, revision, image = self.private_draft()
        rendition = image.get_rendition("width-8")
        member = get_user_model().objects.create_user(username="private-member")
        for user in (None, member, self.editor):
            self.assertDenied(self.image_response(image, user))
            self.assertDenied(serve_rendition_asset(self.request(user), rendition.pk))
        with patch("media_library.delivery._release_db_connections_before_stream") as close_connections:
            preview = self.image_response(image, self.admin)
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview["Cache-Control"], "private, no-store")
            self.assertEqual(preview["X-Accel-Buffering"], "yes")
            self.assertNotIn("X-Accel-Redirect", preview)
            self.assertTrue(self.drain_response(preview))
            close_connections.assert_not_called()

        revision.publish(user=self.admin)
        etags = {}
        for serve in (
            lambda **kw: self.image_response(image, **kw),
            lambda **kw: serve_rendition_asset(self.request(**kw), rendition.pk),
        ):
            full = serve()
            self.assertEqual(full.status_code, 200)
            self.assertEqual(full["X-Accel-Buffering"], "yes")
            self.assertEqual(full["Cache-Control"], "private, no-cache, must-revalidate")
            etag = full["ETag"]
            self.assertTrue(self.drain_response(full))
            etags[serve] = etag
            conditional = serve(HTTP_IF_NONE_MATCH=f'W/{etag}')
            self.assertEqual(conditional.status_code, 304)
            self.assertEqual(conditional.content, b"")
            head = serve(method="HEAD", HTTP_RANGE="bytes=2-4")
            self.assertEqual(head.status_code, 200)
            self.assertEqual(head.content, b"")
            partial = serve(HTTP_RANGE="bytes=2-4")
            self.assertEqual(partial.status_code, 206)
            self.assertEqual(len(self.drain_response(partial)), 3)
            unsatisfiable = serve(HTTP_RANGE="bytes=999999-")
            self.assertEqual(unsatisfiable.status_code, 416)
            self.assertEqual(unsatisfiable["Cache-Control"], "private, no-store")
            self.assertDenied(serve(host="foreign.test", HTTP_IF_NONE_MATCH=etag))
            self.assertDenied(serve(host="private.test:81", HTTP_IF_NONE_MATCH=etag))
        image.refresh_from_db()
        self.assertEqual(image.visibility, VisibilityChoices.RESTRICTED)

        def assert_revoked():
            for serve, etag in etags.items():
                self.assertDenied(serve(HTTP_IF_NONE_MATCH=etag))

        with override_settings(MYBLOG_HTML_EMBED_PUBLIC_ENABLED=False):
            assert_revoked()
        restriction = PageViewRestriction.objects.create(
            page=self.section, restriction_type=PageViewRestriction.PASSWORD, password="unused",
        )
        assert_revoked()
        restriction.delete()
        BlogIndexPage.objects.filter(pk=self.section.pk).update(is_recycled=True)
        assert_revoked()
        BlogIndexPage.objects.filter(pk=self.section.pk).update(is_recycled=False)
        Page.objects.filter(pk=self.section.pk).update(live=False)
        assert_revoked()
        Page.objects.filter(pk=self.section.pk).update(live=True)
        page.refresh_from_db()
        with override_settings(MYBLOG_HTML_EMBED_PUBLIC_ENABLED=False):
            page.unpublish(user=self.admin)
        assert_revoked()

    def test_public_image_survives_importer_and_job_removal(self):
        page, revision, image = self.private_draft()
        job = ImportJob.objects.create(
            job_id=uuid4(), actor=self.admin, site=self.site, parent_page_id=self.section.pk,
            type_key="blog_page", source_name="fixture.md", status=ImportJobStatus.DRAFT_CREATED,
            idempotency_key="private-test", input_digest="0" * 64,
            result_page_id=page.pk, result_revision_id=revision.pk, expires_at=timezone.now(),
        )
        ImportAsset.objects.create(job=job, asset_key="photo.png", target_public_id=image.public_id, media_type="image",
                                   filename="photo.png", expected_size=1, expected_sha256="0" * 64,
                                   object_key=image.file.name, is_staging=False)
        revision.publish(user=self.admin)
        successor = get_user_model().objects.create_superuser(username="private-successor-admin", password="unused")
        AccountLifecycleService.hard_delete(
            actor=successor,
            target_user_id=self.admin.pk,
            transfer_to_user_id=successor.pk,
            confirmed=True,
        )
        self.assertFalse(ImportJob.objects.filter(pk=job.pk).exists())
        self.assertFalse(ImportAsset.objects.filter(job_id=job.pk).exists())
        response = self.image_response(image)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.drain_response(response))

    def test_private_binding_rejects_cross_page_and_new_default_restricted_upload(self):
        page, revision, image = self.private_draft()
        with self.assertRaises(ValidationError):
            self.section.add_child(instance=self._new_page(slug="ordinary", featured_image=image))
        copied = self._new_page(slug="different-html", body=[DEMO], featured_image=image)
        with copied.interactive_html_write_as(self.admin), self.assertRaises(ValidationError):
            self.section.add_child(instance=copied)
        ordinary = self.section.add_child(instance=self._new_page(slug="ordinary-publish"))
        ordinary_revision = ordinary.save_revision(user=self.admin)
        content = {**ordinary_revision.content, "featured_image": image.pk}
        Revision.objects.filter(pk=ordinary_revision.pk).update(content=content)
        ordinary_revision.refresh_from_db()
        with self.assertRaises(ValidationError):
            ordinary_revision.publish(user=self.admin, skip_permission_checks=True)
        self.assertFalse(Page.objects.get(pk=ordinary.pk).live)

        default = self.make_image()
        edited = revision.as_object()
        edited.featured_image = default
        with self.assertRaisesMessage(ValidationError, "受控导入"):
            edited.save_revision(user=self.admin)
        # A new superuser can publish without being the importer or uploader.
        editor = get_user_model().objects.create_superuser(username="private-second-admin", password="unused")
        revision.publish(user=editor)
        edited = revision.as_object()
        edited.title = "Revised HTML with the same private cover"
        new_revision = edited.save_revision(user=editor)
        new_revision.publish(user=editor)
        self.assertEqual(Page.objects.get(pk=page.pk).live_revision_id, new_revision.pk)

    def test_missing_and_mismatched_workflow_revision_cannot_fall_back(self):
        page, _revision, _image = self.private_draft()
        other = self.section.add_child(instance=self._new_page(slug="workflow-other"))
        other_revision = other.save_revision(user=self.admin)
        workflow = SimpleNamespace(pk=9, content_object=page, current_task_state=None)
        with self.assertRaises(PermissionDenied):
            publish_approved_revision(workflow, self.admin)
        workflow.current_task_state = SimpleNamespace(workflow_state_id=9, revision_id=other_revision.pk)
        with self.assertRaises(PermissionDenied):
            publish_approved_revision(workflow, self.admin)
        self.assertFalse(Page.objects.get(pk=page.pk).live)

    def test_api_and_admin_do_not_expose_storage_urls_or_replace_original(self):
        page, revision, image = self.private_draft()
        adapter = BlogPageAdapter()
        detail = revision.as_object()
        detail.body = []
        with patch.object(ControlledFileSystemStorage, "url", side_effect=AssertionError("raw storage URL")):
            self.assertEqual(adapter.serialize_api_list_item(detail)["cover_url"], image.gateway_url)
            self.assertEqual(adapter.serialize_api_detail(detail)["featured_image"]["url"], image.gateway_url)
        form = get_image_form(CustomImage)(
            instance=image, user=self.admin, data={"title": image.title, "collection": self.collection.pk},
            files={"file": png("replacement.png")},
        )
        self.assertFalse(form.is_valid())
        self.assertIn("私有原图不可替换", str(form.errors["file"]))
        self.assertEqual(CustomImage.objects.get(pk=image.pk).file.name, image.file.name)

    def test_non_superuser_image_admin_search_excludes_private_without_filter_error(self):
        from wagtail.search.backends import get_search_backend
        from wagtail.permissions import policy_registry

        _page, _revision, private_image = self.private_draft()
        policy = policy_registry.get_by_type(CustomImage)
        qs = policy.instances_user_has_any_permission_for(self.editor, ["choose"])
        results = list(get_search_backend().search(private_image.title, qs))
        self.assertNotIn(private_image.pk, [img.pk for img in results])

    def test_private_image_public_gate_honors_env_flag_like_html_block(self):
        _page, revision, image = self.private_draft()
        revision.publish(user=self.admin)
        with override_settings(), patch.dict(
            "os.environ", {"MYBLOG_HTML_EMBED_PUBLIC_ENABLED": "1"},
        ):
            delattr(settings, "MYBLOG_HTML_EMBED_PUBLIC_ENABLED")
            resp = self.image_response(image)
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(self.drain_response(resp))

    def test_orphan_cleanup_leaves_reserved_keys_and_audit_reports_by_role(self):
        missing = self.make_image(job_id=uuid4())
        orphan = self.make_image(job_id=uuid4())
        self.assertTrue(default_storage.exists(orphan.file.name))
        orphan_key = orphan.file.name
        orphan.delete()  # The storage guard deliberately keeps orphaned bytes.
        default_path = self.directory / "default" / orphan_key
        default_path.parent.mkdir(parents=True, exist_ok=True)
        default_path.write_bytes(b"unexpected reserved key in default role")
        (self.directory / "private" / missing.file.name).unlink()
        call_command("reconcile_cross_storage", "--clean-orphan-media", "--force-delete", "--media-grace-days=0", stdout=io.StringIO())
        self.assertTrue(CustomImage.objects.filter(pk=missing.pk).exists())
        self.assertTrue(default_storage.exists(orphan_key))
        report = io.StringIO()
        call_command("reconcile_cross_storage", "--audit-private-media", stdout=report)
        result = json.loads(report.getvalue())
        self.assertIn(["private", missing.file.name], result["missing_objects"])
        self.assertIn(["private", orphan_key], result["objects_without_sql_row"])
        self.assertIn(["default", orphan_key], result["objects_without_sql_row"])
        self.assertTrue(default_path.exists())


class PrivatePublicationConcurrencyTests(PrivateImageFixture, TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires independent PostgreSQL connections and real Page row locks")
        # 前序事务测试清库后，缓存中的 ContentType 主键可能已失效。
        ContentType.objects.clear_cache()
        super().setUp()
        Person.objects.get_or_create(
            slug="anonymous",
            defaults={
                "name": "匿名",
                "is_system_anonymous": True,
                "initial": "#",
                "initial_group_rank": 1,
                "sort_key": "匿名",
            },
        )

    def publish_from_thread(self, revision_id, pid_callback=lambda pid: None):
        db = connections["default"]
        try:
            with db.cursor() as cursor:
                cursor.execute("SET lock_timeout = '8s'")
                cursor.execute("SELECT pg_backend_pid()")
                pid = cursor.fetchone()[0]
            pid_callback(pid)
            Revision.objects.get(pk=revision_id).publish(user=self.admin)
            return pid
        finally:
            db.close()

    def test_uncommitted_publish_and_failed_publish_remain_invisible_to_other_connection(self):
        class RollBackPublish(Exception):
            pass

        _page, revision, image = self.private_draft()
        # Prove reconstruction is transactional as well as the live pointer.
        MediaReferenceRecord.objects.filter(revision_id=revision.pk).delete()
        inside, release = Event(), Event()
        pids = []

        def fail_after_page_save(sender, instance, revision, **kwargs):
            self.assertTrue(instance.live)
            self.assertTrue(MediaReferenceRecord.objects.filter(revision_id=revision.pk, asset_id=image.public_id).exists())
            inside.set()
            if not release.wait(8):
                raise TimeoutError("test did not release uncommitted publisher")
            raise RollBackPublish

        page_published.connect(fail_after_page_save, sender=BlogPage, weak=False)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.publish_from_thread, revision.pk, pids.append)
                try:
                    self.assertTrue(inside.wait(8))
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_backend_pid()")
                        self.assertNotEqual(cursor.fetchone()[0], pids[0])
                    self.assertDenied(self.image_response(image))
                    self.assertFalse(MediaReferenceRecord.objects.filter(revision_id=revision.pk).exists())
                finally:
                    release.set()
                with self.assertRaises(RollBackPublish):
                    future.result(8)
        finally:
            page_published.disconnect(fail_after_page_save, sender=BlogPage)
        self.assertDenied(self.image_response(image))
        self.assertFalse(MediaReferenceRecord.objects.filter(revision_id=revision.pk).exists())

    def test_concurrent_repeat_takes_same_row_lock_and_only_publishes_once(self):
        page, revision, image = self.private_draft()
        inside, release, second_connected = Event(), Event(), Event()
        first_pids, second_pids, notifications = [], [], []

        def pause_publish(sender, instance, revision, **kwargs):
            notifications.append(revision.pk)
            inside.set()
            if not release.wait(8):
                raise TimeoutError("test did not release the Page row lock")

        def second_pid(pid):
            second_pids.append(pid)
            second_connected.set()

        page_published.connect(pause_publish, sender=BlogPage, weak=False)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.publish_from_thread, revision.pk, first_pids.append)
                try:
                    self.assertTrue(inside.wait(8))
                    second = pool.submit(self.publish_from_thread, revision.pk, second_pid)
                    self.assertTrue(second_connected.wait(8))
                    deadline = monotonic() + 5
                    blocked = False
                    while monotonic() < deadline:
                        with connection.cursor() as cursor:
                            cursor.execute("SELECT pg_blocking_pids(%s)", [second_pids[0]])
                            blocked = first_pids[0] in cursor.fetchone()[0]
                        if blocked:
                            break
                        if second.done():
                            second.result()
                            break
                        sleep(0.02)
                    self.assertTrue(blocked, "repeat publish never waited on the first transaction")
                    self.assertDenied(self.image_response(image))
                finally:
                    release.set()
                self.assertNotEqual(first.result(8), second.result(8))
        finally:
            page_published.disconnect(pause_publish, sender=BlogPage)
        self.assertEqual(notifications, [revision.pk])
        self.assertEqual(Page.objects.get(pk=page.pk).live_revision_id, revision.pk)
        refs = MediaReferenceRecord.objects.filter(page_id=page.pk, revision_id=revision.pk, asset_id=image.public_id)
        self.assertEqual(set(refs.values_list("field_name", flat=True)), {"featured_image", "body"})
        self.assertEqual(refs.count(), 2)
        response = self.image_response(image)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.drain_response(response))
