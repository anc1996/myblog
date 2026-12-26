"""
第 1 期单元测试：4GB 零 OOM 流式 Range 206 交付、四格式字幕/歌词/会议转写解析、
MediaSubtitleTrack 权限隔离与前后台渲染契约。
"""

from __future__ import annotations

import io
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from content_blocks.blocks.media import CustomAudioBlock, CustomVideoBlock
from content_blocks.sanitizer import sanitize_html
from media_library.delivery import serve_media_asset, serve_subtitle_asset
from media_library.models import (
    Audio,
    MediaSubtitleTrack,
    SubtitleFormatChoices,
    SubtitleKindChoices,
    Video,
    VisibilityChoices,
)
from media_library.subtitles import (
    create_subtitle_track_for_asset,
    parse_and_normalize_subtitle,
    set_default_subtitle_track,
)

User = get_user_model()


def _read_response_bytes(response) -> bytes:
    if getattr(response, "streaming", False):
        return b"".join(response.streaming_content)
    return response.content


class SubtitleParserTests(TestCase):
    """四格式字幕/歌词/会议转写解析、编码回退与 XSS 清洗测试"""

    def test_srt_standard_and_speaker_prefix(self):
        srt = (
            "\n1\n"
            "00:00:01,560 --> 00:00:08,080\n"
            "李卡: 以省市区去学习贯彻全会精神\n\n"
            "2\n"
            "01:17:43,000 --> 01:18:12,010\n"
            "邹锡鸿: 结束语 <script>alert(1)</script>\n"
        ).encode("utf-8")
        vtt, count = parse_and_normalize_subtitle(srt, "srt")
        self.assertEqual(count, 2)
        self.assertTrue(vtt.startswith("WEBVTT\n\n"))
        self.assertIn("00:00:01.560 --> 00:00:08.080", vtt)
        self.assertIn("01:17:43.000 --> 01:18:12.010", vtt)
        self.assertIn("李卡: 以省市区去学习贯彻全会精神", vtt)
        self.assertNotIn("<script>", vtt)

    def test_vtt_strips_style_region_note_and_tags(self):
        raw_vtt = (
            "WEBVTT\n\n"
            "STYLE\n::cue { color: red; }\n\n"
            "NOTE 内部备注不应保留\n\n"
            "00:00:01.000 --> 00:00:03.500 align:start\n"
            "<c.evil>第一句</c> --> 尝试注入\n"
        ).encode("utf-8")
        vtt, count = parse_and_normalize_subtitle(raw_vtt, "vtt")
        self.assertEqual(count, 1)
        self.assertNotIn("STYLE", vtt)
        self.assertNotIn("NOTE", vtt)
        self.assertNotIn("<c.evil>", vtt)
        self.assertIn("第一句 -&gt; 尝试注入", vtt)

    def test_meeting_txt_with_duration_header_keywords_and_hour_rollover(self):
        txt = (
            "2026年11月13日 下午 5:49|1小时 18分钟 12秒\n\n"
            "关键词:\n"
            "全会、同志、干部\n\n"
            "文字记录:\n"
            "李卡 00:01 \n"
            "第一段发言。\n\n"
            "发言人 1 59:38 \n"
            "跨小时前发言。\n\n"
            "林智尧 01:10:34 \n"
            "跨小时后发言。\n\n"
            "邹锡鸿 01:17:43 \n"
            "最后一段总结。\n"
        ).encode("utf-8")
        vtt, count = parse_and_normalize_subtitle(txt, "txt")
        self.assertEqual(count, 4)
        self.assertNotIn("关键词", vtt)
        self.assertIn("00:00:01.000 --> 00:59:38.000\n李卡: 第一段发言。", vtt)
        self.assertIn("00:59:38.000 --> 01:10:34.000\n发言人 1: 跨小时前发言。", vtt)
        self.assertIn("01:17:43.000 --> 01:18:12.000\n邹锡鸿: 最后一段总结。", vtt)

    def test_meeting_txt_rejects_backwards_timestamps(self):
        txt = "文字记录:\n甲 00:10\n第一段\n乙 00:05\n倒序\n".encode("utf-8")
        with self.assertRaises(ValidationError):
            parse_and_normalize_subtitle(txt, "txt")

    def test_lrc_multi_timestamp_offset_and_gb18030_fallback(self):
        lrc_text = (
            "[ti:测试歌曲]\n"
            "[offset:500]\n"
            "[00:01.00][00:10.50]副歌重复句\n"
            "[00:05.20]主歌第一句\n"
        )
        vtt, count = parse_and_normalize_subtitle(lrc_text.encode("gb18030"), "lrc")
        self.assertEqual(count, 3)
        self.assertIn("00:00:01.500 --> 00:00:05.700\n副歌重复句", vtt)
        self.assertIn("00:00:05.700 --> 00:00:11.000\n主歌第一句", vtt)
        self.assertIn("00:00:11.000 --> 00:00:16.000\n副歌重复句", vtt)

    def test_rejects_nul_binary_payload(self):
        with self.assertRaises(ValidationError):
            parse_and_normalize_subtitle(b"WEBVTT\x00\x01\x02", "vtt")


