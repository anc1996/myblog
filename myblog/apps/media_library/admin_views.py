"""
Wagtail 管理后台专用媒体预览元数据只读接口。
"""

from __future__ import annotations

from pathlib import Path
from django.contrib import messages
from django.db import transaction
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from wagtail.admin.auth import require_admin_access
from wagtail.permissions import policy_registry

from media_library.access import check_media_access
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
    get_subtitle_max_upload_bytes,
    set_default_subtitle_track,
)


def _no_store_json(payload: dict, status: int = 200) -> JsonResponse:
    resp = JsonResponse(payload, status=status)
    resp["Cache-Control"] = "no-store, private"
    return resp


@require_admin_access
@require_GET
def media_preview_metadata(request):
    """
    为 Wagtail 后台左右分栏编辑器返回受控预览元数据。
    仅接受本地 Audio / Video 主键，复用 Wagtail 选用权限与 check_media_access。
    """
    kind = (request.GET.get("kind") or "").strip().lower()
    raw_id = (request.GET.get("id") or "").strip()

    if kind not in ("audio", "video"):
        return _no_store_json({"ok": False, "error": "不支持的媒体类型"}, status=400)
    if not raw_id.isdigit() or int(raw_id) <= 0:
        return _no_store_json({"ok": False, "error": "媒体主键格式非法"}, status=400)

    pk_val = int(raw_id)
    model_cls = Audio if kind == "audio" else Video
    qs = model_cls.objects.select_related("poster") if kind == "video" else model_cls.objects
    try:
        asset = qs.get(pk=pk_val)
    except model_cls.DoesNotExist:
        return _no_store_json({"ok": False, "error": "媒体记录不存在"}, status=404)

    policy = policy_registry.get_by_type(model_cls)
    can_choose = policy.user_has_permission_for_instance(request.user, "choose", asset)
    if not (can_choose and check_media_access(asset, request)):
        return _no_store_json({"ok": False, "error": "无权预览该受限媒体"}, status=403)

    src = reverse("media_gateway_asset", kwargs={"asset_type": kind, "asset_id": asset.public_id})
    poster_url = None
    if kind == "video" and getattr(asset, "poster", None) is not None:
        if check_media_access(asset.poster, request):
            poster_url = reverse(
                "media_gateway_asset",
                kwargs={"asset_type": "image", "asset_id": asset.poster.public_id},
            )

    tracks_payload = [
        {
            "public_id": str(t.public_id),
            "src": reverse("media_gateway_subtitle", kwargs={"public_id": t.public_id}),
            "kind": "metadata" if kind == "audio" else t.kind,
            "srclang": t.language,
            "label": t.label,
            "is_default": bool(t.is_default),
            "source_format": t.source_format,
        }
        for t in asset.subtitle_tracks.all().order_by("-is_default", "created_at")
    ]

    return _no_store_json(
        {
            "ok": True,
            "kind": kind,
            "asset_id": str(asset.public_id),
            "title": asset.title,
            "src": src,
            "poster": poster_url,
            "tracks": tracks_payload,
        },
        status=200,
    )


def _resolve_parent_for_subtitle_admin(request, media_kind: str, pk: int):
    """按 AuthorIsolatedSnippetPermissionPolicy 核验父资产实例 change 权限。"""
    kind = (media_kind or "").strip().lower()
    if kind not in ("audio", "video"):
        raise Http404("不支持的媒体类型")
    model_cls = Audio if kind == "audio" else Video
    parent = get_object_or_404(model_cls, pk=pk)
    policy = policy_registry.get_by_type(model_cls)
    if not policy.user_has_permission_for_instance(request.user, "change", parent):
        raise PermissionDenied("无权维护该媒体资产的字幕轨。")
    return kind, parent


