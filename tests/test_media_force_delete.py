"""受控媒体删除（MEDIA-REF-01 精确提示 + 超级管理员受控强删）回归测试。"""

from datetime import date
from io import BytesIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import Client, TestCase
from PIL import Image
from wagtail.models import Collection, GroupCollectionPermission, Page, Site

from blog.models import BlogIndexPage, BlogPage
from content_blocks.contracts import MediaReference
from home.models import HomePage
from media_library.models import CustomDocument, CustomImage, MediaReferenceRecord
from media_library.references import MediaReferenceTracker
from media_library.signals import allow_superuser_force_media_delete


def _make_png(name: str = "test.png") -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (8, 8), color=(64, 128, 192)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


class MediaForceDeleteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.superuser = User.objects.create_superuser(
            username=f"mfd-root-{uuid4().hex[:6]}",
            email=f"mfd-root-{uuid4().hex[:6]}@example.test",
            password="TestPassword!123",
        )
        cls.editor = User.objects.create_user(
            username=f"mfd-ed-{uuid4().hex[:6]}",
            email=f"mfd-ed-{uuid4().hex[:6]}@example.test",
            password="TestPassword!123",
            is_staff=True,
        )
        root_col = Collection.get_first_root_node()
        editors_group = Group.objects.create(name=f"MFD Editors {uuid4().hex[:6]}")
        editors_group.permissions.add(
            Permission.objects.get(content_type__app_label="wagtailadmin", codename="access_admin")
        )
        for codename in ("add_image", "change_image", "choose_image", "add_document", "change_document", "choose_document"):
            app_label = "wagtailimages" if "image" in codename else "wagtaildocs"
            perm = Permission.objects.get(content_type__app_label=app_label, codename=codename)
            GroupCollectionPermission.objects.create(group=editors_group, collection=root_col, permission=perm)
        cls.editor.groups.add(editors_group)

        root = Page.get_first_root_node() or Page.add_root(title="Root")
        cls.home = HomePage.objects.first()
        if cls.home is None:
            cls.home = HomePage(title="MFD Home", slug=f"mfd-home-{uuid4().hex[:6]}")
            root.add_child(instance=cls.home)
            cls.home.save_revision().publish()
        if not Site.objects.filter(hostname="testserver").exists():
            Site.objects.create(
                hostname="testserver",
                port=80,
                root_page=cls.home,
                is_default_site=not Site.objects.filter(is_default_site=True).exists(),
            )
        Site.clear_site_root_paths_cache()

        cls.col = BlogIndexPage(title="MFD Col", slug=f"mfd-col-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.col)
        cls.col.save_revision().publish()

        cls.post = BlogPage(title="MFD 文章", slug=f"mfd-post-{uuid4().hex[:6]}", authored_on=date(2026, 12, 31))
        cls.col.add_child(instance=cls.post)
        cls.rev1 = cls.post.save_revision()
        cls.rev1.publish()
        cls.rev2 = cls.post.save_revision()
        cls.rev2.publish()
        cls.post.refresh_from_db()

    def _make_img(self, title: str, *, owner=None) -> CustomImage:
        return CustomImage.objects.create(
            title=title,
            public_id=uuid4(),
            file=_make_png(f"{uuid4().hex[:6]}.png"),
            uploaded_by_user=owner or self.superuser,
        )

    def _register_ref(self, asset, rev_id: int, asset_type: str = "image"):
        MediaReferenceTracker.register_revision_references(
            page_id=self.post.id,
            revision_id=rev_id,
            references=[MediaReference(asset_id=asset.public_id, asset_type=asset_type, block_path="body.0")],
        )

    def _msg_text(self, response) -> str:
        return " ".join(str(m) for m in get_messages(response.wsgi_request))

    def test_bypass_rejects_non_superuser_and_direct_delete_stays_blocked(self):
        img = self._make_img("live-ref-img")
        self._register_ref(img, self.rev2.id)

        with self.assertRaises(PermissionDenied):
            with allow_superuser_force_media_delete(self.editor):
                pass

        with self.assertRaises(PermissionDenied) as ctx:
            with transaction.atomic():
                img.delete()
        self.assertIn("当前线上版本", str(ctx.exception))
        self.assertIn(str(self.post.id), str(ctx.exception))
        self.assertTrue(CustomImage.objects.filter(pk=img.pk).exists())

    def test_non_superuser_bulk_and_single_delete_show_clear_ref_reason(self):
        img = self._make_img("editor-live-img", owner=self.editor)
        self._register_ref(img, self.rev2.id)

        client = Client()
        client.force_login(self.editor)

        bulk_url = f"/admin/bulk/media_library/customimage/delete/?id={img.id}&next=%2Fadmin%2Fimages%2F"
        resp = client.post(bulk_url)
        self.assertEqual(resp.status_code, 302)
        msg = self._msg_text(resp)
        self.assertIn("当前线上版本", msg)
        self.assertNotIn("没有权限访问", msg)
        self.assertTrue(CustomImage.objects.filter(pk=img.pk).exists())

        single_resp = client.post(f"/admin/images/{img.id}/delete/")
        self.assertEqual(single_resp.status_code, 302)
        single_msg = self._msg_text(single_resp)
        self.assertIn("当前线上版本", single_msg)
        self.assertNotIn("没有权限访问", single_msg)
        self.assertTrue(CustomImage.objects.filter(pk=img.pk).exists())

    def test_superuser_bulk_delete_history_only_succeeds_and_clears_refs(self):
        img1 = self._make_img("hist-1")
        img2 = self._make_img("hist-2")
        self._register_ref(img1, self.rev1.id)
        self._register_ref(img2, self.rev1.id)

        client = Client()
        client.force_login(self.superuser)

        bulk_url = f"/admin/bulk/media_library/customimage/delete/?id={img1.id}&id={img2.id}&next=%2Fadmin%2Fimages%2F"
        resp = client.post(bulk_url)
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(CustomImage.objects.filter(pk__in=[img1.pk, img2.pk]).exists())
        self.assertEqual(MediaReferenceRecord.objects.filter(asset_id__in=[img1.public_id, img2.public_id]).count(), 0)
        self.assertIn("已强制删除 2 项", self._msg_text(resp))

    def test_superuser_bulk_delete_live_ref_requires_confirm_then_deletes(self):
        img = self._make_img("live-confirm-img")
        self._register_ref(img, self.rev2.id)

        client = Client()
        client.force_login(self.superuser)

        bulk_url = f"/admin/bulk/media_library/customimage/delete/?id={img.id}&next=%2Fadmin%2Fimages%2F"
        r1 = client.post(bulk_url)
        self.assertEqual(r1.status_code, 200)
        self.assertContains(r1, "确认强制删除受引用媒体")
        self.assertContains(r1, "当前线上版本")
        self.assertContains(r1, self.post.title)
        self.assertTrue(CustomImage.objects.filter(pk=img.pk).exists())

        r2 = client.post(bulk_url, {"force_delete_confirm": "1"})
        self.assertEqual(r2.status_code, 302)
        self.assertFalse(CustomImage.objects.filter(pk=img.pk).exists())
        self.assertEqual(MediaReferenceRecord.objects.filter(asset_id=img.public_id).count(), 0)

    def test_superuser_single_image_and_document_force_delete(self):
        img = self._make_img("single-live-img")
        self._register_ref(img, self.post.live_revision_id)
        can_delete, _, details = MediaReferenceTracker.check_asset_references(img.public_id)
        self.assertFalse(can_delete)
        self.assertEqual(details[0]["revision_id"], self.post.live_revision_id)
        self.assertEqual(
            MediaReferenceRecord.objects.filter(asset_id=img.public_id).count(),
            1,
        )

        doc = CustomDocument.objects.create(
            title="single-live-doc",
            public_id=uuid4(),
            file=ContentFile(b"hello", name=f"{uuid4().hex[:6]}.txt"),
            uploaded_by_user=self.superuser,
        )
        MediaReferenceTracker.register_revision_references(
            page_id=self.post.id,
            revision_id=self.post.live_revision_id,
            references=[
                MediaReference(asset_id=img.public_id, asset_type="image", block_path="body.0"),
                MediaReference(asset_id=doc.public_id, asset_type="document", block_path="body.1"),
            ],
        )

        client = Client()
        client.force_login(self.superuser)

        r_img_1 = client.post(f"/admin/images/{img.id}/delete/")
        self.assertEqual(
            r_img_1.status_code,
            200,
            f"url={getattr(r_img_1, 'url', None)} msg={self._msg_text(r_img_1)}",
        )
        self.assertTrue(CustomImage.objects.filter(pk=img.pk).exists())
        r_img_2 = client.post(f"/admin/images/{img.id}/delete/", {"force_delete_confirm": "1"})
        self.assertEqual(r_img_2.status_code, 302)
        self.assertFalse(CustomImage.objects.filter(pk=img.pk).exists())
        self.assertEqual(MediaReferenceRecord.objects.filter(asset_id=img.public_id).count(), 0)

        r_doc_1 = client.post(f"/admin/documents/delete/{doc.id}/")
        self.assertEqual(r_doc_1.status_code, 200)
        self.assertTrue(CustomDocument.objects.filter(pk=doc.pk).exists())
        r_doc_2 = client.post(f"/admin/documents/delete/{doc.id}/", {"force_delete_confirm": "1"})
        self.assertEqual(r_doc_2.status_code, 302)
        self.assertFalse(CustomDocument.objects.filter(pk=doc.pk).exists())
        self.assertEqual(MediaReferenceRecord.objects.filter(asset_id=doc.public_id).count(), 0)
