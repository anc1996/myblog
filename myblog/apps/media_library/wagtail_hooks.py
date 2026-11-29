"""
media_library.wagtail_hooks
1. 注册受控 Audio / Video SnippetViewSet（支持页面内直接上传与作者权限隔离）；
2. 拦截 Wagtail 原生文档下载路由 (/documents/<id>/<filename>)，统一转交受控媒体网关实时鉴权交付；
3. 注册后台音视频分栏预览元数据只读接口。
"""

from django.urls import path
from django.urls import reverse
from wagtail import hooks
from wagtail.admin.menu import MenuItem
from wagtail.admin.widgets.button import Button
from wagtail.permissions import policy_registry
from wagtail.snippets.models import register_snippet

from media_library.admin_views import (
    delete_subtitle_track_view,
    manage_subtitle_tracks,
    media_preview_metadata,
    resumable_upload_page_view,
    set_default_subtitle_track_view,
    upload_abort_api,
    upload_complete_api,
    upload_init_api,
    upload_part_api,
    upload_status_api,
)
from media_library.delivery import serve_media_asset
from media_library.models import Audio, Video
from media_library.snippets import AudioSnippetViewSet, VideoSnippetViewSet

register_snippet(AudioSnippetViewSet)
register_snippet(VideoSnippetViewSet)


@hooks.register("register_admin_urls")
def register_media_library_admin_urls():
    return [
        path(
            "media-library/preview-metadata/",
            media_preview_metadata,
            name="media_library_preview_metadata",
        ),
        path(
            "media-library/subtitles/<str:media_kind>/<int:pk>/",
            manage_subtitle_tracks,
            name="media_library_subtitle_tracks",
        ),
        path(
            "media-library/subtitles/<str:media_kind>/<int:pk>/<int:track_id>/default/",
            set_default_subtitle_track_view,
            name="media_library_subtitle_set_default",
        ),
        path(
            "media-library/subtitles/<str:media_kind>/<int:pk>/<int:track_id>/delete/",
            delete_subtitle_track_view,
            name="media_library_subtitle_delete",
        ),
        path(
            "media-library/uploads/<str:media_kind>/page/",
            resumable_upload_page_view,
            name="media_library_resumable_upload_page",
        ),
        path(
            "media-library/uploads/init/",
            upload_init_api,
            name="media_library_upload_init",
        ),
        path(
            "media-library/uploads/<uuid:session_id>/part/<int:part_number>/",
            upload_part_api,
            name="media_library_upload_part",
        ),
        path(
            "media-library/uploads/<uuid:session_id>/status/",
            upload_status_api,
            name="media_library_upload_status",
        ),
        path(
            "media-library/uploads/<uuid:session_id>/complete/",
            upload_complete_api,
            name="media_library_upload_complete",
        ),
        path(
            "media-library/uploads/<uuid:session_id>/abort/",
            upload_abort_api,
            name="media_library_upload_abort",
        ),
    ]


class _ResumableUploadMenuItem(MenuItem):
    def __init__(self, label, url, media_kind, **kwargs):
        self._media_kind = media_kind
        super().__init__(label, url, **kwargs)

    def is_shown(self, request):
        user = request.user
        if not (user and user.is_authenticated and user.is_active):
            return False
        return (
            user.is_superuser
            or user.has_perm(f"media_library.add_{self._media_kind}")
            or user.has_perm(f"media_library.change_{self._media_kind}")
        )


@hooks.register("register_admin_menu_item")
def register_resumable_video_upload_menu_item():
    return _ResumableUploadMenuItem(
        "大视频断点续传",
        reverse("media_library_resumable_upload_page", kwargs={"media_kind": "video"}),
        media_kind="video",
        icon_name="upload",
        order=415,
    )


@hooks.register("register_admin_menu_item")
def register_resumable_audio_upload_menu_item():
    return _ResumableUploadMenuItem(
        "大音频断点续传",
        reverse("media_library_resumable_upload_page", kwargs={"media_kind": "audio"}),
        media_kind="audio",
        icon_name="upload",
        order=416,
    )


@hooks.register("register_snippet_listing_buttons")
def add_subtitle_manage_button(snippet, user, next_url=None):
    """在音频库与视频库列表中为有编辑权限的作者/主编提供直达「字幕/歌词管理」按钮。"""
    if isinstance(snippet, Video):
        kind = "video"
    elif isinstance(snippet, Audio):
        kind = "audio"
    else:
        return
    policy = policy_registry.get_by_type(type(snippet))
    if not policy.user_has_permission_for_instance(user, "change", snippet):
        return
    yield Button(
        "字幕/歌词",
        reverse("media_library_subtitle_tracks", kwargs={"media_kind": kind, "pk": snippet.pk}),
        icon_name="doc-full",
        priority=25,
    )


@hooks.register("before_serve_document")
def enforce_controlled_document_gateway(document, request):
    """禁止直接重定向到内网 RustFS 或绕过 CustomDocument.visibility 策略。"""
    return serve_media_asset(request, "document", document.public_id)
