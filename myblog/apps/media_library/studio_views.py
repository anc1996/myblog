"""
Wagtail 后台「音视频中心（Media Studio）」统一三栏工作台视图与 JSON API。

设计边界：
1. 零新增数据表、零破坏既有 SnippetChooserBlock 选择器与表单；
2. 严格复用 AuthorIsolatedSnippetPermissionPolicy、MEDIA-ACL-02 与 MEDIA-REF-01；
3. 批量聚合字幕轨与 MediaReferenceRecord，避免 N+1 查询；
4. 所有写接口强制 @require_admin_access + @require_POST + CSRF，响应统一 private, no-store。
"""

from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from wagtail.admin.auth import require_admin_access
from wagtail.admin.panels import get_edit_handler
from wagtail.models import Page
from wagtail.permissions import policy_registry

from media_library.access import check_media_access, plan_restrict
from media_library.forms import _validate_av_upload
from media_library.models import (
    Audio,
    MediaReferenceRecord,
    MediaSubtitleTrack,
    MediaUploadSession,
    SubtitleFormatChoices,
    SubtitleKindChoices,
    UploadSessionStateChoices,
    Video,
    VisibilityChoices,
)
from media_library.multipart import (
    _ACTIVE_RESERVED_STATES,
    _allowed_extensions_for_type,
    _assert_user_can_upload,
    _lock_settings_singleton,
    check_av_quota_for_size,
    cleanup_abandoned_upload_sessions,
    format_human_bytes,
    get_av_storage_usage_snapshot,
    get_multipart_part_size,
    is_rustfs_multipart_enabled,
)
from media_library.references import MediaReferenceTracker
from media_library.snippets import _sync_file_metadata
from media_library.subtitles import (
    create_subtitle_track_for_asset,
    get_subtitle_max_upload_bytes,
    set_default_subtitle_track,
)
from common.http import no_store_json

_MIB = 1024 * 1024
_GIB = 1024 * 1024 * 1024
_PAGE_SIZE = 24


def _no_store_json(payload: dict[str, Any], status: int = 200) -> JsonResponse:
    return no_store_json(
        payload,
        status=status,
        extra_headers={"Cache-Control": "private, no-store"},
        ensure_ascii=True,
    )


def _format_duration_label(seconds: int | None) -> str:
    if not seconds or seconds <= 0:
        return "—"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _can_manage_global_av(user, media_kind: str) -> bool:
    if not (user and user.is_authenticated and user.is_active):
        return False
    if user.is_superuser:
        return True
    return user.has_perm(f"media_library.change_{media_kind}")


def _can_manage_quota(user) -> bool:
    if not (user and user.is_authenticated and user.is_active):
        return False
    return bool(user.is_superuser or user.has_perm("site_settings.change_mediauploadsettings"))


def _user_can_access_studio(user) -> bool:
    if not (user and user.is_authenticated and user.is_active):
        return False
    if user.is_superuser:
        return True
    for model_cls in (Video, Audio):
        policy = policy_registry.get_by_type(model_cls)
        if policy.user_has_any_permission(user, ["view", "choose", "add", "change"]):
            return True
    return False


def _serialize_tracks(tracks, *, is_audio: bool) -> list[dict[str, Any]]:
    return [
        {
            "id": t.pk,
            "public_id": str(t.public_id),
            "src": reverse("media_gateway_subtitle", kwargs={"public_id": t.public_id}),
            "kind": "metadata" if is_audio else t.kind,
            "srclang": t.language,
            "label": t.label,
            "source_format": t.source_format,
            "byte_size": t.byte_size,
            "byte_size_label": format_human_bytes(t.byte_size),
            "is_default": bool(t.is_default),
        }
        for t in tracks
    ]


