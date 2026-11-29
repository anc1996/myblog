"""
大文件 8 MiB 分片断点续传核心服务（仅 RustFS S3 后端开放）与全站音视频配额护栏。

设计契约（按第 2 期定稿方案）：
1. 配额单一真相源：Audio.file_size + Video.file_size + 活跃/待核销 MediaUploadSession.expected_size；
2. 简洁行级锁：新建会话锁 MediaUploadSettings 行；单会话推进（收片/合并/取消/清理）锁 MediaUploadSession 行；
   绝不在持有数据库行锁期间调用 S3 网络 I/O；
3. 容器魔数准入：读前 64 KiB 校验容器头（不要求 MP4 前 64 KiB 必须含 moov；对带大图封面的 MP3 解析
   ID3v2 长度后再 Range 读取标签后 4 KiB 校验真实音频帧）；
4. 跨存储失败原则：SQL 回滚绝不物理删除已合并对象；清理命令先核实远端已中止再置 ABORTED 释放配额。
"""

from __future__ import annotations

from datetime import timedelta
import hashlib
import logging
import math
from pathlib import Path
import struct
from typing import Any
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import default_storage
from django.db import DatabaseError, transaction
from django.db.models import Sum
from django.utils import timezone

from media_library.delivery import _guess_content_type, _is_s3_storage, _resolve_s3_key
from media_library.models import (
    Audio,
    MediaUploadSession,
    UploadMediaTypeChoices,
    UploadSessionStateChoices,
    Video,
    VisibilityChoices,
)

logger = logging.getLogger(__name__)

