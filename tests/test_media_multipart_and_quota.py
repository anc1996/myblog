"""
第 2 期单元测试：4GB 后台 8 MiB 分片断点续传（RustFS S3 Multipart）、
MediaUploadSettings 双层护栏与全站音视频配额、容器魔数（含大封面 MP3 与非 FastStart MP4）与超期清理命令。
"""

from __future__ import annotations

from datetime import timedelta
import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from media_library.models import (
    Audio,
    MediaUploadSession,
    UploadMediaTypeChoices,
    UploadSessionStateChoices,
    Video,
    VisibilityChoices,
)
from media_library.multipart import (
    check_av_quota_for_size,
    get_av_storage_usage_snapshot,
    verify_container_magic_bytes,
)
from site_settings.models import MediaUploadSettings, MediaUploadSettingsForm

User = get_user_model()
_MIB = 1024 * 1024
_GIB = 1024 * 1024 * 1024


def _encode_synchsafe(n: int) -> bytes:
    return bytes([
        (n >> 21) & 0x7F,
        (n >> 14) & 0x7F,
        (n >> 7) & 0x7F,
        n & 0x7F,
    ])


class MediaUploadSettingsAndMagicTests(TestCase):
    """后台 10 GiB 软硬双层护栏与容器魔数测试"""

    def test_settings_form_allows_10gb_within_hard_cap_and_blocks_overflow(self):
        from wagtail.admin.panels import get_edit_handler

        inst, _ = MediaUploadSettings.objects.get_or_create(pk=1)
        form_cls = get_edit_handler(MediaUploadSettings).get_form_class()

        # 合法：10 GiB 单视频在默认 10 GiB 硬上限内，警戒 40 GiB < 封顶 50 GiB
        form_ok = form_cls(
            data={
                "video_max_gib": "10.00",
                "audio_max_mib": "500",
                "subtitle_max_mib": "10",
                "av_warn_gib": "40.00",
                "av_quota_gib": "50.00",
            },
            instance=inst,
        )
        self.assertTrue(form_ok.is_valid(), form_ok.errors)
        saved = form_ok.save()
        self.assertEqual(saved.video_max_bytes, 10 * _GIB)

        # 越界：单视频 12 GiB 超过默认 10 GiB 服务端硬上限 + 警戒线 >= 封顶
        form_bad = form_cls(
            data={
                "video_max_gib": "12.00",
                "audio_max_mib": "500",
                "subtitle_max_mib": "10",
                "av_warn_gib": "60.00",
                "av_quota_gib": "50.00",
            },
            instance=saved,
        )
        self.assertFalse(form_bad.is_valid())
        self.assertIn("video_max_gib", form_bad.errors)
        self.assertIn("av_warn_gib", form_bad.errors)

    def test_container_magic_mp4_non_faststart_and_mp3_large_id3v2(self):
        # 1. 非 FastStart MP4（前 64 KiB 仅有 ftyp + mdat，无 moov）：放行并给出温和 FastStart 提示
        non_faststart_mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isom\x00\x00\x00\x08mdat" + (b"\x00" * 100)
        ok, reason, hint = verify_container_magic_bytes(non_faststart_mp4, ".mp4", 4 * _GIB)
        self.assertTrue(ok, reason)
        self.assertTrue(hint)

        # 2. FastStart MP4（含 moov）：放行且无需提示
        faststart_mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isom\x00\x00\x00\x08moov" + (b"\x00" * 100)
        ok, reason, hint = verify_container_magic_bytes(faststart_mp4, ".mp4", 1024 * 1024)
        self.assertTrue(ok, reason)
        self.assertFalse(hint)

        # 3. 伪造 MP4（纯文本冒充）：拒绝
        ok, reason, _ = verify_container_magic_bytes(b"<html>not a video file at all</html>", ".mp4", 2048)
        self.assertFalse(ok)

        # 4. 内嵌 128 KiB 高清封面的合法 MP3（ID3v2 超过前 64 KiB 窗口）：触发二次 Range 读取后通过
        id3_body_size = 128 * 1024
        mp3_head = b"ID3\x03\x00\x00" + _encode_synchsafe(id3_body_size) + (b"\x00" * 1024)
        range_calls = []

        def fake_range_reader(start: int, end: int) -> bytes:
            range_calls.append((start, end))
            return b"\x00\x00\xff\xfb\x90\x00" + (b"\x00" * 64)

        ok, reason, _ = verify_container_magic_bytes(
            mp3_head, ".mp3", 5 * _MIB, read_range_fn=fake_range_reader
        )
        self.assertTrue(ok, reason)
        self.assertEqual(len(range_calls), 1)
        self.assertEqual(range_calls[0][0], 10 + id3_body_size)

        # 5. ID3v2 之后无真实 MP3 帧头：拒绝
        ok, _, _ = verify_container_magic_bytes(
            mp3_head, ".mp3", 5 * _MIB, read_range_fn=lambda s, e: b"NOT_MP3_AUDIO" * 10
        )
        self.assertFalse(ok)