class StreamingRangeAndSubtitleGatewayTests(TestCase):
    """RFC 9110 流式 Range 206、S3 原生 Range 透传、字幕路由与权限测试"""

    def setUp(self):
        self.factory = RequestFactory()
        self.owner = User.objects.create_user(username="media_owner", password="pw", is_staff=True)
        self.other = User.objects.create_user(username="media_other", password="pw", is_staff=True)
        self.superuser = User.objects.create_superuser(username="media_super", email="s@example.com", password="pw")
        add_audio = Permission.objects.get(codename="add_audio")
        add_video = Permission.objects.get(codename="add_video")
        self.owner.user_permissions.add(add_audio, add_video)
        self.other.user_permissions.add(add_audio, add_video)

        self.payload = b"0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        self.video = Video.objects.create(
            title="测试大视频",
            public_id=uuid4(),
            uploaded_by_user=self.owner,
            visibility=VisibilityChoices.PUBLIC,
            file=ContentFile(self.payload, name="demo_stream.mp4"),
            file_size=len(self.payload),
        )
        self.audio = Audio.objects.create(
            title="受限会议录音",
            public_id=uuid4(),
            uploaded_by_user=self.owner,
            visibility=VisibilityChoices.RESTRICTED,
            file=ContentFile(self.payload, name="meeting.m4a"),
            file_size=len(self.payload),
        )

    def test_streaming_range_rfc9110_cases(self):
        # 1. Open-ended Range: bytes=10- -> 206 StreamingHttpResponse
        req = self.factory.get(f"/media-gateway/video/{self.video.public_id}/", HTTP_RANGE="bytes=10-")
        resp = serve_media_asset(req, "video", self.video.public_id)
        self.assertEqual(resp.status_code, 206)
        self.assertTrue(getattr(resp, "streaming", False))
        self.assertEqual(resp["Content-Type"], "video/mp4")
        self.assertEqual(resp["Content-Range"], f"bytes 10-{len(self.payload) - 1}/{len(self.payload)}")
        self.assertEqual(_read_response_bytes(resp), self.payload[10:])

        # 2. Clamped end >= file_size -> 206
        req = self.factory.get(f"/media-gateway/video/{self.video.public_id}/", HTTP_RANGE="bytes=50-999999")
        resp = serve_media_asset(req, "video", self.video.public_id)
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(_read_response_bytes(resp), self.payload[50:])

        # 3. Suffix Range: bytes=-10 -> last 10 bytes
        req = self.factory.get(f"/media-gateway/video/{self.video.public_id}/", HTTP_RANGE="bytes=-10")
        resp = serve_media_asset(req, "video", self.video.public_id)
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(_read_response_bytes(resp), self.payload[-10:])

        # 4. Unsatisfiable start >= size -> 416
        req = self.factory.get(f"/media-gateway/video/{self.video.public_id}/", HTTP_RANGE="bytes=9999-10000")
        resp = serve_media_asset(req, "video", self.video.public_id)
        self.assertEqual(resp.status_code, 416)
        self.assertEqual(resp["Content-Range"], f"bytes */{len(self.payload)}")

        # 5. Multi-range ignored -> 200 full streaming
        req = self.factory.get(f"/media-gateway/video/{self.video.public_id}/", HTTP_RANGE="bytes=0-1, 4-5")
        resp = serve_media_asset(req, "video", self.video.public_id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(_read_response_bytes(resp), self.payload)

        # 6. HEAD ignores Range -> 200 empty body with full Content-Length
        req = self.factory.head(f"/media-gateway/video/{self.video.public_id}/", HTTP_RANGE="bytes=0-5")
        resp = serve_media_asset(req, "video", self.video.public_id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Length"], str(len(self.payload)))
        self.assertEqual(resp.content, b"")

        # 7. If-Range mismatch -> falls back to 200 full streaming
        req = self.factory.get(
            f"/media-gateway/video/{self.video.public_id}/",
            HTTP_RANGE="bytes=0-5",
            HTTP_IF_RANGE='"non-matching-etag"',
        )
        resp = serve_media_asset(req, "video", self.video.public_id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(_read_response_bytes(resp), self.payload)

    def test_s3_native_range_streams_and_closes_body(self):
        fake_body = MagicMock()
        fake_body.read.side_effect = [b"chunk1", b"chunk2", b""]
        fake_client = MagicMock()
        fake_client.get_object.return_value = {
            "Body": fake_body,
            "ContentLength": 12,
            "ContentRange": "bytes 0-11/4294967296",
            "ETag": '"abc123"',
            "LastModified": datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc),
        }
        fake_storage = SimpleNamespace(
            bucket_name="myblog-private",
            connection=SimpleNamespace(meta=SimpleNamespace(client=fake_client)),
            _clean_name=lambda n: n,
            _normalize_name=lambda n: n.lstrip("/"),
        )
        fake_asset = SimpleNamespace(
            visibility=VisibilityChoices.PUBLIC,
            file_size=4294967296,
            file=SimpleNamespace(name="video/huge_4gb.mp4", storage=fake_storage),
        )
        req = self.factory.get(f"/media-gateway/video/{self.video.public_id}/", HTTP_RANGE="bytes=0-11")
        with patch("media_library.delivery.get_media_asset_by_id", return_value=fake_asset):
            resp = serve_media_asset(req, "video", self.video.public_id)
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp["Content-Range"], "bytes 0-11/4294967296")
        self.assertEqual(_read_response_bytes(resp), b"chunk1chunk2")
        fake_client.get_object.assert_called_once_with(
            Bucket="myblog-private",
            Key="video/huge_4gb.mp4",
            Range="bytes=0-11",
        )
        fake_body.close.assert_called()

    def test_open_ended_range_on_4gb_video_caps_window_and_releases_db(self):
        from media_library.delivery import OPEN_ENDED_AV_RANGE_WINDOW

        fake_body = MagicMock()
        fake_body.read.side_effect = [b"x" * 16, b""]
        fake_client = MagicMock()
        expected_end = OPEN_ENDED_AV_RANGE_WINDOW - 1
        fake_client.get_object.return_value = {
            "Body": fake_body,
            "ContentLength": OPEN_ENDED_AV_RANGE_WINDOW,
            "ContentRange": f"bytes 0-{expected_end}/4294967296",
            "ETag": '"etag-4gb"',
            "LastModified": datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc),
        }
        fake_storage = SimpleNamespace(
            bucket_name="myblog-private",
            connection=SimpleNamespace(meta=SimpleNamespace(client=fake_client)),
            _clean_name=lambda n: n,
            _normalize_name=lambda n: n.lstrip("/"),
        )
        fake_asset = SimpleNamespace(
            visibility=VisibilityChoices.PUBLIC,
            file_size=4294967296,
            file=SimpleNamespace(name="video/huge_4gb.mp4", storage=fake_storage),
        )
        req = self.factory.get(f"/media-gateway/video/{self.video.public_id}/", HTTP_RANGE="bytes=0-")
        with patch("media_library.delivery.get_media_asset_by_id", return_value=fake_asset), patch(
            "media_library.delivery._release_db_connections_before_stream"
        ) as mock_release:
            resp = serve_media_asset(req, "video", self.video.public_id)
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp["Content-Range"], f"bytes 0-{expected_end}/4294967296")
        fake_client.get_object.assert_called_once_with(
            Bucket="myblog-private",
            Key="video/huge_4gb.mp4",
            Range=f"bytes=0-{expected_end}",
        )
        mock_release.assert_called_once()
        self.assertEqual(_read_response_bytes(resp), b"x" * 16)
        fake_body.close.assert_called()

    def test_subtitle_track_constraints_gateway_and_permissions(self):
        srt = b"1\n00:00:01,000 --> 00:00:03,000\n\xe6\xb5\x8b\xe8\xaf\x95\xe5\xad\x97\xe5\xb9\x95\n"
        t1, count = create_subtitle_track_for_asset(
            parent_asset=self.audio,
            raw_bytes=srt,
            source_format="srt",
            label="会议原文",
            language="zh-CN",
        )
        self.assertEqual(count, 1)
        self.assertTrue(t1.is_default)
        self.assertEqual(t1.kind, SubtitleKindChoices.METADATA)

        # 路由反解必须命中独立 subtitle 路由，而非通配 <str:asset_type>
        url = reverse("media_gateway_subtitle", kwargs={"public_id": t1.public_id})
        self.assertEqual(url, f"/media-gateway/subtitle/{t1.public_id}/")

        # 受限父资产：匿名/其他作者 403，上传者本人与超管 200 UTF-8 text/vtt
        anon_req = self.factory.get(url)
        self.assertEqual(serve_subtitle_asset(anon_req, t1.public_id).status_code, 403)

        other_req = self.factory.get(url)
        other_req.user = self.other
        self.assertEqual(serve_subtitle_asset(other_req, t1.public_id).status_code, 403)

        owner_req = self.factory.get(url)
        owner_req.user = self.owner
        resp = serve_subtitle_asset(owner_req, t1.public_id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/vtt; charset=utf-8")
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        streamed = b"".join(resp.streaming_content)
        self.assertIn("WEBVTT", streamed.decode("utf-8"))

        # 数据库 CheckConstraint 拦截同时填 video 和 audio
        with self.assertRaises(IntegrityError), transaction.atomic():
            MediaSubtitleTrack.objects.create(
                video=self.video,
                audio=self.audio,
                storage_key=f"subtitles/{uuid4()}.vtt",
                label="非法双父",
                source_format=SubtitleFormatChoices.VTT,
            )

        # 新增第二条轨并原子切换默认轨
        t2, _ = create_subtitle_track_for_asset(
            parent_asset=self.audio,
            raw_bytes=srt,
            source_format="srt",
            label="精简纪要",
            language="zh-CN",
            is_default=False,
        )
        self.assertFalse(t2.is_default)
        set_default_subtitle_track(t2)
        t1.refresh_from_db()
        t2.refresh_from_db()
        self.assertFalse(t1.is_default)
        self.assertTrue(t2.is_default)

    def test_sanitizer_and_media_blocks_track_security(self):
        uid = uuid4()
        raw = f'<video controls><track src="/media-gateway/subtitle/{uid}/" kind="subtitles" srclang="zh-CN" label="中" default></video>'
        # 默认作者模式必须剔除 <track>
        author_cleaned = sanitize_html(raw)
        self.assertNotIn("<track", author_cleaned)

        # 服务端媒体模式放行合规 /media-gateway/subtitle/<uuid>/ 并剥离外链与 default="false"
        media_cleaned = sanitize_html(raw, allow_media_tracks=True)
        self.assertIn("<track", media_cleaned)
        self.assertIn(f"/media-gateway/subtitle/{uid}/", media_cleaned)
        self.assertIn("default", media_cleaned)

        evil = '<video controls><track src="https://evil.example/a.vtt" kind="subtitles" default="false"></video>'
        evil_cleaned = sanitize_html(evil, allow_media_tracks=True)
        self.assertNotIn("evil.example", evil_cleaned)
        self.assertNotIn("default", evil_cleaned)

        # 受限音频块：无权用户渲染绝不泄露字幕轨标签与 UUID；上传者本人可见
        srt = b"1\n00:00:01,000 --> 00:00:02,000\nsecret\n"
        t_sec, _ = create_subtitle_track_for_asset(
            parent_asset=self.audio,
            raw_bytes=srt,
            source_format="srt",
            label="机密会议轨",
            language="zh-CN",
        )
        audio_block = CustomAudioBlock()
        other_req = self.factory.get("/")
        other_req.user = self.other
        res_denied = audio_block.render_clean({"audio": self.audio, "title_override": ""}, context={"request": other_req})
        self.assertNotIn("机密会议轨", res_denied.html)
        self.assertNotIn(str(t_sec.public_id), res_denied.html)

        owner_req = self.factory.get("/")
        owner_req.user = self.owner
        res_ok = audio_block.render_clean({"audio": self.audio, "title_override": ""}, context={"request": owner_req})
        self.assertIn("机密会议轨", res_ok.html)
        self.assertIn(f"/media-gateway/subtitle/{t_sec.public_id}/", res_ok.html)

        # 公开视频块：无 request 时正常输出公开视频的字幕轨
        t_pub, _ = create_subtitle_track_for_asset(
            parent_asset=self.video,
            raw_bytes=srt,
            source_format="srt",
            label="中文字幕",
            language="zh-CN",
        )
        video_block = CustomVideoBlock()
        res_vid = video_block.render_clean({"video": self.video, "title_override": ""}, context={})
        self.assertIn("中文字幕", res_vid.html)
        self.assertIn(f"/media-gateway/subtitle/{t_pub.public_id}/", res_vid.html)

    def test_admin_preview_metadata_and_subtitle_management_views(self):
        srt = b"1\n00:00:01,000 --> 00:00:03,000\nhello\n"
        client = Client()
        client.force_login(self.superuser)

        manage_url = reverse("media_library_subtitle_tracks", kwargs={"media_kind": "video", "pk": self.video.pk})
        resp_upload = client.post(
            manage_url,
            {
                "subtitle_file": ContentFile(srt, name="demo.srt"),
                "label": "简体中文",
                "language": "zh-CN",
                "kind": "subtitles",
                "is_default": "1",
            },
        )
        self.assertEqual(resp_upload.status_code, 302)
        self.assertEqual(self.video.subtitle_tracks.count(), 1)

        preview_url = reverse("media_library_preview_metadata")
        resp_meta = client.get(preview_url, {"kind": "video", "id": str(self.video.pk)})
        self.assertEqual(resp_meta.status_code, 200)
        data = resp_meta.json()
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["tracks"]), 1)
        self.assertEqual(data["tracks"][0]["label"], "简体中文")
        self.assertTrue(data["tracks"][0]["is_default"])