_ACTIVE_RESERVED_STATES = (
    UploadSessionStateChoices.INITIATED,
    UploadSessionStateChoices.UPLOADING,
    UploadSessionStateChoices.COMPLETING,
    UploadSessionStateChoices.ABORTING,
    UploadSessionStateChoices.FAILED_PENDING_CLEANUP,
)
_ISOBMFF_BOX_TYPES = {b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip", b"pnot", b"uuid"}
_MAX_S3_PARTS = 10_000
_MIN_S3_NON_LAST_PART_SIZE = 5 * 1024 * 1024  # S3 协议规定除最后一片外每片最小 5 MiB


class MultipartUploadError(Exception):
    """带 HTTP 状态码的业务错误，方便后台 API 返回清晰中文说明。"""

    def __init__(self, message: str, status_code: int = 400, *, code: str = "upload_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def is_rustfs_multipart_enabled() -> bool:
    return _is_s3_storage(default_storage)


def get_multipart_part_size() -> int:
    raw = int(getattr(settings, "MEDIA_MULTIPART_PART_SIZE", 8 * 1024 * 1024))
    return max(_MIN_S3_NON_LAST_PART_SIZE, raw)


def format_human_bytes(num_bytes: int) -> str:
    val = max(0, int(num_bytes or 0))
    gib = 1024 ** 3
    mib = 1024 ** 2
    kib = 1024
    if val >= gib:
        return f"{val / gib:.2f} GiB"
    if val >= mib:
        return f"{val / mib:.1f} MiB"
    if val >= kib:
        return f"{val / kib:.1f} KiB"
    return f"{val} B"


def get_effective_upload_limits() -> dict[str, int]:
    from site_settings.models import MediaUploadSettings

    return MediaUploadSettings.get_effective_limits()


def _compute_av_usage_bytes() -> tuple[int, int]:
    audio_sum = int(Audio.objects.aggregate(total=Sum("file_size")).get("total") or 0)
    video_sum = int(Video.objects.aggregate(total=Sum("file_size")).get("total") or 0)
    stored = audio_sum + video_sum
    try:
        reserved = int(
            MediaUploadSession.objects.filter(state__in=_ACTIVE_RESERVED_STATES)
            .aggregate(total=Sum("expected_size"))
            .get("total")
            or 0
        )
    except DatabaseError:
        reserved = 0
    return stored, reserved


def get_av_storage_usage_snapshot() -> dict[str, Any]:
    limits = get_effective_upload_limits()
    stored, reserved = _compute_av_usage_bytes()
    total = stored + reserved
    quota = limits["av_quota_bytes"]
    warn = limits["av_warn_bytes"]
    remaining = max(0, quota - total)
    usage_pct = min(100.0, round((total / quota) * 100.0, 1)) if quota > 0 else 100.0
    return {
        "stored_bytes": stored,
        "reserved_bytes": reserved,
        "total_bytes": total,
        "warn_bytes": warn,
        "quota_bytes": quota,
        "remaining_bytes": remaining,
        "usage_percent": usage_pct,
        "is_over_warn": total >= warn,
        "is_over_quota": total >= quota,
        "stored_label": format_human_bytes(stored),
        "reserved_label": format_human_bytes(reserved),
        "total_label": format_human_bytes(total),
        "quota_label": format_human_bytes(quota),
        "remaining_label": format_human_bytes(remaining),
        "rustfs_enabled": is_rustfs_multipart_enabled(),
        "limits": limits,
    }


def check_av_quota_for_size(new_bytes: int) -> None:
    """供常规小文件上传表单共用的全站音视频配额校验。"""
    if new_bytes <= 0:
        return
    limits = get_effective_upload_limits()
    stored, reserved = _compute_av_usage_bytes()
    quota = limits["av_quota_bytes"]
    if stored + reserved + new_bytes > quota:
        remaining = max(0, quota - stored - reserved)
        raise ValidationError(
            f"全站音视频累计容量配额不足（当前剩余 {format_human_bytes(remaining)}，本次需要 {format_human_bytes(new_bytes)}）。"
            "请清理未使用的草稿媒体或联系管理员调大配额。"
        )


def _lock_settings_singleton():
    from site_settings.models import MediaUploadSettings

    obj = MediaUploadSettings.objects.select_for_update().first()
    if obj is None:
        # 首次初始化单例后再加行锁，串行化所有配额预留
        MediaUploadSettings.objects.get_or_create(pk=1)
        obj = MediaUploadSettings.objects.select_for_update().first()
    return obj


def _get_s3_client_and_bucket():
    if not is_rustfs_multipart_enabled():
        raise MultipartUploadError(
            "当前环境未启用 RustFS 对象存储，大文件分片断点续传仅在 RustFS 模式下开放。",
            status_code=503,
            code="rustfs_required",
        )
    client = default_storage.connection.meta.client
    bucket = default_storage.bucket_name
    return client, bucket


def _allowed_extensions_for_type(media_type: str) -> tuple[str, ...]:
    if media_type == UploadMediaTypeChoices.AUDIO:
        return tuple(getattr(settings, "MEDIA_AUDIO_ALLOWED_EXTENSIONS", (".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac")))
    return tuple(getattr(settings, "MEDIA_VIDEO_ALLOWED_EXTENSIONS", (".mp4", ".webm", ".mov", ".m4v")))


def _has_mp3_frame_sync(buf: bytes) -> bool:
    limit = len(buf) - 1
    for i in range(limit):
        if buf[i] == 0xFF and (buf[i + 1] & 0xE0) == 0xE0:
            return True
    return False


def _has_aac_adts_sync(buf: bytes) -> bool:
    limit = len(buf) - 1
    for i in range(limit):
        if buf[i] == 0xFF and (buf[i + 1] & 0xF6) == 0xF0:
            return True
    return False


def _parse_id3v2_total_length(head: bytes) -> int | None:
    if len(head) < 10 or head[:3] != b"ID3":
        return None
    b0, b1, b2, b3 = head[6], head[7], head[8], head[9]
    if (b0 | b1 | b2 | b3) & 0x80:
        return None
    tag_body = (b0 << 21) | (b1 << 14) | (b2 << 7) | b3
    has_footer = bool(head[5] & 0x10)
    return 10 + tag_body + (10 if has_footer else 0)


def verify_container_magic_bytes(
    head_bytes: bytes,
    ext: str,
    file_size: int,
    *,
    read_range_fn=None,
) -> tuple[bool, str, bool]:
    """
    校验已合并对象的前 64 KiB 容器签名（返回 `(is_valid, reason, faststart_hint)`）：
    - ISO BMFF (.mp4/.mov/.m4v/.m4a)：校验顶层 Box 合法即可，绝不要求前 64 KiB 含 moov（未含则仅返回 faststart_hint=True）；
    - MP3 带大封面（ID3v2 > 64 KiB）：解析有界 ID3v2 长度并核验边界，通过 read_range_fn 读取紧随其后的 4 KiB 校验真实音频帧。
    """
    ext_norm = (ext or "").strip().lower()
    if len(head_bytes) < 12:
        return False, "文件过小，缺少合法容器头部。", False

    if ext_norm in {".mp4", ".mov", ".m4v", ".m4a"}:
        box_size = struct.unpack(">I", head_bytes[:4])[0]
        box_type = head_bytes[4:8]
        if box_type not in _ISOBMFF_BOX_TYPES or (box_size != 0 and box_size != 1 and box_size < 8):
            return False, "文件头部不符合 MP4/MOV/M4A 容器签名。", False
        has_moov_in_head = b"moov" in head_bytes
        return True, "", (ext_norm in {".mp4", ".mov", ".m4v"} and not has_moov_in_head)

    if ext_norm == ".webm":
        if head_bytes[:4] == b"\x1a\x45\xdf\xa3":
            return True, "", False
        return False, "文件头部不符合 WebM/EBML 容器签名。", False

    if ext_norm == ".wav":
        if head_bytes[:4] == b"RIFF" and head_bytes[8:12] == b"WAVE":
            return True, "", False
        return False, "文件头部不符合 WAV (RIFF/WAVE) 签名。", False

    if ext_norm == ".flac":
        if head_bytes[:4] == b"fLaC":
            return True, "", False
        return False, "文件头部不符合 FLAC 签名。", False

    if ext_norm == ".ogg":
        if head_bytes[:4] == b"OggS":
            return True, "", False
        return False, "文件头部不符合 Ogg 签名。", False

    if ext_norm == ".aac":
        if _has_aac_adts_sync(head_bytes[:4096]) or head_bytes[4:8] in _ISOBMFF_BOX_TYPES:
            return True, "", False
        return False, "文件头部不符合 AAC ADTS/ADIF 音频签名。", False

    if ext_norm == ".mp3":
        if head_bytes[:3] == b"ID3":
            id3_end = _parse_id3v2_total_length(head_bytes)
            if id3_end is None or id3_end >= file_size:
                return False, "MP3 的 ID3v2 标签长度异常或超出文件边界。", False
            if id3_end < len(head_bytes):
                if _has_mp3_frame_sync(head_bytes[id3_end : id3_end + 4096]):
                    return True, "", False
                return False, "MP3 ID3v2 标签之后未发现合法音频帧头。", False
            # ID3v2 超过前 64 KiB（如内嵌大图专辑封面）：额外 Range 读取标签后 4 KiB
            if read_range_fn is None:
                return False, "缺少远端窗口读取器以校验超长 ID3v2 后的 MP3 帧头。", False
            tail_end = min(file_size - 1, id3_end + 4095)
            after_id3 = read_range_fn(id3_end, tail_end)
            if _has_mp3_frame_sync(after_id3):
                return True, "", False
            return False, "MP3 大封面 ID3v2 标签后未发现合法音频帧头。", False
        if _has_mp3_frame_sync(head_bytes[:4096]):
            return True, "", False
        return False, "文件头部不符合 MP3 音频帧签名。", False

    return False, f"不支持的音视频扩展名：{ext_norm}", False


def _assert_user_can_upload(user, media_type: str) -> None:
    if not (user and user.is_authenticated and user.is_active):
        raise PermissionDenied("请先登录后台账号。")
    if user.is_superuser:
        return
    perm = f"media_library.add_{media_type}"
    change_perm = f"media_library.change_{media_type}"
    if not (user.has_perm(perm) or user.has_perm(change_perm)):
        raise PermissionDenied(f"当前账号无权上传{media_type}资源。")


def _expected_part_length(session: MediaUploadSession, part_number: int) -> int:
    if part_number < 1 or part_number > session.total_parts:
        raise MultipartUploadError(f"分片编号越界（有效范围 1..{session.total_parts}）。", status_code=400)
    if part_number < session.total_parts:
        return int(session.part_size)
    rem = int(session.expected_size) - (session.total_parts - 1) * int(session.part_size)
    return rem


def init_upload_session(
    *,
    user,
    media_type: str,
    original_name: str,
    title: str,
    expected_size: int,
    fingerprint: str,
    idempotency_key: str,
) -> tuple[MediaUploadSession, bool]:
    """
    初始化或恢复一个 8 MiB 分片上传会话。返回 `(session, resumed)`。
    """
    mtype = (media_type or "").strip().lower()
    if mtype not in {UploadMediaTypeChoices.AUDIO, UploadMediaTypeChoices.VIDEO}:
        raise MultipartUploadError("媒体类型必须为 audio 或 video。", status_code=400)
    _assert_user_can_upload(user, mtype)
    client, bucket = _get_s3_client_and_bucket()

    clean_name = Path(original_name or "").name.strip()
    ext = Path(clean_name).suffix.lower()
    allowed_exts = _allowed_extensions_for_type(mtype)
    if not ext or ext not in allowed_exts:
        raise MultipartUploadError(f"不支持的文件格式（仅允许: {', '.join(allowed_exts)}）。", status_code=400)

    clean_title = (title or Path(clean_name).stem or "未命名媒体").strip()[:255]
    clean_fp = (fingerprint or "").strip()[:128]
    clean_idem = (idempotency_key or "").strip()[:128]
    if not clean_fp or not clean_idem:
        raise MultipartUploadError("缺少文件指纹或幂等键。", status_code=400)

    size_int = int(expected_size or 0)
    if size_int <= 0:
        raise MultipartUploadError("文件大小必须大于 0 字节。", status_code=400)

    limits = get_effective_upload_limits()
    max_single = limits["video_max_bytes"] if mtype == UploadMediaTypeChoices.VIDEO else limits["audio_max_bytes"]
    if size_int > max_single:
        raise MultipartUploadError(
            f"单文件大小（{format_human_bytes(size_int)}）超过当前后台允许上限（{format_human_bytes(max_single)}）。",
            status_code=413,
            code="file_too_large",
        )

    part_size = get_multipart_part_size()
    total_parts = max(1, math.ceil(size_int / part_size))
    if total_parts > _MAX_S3_PARTS:
        raise MultipartUploadError(f"分片总数 {total_parts} 超过 S3 上限（{_MAX_S3_PARTS} 片）。", status_code=400)

    max_concurrent = int(getattr(settings, "MEDIA_UPLOAD_MAX_CONCURRENT_SESSIONS_PER_USER", 3))
    created_new = False
    resumed = False

    with transaction.atomic():
        _lock_settings_singleton()

        # 1. 幂等键去重
        existing_idem = MediaUploadSession.objects.filter(
            uploaded_by_user=user,
            idempotency_key=clean_idem,
        ).first()
        if existing_idem is not None:
            if (
                existing_idem.media_type != mtype
                or existing_idem.expected_size != size_int
                or existing_idem.fingerprint != clean_fp
            ):
                raise MultipartUploadError("相同幂等键被用于不同文件参数。", status_code=409, code="idempotency_conflict")
            session = existing_idem
            resumed = True
        else:
            # 2. 尝试按指纹命中同一用户可续传的活跃会话（防止重复预占配额）
            resumable = (
                MediaUploadSession.objects.filter(
                    uploaded_by_user=user,
                    media_type=mtype,
                    fingerprint=clean_fp,
                    expected_size=size_int,
                    storage_namespace=bucket,
                    state__in=(UploadSessionStateChoices.INITIATED, UploadSessionStateChoices.UPLOADING),
                )
                .order_by("-last_activity_at")
                .first()
            )
            if resumable is not None:
                session = resumable
                resumed = True
            else:
                # 3. 并发会话数与全站总配额校验
                user_active = MediaUploadSession.objects.filter(
                    uploaded_by_user=user,
                    state__in=(UploadSessionStateChoices.INITIATED, UploadSessionStateChoices.UPLOADING),
                ).count()
                if user_active >= max_concurrent:
                    raise MultipartUploadError(
                        f"您同时有 {user_active} 个未完成的上传会话（上限 {max_concurrent}），请先续传或取消旧任务。",
                        status_code=429,
                        code="too_many_sessions",
                    )

                stored, reserved = _compute_av_usage_bytes()
                quota = limits["av_quota_bytes"]
                if stored + reserved + size_int > quota:
                    remaining = max(0, quota - stored - reserved)
                    raise MultipartUploadError(
                        f"全站音视频累计配额不足（当前剩余 {format_human_bytes(remaining)}，本次需要 {format_human_bytes(size_int)}）。",
                        status_code=413,
                        code="quota_exceeded",
                    )

                session_uuid = uuid4()
                object_key = f"{mtype}/multipart/{session_uuid}{ext}"
                session = MediaUploadSession.objects.create(
                    public_id=session_uuid,
                    uploaded_by_user=user,
                    media_type=mtype,
                    original_name=clean_name,
                    title=clean_title,
                    expected_size=size_int,
                    part_size=part_size,
                    total_parts=total_parts,
                    fingerprint=clean_fp,
                    idempotency_key=clean_idem,
                    storage_namespace=bucket,
                    object_key=object_key,
                    state=UploadSessionStateChoices.INITIATED,
                )
                created_new = True

    # 仅由首次建行的唯一执行者在锁外向 RustFS 创建 Multipart Upload，避免并发初始化重复创建
    if created_new:
        try:
            s3_key = _resolve_s3_key(default_storage, session.object_key)
            resp = client.create_multipart_upload(
                Bucket=bucket,
                Key=s3_key,
                ContentType=_guess_content_type(session.original_name),
                Metadata={"upload-session": str(session.public_id)},
            )
            upload_id = resp["UploadId"]
        except Exception as exc:
            logger.error("Failed to create S3 multipart upload for session %s", session.public_id, exc_info=True)
            # 未拿到 UploadId 时保留待核对状态，不盲目释放或二次创建
            MediaUploadSession.objects.filter(pk=session.pk, state=UploadSessionStateChoices.INITIATED).update(
                state=UploadSessionStateChoices.FAILED_PENDING_CLEANUP,
                last_activity_at=timezone.now(),
            )
            raise MultipartUploadError(f"初始化对象存储分片会话失败：{exc}", status_code=502) from exc

        with transaction.atomic():
            locked = MediaUploadSession.objects.select_for_update().get(pk=session.pk)
            # 严格校验当前仍处于 INITIATED 状态，防止将已取消/异常会话复活为 UPLOADING
            if locked.state == UploadSessionStateChoices.INITIATED and not locked.multipart_upload_id:
                locked.multipart_upload_id = upload_id
                locked.state = UploadSessionStateChoices.UPLOADING
                locked.last_activity_at = timezone.now()
                locked.save(update_fields=["multipart_upload_id", "state", "last_activity_at"])
            session = locked

    return session, resumed


def get_upload_session_for_user(session_id: UUID, user) -> MediaUploadSession:
    try:
        session = MediaUploadSession.objects.get(public_id=session_id)
    except MediaUploadSession.DoesNotExist as exc:
        raise MultipartUploadError("上传会话不存在或已过期。", status_code=404, code="not_found") from exc
    if not (user.is_superuser or session.uploaded_by_user_id == user.pk):
        raise PermissionDenied("无权访问他人的上传会话。")
    return session


def upload_session_part(
    *,
    session_id: UUID,
    user,
    part_number: int,
    raw_stream,
    declared_length: int | None = None,
) -> dict[str, Any]:
    """
    接收单个分片原始二进制并直传 RustFS `upload_part`（有界读取，不持有 DB 锁调 S3）。
    """
    session = get_upload_session_for_user(session_id, user)
    _assert_user_can_upload(user, session.media_type)
    client, bucket = _get_s3_client_and_bucket()

    if session.state != UploadSessionStateChoices.UPLOADING or not session.multipart_upload_id:
        raise MultipartUploadError(f"当前会话状态（{session.get_state_display()}）不允许上传分片。", status_code=409)

    limits = get_effective_upload_limits()
    hard_cap = (
        limits["video_hard_max_bytes"]
        if session.media_type == UploadMediaTypeChoices.VIDEO
        else limits["audio_hard_max_bytes"]
    )
    if session.expected_size > hard_cap:
        raise MultipartUploadError("文件总大小已超过当前服务端硬上限，已停止接收新分片。", status_code=413)

    expected_len = _expected_part_length(session, part_number)
    if declared_length is not None and declared_length != expected_len:
        raise MultipartUploadError(
            f"分片 #{part_number} 声明长度（{declared_length} B）与预期（{expected_len} B）不符。",
            status_code=400,
        )

    # 有界读取最多 expected_len + 1 字节，杜绝恶意超大包撑爆内存
    chunk = raw_stream.read(expected_len + 1)
    if len(chunk) != expected_len:
        raise MultipartUploadError(
            f"分片 #{part_number} 实际字节数（{len(chunk)} B）与预期（{expected_len} B）不符。",
            status_code=400,
        )
    chunk_sha256 = hashlib.sha256(chunk).hexdigest()

    # 若该分片已有登记记录，仅允许相同 SHA-256 摘要的重试，拒绝用不同正文覆写分片
    existing_part = (session.parts or {}).get(str(part_number))
    if existing_part and existing_part.get("sha256") and existing_part["sha256"] != chunk_sha256:
        raise MultipartUploadError(
            f"分片 #{part_number} 内容摘要与已上传记录不一致，拒绝覆盖。请确认选中的是同一文件。",
            status_code=409,
            code="part_digest_mismatch",
        )

    s3_key = _resolve_s3_key(default_storage, session.object_key)
    try:
        resp = client.upload_part(
            Bucket=bucket,
            Key=s3_key,
            UploadId=session.multipart_upload_id,
            PartNumber=part_number,
            Body=chunk,
        )
        etag = (resp.get("ETag") or "").strip()
    except Exception as exc:
        logger.warning("upload_part failed for session %s part %s", session.public_id, part_number, exc_info=True)
        raise MultipartUploadError(f"对象存储写入分片 #{part_number} 失败，请重试。", status_code=502) from exc

    with transaction.atomic():
        locked = MediaUploadSession.objects.select_for_update().get(pk=session.pk)
        if locked.state != UploadSessionStateChoices.UPLOADING:
            raise MultipartUploadError("上传会话状态已变更，请刷新重试。", status_code=409)
        parts_map = dict(locked.parts or {})
        prev = parts_map.get(str(part_number))
        if prev and prev.get("sha256") and prev["sha256"] != chunk_sha256:
            raise MultipartUploadError(
                f"分片 #{part_number} 并发写入内容摘要冲突。",
                status_code=409,
                code="part_digest_mismatch",
            )
        parts_map[str(part_number)] = {"size": len(chunk), "etag": etag, "sha256": chunk_sha256}
        locked.parts = parts_map
        locked.last_activity_at = timezone.now()
        locked.save(update_fields=["parts", "last_activity_at"])

    return {
        "part_number": part_number,
        "size": len(chunk),
        "etag": etag,
        "uploaded_count": len(parts_map),
        "total_parts": locked.total_parts,
    }


def _list_all_s3_parts(client, bucket: str, key: str, upload_id: str) -> dict[int, dict[str, Any]]:
    remote_parts: dict[int, dict[str, Any]] = {}
    marker = None
    while True:
        params = {"Bucket": bucket, "Key": key, "UploadId": upload_id}
        if marker is not None:
            params["PartNumberMarker"] = marker
        resp = client.list_parts(**params)
        for p in resp.get("Parts") or []:
            pnum = int(p["PartNumber"])
            remote_parts[pnum] = {"size": int(p["Size"]), "etag": (p.get("ETag") or "").strip()}
        if resp.get("IsTruncated"):
            marker = resp.get("NextPartNumberMarker")
        else:
            break
    return remote_parts


def complete_upload_session(*, session_id: UUID, user) -> dict[str, Any]:
    """
    合并分片、核验 HeadObject 与容器魔数（含 MP3 大封面 ID3v2 专项处理），并幂等创建 Video/Audio 资产。
    """
    session_probe = get_upload_session_for_user(session_id, user)
    _assert_user_can_upload(user, session_probe.media_type)
    client, bucket = _get_s3_client_and_bucket()

    with transaction.atomic():
        session = MediaUploadSession.objects.select_for_update().get(pk=session_probe.pk)
        if session.state == UploadSessionStateChoices.COMPLETED and session.result_asset_public_id:
            model_cls = Video if session.media_type == UploadMediaTypeChoices.VIDEO else Audio
            asset = model_cls.objects.get(public_id=session.result_asset_public_id)
            return {
                "asset": asset,
                "faststart_hint": False,
                "already_completed": True,
            }
        if session.state not in (UploadSessionStateChoices.UPLOADING, UploadSessionStateChoices.COMPLETING):
            raise MultipartUploadError(f"当前会话状态（{session.get_state_display()}）无法合并完成。", status_code=409)

        limits = get_effective_upload_limits()
        hard_cap = (
            limits["video_hard_max_bytes"]
            if session.media_type == UploadMediaTypeChoices.VIDEO
            else limits["audio_hard_max_bytes"]
        )
        if session.expected_size > hard_cap:
            raise MultipartUploadError("文件大小超出当前服务端硬上限，已拒绝合并入库。", status_code=413)

        parts_map = session.parts or {}
        missing = [n for n in range(1, session.total_parts + 1) if str(n) not in parts_map]
        if missing:
            raise MultipartUploadError(
                f"仍有 {len(missing)} 个分片尚未上传完成（首个缺失分片 #{missing[0]}）。",
                status_code=400,
                code="missing_parts",
            )
        session.state = UploadSessionStateChoices.COMPLETING
        session.last_activity_at = timezone.now()
        session.save(update_fields=["state", "last_activity_at"])

    s3_key = _resolve_s3_key(default_storage, session.object_key)
    # 锁外在 RustFS 校验分片列表并完成合并（容忍 NoSuchUpload 后反查目标唯一对象）
    try:
        remote_parts = _list_all_s3_parts(client, bucket, s3_key, session.multipart_upload_id)
        complete_payload = []
        for n in range(1, session.total_parts + 1):
            rp = remote_parts.get(n)
            lp = (session.parts or {}).get(str(n))
            if (
                not rp
                or not lp
                or rp["size"] != _expected_part_length(session, n)
                or (lp.get("etag") and rp["etag"] != lp["etag"])
            ):
                raise MultipartUploadError(f"远端分片 #{n} 校验不一致，请重新上传该分片。", status_code=409)
            complete_payload.append({"PartNumber": n, "ETag": rp["etag"]})
        client.complete_multipart_upload(
            Bucket=bucket,
            Key=s3_key,
            UploadId=session.multipart_upload_id,
            MultipartUpload={"Parts": complete_payload},
        )
    except MultipartUploadError:
        MediaUploadSession.objects.filter(pk=session.pk, state=UploadSessionStateChoices.COMPLETING).update(
            state=UploadSessionStateChoices.UPLOADING
        )
        raise
    except Exception as exc:
        # 若远端报 NoSuchUpload，先检查对象是否其实已经合并成功（容忍上次合并响应丢失）
        err_code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if err_code != "NoSuchUpload":
            logger.warning("complete_multipart_upload failed for session %s", session.public_id, exc_info=True)
            raise MultipartUploadError(f"对象存储合并分片失败：{exc}", status_code=502) from exc

    # 核验已合并对象大小与前 64 KiB 容器签名
    try:
        head = client.head_object(Bucket=bucket, Key=s3_key)
        actual_size = int(head.get("ContentLength", 0))
        if actual_size != int(session.expected_size):
            raise ValueError(f"合并后实际大小 {actual_size} 与声明 {session.expected_size} 不符")
        read_end = min(actual_size - 1, 65535)
        obj = client.get_object(Bucket=bucket, Key=s3_key, Range=f"bytes=0-{read_end}")
        body = obj["Body"]
        try:
            head_bytes = body.read(65536)
        finally:
            body.close()

        def _read_s3_window(r_start: int, r_end: int) -> bytes:
            sub_obj = client.get_object(Bucket=bucket, Key=s3_key, Range=f"bytes={r_start}-{r_end}")
            sub_body = sub_obj["Body"]
            try:
                return sub_body.read(r_end - r_start + 1)
            finally:
                sub_body.close()

        ext = Path(session.original_name).suffix.lower()
        ok_magic, reason, faststart_hint = verify_container_magic_bytes(
            head_bytes,
            ext,
            actual_size,
            read_range_fn=_read_s3_window,
        )
    except Exception as exc:
        logger.warning("Post-merge verification failed for session %s", session.public_id, exc_info=True)
        MediaUploadSession.objects.filter(pk=session.pk).update(
            state=UploadSessionStateChoices.FAILED_PENDING_CLEANUP,
            last_activity_at=timezone.now(),
        )
        raise MultipartUploadError(f"合并后文件核验失败（已隔离待清理）：{exc}", status_code=400) from exc

    if not ok_magic:
        MediaUploadSession.objects.filter(pk=session.pk).update(
            state=UploadSessionStateChoices.FAILED_PENDING_CLEANUP,
            last_activity_at=timezone.now(),
        )
        raise MultipartUploadError(f"文件内容校验未通过：{reason}（文件未入库，已标记待清理）", status_code=400)

    # 最终事务：统一锁序（先配额单例行锁 -> 再会话行锁），确保预留转实占与并发配额汇总严格一致
    model_cls = Video if session.media_type == UploadMediaTypeChoices.VIDEO else Audio
    with transaction.atomic():
        _lock_settings_singleton()
        locked = MediaUploadSession.objects.select_for_update().get(pk=session.pk)
        if locked.state == UploadSessionStateChoices.COMPLETED and locked.result_asset_public_id:
            asset = model_cls.objects.get(public_id=locked.result_asset_public_id)
            return {"asset": asset, "faststart_hint": faststart_hint, "already_completed": True}
        limits = get_effective_upload_limits()
        hard_cap = (
            limits["video_hard_max_bytes"]
            if locked.media_type == UploadMediaTypeChoices.VIDEO
            else limits["audio_hard_max_bytes"]
        )
        if actual_size > hard_cap:
            raise MultipartUploadError("文件大小超出当前服务端硬上限，已拒绝入库。", status_code=413)

        asset = model_cls(
            title=locked.title,
            uploaded_by_user=locked.uploaded_by_user,
            visibility=VisibilityChoices.RESTRICTED,
            storage_key=locked.object_key,
            file_size=actual_size,
        )
        asset.file.name = locked.object_key
        asset.save()

        locked.state = UploadSessionStateChoices.COMPLETED
        locked.result_asset_public_id = asset.public_id
        locked.last_activity_at = timezone.now()
        locked.save(update_fields=["state", "result_asset_public_id", "last_activity_at"])

    return {"asset": asset, "faststart_hint": faststart_hint, "already_completed": False}


def _s3_object_exists(client, bucket: str, s3_key: str) -> bool:
    try:
        client.head_object(Bucket=bucket, Key=s3_key)
        return True
    except Exception:
        return False


def abort_upload_session(*, session_id: UUID, user) -> MediaUploadSession:
    """取消未完成上传，确认中止 RustFS 分片且最终对象不存在后才释放预占配额（绝不删除已完成入库的资产）。"""
    session_probe = get_upload_session_for_user(session_id, user)
    _assert_user_can_upload(user, session_probe.media_type)
    with transaction.atomic():
        session = MediaUploadSession.objects.select_for_update().get(pk=session_probe.pk)
        if session.state == UploadSessionStateChoices.COMPLETED:
            raise MultipartUploadError("该会话已完成入库，无法取消。", status_code=409)
        if session.state == UploadSessionStateChoices.ABORTED:
            return session
        session.state = UploadSessionStateChoices.ABORTING
        session.last_activity_at = timezone.now()
        session.save(update_fields=["state", "last_activity_at"])

    if not is_rustfs_multipart_enabled() or not session.multipart_upload_id:
        MediaUploadSession.objects.filter(pk=session.pk, state=UploadSessionStateChoices.ABORTING).update(
            state=UploadSessionStateChoices.FAILED_PENDING_CLEANUP,
            last_activity_at=timezone.now(),
        )
        raise MultipartUploadError("远端分片状态无法核实，已标记待人工对账清理，暂不释放配额。", status_code=503)

    client, bucket = _get_s3_client_and_bucket()
    if session.storage_namespace != bucket:
        MediaUploadSession.objects.filter(pk=session.pk, state=UploadSessionStateChoices.ABORTING).update(
            state=UploadSessionStateChoices.FAILED_PENDING_CLEANUP,
            last_activity_at=timezone.now(),
        )
        raise MultipartUploadError("存储桶配置已切换，已标记待人工对账清理，暂不释放配额。", status_code=409)

    s3_key = _resolve_s3_key(default_storage, session.object_key)
    try:
        client.abort_multipart_upload(
            Bucket=bucket,
            Key=s3_key,
            UploadId=session.multipart_upload_id,
        )
    except Exception as exc:
        err_code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if err_code != "NoSuchUpload":
            logger.warning("abort_multipart_upload failed for session %s", session.public_id, exc_info=True)
            raise MultipartUploadError(f"中止远端分片失败，配额暂未释放：{exc}", status_code=502) from exc
        if _s3_object_exists(client, bucket, s3_key):
            MediaUploadSession.objects.filter(pk=session.pk, state=UploadSessionStateChoices.ABORTING).update(
                state=UploadSessionStateChoices.FAILED_PENDING_CLEANUP,
                last_activity_at=timezone.now(),
            )
            raise MultipartUploadError("检测到目标对象已存在于存储中，已保留配额并转入待对账状态。", status_code=409)

    with transaction.atomic():
        locked = MediaUploadSession.objects.select_for_update().get(pk=session.pk)
        if locked.state == UploadSessionStateChoices.ABORTING:
            locked.state = UploadSessionStateChoices.ABORTED
            locked.last_activity_at = timezone.now()
            locked.save(update_fields=["state", "last_activity_at"])
        return locked


def cleanup_abandoned_upload_sessions(*, stale_hours: int = 24, dry_run: bool = False) -> dict[str, int]:
    """
    清理超过 stale_hours 小时无活动的未完成分片会话并释放配额预留。
    安全保护：先核实目标对象未已合并成资产，确认中止远端分片后才标记 ABORTED。
    """
    cutoff = timezone.now() - timedelta(hours=max(1, int(stale_hours)))
    candidates = list(
        MediaUploadSession.objects.filter(
            state__in=(
                UploadSessionStateChoices.INITIATED,
                UploadSessionStateChoices.UPLOADING,
                UploadSessionStateChoices.ABORTING,
            ),
            last_activity_at__lt=cutoff,
        ).values_list("pk", flat=True)
    )
    summary = {"scanned": len(candidates), "aborted": 0, "skipped": 0, "errors": 0, "freed_bytes": 0}
    if dry_run or not candidates:
        return summary

    s3_ready = is_rustfs_multipart_enabled()
    client, bucket = (_get_s3_client_and_bucket() if s3_ready else (None, ""))

    for pk in candidates:
        try:
            with transaction.atomic():
                session = MediaUploadSession.objects.select_for_update().get(pk=pk)
                if session.state not in (
                    UploadSessionStateChoices.INITIATED,
                    UploadSessionStateChoices.UPLOADING,
                    UploadSessionStateChoices.ABORTING,
                ) or session.last_activity_at >= cutoff:
                    summary["skipped"] += 1
                    continue
                upload_id = session.multipart_upload_id
                obj_key = session.object_key
                expected_size = int(session.expected_size)
                session_bucket = session.storage_namespace
                if not (upload_id and s3_ready and client is not None and session_bucket == bucket):
                    summary["skipped"] += 1
                    continue
                # 锁内先占有 ABORTING 状态，阻断并发分片上传与清理竞态
                session.state = UploadSessionStateChoices.ABORTING
                session.last_activity_at = timezone.now()
                session.save(update_fields=["state", "last_activity_at"])

            s3_key = _resolve_s3_key(default_storage, obj_key)
            try:
                client.abort_multipart_upload(Bucket=bucket, Key=s3_key, UploadId=upload_id)
            except Exception as exc:
                err_code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
                if err_code != "NoSuchUpload":
                    summary["errors"] += 1
                    continue
                if _s3_object_exists(client, bucket, s3_key):
                    MediaUploadSession.objects.filter(pk=pk, state=UploadSessionStateChoices.ABORTING).update(
                        state=UploadSessionStateChoices.FAILED_PENDING_CLEANUP,
                        last_activity_at=timezone.now(),
                    )
                    summary["skipped"] += 1
                    continue

            with transaction.atomic():
                locked = MediaUploadSession.objects.select_for_update().get(pk=pk)
                if locked.state == UploadSessionStateChoices.ABORTING:
                    locked.state = UploadSessionStateChoices.ABORTED
                    locked.last_activity_at = timezone.now()
                    locked.save(update_fields=["state", "last_activity_at"])
                    summary["aborted"] += 1
                    summary["freed_bytes"] += expected_size
                else:
                    summary["skipped"] += 1
        except Exception:
            logger.warning("Failed to cleanup upload session pk=%s", pk, exc_info=True)
            summary["errors"] += 1

    return summary