def _batch_load_refs_by_asset(public_ids: list) -> dict[str, list[dict[str, Any]]]:
    """单次批量查询 MediaReferenceRecord 与对应 Page 标题，避免详情与列表 N+1。"""
    if not public_ids:
        return {}
    records = list(
        MediaReferenceRecord.objects.filter(asset_id__in=public_ids).values("asset_id", "page_id", "revision_id")
    )
    if not records:
        return {}
    page_ids = {r["page_id"] for r in records}
    pages_map = {
        p.id: p for p in Page.objects.filter(id__in=page_ids).only("id", "title", "live", "live_revision_id")
    }
    grouped: dict[str, dict[int, dict[str, Any]]] = defaultdict(dict)
    for r in records:
        aid = str(r["asset_id"])
        pid = int(r["page_id"])
        page = pages_map.get(pid)
        if page is not None:
            is_live = bool(page.live and page.live_revision_id == r["revision_id"])
            existing = grouped[aid].get(pid)
            if existing is None:
                grouped[aid][pid] = {
                    "page_id": pid,
                    "title": page.title,
                    "edit_url": reverse("wagtailadmin_pages:edit", args=[pid]),
                    "is_live": is_live,
                }
            elif is_live:
                existing["is_live"] = True
        elif pid not in grouped[aid]:
            grouped[aid][pid] = {
                "page_id": pid,
                "title": f"历史遗留页面 (ID:{pid})",
                "edit_url": "",
                "is_live": False,
            }
    return {aid: list(pmap.values()) for aid, pmap in grouped.items()}