class _FakeS3Client:
    """内存模拟 RustFS S3 Multipart 协议，验证端到端分片、合并、取消与清理。"""

    def __init__(self):
        self.uploads: dict[str, dict] = {}
        self.objects: dict[str, bytes] = {}
        self.aborted_ids: list[str] = []

    def create_multipart_upload(self, Bucket, Key, ContentType=None, Metadata=None):
        uid = f"upload-{uuid4().hex[:10]}"
        self.uploads[uid] = {"bucket": Bucket, "key": Key, "parts": {}, "metadata": Metadata or {}}
        return {"UploadId": uid}

    def upload_part(self, Bucket, Key, UploadId, PartNumber, Body):
        data = Body if isinstance(Body, (bytes, bytearray)) else Body.read()
        etag = f'"etag-{PartNumber}-{len(data)}"'
        self.uploads[UploadId]["parts"][int(PartNumber)] = {"data": bytes(data), "etag": etag}
        return {"ETag": etag}

    def list_parts(self, Bucket, Key, UploadId, PartNumberMarker=None):
        parts = [
            {"PartNumber": num, "Size": len(info["data"]), "ETag": info["etag"]}
            for num, info in sorted(self.uploads[UploadId]["parts"].items())
        ]
        return {"Parts": parts, "IsTruncated": False}

    def complete_multipart_upload(self, Bucket, Key, UploadId, MultipartUpload):
        up = self.uploads.pop(UploadId)
        assembled = b"".join(up["parts"][p["PartNumber"]]["data"] for p in MultipartUpload["Parts"])
        self.objects[Key] = assembled
        return {"Location": f"s3://{Bucket}/{Key}", "ETag": '"final-etag"'}

    def abort_multipart_upload(self, Bucket, Key, UploadId):
        self.uploads.pop(UploadId, None)
        self.aborted_ids.append(UploadId)
        return {}

    def head_object(self, Bucket, Key):
        data = self.objects[Key]
        return {"ContentLength": len(data), "ETag": '"final-etag"'}

    def get_object(self, Bucket, Key, Range=None):
        data = self.objects[Key]
        if Range and Range.startswith("bytes="):
            s_str, e_str = Range[6:].split("-", 1)
            s, e = int(s_str), int(e_str)
            sliced = data[s : e + 1]
        else:
            sliced = data
        return {"Body": io.BytesIO(sliced), "ContentLength": len(sliced)}