@require_admin_access
def manage_subtitle_tracks(request, media_kind: str, pk: int):
    """后台音视频外挂字幕 / 歌词 / 会议记录管理页（支持上传 .vtt / .srt / .txt / .lrc）。"""
    kind, parent = _resolve_parent_for_subtitle_admin(request, media_kind, pk)
    form_error = ""

    if request.method == "POST":
        uploaded = request.FILES.get("subtitle_file")
        label = (request.POST.get("label") or "").strip()
        language = (request.POST.get("language") or "zh-CN").strip()
        track_kind = (request.POST.get("kind") or SubtitleKindChoices.SUBTITLES).strip()
        is_default = request.POST.get("is_default") in {"1", "true", "on", "yes"}

        if not uploaded:
            form_error = "请先选择要上传的字幕/歌词/会议文字记录文件（.vtt / .srt / .txt / .lrc）。"
        else:
            ext = Path(uploaded.name or "").suffix.lower().lstrip(".")
            if ext not in {c.value for c in SubtitleFormatChoices}:
                form_error = "不支持的文件格式，仅允许 .vtt、.srt、.txt、.lrc。"
            else:
                if not label:
                    label = Path(uploaded.name).stem[:120] or "中文字幕"
                try:
                    max_bytes = get_subtitle_max_upload_bytes()
                    if getattr(uploaded, "size", 0) and uploaded.size > max_bytes:
                        raise ValidationError(f"字幕文件超过允许上限（最大 {max_bytes // (1024 * 1024)} MiB）。")
                    raw_bytes = uploaded.read(max_bytes + 1)
                    if len(raw_bytes) > max_bytes:
                        raise ValidationError(f"字幕文件超过允许上限（最大 {max_bytes // (1024 * 1024)} MiB）。")
                    track, cue_count = create_subtitle_track_for_asset(
                        parent_asset=parent,
                        raw_bytes=raw_bytes,
                        source_format=ext,
                        label=label,
                        language=language,
                        kind=track_kind,
                        is_default=is_default,
                    )
                    messages.success(
                        request,
                        f"已上传并转换字幕轨「{track.label}」（共 {cue_count} 段，标准 WebVTT）。",
                    )
                    return redirect("media_library_subtitle_tracks", media_kind=kind, pk=parent.pk)
                except ValidationError as exc:
                    form_error = "；".join(exc.messages)

    tracks = list(parent.subtitle_tracks.all().order_by("-is_default", "created_at"))
    snippet_edit_url = reverse(
        f"wagtailsnippets_media_library_{kind}:edit",
        args=[parent.pk],
    )
    snippet_list_url = reverse(f"wagtailsnippets_media_library_{kind}:list")

    return render(
        request,
        "media_library/admin/subtitle_tracks.html",
        {
            "media_kind": kind,
            "media_kind_label": "音频" if kind == "audio" else "视频",
            "parent": parent,
            "is_public_parent": parent.visibility == VisibilityChoices.PUBLIC,
            "tracks": tracks,
            "form_error": form_error,
            "snippet_edit_url": snippet_edit_url,
            "snippet_list_url": snippet_list_url,
            "kind_choices": [
                (SubtitleKindChoices.SUBTITLES, "字幕 (subtitles)"),
                (SubtitleKindChoices.CAPTIONS, "隐藏式字幕 (captions)"),
            ],
        },
    )


@require_admin_access
@require_POST
def set_default_subtitle_track_view(request, media_kind: str, pk: int, track_id: int):
    kind, parent = _resolve_parent_for_subtitle_admin(request, media_kind, pk)
    filter_kwargs = {"pk": track_id, "video": parent} if kind == "video" else {"pk": track_id, "audio": parent}
    track = get_object_or_404(MediaSubtitleTrack, **filter_kwargs)
    set_default_subtitle_track(track)
    messages.success(request, f"已将「{track.label}」设为默认字幕轨。")
    return redirect("media_library_subtitle_tracks", media_kind=kind, pk=parent.pk)


@require_admin_access
@require_POST
def delete_subtitle_track_view(request, media_kind: str, pk: int, track_id: int):
    kind, parent = _resolve_parent_for_subtitle_admin(request, media_kind, pk)
    filter_kwargs = {"pk": track_id, "video": parent} if kind == "video" else {"pk": track_id, "audio": parent}
    parent_model = Video if kind == "video" else Audio
    with transaction.atomic():
        parent_model.objects.select_for_update().get(pk=parent.pk)
        track = get_object_or_404(MediaSubtitleTrack, **filter_kwargs)
        label = track.label
        # 删除数据库记录；底层存储对象由 ProtectedRustFSStorage / 离线对账按保留期回收
        track.delete()
    messages.success(request, f"已移除字幕轨「{label}」。")
    return redirect("media_library_subtitle_tracks", media_kind=kind, pk=parent.pk)