def _serialize_media_item(
    asset: Video | Audio,
    *,
    request,
    refs_map: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    is_video = isinstance(asset, Video)
    kind = "video" if is_video else "audio"
    policy = policy_registry.get_by_type(type(asset))
    can_edit = bool(policy.user_has_permission_for_instance(request.user, "change", asset))
    can_delete = bool(policy.user_has_permission_for_instance(request.user, "delete", asset))
    can_change_vis = _can_manage_global_av(request.user, kind)

    poster_url = None
    if is_video and getattr(asset, "poster", None) is not None and check_media_access(asset.poster, request):
        poster_url = reverse(
            "media_gateway_asset",
            kwargs={"asset_type": "image", "asset_id": asset.poster.public_id},
        )

    tracks_qs = sorted(
        list(asset.subtitle_tracks.all()),
        key=lambda t: (not t.is_default, t.created_at),
    )
    refs = refs_map.get(str(asset.public_id), [])
    file_name = Path(getattr(asset.file, "name", "") or asset.storage_key or "").name or asset.title
    author_obj = getattr(asset, "uploaded_by_user", None)
    author_name = (
        (author_obj.get_full_name().strip() if author_obj else "")
        or getattr(author_obj, "username", "")
        or "系统"
    )
    created_local = timezone.localtime(asset.created_at) if asset.created_at else None

    return {
        "id": asset.pk,
        "kind": kind,
        "public_id": str(asset.public_id),
        "title": asset.title,
        "file_name": file_name,
        "file_size": int(asset.file_size or 0),
        "file_size_label": format_human_bytes(int(asset.file_size or 0)),
        "duration": asset.duration,
        "duration_label": _format_duration_label(asset.duration),
        "visibility": asset.visibility,
        "author": author_name,
        "created_at": created_local.strftime("%Y-%m-%d %H:%M") if created_local else "",
        "gateway_url": reverse("media_gateway_asset", kwargs={"asset_type": kind, "asset_id": asset.public_id}),
        "poster_url": poster_url,
        "edit_url": reverse(f"wagtailsnippets_media_library_{kind}:edit", args=[asset.pk]),
        "subtitle_manage_url": reverse("media_library_subtitle_tracks", kwargs={"media_kind": kind, "pk": asset.pk}),
        "can_edit": can_edit,
        "can_change_visibility": can_change_vis,
        "can_delete": can_delete,
        "ref_count": len(refs),
        "refs": refs,
        "tracks": _serialize_tracks(tracks_qs, is_audio=not is_video),
    }


def _get_accessible_av_querysets(user):
    v_policy = policy_registry.get_by_type(Video)
    a_policy = policy_registry.get_by_type(Audio)
    v_qs = v_policy.instances_user_has_any_permission_for(user, ["view", "choose", "change"])
    a_qs = a_policy.instances_user_has_any_permission_for(user, ["view", "choose", "change"])
    return v_qs, a_qs


def _active_queue_qs_for_user(user):
    qs = MediaUploadSession.objects.filter(state__in=_ACTIVE_RESERVED_STATES)
    if not user.is_superuser:
        qs = qs.filter(uploaded_by_user=user)
    return qs.order_by("-last_activity_at")


@require_admin_access
@require_GET
def media_studio_page(request):
    """「音视频中心」三栏可折叠可拖拽统一后台入口。"""
    if not _user_can_access_studio(request.user):
        raise PermissionDenied("无权访问音视频中心。")

    initial_tab = (request.GET.get("tab") or "all").strip().lower()
    if initial_tab not in {"all", "video", "audio", "subtitled", "queue", "settings"}:
        initial_tab = "all"

    user = request.user
    can_upload_video = bool(
        user.is_superuser or user.has_perm("media_library.add_video") or user.has_perm("media_library.change_video")
    )
    can_upload_audio = bool(
        user.is_superuser or user.has_perm("media_library.add_audio") or user.has_perm("media_library.change_audio")
    )

    upload_init_url = reverse("media_library_upload_init")
    studio_config = {
        "can_upload_video": can_upload_video,
        "can_upload_audio": can_upload_audio,
        "can_manage_quota": _can_manage_quota(user),
        "rustfs_enabled": is_rustfs_multipart_enabled(),
        "part_size_bytes": get_multipart_part_size(),
        "direct_video_max_bytes": int(getattr(settings, "MEDIA_VIDEO_MAX_UPLOAD_SIZE", 300 * _MIB)),
        "direct_audio_max_bytes": int(getattr(settings, "MEDIA_AUDIO_MAX_UPLOAD_SIZE", 50 * _MIB)),
        "allowed_video_exts": list(_allowed_extensions_for_type("video")),
        "allowed_audio_exts": list(_allowed_extensions_for_type("audio")),
        "initial_tab": initial_tab,
        "urls": {
            "items": reverse("media_library_studio_items"),
            "item_update_tpl": reverse(
                "media_library_studio_item_update", kwargs={"media_kind": "__KIND__", "pk": 0}
            ).replace("/0/", "/__PK__/"),
            "item_delete_tpl": reverse(
                "media_library_studio_item_delete", kwargs={"media_kind": "__KIND__", "pk": 0}
            ).replace("/0/", "/__PK__/"),
            "sub_upload_tpl": reverse(
                "media_library_studio_subtitle_upload", kwargs={"media_kind": "__KIND__", "pk": 0}
            ).replace("/0/", "/__PK__/"),
            "sub_default_tpl": reverse(
                "media_library_studio_subtitle_default",
                kwargs={"media_kind": "__KIND__", "pk": 0, "track_id": 999999},
            )
            .replace("/0/", "/__PK__/")
            .replace("/999999/", "/__TID__/"),
            "sub_delete_tpl": reverse(
                "media_library_studio_subtitle_delete",
                kwargs={"media_kind": "__KIND__", "pk": 0, "track_id": 999999},
            )
            .replace("/0/", "/__PK__/")
            .replace("/999999/", "/__TID__/"),
            "direct_upload": reverse("media_library_studio_direct_upload"),
            "upload_init": upload_init_url,
            "upload_api_base": upload_init_url.rsplit("init/", 1)[0],
            "queue": reverse("media_library_studio_queue"),
            "queue_cleanup": reverse("media_library_studio_queue_cleanup"),
            "settings": reverse("media_library_studio_settings"),
        },
    }

    return render(
        request,
        "media_library/admin/studio.html",
        {
            "studio_config": studio_config,
            "can_upload_any": can_upload_video or can_upload_audio,
            "can_manage_quota": _can_manage_quota(user),
            "quota_snapshot": get_av_storage_usage_snapshot(),
        },
    )


@require_admin_access
@require_GET
def studio_items_api(request):
    """按权限隔离返回统一视频/音频资产列表、统计数字、引用信息与字幕轨。"""
    if not _user_can_access_studio(request.user):
        return _no_store_json({"ok": False, "error": "无权访问音视频中心。"}, status=403)

    tab = (request.GET.get("tab") or "all").strip().lower()
    query = (request.GET.get("q") or "").strip()
    visibility = (request.GET.get("visibility") or "all").strip().lower()
    sort = (request.GET.get("sort") or "newest").strip().lower()
    try:
        page_num = max(1, int(request.GET.get("page") or 1))
    except ValueError:
        page_num = 1

    base_v_qs, base_a_qs = _get_accessible_av_querysets(request.user)

    video_total = base_v_qs.count()
    audio_total = base_a_qs.count()
    subtitled_total = (
        base_v_qs.filter(subtitle_tracks__isnull=False).distinct().count()
        + base_a_qs.filter(subtitle_tracks__isnull=False).distinct().count()
    )
    queue_total = _active_queue_qs_for_user(request.user).count()

    v_qs = base_v_qs.select_related("uploaded_by_user", "poster").prefetch_related("subtitle_tracks")
    a_qs = base_a_qs.select_related("uploaded_by_user").prefetch_related("subtitle_tracks")

    if visibility in {VisibilityChoices.PUBLIC, VisibilityChoices.RESTRICTED}:
        v_qs = v_qs.filter(visibility=visibility)
        a_qs = a_qs.filter(visibility=visibility)
    if tab == "subtitled":
        v_qs = v_qs.filter(subtitle_tracks__isnull=False).distinct()
        a_qs = a_qs.filter(subtitle_tracks__isnull=False).distinct()
    if query:
        q_filter = (
            Q(title__icontains=query)
            | Q(storage_key__icontains=query)
            | Q(uploaded_by_user__username__icontains=query)
        )
        v_qs = v_qs.filter(q_filter)
        a_qs = a_qs.filter(q_filter)

    combined: list[Video | Audio] = []
    if tab in {"all", "video", "subtitled"}:
        combined.extend(list(v_qs))
    if tab in {"all", "audio", "subtitled"}:
        combined.extend(list(a_qs))

    # 若按引用数排序，预先批量统计引用数
    if sort == "refs_desc":
        ref_counts = dict(
            MediaReferenceRecord.objects.filter(asset_id__in=[c.public_id for c in combined])
            .values("asset_id")
            .annotate(cnt=Count("page_id", distinct=True))
            .values_list("asset_id", "cnt")
        )
        combined.sort(key=lambda obj: (ref_counts.get(obj.public_id, 0), obj.created_at), reverse=True)
    elif sort == "size_desc":
        combined.sort(key=lambda obj: (int(obj.file_size or 0), obj.created_at), reverse=True)
    else:
        combined.sort(key=lambda obj: obj.created_at, reverse=True)

    total_count = len(combined)
    total_pages = max(1, (total_count + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page_num = min(page_num, total_pages)
    start = (page_num - 1) * _PAGE_SIZE
    page_slice = combined[start : start + _PAGE_SIZE]

    refs_map = _batch_load_refs_by_asset([obj.public_id for obj in page_slice])
    serialized = [_serialize_media_item(obj, request=request, refs_map=refs_map) for obj in page_slice]

    return _no_store_json(
        {
            "ok": True,
            "counts": {
                "all": video_total + audio_total,
                "video": video_total,
                "audio": audio_total,
                "subtitled": subtitled_total,
                "queue": queue_total,
            },
            "quota": get_av_storage_usage_snapshot(),
            "items": serialized,
            "page": page_num,
            "total_pages": total_pages,
            "total_count": total_count,
        }
    )


def _resolve_studio_asset(request, media_kind: str, pk: int, *, action: str = "change"):
    kind = (media_kind or "").strip().lower()
    if kind not in ("audio", "video"):
        return None, None, _no_store_json({"ok": False, "error": "不支持的媒体类型。"}, status=400)
    model_cls = Video if kind == "video" else Audio
    qs = model_cls.objects.select_related("uploaded_by_user", "poster") if kind == "video" else model_cls.objects.select_related("uploaded_by_user")
    asset = get_object_or_404(qs.prefetch_related("subtitle_tracks"), pk=pk)
    policy = policy_registry.get_by_type(model_cls)
    if not policy.user_has_permission_for_instance(request.user, action, asset):
        return None, None, _no_store_json({"ok": False, "error": "无权操作该媒体资产。"}, status=403)
    return kind, asset, None


@require_admin_access
@require_POST
def studio_item_update_api(request, media_kind: str, pk: int):
    """右侧检查器原地修改标题、时长与可见性（遵守 MEDIA-ACL-02 公开转受限引用保护）。"""
    kind, asset, err_resp = _resolve_studio_asset(request, media_kind, pk, action="change")
    if err_resp is not None:
        return err_resp

    try:
        raw = request.read(65536)
        payload = json.loads(raw.decode("utf-8") if raw else "{}")
    except Exception:
        return _no_store_json({"ok": False, "error": "请求体必须为合法 JSON。"}, status=400)

    new_title = (payload.get("title") or "").strip()
    if not new_title or len(new_title) > 255:
        return _no_store_json({"ok": False, "error": "标题不能为空且不超过 255 字符。"}, status=400)

    update_fields = ["title"]
    asset.title = new_title

    if "duration" in payload:
        raw_dur = payload.get("duration")
        if raw_dur in (None, ""):
            asset.duration = None
            update_fields.append("duration")
        else:
            try:
                dur_int = int(raw_dur)
                if dur_int < 0 or dur_int > 86400 * 7:
                    raise ValueError()
            except (TypeError, ValueError):
                return _no_store_json({"ok": False, "error": "时长必须为非负整数秒。"}, status=400)
            asset.duration = dur_int
            update_fields.append("duration")

    if "visibility" in payload and payload.get("visibility") != asset.visibility:
        target_vis = str(payload.get("visibility") or "").strip().lower()
        if target_vis not in {VisibilityChoices.PUBLIC, VisibilityChoices.RESTRICTED}:
            return _no_store_json({"ok": False, "error": "无效的可见性策略。"}, status=400)
        if not _can_manage_global_av(request.user, kind):
            return _no_store_json({"ok": False, "error": "仅主编或超级管理员可手动修改媒体可见性。"}, status=403)
        # MEDIA-ACL-02：公开改受限时，如正被已上线公开页面引用，必须拦截并引导先下架/解绑
        if asset.visibility == VisibilityChoices.PUBLIC and target_vis == VisibilityChoices.RESTRICTED:
            plan = plan_restrict(kind, asset.public_id)
            if plan["requires_confirmation"]:
                titles = "、".join(f"《{p['title']}》" for p in plan["affected_pages"][:3])
                return _no_store_json(
                    {
                        "ok": False,
                        "code": "affected_publications",
                        "error": f"该资产正被 {len(plan['affected_pages'])} 篇已发布文章引用（{titles}），已按 MEDIA-ACL-02 阻断直接转受限，请先前往引用文章解绑或下架。",
                    },
                    status=409,
                )
        asset.visibility = target_vis
        update_fields.append("visibility")

    asset.save(update_fields=update_fields)
    refs_map = _batch_load_refs_by_asset([asset.public_id])
    return _no_store_json(
        {
            "ok": True,
            "item": _serialize_media_item(asset, request=request, refs_map=refs_map),
        }
    )


@require_admin_access
@require_POST
def studio_item_delete_api(request, media_kind: str, pk: int):
    """安全删除零引用音视频并实时释放全站配额（MEDIA-REF-01 一票否决拦截）。"""
    kind, asset, err_resp = _resolve_studio_asset(request, media_kind, pk, action="delete")
    if err_resp is not None:
        return err_resp

    can_delete, reason, details = MediaReferenceTracker.check_asset_references(asset.public_id)
    if not can_delete:
        titles = "、".join(f"《{d.get('page_title', '未知页面')}》" for d in details[:3])
        return _no_store_json(
            {
                "ok": False,
                "code": "referenced_media",
                "error": f"无法删除：正被 {titles} 等 {len(details)} 处页面版本引用（MEDIA-REF-01）。",
            },
            status=409,
        )

    try:
        with transaction.atomic():
            _lock_settings_singleton()
            asset.delete()
    except PermissionDenied as exc:
        return _no_store_json({"ok": False, "error": str(exc)}, status=409)

    return _no_store_json({"ok": True, "quota": get_av_storage_usage_snapshot()})


@require_admin_access
@require_POST
def studio_subtitle_upload_api(request, media_kind: str, pk: int):
    """右侧检查器内联上传 .vtt / .srt / .txt / .lrc 字幕轨。"""
    kind, asset, err_resp = _resolve_studio_asset(request, media_kind, pk, action="change")
    if err_resp is not None:
        return err_resp

    uploaded = request.FILES.get("subtitle_file")
    if not uploaded:
        return _no_store_json({"ok": False, "error": "请先选择要上传的字幕/歌词/会议记录文件。"}, status=400)

    ext = Path(uploaded.name or "").suffix.lower().lstrip(".")
    if ext not in {c.value for c in SubtitleFormatChoices}:
        return _no_store_json({"ok": False, "error": "仅支持 .vtt、.srt、.txt、.lrc 格式。"}, status=400)

    label = (request.POST.get("label") or "").strip() or Path(uploaded.name).stem[:120] or "中文字幕"
    language = (request.POST.get("language") or "zh-CN").strip()
    track_kind = (request.POST.get("kind") or SubtitleKindChoices.SUBTITLES).strip()
    is_default = request.POST.get("is_default") in {"1", "true", "on", "yes"}

    try:
        max_bytes = get_subtitle_max_upload_bytes()
        if getattr(uploaded, "size", 0) and uploaded.size > max_bytes:
            raise ValidationError(f"字幕文件超过允许上限（最大 {max_bytes // _MIB} MiB）。")
        raw_bytes = uploaded.read(max_bytes + 1)
        if len(raw_bytes) > max_bytes:
            raise ValidationError(f"字幕文件超过允许上限（最大 {max_bytes // _MIB} MiB）。")
        _track, cue_count = create_subtitle_track_for_asset(
            parent_asset=asset,
            raw_bytes=raw_bytes,
            source_format=ext,
            label=label,
            language=language,
            kind=track_kind,
            is_default=is_default,
        )
    except ValidationError as exc:
        return _no_store_json({"ok": False, "error": "；".join(exc.messages)}, status=400)

    tracks = list(asset.subtitle_tracks.all().order_by("-is_default", "created_at"))
    return _no_store_json(
        {
            "ok": True,
            "cue_count": cue_count,
            "tracks": _serialize_tracks(tracks, is_audio=(kind == "audio")),
        },
        status=201,
    )


@require_admin_access
@require_POST
def studio_subtitle_default_api(request, media_kind: str, pk: int, track_id: int):
    kind, asset, err_resp = _resolve_studio_asset(request, media_kind, pk, action="change")
    if err_resp is not None:
        return err_resp
    filter_kw = {"pk": track_id, "video": asset} if kind == "video" else {"pk": track_id, "audio": asset}
    track = get_object_or_404(MediaSubtitleTrack, **filter_kw)
    set_default_subtitle_track(track)
    tracks = list(asset.subtitle_tracks.all().order_by("-is_default", "created_at"))
    return _no_store_json({"ok": True, "tracks": _serialize_tracks(tracks, is_audio=(kind == "audio"))})


@require_admin_access
@require_POST
def studio_subtitle_delete_api(request, media_kind: str, pk: int, track_id: int):
    kind, asset, err_resp = _resolve_studio_asset(request, media_kind, pk, action="change")
    if err_resp is not None:
        return err_resp
    filter_kw = {"pk": track_id, "video": asset} if kind == "video" else {"pk": track_id, "audio": asset}
    parent_model = Video if kind == "video" else Audio
    with transaction.atomic():
        parent_model.objects.select_for_update().get(pk=asset.pk)
        track = get_object_or_404(MediaSubtitleTrack, **filter_kw)
        track.delete()
    tracks = list(asset.subtitle_tracks.all().order_by("-is_default", "created_at"))
    return _no_store_json({"ok": True, "tracks": _serialize_tracks(tracks, is_audio=(kind == "audio"))})


@require_admin_access
@require_POST
def studio_direct_upload_api(request):
    """统一上传抽屉的小文件快传通道（与分片上传共享配额锁、作者隔离与默认 RESTRICTED）。"""
    mtype = (request.POST.get("media_type") or "").strip().lower()
    uploaded = request.FILES.get("file")
    if not uploaded:
        return _no_store_json({"ok": False, "error": "请选择要上传的音视频文件。"}, status=400)

    ext = Path(uploaded.name or "").suffix.lower()
    if mtype not in ("audio", "video"):
        if ext in _allowed_extensions_for_type("video"):
            mtype = "video"
        elif ext in _allowed_extensions_for_type("audio"):
            mtype = "audio"
        else:
            return _no_store_json({"ok": False, "error": f"不支持的音视频扩展名：{ext or '无'}。"}, status=400)

    try:
        _assert_user_can_upload(request.user, mtype)
    except PermissionDenied as exc:
        return _no_store_json({"ok": False, "error": str(exc)}, status=403)

    max_direct = (
        int(getattr(settings, "MEDIA_VIDEO_MAX_UPLOAD_SIZE", 300 * _MIB))
        if mtype == "video"
        else int(getattr(settings, "MEDIA_AUDIO_MAX_UPLOAD_SIZE", 50 * _MIB))
    )
    try:
        _validate_av_upload(
            uploaded,
            allowed_exts=_allowed_extensions_for_type(mtype),
            max_size=max_direct,
            kind_label="视频" if mtype == "video" else "音频",
            expected_mime_prefix=f"{mtype}/",
        )
    except ValidationError as exc:
        return _no_store_json({"ok": False, "error": "；".join(exc.messages)}, status=400)

    title = (request.POST.get("title") or "").strip() or Path(uploaded.name).stem[:255] or "未命名媒体"
    model_cls = Video if mtype == "video" else Audio
    try:
        with transaction.atomic():
            _lock_settings_singleton()
            if getattr(uploaded, "size", 0):
                check_av_quota_for_size(int(uploaded.size))
            asset = model_cls.objects.create(
                title=title[:255],
                file=uploaded,
                uploaded_by_user=request.user,
                visibility=VisibilityChoices.RESTRICTED,
            )
            _sync_file_metadata(asset)
    except ValidationError as exc:
        return _no_store_json({"ok": False, "error": "；".join(exc.messages)}, status=413)

    return _no_store_json(
        {
            "ok": True,
            "item": _serialize_media_item(asset, request=request, refs_map={}),
            "quota": get_av_storage_usage_snapshot(),
        },
        status=201,
    )


@require_admin_access
@require_GET
def studio_queue_api(request):
    """返回当前用户（或超管全站）在途/暂停/待清理的分片上传会话。"""
    if not _user_can_access_studio(request.user):
        return _no_store_json({"ok": False, "error": "无权查看上传队列。"}, status=403)

    sessions = list(_active_queue_qs_for_user(request.user)[:50])
    rows = []
    for s in sessions:
        uploaded_count = len((s.parts or {}).keys())
        last_act = timezone.localtime(s.last_activity_at).strftime("%Y-%m-%d %H:%M") if s.last_activity_at else ""
        rows.append(
            {
                "public_id": str(s.public_id),
                "title": s.title,
                "original_name": s.original_name,
                "media_type": s.media_type,
                "expected_size": int(s.expected_size),
                "expected_size_label": format_human_bytes(int(s.expected_size)),
                "uploaded_count": uploaded_count,
                "total_parts": s.total_parts,
                "state": s.state,
                "state_label": s.get_state_display(),
                "last_activity_at": last_act,
                "can_abort": s.state in {
                    UploadSessionStateChoices.INITIATED,
                    UploadSessionStateChoices.UPLOADING,
                    UploadSessionStateChoices.ABORTING,
                },
            }
        )
    return _no_store_json(
        {
            "ok": True,
            "can_cleanup": bool(request.user.is_superuser),
            "sessions": rows,
            "quota": get_av_storage_usage_snapshot(),
        }
    )


@require_admin_access
@require_POST
def studio_queue_cleanup_api(request):
    """超管一键触发清理超过 24 小时无活动的僵尸分片会话。"""
    if not request.user.is_superuser:
        return _no_store_json({"ok": False, "error": "仅超级管理员可执行全站残片清理。"}, status=403)
    stale_hours = int(getattr(settings, "MEDIA_UPLOAD_STALE_HOURS", 24))
    res = cleanup_abandoned_upload_sessions(stale_hours=stale_hours, dry_run=False)
    msg = (
        f"扫描 {res['scanned']} 条超期会话，已清理 {res['aborted']} 条，"
        f"跳过 {res['skipped']} 条，释放 {format_human_bytes(res['freed_bytes'])}。"
    )
    return _no_store_json({"ok": True, "message": msg, "summary": res, "quota": get_av_storage_usage_snapshot()})


@require_admin_access
@require_http_methods(["GET", "POST"])
def studio_settings_api(request):
    """工作台内嵌读写 MediaUploadSettings（复用 MediaUploadSettingsForm 双层护栏校验）。"""
    if not _user_can_access_studio(request.user):
        return _no_store_json({"ok": False, "error": "无权查看配额设置。"}, status=403)

    from site_settings.models import MediaUploadSettings

    can_edit = _can_manage_quota(request.user)
    inst, _ = MediaUploadSettings.objects.get_or_create(pk=1)
    limits = MediaUploadSettings.get_effective_limits()

    def _serialize_values(obj: MediaUploadSettings) -> dict[str, Any]:
        return {
            "video_max_gib": round((obj.video_max_bytes or 5 * _GIB) / _GIB, 2),
            "audio_max_mib": max(10, round((obj.audio_max_bytes or 500 * _MIB) / _MIB)),
            "subtitle_max_mib": max(1, round((obj.subtitle_max_bytes or 10 * _MIB) / _MIB)),
            "av_warn_gib": round((obj.av_warn_bytes or 40 * _GIB) / _GIB, 2),
            "av_quota_gib": round((obj.av_quota_bytes or 50 * _GIB) / _GIB, 2),
        }

    hard_labels = {
        "video": format_human_bytes(limits["video_hard_max_bytes"]),
        "audio": format_human_bytes(limits["audio_hard_max_bytes"]),
        "subtitle": format_human_bytes(limits["subtitle_hard_max_bytes"]),
        "site": format_human_bytes(limits["site_hard_max_bytes"]),
    }

    if request.method == "GET":
        return _no_store_json(
            {
                "ok": True,
                "can_edit": can_edit,
                "values": _serialize_values(inst),
                "hard_labels": hard_labels,
                "quota": get_av_storage_usage_snapshot(),
            }
        )

    if not can_edit:
        return _no_store_json({"ok": False, "error": "仅超级管理员或授权管理员可修改全站配额设置。"}, status=403)

    try:
        raw = request.read(65536)
        payload = json.loads(raw.decode("utf-8") if raw else "{}")
    except Exception:
        return _no_store_json({"ok": False, "error": "请求体必须为合法 JSON。"}, status=400)

    form_cls = get_edit_handler(MediaUploadSettings).get_form_class()
    with transaction.atomic():
        locked_inst = MediaUploadSettings.objects.select_for_update().get(pk=inst.pk)
        form = form_cls(
            data={
                "video_max_gib": str(payload.get("video_max_gib", "")),
                "audio_max_mib": str(payload.get("audio_max_mib", "")),
                "subtitle_max_mib": str(payload.get("subtitle_max_mib", "")),
                "av_warn_gib": str(payload.get("av_warn_gib", "")),
                "av_quota_gib": str(payload.get("av_quota_gib", "")),
            },
            instance=locked_inst,
        )
        if not form.is_valid():
            flat_errors = {k: [str(m) for m in v] for k, v in form.errors.items()}
            first_msg = next((msgs[0] for msgs in flat_errors.values() if msgs), "配额参数校验失败。")
            return _no_store_json({"ok": False, "error": first_msg, "errors": flat_errors}, status=400)
        saved = form.save()

    return _no_store_json(
        {
            "ok": True,
            "values": _serialize_values(saved),
            "hard_labels": hard_labels,
            "quota": get_av_storage_usage_snapshot(),
        }
    )
