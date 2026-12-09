"""
第二批（选项 A）：Wagtail 8.1 后台左右分栏编辑器（Vditor + Mermaid + 复杂表格预览 + 粘贴传图）测试。
"""

import io
import json
from PIL import Image
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from wagtail.admin.telepath import JSContext
from wagtail.models import Collection, GroupCollectionPermission

from content_blocks.blocks.markdown import CustomMarkdownBlock
from content_blocks.blocks.media import CustomAudioBlock, CustomVideoBlock
from content_blocks.blocks.mermaid import CustomMermaidBlock
from content_blocks.blocks.table import CustomTableBlock
from content_blocks.widgets import (
    MermaidSplitWidget,
    TableJsonSplitWidget,
    VditorMarkdownWidget,
)
from content_lifecycle.permissions import ensure_author_role_infrastructure
from media_library.models import Audio, CustomImage, Video, VisibilityChoices

User = get_user_model()


def _make_png_upload(name="paste.png", size=(32, 32)):
    buf = io.BytesIO()
    Image.new("RGB", size, color=(20, 120, 220)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


class AdminSplitEditorsTests(TestCase):

    def test_block_widgets_and_telepath_registration(self):
        """验证三大积木均装配对应后台分栏控件且 Telepath 序列化正常"""
        md_block = CustomMarkdownBlock()
        self.assertIsInstance(md_block.field.widget, VditorMarkdownWidget)
        self.assertFalse(md_block.field.strip)
        md_html = md_block.field.widget.render("body-0-value", "  # keep indent\n")
        self.assertIn('data-cb-vditor-markdown="true"', md_html)
        self.assertIn('data-vditor-mode="sv"', md_html)
        self.assertIn(reverse("content_blocks_vditor_image_upload"), md_html)

        mermaid_block = CustomMermaidBlock()
        m_widget = mermaid_block.child_blocks["diagram_code"].field.widget
        self.assertIsInstance(m_widget, MermaidSplitWidget)
        m_html = m_widget.render("diagram_code", "graph TD; A-->B;")
        self.assertIn("data-cb-admin-mermaid-field", m_html)
        self.assertIn("data-cb-admin-mermaid-theme-label", m_html)
        for needle in (
            "data-cb-mmd-template-select",
            "data-cb-mmd-snippet-select",
            "data-cb-mmd-splitter",
            "data-cb-mmd-zoom-in",
            "data-cb-mmd-zoom-fit",
            "data-cb-mmd-view-preview",
            "data-cb-mmd-export-svg",
            "data-cb-mmd-export-png",
            "data-cb-mmd-expand",
            "data-cb-mmd-jump-line",
            "data-cb-mmd-status-pill",
        ):
            self.assertIn(needle, m_html)

        table_block = CustomTableBlock()
        t_widget = table_block.child_blocks["table_data"].field.widget
        self.assertIsInstance(t_widget, TableJsonSplitWidget)
        t_html = t_widget.render("table_data", '{"rows": []}')
        self.assertIn("data-cb-admin-table-field", t_html)
        self.assertIn("data-cb-table-sample-btn", t_html)
        self.assertIn(reverse("content_blocks_table_preview"), t_html)

        js_ctx = JSContext()
        packed = js_ctx.pack([md_block.field.widget, m_widget, t_widget])
        packed_json = json.dumps(packed)
        self.assertIn("content_blocks.widgets.VditorMarkdownWidget", packed_json)
        self.assertIn("content_blocks.widgets.MermaidSplitWidget", packed_json)
        self.assertIn("content_blocks.widgets.TableJsonSplitWidget", packed_json)

    def test_av3_media_split_struct_block_template_and_telepath_media(self):
        from wagtail import hooks

        hooks.search_for_hooks()
        audio_block = CustomAudioBlock()
        video_block = CustomVideoBlock()
        self.assertEqual(audio_block.meta.form_template, "content_blocks/widgets/media_split.html")
        self.assertEqual(video_block.meta.form_template, "content_blocks/widgets/media_split.html")

        js_ctx = JSContext()
        packed = js_ctx.pack([audio_block, video_block])
        packed_json = json.dumps(packed)
        self.assertIn("data-cb-admin-media-split", packed_json)
        self.assertIn(reverse("media_library_preview_metadata"), packed_json)
        media_html = str(js_ctx.media)
        self.assertIn("content_blocks/js/media-player.js", media_html)
        self.assertIn("content_blocks/js/admin-media-split.js", media_html)
        self.assertIn("content_blocks/css/media-blocks.css", media_html)
        self.assertIn("content_blocks/css/admin-split-editors.css", media_html)

    def test_av3_media_preview_metadata_permissions_and_payload(self):
        url = reverse("media_library_preview_metadata")
        infra = ensure_author_role_infrastructure()
        superuser = User.objects.create_superuser(
            username="av_meta_su", email="su@example.com", password="Password123!"
        )
        author_a = User.objects.create_user(username="av_meta_a", password="Password123!")
        author_b = User.objects.create_user(username="av_meta_b", password="Password123!")
        author_a.groups.add(infra["authors_group"])
        author_b.groups.add(infra["authors_group"])

        plain_admin = User.objects.create_user(username="av_meta_plain", password="Password123!")
        plain_admin.user_permissions.add(Permission.objects.get(codename="access_admin"))

        poster_a = CustomImage.objects.create(
            title="作者A封面",
            file=_make_png_upload("poster_a.png"),
            collection=infra["workspace_collection"],
            uploaded_by_user=author_a,
            visibility=VisibilityChoices.RESTRICTED,
        )
        poster_b = CustomImage.objects.create(
            title="作者B受限封面",
            file=_make_png_upload("poster_b.png"),
            collection=infra["workspace_collection"],
            uploaded_by_user=author_b,
            visibility=VisibilityChoices.RESTRICTED,
        )
        audio_a = Audio.objects.create(
            title="作者A音频",
            file=SimpleUploadedFile("demo.mp3", b"ID3-audio", content_type="audio/mpeg"),
            uploaded_by_user=author_a,
            visibility=VisibilityChoices.RESTRICTED,
            storage_key="secret/path/demo.mp3",
        )
        video_a = Video.objects.create(
            title="作者A视频",
            file=SimpleUploadedFile("demo.mp4", b"ftypmp42", content_type="video/mp4"),
            poster=poster_a,
            uploaded_by_user=author_a,
            visibility=VisibilityChoices.RESTRICTED,
            storage_key="secret/path/demo.mp4",
        )
        video_cross_poster = Video.objects.create(
            title="跨作者受限封面视频",
            file=SimpleUploadedFile("demo2.mp4", b"ftypmp42", content_type="video/mp4"),
            poster=poster_b,
            uploaded_by_user=author_a,
            visibility=VisibilityChoices.RESTRICTED,
        )

        resp_anon = self.client.get(url, {"kind": "audio", "id": str(audio_a.pk)})
        self.assertIn(resp_anon.status_code, (302, 403))

        self.client.force_login(author_a)
        self.assertEqual(self.client.get(url, {"kind": "image", "id": str(audio_a.pk)}).status_code, 400)
        self.assertEqual(self.client.get(url, {"kind": "audio", "id": "not-an-int"}).status_code, 400)
        self.assertEqual(self.client.get(url, {"kind": "audio", "id": "9999999"}).status_code, 404)

        r_audio = self.client.get(url, {"kind": "audio", "id": str(audio_a.pk)})
        self.assertEqual(r_audio.status_code, 200)
        self.assertIn("no-store", r_audio.headers.get("Cache-Control", ""))
        audio_data = r_audio.json()
        self.assertEqual(audio_data["asset_id"], str(audio_a.public_id))
        self.assertEqual(audio_data["src"], f"/media-gateway/audio/{audio_a.public_id}/")
        self.assertIsNone(audio_data["poster"])
        self.assertNotIn("storage_key", json.dumps(audio_data))
        self.assertEqual(self.client.get(audio_data["src"]).status_code, 200)

        r_video = self.client.get(url, {"kind": "video", "id": str(video_a.pk)})
        self.assertEqual(r_video.status_code, 200)
        video_data = r_video.json()
        self.assertEqual(video_data["src"], f"/media-gateway/video/{video_a.public_id}/")
        self.assertEqual(video_data["poster"], f"/media-gateway/image/{poster_a.public_id}/")

        r_cross = self.client.get(url, {"kind": "video", "id": str(video_cross_poster.pk)})
        self.assertEqual(r_cross.status_code, 200)
        self.assertIsNone(r_cross.json()["poster"])

        self.client.force_login(author_b)
        self.assertEqual(self.client.get(url, {"kind": "audio", "id": str(audio_a.pk)}).status_code, 403)
        self.assertEqual(self.client.get(audio_data["src"]).status_code, 403)
        self.client.force_login(plain_admin)
        self.assertEqual(self.client.get(url, {"kind": "audio", "id": str(audio_a.pk)}).status_code, 403)

        self.client.force_login(superuser)
        self.assertEqual(self.client.get(url, {"kind": "video", "id": str(video_a.pk)}).status_code, 200)

        for f in (poster_a.file, poster_b.file, audio_a.file, video_a.file, video_cross_poster.file):
            f.delete(save=False)

    def test_vditor_image_upload_permission_and_author_isolation(self):
        """验证 Vditor 粘贴传图：匿名拦截、无权拦截、受限作者上传自动绑定 RESTRICTED 与工作区集合"""
        url = reverse("content_blocks_vditor_image_upload")

        # 1. 未登录拦截
        resp_anon = self.client.post(url, {"file": _make_png_upload()})
        self.assertIn(resp_anon.status_code, (302, 403))

        # 2. 有后台登录权但无图片 add 权的普通编辑被 403 拒绝
        no_img_user = User.objects.create_user(username="noimg_editor", password="Password123!")
        access_perm = Permission.objects.get(codename="access_admin")
        no_img_user.user_permissions.add(access_perm)
        self.client.force_login(no_img_user)
        resp_no_perm = self.client.post(url, {"file": _make_png_upload()})
        self.assertEqual(resp_no_perm.status_code, 403)

        # 3. Authors 受限作者上传成功：落入 Author Workspace、visibility=RESTRICTED、uploaded_by_user=本人
        infra = ensure_author_role_infrastructure()
        author = User.objects.create_user(username="vditor_author", password="Password123!")
        author.groups.add(infra["authors_group"])
        self.client.force_login(author)

        resp_ok = self.client.post(url, {"file": _make_png_upload("arch-shot.png")})
        self.assertEqual(resp_ok.status_code, 201)
        data = resp_ok.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["markdown"].startswith("![arch-shot](asset://image/"))
        self.assertEqual(data["preview_url"], f"/media-gateway/image/{data['asset_id']}/")

        img = CustomImage.objects.get(public_id=data["asset_id"])
        self.assertEqual(img.uploaded_by_user_id, author.id)
        self.assertEqual(img.visibility, VisibilityChoices.RESTRICTED)
        self.assertEqual(img.collection_id, infra["workspace_collection"].id)

        # 4. 非法图片内容被拒绝
        bad_file = SimpleUploadedFile("bad.png", b"not-an-image", content_type="image/png")
        resp_bad = self.client.post(url, {"file": bad_file})
        self.assertEqual(resp_bad.status_code, 400)

    def test_table_live_preview_endpoint(self):
        """验证复杂表格后台实时预览接口：返回跨行/公式/代码 HTML，非法网格返回 400"""
        url = reverse("content_blocks_table_preview")
        resp_anon = self.client.post(url, data=json.dumps({}), content_type="application/json")
        self.assertIn(resp_anon.status_code, (302, 403))

        infra = ensure_author_role_infrastructure()
        author = User.objects.create_user(username="tbl_preview_author", password="Password123!")
        author.groups.add(infra["authors_group"])
        self.client.force_login(author)

        valid_payload = {
            "caption": "后台实时预览测试表",
            "has_header_row": True,
            "has_header_col": False,
            "alignment": "center",
            "table_data": json.dumps({
                "rows": [
                    [{"value": "模块", "rowspan": 2, "header": True}, {"value": "指标", "colspan": 2, "header": True}],
                    [{"value": "公式", "header": True}, {"value": "代码", "header": True}],
                    [{"value": "![主库图|240](asset://image/11111111-1111-1111-1111-111111111111)", "rowspan": 2}, "$E=mc^2$", "`SELECT 1`"],
                    ["$t \\le 2$", "```sql\nSELECT 1;\n```"],
                ]
            }),
        }
        resp_ok = self.client.post(url, data=json.dumps(valid_payload), content_type="application/json")
        self.assertEqual(resp_ok.status_code, 200)
        body_ok = resp_ok.json()
        self.assertTrue(body_ok["ok"])
        self.assertIn('class="responsive-table-wrapper"', body_ok["html"])
        self.assertIn('rowspan="2"', body_ok["html"])
        self.assertIn('width="240"', body_ok["html"])
        self.assertIn('/media-gateway/image/11111111-1111-1111-1111-111111111111/', body_ok["html"])
        self.assertIn('data-cb-math="inline"', body_ok["html"])
        self.assertIn('<code class="cb-inline-code">SELECT 1</code>', body_ok["html"])

        bad_payload = {
            "table_data": json.dumps({"rows": [[{"value": "A", "rowspan": 3}], [{"value": "B"}]]}),
        }
        resp_err = self.client.post(url, data=json.dumps(bad_payload), content_type="application/json")
        self.assertEqual(resp_err.status_code, 400)
        body_err = resp_err.json()
        self.assertFalse(body_err["ok"])
        self.assertTrue(len(body_err["errors"]) > 0)

    def test_vditor_fullscreen_css_matches_same_element_and_respects_wagtail_chrome(self):
        """回归测试：Vditor 全屏贴合 #main 主工作区，不遮挡 Wagtail 左侧栏与顶部栏，且隐藏右侧小地图。"""
        from pathlib import Path

        css_path = (
            Path(__file__).resolve().parents[1]
            / "myblog/apps/content_blocks/static/content_blocks/css/admin-split-editors.css"
        )
        css = css_path.read_text(encoding="utf-8")
        self.assertIn(".cb-vditor-editor.vditor--fullscreen", css)
        self.assertIn("z-index: 98 !important;", css)
        self.assertIn("var(--cb-vditor-fullscreen-top, 0px)", css)
        self.assertIn("var(--cb-vditor-fullscreen-left, 0px)", css)
        self.assertIn("body.cb-vditor-fullscreen-active .w-minimap", css)
        self.assertIn("body.cb-vditor-fullscreen-active", css)