@override_settings(MEDIA_MULTIPART_PART_SIZE=5 * _MIB)
class MultipartResumableUploadApiTests(TestCase):
    """分片续传 API 全链路、作者隔离、配额保护与超期清理测试"""

    def setUp(self):
        self.owner = User.objects.create_user(username="up_owner", password="pw", is_staff=True)
        self.other = User.objects.create_user(username="up_other", password="pw", is_staff=True)
        access_admin = Permission.objects.get(codename="access_admin")
        add_video = Permission.objects.get(codename="add_video")
        self.owner.user_permissions.add(access_admin, add_video)
        self.other.user_permissions.add(access_admin, add_video)

        self.fake_client = _FakeS3Client()
        self.fake_storage = SimpleNamespace(
            bucket_name="myblog-private",
            connection=SimpleNamespace(meta=SimpleNamespace(client=self.fake_client)),
            _clean_name=lambda n: n,
            _normalize_name=lambda n: n.lstrip("/"),
        )
        MediaUploadSettings.objects.update_or_create(
            pk=1,
            defaults={
                "video_max_bytes": 5 * _GIB,
                "audio_max_bytes": 500 * _MIB,
                "subtitle_max_bytes": 10 * _MIB,
                "av_warn_bytes": 20 * _MIB,
                "av_quota_bytes": 30 * _MIB,
            },
        )

    def test_full_multipart_resume_complete_isolation_and_quota(self):
        header = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isom\x00\x00\x00\x08moov"
        part1 = header + (b"A" * (5 * _MIB - len(header)))
        part2 = b"B" * (1 * _MIB)
        total_size = len(part1) + len(part2)

        client = Client()
        client.force_login(self.owner)
        other_client = Client()
        other_client.force_login(self.other)

        with patch("media_library.multipart.default_storage", self.fake_storage):
            # 1. init 创建会话并预占配额
            init_url = reverse("media_library_upload_init")
            resp1 = client.post(
                init_url,
                data=json.dumps({
                    "media_type": "video",
                    "title": "6MB 测试分片视频",
                    "original_name": "lecture.mp4",
                    "expected_size": total_size,
                    "fingerprint": "fp-video-6m",
                    "idempotency_key": "idem-1",
                }),
                content_type="application/json",
            )
            self.assertEqual(resp1.status_code, 201)
            d1 = resp1.json()
            self.assertTrue(d1["ok"])
            self.assertEqual(d1["total_parts"], 2)
            sid = d1["session_id"]

            snap = get_av_storage_usage_snapshot()
            self.assertEqual(snap["reserved_bytes"], total_size)

            # 2. 相同指纹重进 init 自动续传，绝不重复扣配额
            resp_resume = client.post(
                init_url,
                data=json.dumps({
                    "media_type": "video",
                    "title": "6MB 测试分片视频",
                    "original_name": "lecture.mp4",
                    "expected_size": total_size,
                    "fingerprint": "fp-video-6m",
                    "idempotency_key": "idem-new-after-refresh",
                }),
                content_type="application/json",
            )
            self.assertEqual(resp_resume.status_code, 200)
            self.assertEqual(resp_resume.json()["session_id"], sid)
            self.assertTrue(resp_resume.json()["resumed"])
            self.assertEqual(get_av_storage_usage_snapshot()["reserved_bytes"], total_size)

            # 3. 越权作者无法窥探或上传他人会话
            status_url = reverse("media_library_upload_status", kwargs={"session_id": sid})
            self.assertEqual(other_client.get(status_url).status_code, 403)

            # 4. 上传第 1 片 -> 查 status 确认断点记录
            p1_url = reverse("media_library_upload_part", kwargs={"session_id": sid, "part_number": 1})
            r_p1 = client.put(p1_url, data=part1, content_type="application/octet-stream")
            self.assertEqual(r_p1.status_code, 200)
            self.assertEqual(client.get(status_url).json()["uploaded_parts"], [1])

            # 4.1 拒绝用不同正文覆写已确认的第 1 片（409）
            tampered_p1 = b"Z" * len(part1)
            r_tamper = client.put(p1_url, data=tampered_p1, content_type="application/octet-stream")
            self.assertEqual(r_tamper.status_code, 409)
            self.assertEqual(r_tamper.json()["code"], "part_digest_mismatch")

            # 5. 上传第 2 片 -> complete 合并入库
            p2_url = reverse("media_library_upload_part", kwargs={"session_id": sid, "part_number": 2})
            r_p2 = client.put(p2_url, data=part2, content_type="application/octet-stream")
            self.assertEqual(r_p2.status_code, 200)

            comp_url = reverse("media_library_upload_complete", kwargs={"session_id": sid})
            r_comp = client.post(comp_url)
            self.assertEqual(r_comp.status_code, 200)
            cd = r_comp.json()
            self.assertTrue(cd["ok"])
            self.assertEqual(cd["file_size"], total_size)
            self.assertFalse(cd["faststart_hint"])

            video = Video.objects.get(pk=cd["asset_pk"])
            self.assertEqual(video.uploaded_by_user_id, self.owner.pk)
            self.assertEqual(video.visibility, VisibilityChoices.RESTRICTED)
            self.assertEqual(video.file_size, total_size)
            self.assertEqual(video.file.name, video.storage_key)

            # 5.1 编辑已有大视频的标题（不更换文件）：不应触发 300MiB 小文件表单拦截或重复配额检查
            from media_library.forms import VideoUploadForm
            edit_form = VideoUploadForm(data={"title": "改名后的大视频"}, instance=video)
            self.assertTrue(edit_form.is_valid(), edit_form.errors)

            # 6. 幂等重复 complete 返回同一资产；已完成会话拒绝 abort
            r_comp2 = client.post(comp_url)
            self.assertEqual(r_comp2.status_code, 200)
            self.assertEqual(r_comp2.json()["asset_pk"], video.pk)
            self.assertTrue(r_comp2.json()["already_completed"])

            abort_url = reverse("media_library_upload_abort", kwargs={"session_id": sid})
            self.assertEqual(client.post(abort_url).status_code, 409)

            # 7. 配额已无缝从 reserved 转为 stored
            snap_after = get_av_storage_usage_snapshot()
            self.assertEqual(snap_after["reserved_bytes"], 0)
            self.assertEqual(snap_after["stored_bytes"], total_size)

            # 8. 剩余配额约 24 MiB，申请 25 MiB 必须被 413 拦截，小文件表单共用检查同样拦截
            resp_over = client.post(
                init_url,
                data=json.dumps({
                    "media_type": "video",
                    "title": "超配额视频",
                    "original_name": "too_big.mp4",
                    "expected_size": 25 * _MIB,
                    "fingerprint": "fp-over",
                    "idempotency_key": "idem-over",
                }),
                content_type="application/json",
            )
            self.assertEqual(resp_over.status_code, 413)
            with self.assertRaises(ValidationError):
                check_av_quota_for_size(25 * _MIB)

    def test_abort_and_cleanup_abandoned_command_release_quota(self):
        client = Client()
        client.force_login(self.owner)
        with patch("media_library.multipart.default_storage", self.fake_storage):
            init_url = reverse("media_library_upload_init")
            r1 = client.post(
                init_url,
                data=json.dumps({
                    "media_type": "video",
                    "title": "主动取消任务",
                    "original_name": "cancel.mp4",
                    "expected_size": 6 * _MIB,
                    "fingerprint": "fp-cancel",
                    "idempotency_key": "idem-cancel",
                }),
                content_type="application/json",
            )
            sid1 = r1.json()["session_id"]
            abort_url = reverse("media_library_upload_abort", kwargs={"session_id": sid1})
            self.assertEqual(client.post(abort_url).status_code, 200)
            self.assertEqual(get_av_storage_usage_snapshot()["reserved_bytes"], 0)

            # 构造一条 30 小时前无活动的僵尸会话
            r2 = client.post(
                init_url,
                data=json.dumps({
                    "media_type": "video",
                    "title": "僵尸会话",
                    "original_name": "stale.mp4",
                    "expected_size": 7 * _MIB,
                    "fingerprint": "fp-stale",
                    "idempotency_key": "idem-stale",
                }),
                content_type="application/json",
            )
            sid2 = r2.json()["session_id"]
            MediaUploadSession.objects.filter(public_id=sid2).update(
                last_activity_at=timezone.now() - timedelta(hours=30)
            )
            out = io.StringIO()
            call_command("cleanup_abandoned_media_uploads", hours=24, stdout=out)
            self.assertIn("已清理 1 个", out.getvalue())
            self.assertEqual(
                MediaUploadSession.objects.get(public_id=sid2).state,
                UploadSessionStateChoices.ABORTED,
            )
            self.assertEqual(get_av_storage_usage_snapshot()["reserved_bytes"], 0)

    def test_local_fallback_without_rustfs_rejects_multipart_init_cleanly(self):
        client = Client()
        client.force_login(self.owner)
        local_storage = SimpleNamespace(location="/tmp/local")
        with patch("media_library.multipart.default_storage", local_storage):
            resp = client.post(
                reverse("media_library_upload_init"),
                data=json.dumps({
                    "media_type": "video",
                    "title": "无 RustFS 测试",
                    "original_name": "a.mp4",
                    "expected_size": 10 * _MIB,
                    "fingerprint": "fp-local",
                    "idempotency_key": "idem-local",
                }),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 503)
            self.assertEqual(resp.json()["code"], "rustfs_required")

            page_resp = client.get(reverse("media_library_resumable_upload_page", kwargs={"media_kind": "video"}))
            self.assertEqual(page_resp.status_code, 200)
