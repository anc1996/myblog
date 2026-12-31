"""
media_library.wagtail_hooks
1. 注册受控 Audio / Video SnippetViewSet（支持页面内直接上传与作者权限隔离）；
2. 拦截 Wagtail 原生文档下载路由 (/documents/<id>/<filename>)，统一转交受控媒体网关实时鉴权交付；
3. 注册后台音视频分栏预览元数据只读接口。
"""

from django.urls import path
from django.urls import reverse
from wagtail import hooks
from wagtail.admin.menu import Menu, MenuItem, SubmenuMenuItem
from wagtail.admin.widgets.button import Button
from wagtail.permissions import policy_registry, register_permission_policy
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
from media_library.delete_views import handle_media_bulk_delete
from media_library.models import Audio, CustomDocument, CustomImage, Video
from media_library.permissions import AuthorIsolatedSnippetPermissionPolicy
from media_library.snippets import AudioSnippetViewSet, VideoSnippetViewSet

# 在注册 SnippetViewSet 前幂等注册自定义权限策略，避免 Wagtail 8.x 在 snippets.apps.ready()
# 提前触发 wagtail_hooks 时为 Audio/Video 生成默认 fallback policy。
if policy_registry.get_by_type(Audio, fallback=False) is None:
    register_permission_policy(Audio, AuthorIsolatedSnippetPermissionPolicy(Audio))
if policy_registry.get_by_type(Video, fallback=False) is None:
    register_permission_policy(Video, AuthorIsolatedSnippetPermissionPolicy(Video))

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
        # 「音视频中心」三栏统一工作台与 JSON API
        path(
            "media-library/studio/",
            media_studio_page,
            name="media_library_studio",
        ),
        path(
            "media-library/studio/api/items/",
            studio_items_api,
            name="media_library_studio_items",
        ),
        path(
            "media-library/studio/api/items/<str:media_kind>/<int:pk>/update/",
            studio_item_update_api,
            name="media_library_studio_item_update",
        ),
        path(
            "media-library/studio/api/items/<str:media_kind>/<int:pk>/delete/",
            studio_item_delete_api,
            name="media_library_studio_item_delete",
        ),
        path(
            "media-library/studio/api/items/<str:media_kind>/<int:pk>/subtitles/upload/",
            studio_subtitle_upload_api,
            name="media_library_studio_subtitle_upload",
        ),
        path(
            "media-library/studio/api/items/<str:media_kind>/<int:pk>/subtitles/<int:track_id>/default/",
            studio_subtitle_default_api,
            name="media_library_studio_subtitle_default",
        ),
        path(
            "media-library/studio/api/items/<str:media_kind>/<int:pk>/subtitles/<int:track_id>/delete/",
            studio_subtitle_delete_api,
            name="media_library_studio_subtitle_delete",
        ),
        path(
            "media-library/studio/api/direct-upload/",
            studio_direct_upload_api,
            name="media_library_studio_direct_upload",
        ),
        path(
            "media-library/studio/api/queue/",
            studio_queue_api,
            name="media_library_studio_queue",
        ),
        path(
            "media-library/studio/api/queue/cleanup/",
            studio_queue_cleanup_api,
            name="media_library_studio_queue_cleanup",
        ),
        path(
            "media-library/studio/api/settings/",
            studio_settings_api,
            name="media_library_studio_settings",
        ),
    ]


class _StudioEntryMenuItem(MenuItem):
    def is_shown(self, request):
        user = request.user
        if not (user and user.is_authenticated and user.is_active):
            return False
        if user.is_superuser:
            return True
        for model_cls in (Video, Audio):
            policy = policy_registry.get_by_type(model_cls)
            if policy.user_has_any_permission(user, ["view", "choose", "add", "change"]):
                return True
        return False


class _QuotaSettingsMenuItem(MenuItem):
    def is_shown(self, request):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.is_active
            and (user.is_superuser or user.has_perm("site_settings.change_mediauploadsettings"))
        )


@hooks.register("register_admin_menu_item")
def register_media_studio_submenu():
    """收口左侧主菜单：以唯一顶层「音视频中心」聚合媒体工作台、断点续传队列、经典库与配额设置。"""
    studio_url = reverse("media_library_studio")
    submenu = Menu(
        items=[
            _StudioEntryMenuItem("媒体工作台", studio_url, icon_name="media", order=10),
            _StudioEntryMenuItem("断点续传队列", f"{studio_url}?tab=queue", icon_name="upload", order=20),
            _StudioEntryMenuItem("视频库（经典）", reverse("wagtailsnippets_media_library_video:list"), icon_name="media", order=30),
            _StudioEntryMenuItem("音频库（经典）", reverse("wagtailsnippets_media_library_audio:list"), icon_name="media", order=40),
            _QuotaSettingsMenuItem("上传与配额设置", f"{studio_url}?tab=settings", icon_name="cog", order=50),
        ]
    )
    return SubmenuMenuItem(
        "音视频中心",
        submenu,
        icon_name="media",
        order=410,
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


@hooks.register("before_bulk_action")
def guard_and_allow_superuser_media_bulk_delete(request, action_type, objects, bulk_action):
    """
    拦截 CustomImage / CustomDocument 批量删除：
    - 非超管遇引用时返回清晰中文错误，杜绝 Wagtail 吞掉 PermissionDenied 后误报“无权访问”；
    - 超管遇仅历史旧版本引用直接放行清理；遇活动引用展示二次确认页，确认后受控强删。
    """
    if action_type != "delete" or request.method != "POST":
        return None
    if not issubclass(bulk_action.model, (CustomImage, CustomDocument)):
        return None
    return handle_media_bulk_delete(request, objects, bulk_action)
from media_library.studio_views import (
    media_studio_page,
    studio_direct_upload_api,
    studio_item_delete_api,
    studio_item_update_api,
    studio_items_api,
    studio_queue_api,
    studio_queue_cleanup_api,
    studio_settings_api,
    studio_subtitle_default_api,
    studio_subtitle_delete_api,
    studio_subtitle_upload_api,
)
