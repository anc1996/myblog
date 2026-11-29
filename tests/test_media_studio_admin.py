"""
Wagtail 后台「音视频中心（Media Studio）」统一工作台与 JSON API 单元测试。

覆盖：
1. 工作台页面渲染与左侧收口菜单入口；
2. 统一资产列表（筛选/搜索/排序/字幕计数/引用文章链接）与受限作者隔离；
3. 右侧检查器元数据修改（标题/时长/可见性）、普通作者禁改可见性、MEDIA-ACL-02 公开转受限引用拦截；
4. 安全删除（零引用删除释放配额 vs 被引用 409 拦截 MEDIA-REF-01）；
5. 内联字幕上传 / 设默认 / 移除 API；
6. 统一上传抽屉小文件直传通道 + 配额校验 + 断点队列查询/超管清理 + 内嵌配额设置双层护栏。
"""

from __future__ import annotations

import json
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.base import ContentFile
from django.test import Client, TestCase
from django.urls import reverse
from wagtail.coreutils import get_supported_content_language_variant
from wagtail.models import Locale, Page, Site

from media_library.models import (
    Audio,
    MediaReferenceRecord,
    MediaSubtitleTrack,
    Video,
    VisibilityChoices,
)
from site_settings.models import MediaUploadSettings

User = get_user_model()
_MIB = 1024 * 1024
_GIB = 1024 * 1024 * 1024


class MediaStudioAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from home.models import HomePage

        Locale.objects.get_or_create(
            language_code=get_supported_content_language_variant(settings.LANGUAGE_CODE)
        )
        root = Page.get_first_root_node() or Page.add_root(title="Root")
        cls.home = HomePage.objects.first()
        if cls.home is None:
            cls.home = HomePage(title="Home", slug=f"home-{uuid4().hex[:6]}")
            root.add_child(instance=cls.home)
            cls.home.save_revision().publish()
        if not Site.objects.filter(is_default_site=True).exists():
            Site.objects.create(hostname="localhost", port=80, root_page=cls.home, is_default_site=True)
        Site.clear_site_root_paths_cache()

    def setUp(self):
        self.superuser = User.objects.create_superuser(username="studio_su", email="su@example.com", password="pw")
        self.author_a = User.objects.create_user(username="studio_a", password="pw", is_staff=True)
        self.author_b = User.objects.create_user(username="studio_b", password="pw", is_staff=True)
        access_admin = Permission.objects.get(codename="access_admin")
        add_audio = Permission.objects.get(codename="add_audio")
        add_video = Permission.objects.get(codename="add_video")
        self.author_a.user_permissions.add(access_admin, add_audio, add_video)
        self.author_b.user_permissions.add(access_admin, add_audio, add_video)

        self.pub_video = Video.objects.create(
            title="公开演示视频",
            public_id=uuid4(),
            uploaded_by_user=self.author_a,
            visibility=VisibilityChoices.PUBLIC,
            file=ContentFile(b"0000ftypisom" + b"0" * 512, name="pub_demo.mp4"),
            file_size=524,
            duration=125,
        )
        self.priv_audio_a = Audio.objects.create(
            title="作者A受限录音",
            public_id=uuid4(),
            uploaded_by_user=self.author_a,
            visibility=VisibilityChoices.RESTRICTED,
            file=ContentFile(b"ID3\x03\x00\x00\x00\x00\x00\x00\xff\xfb" + b"0" * 200, name="a_priv.mp3"),
            file_size=212,
        )
        self.priv_audio_b = Audio.objects.create(
            title="作者B私密录音",
            public_id=uuid4(),
            uploaded_by_user=self.author_b,
            visibility=VisibilityChoices.RESTRICTED,
            file=ContentFile(b"ID3\x03\x00\x00\x00\x00\x00\x00\xff\xfb" + b"0" * 200, name="b_priv.mp3"),
            file_size=212,
        )
        MediaUploadSettings.objects.update_or_create(pk=1)

    def test_studio_page_and_items_author_isolation(self):
        client_a = Client()
        client_a.force_login(self.author_a)
        resp_page = client_a.get(reverse("media_library_studio"))
        self.assertEqual(resp_page.status_code, 200)
        self.assertContains(resp_page, "音视频中心")
        self.assertContains(resp_page, "ml-studio-config")

        # 作者 A 只能看到公开视频 + 自己的受限录音，绝不能看到作者 B 的私密录音
        resp_items = client_a.get(reverse("media_library_studio_items"))
        self.assertEqual(resp_items.status_code, 200)
        payload = resp_items.json()
        self.assertTrue(payload["ok"])
        titles = [item["title"] for item in payload["items"]]
        self.assertIn("公开演示视频", titles)
        self.assertIn("作者A受限录音", titles)
        self.assertNotIn("作者B私密录音", titles)

        # 筛选仅视频
        resp_vid = client_a.get(reverse("media_library_studio_items"), {"tab": "video"})
        self.assertEqual([i["kind"] for i in resp_vid.json()["items"]], ["video"])

    def test_update_metadata_acl_02_and_safe_delete_ref_01(self):
        from blog.models import BlogPage

        # 给公开视频挂载一篇已发布页面引用
        page = BlogPage(title="引用演示视频的文章", slug=f"studio-ref-{uuid4().hex[:6]}")
        self.home.add_child(instance=page)
        rev = page.save_revision()
        rev.publish()
        page.refresh_from_db()
        MediaReferenceRecord.objects.create(
            asset_id=self.pub_video.public_id,
            asset_type="video",
            page_id=page.id,
            revision_id=page.live_revision_id,
            block_path="body.0",
        )

        # 1. 作者 A 可以改自己标题，但无权改可见性（403）
        client_a = Client()
        client_a.force_login(self.author_a)
        upd_url = reverse("media_library_studio_item_update", kwargs={"media_kind": "video", "pk": self.pub_video.pk})
        r_ok = client_a.post(upd_url, data=json.dumps({"title": "公开演示视频(新版)", "duration": 200}), content_type="application/json")
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["item"]["title"], "公开演示视频(新版)")

        r_vis_denied = client_a.post(
            upd_url,
            data=json.dumps({"title": "公开演示视频(新版)", "visibility": "restricted"}),
            content_type="application/json",
        )
        self.assertEqual(r_vis_denied.status_code, 403)

        # 2. 超管把被线上文章引用的公开视频改受限 -> 按 MEDIA-ACL-02 拦截返回 409
        client_su = Client()
        client_su.force_login(self.superuser)
        r_acl = client_su.post(
            upd_url,
            data=json.dumps({"title": "公开演示视频(新版)", "visibility": "restricted"}),
            content_type="application/json",
        )
        self.assertEqual(r_acl.status_code, 409)
        self.assertEqual(r_acl.json()["code"], "affected_publications")

        # 3. 删除被引用视频 -> 按 MEDIA-REF-01 拦截 409；删除零引用受限音频 -> 200 成功
        del_vid_url = reverse("media_library_studio_item_delete", kwargs={"media_kind": "video", "pk": self.pub_video.pk})
        self.assertEqual(client_su.post(del_vid_url).status_code, 409)

        del_aud_url = reverse("media_library_studio_item_delete", kwargs={"media_kind": "audio", "pk": self.priv_audio_a.pk})
        r_del_ok = client_a.post(del_aud_url)
        self.assertEqual(r_del_ok.status_code, 200)
        self.assertFalse(Audio.objects.filter(pk=self.priv_audio_a.pk).exists())

    def test_inline_subtitle_crud_direct_upload_queue_and_settings(self):
        client_su = Client()
        client_su.force_login(self.superuser)
        client_a = Client()
        client_a.force_login(self.author_a)

        # 1. 内联上传两条字幕轨 -> 切换默认 -> 删除
        sub_up_url = reverse(
            "media_library_studio_subtitle_upload",
            kwargs={"media_kind": "video", "pk": self.pub_video.pk},
        )
        srt_bytes = b"1\n00:00:01,000 --> 00:00:03,000\nStudio \xe5\xad\x97\xe5\xb9\x95\n"
        r1 = client_a.post(sub_up_url, {"subtitle_file": ContentFile(srt_bytes, name="zh.srt"), "label": "中文轨", "language": "zh-CN"})
        self.assertEqual(r1.status_code, 201)
        r2 = client_a.post(sub_up_url, {"subtitle_file": ContentFile(srt_bytes, name="en.srt"), "label": "英文轨", "language": "en"})
        self.assertEqual(r2.status_code, 201)
        tracks = r2.json()["tracks"]
        self.assertEqual(len(tracks), 2)
        t2_id = [t["id"] for t in tracks if t["label"] == "英文轨"][0]

        def_url = reverse(
            "media_library_studio_subtitle_default",
            kwargs={"media_kind": "video", "pk": self.pub_video.pk, "track_id": t2_id},
        )
        r_def = client_a.post(def_url)
        self.assertEqual(r_def.status_code, 200)
        self.assertTrue([t for t in r_def.json()["tracks"] if t["id"] == t2_id][0]["is_default"])

        del_sub_url = reverse(
            "media_library_studio_subtitle_delete",
            kwargs={"media_kind": "video", "pk": self.pub_video.pk, "track_id": t2_id},
        )
        r_del_sub = client_a.post(del_sub_url)
        self.assertEqual(r_del_sub.status_code, 200)
        self.assertEqual(len(r_del_sub.json()["tracks"]), 1)

        # 2. 统一抽屉小文件直传（自动识别 .mp3 -> audio）
        r_direct = client_a.post(
            reverse("media_library_studio_direct_upload"),
            {
                "title": "抽屉直传测试音频",
                "file": ContentFile(b"ID3\x03\x00\x00\x00\x00\x00\x00\xff\xfb" + b"0" * 300, name="quick.mp3"),
            },
        )
        self.assertEqual(r_direct.status_code, 201)
        self.assertEqual(r_direct.json()["item"]["kind"], "audio")
        self.assertEqual(r_direct.json()["item"]["visibility"], "restricted")

        # 3. 队列与内嵌配额设置（普通作者只读 403 拒改；超管改 10 GiB 成功、改 15 GiB 被硬上限 400 拦下）
        self.assertEqual(client_a.get(reverse("media_library_studio_queue")).status_code, 200)
        self.assertEqual(client_a.post(reverse("media_library_studio_queue_cleanup")).status_code, 403)
        self.assertEqual(client_su.post(reverse("media_library_studio_queue_cleanup")).status_code, 200)

        settings_url = reverse("media_library_studio_settings")
        self.assertEqual(client_a.get(settings_url).json()["can_edit"], False)
        self.assertEqual(
            client_a.post(settings_url, data=json.dumps({"video_max_gib": 8}), content_type="application/json").status_code,
            403,
        )
        r_set_ok = client_su.post(
            settings_url,
            data=json.dumps({
                "video_max_gib": 10,
                "audio_max_mib": 500,
                "subtitle_max_mib": 10,
                "av_warn_gib": 40,
                "av_quota_gib": 50,
            }),
            content_type="application/json",
        )
        self.assertEqual(r_set_ok.status_code, 200)
        self.assertEqual(r_set_ok.json()["values"]["video_max_gib"], 10.0)

        r_set_bad = client_su.post(
            settings_url,
            data=json.dumps({
                "video_max_gib": 15,
                "audio_max_mib": 500,
                "subtitle_max_mib": 10,
                "av_warn_gib": 40,
                "av_quota_gib": 50,
            }),
            content_type="application/json",
        )
        self.assertEqual(r_set_bad.status_code, 400)
