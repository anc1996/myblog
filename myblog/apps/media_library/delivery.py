"""
私有媒体统一受控交付网关 (Media Gateway)。

路由入口：
- /media-gateway/<str:asset_type>/<uuid:asset_id>/
- /media-gateway/rendition/<int:rendition_id>/

落实 MEDIA-GATEWAY-02 契约：
1. 每次请求逐次执行权限鉴权，无权访问直接返回 403 Forbidden；
2. 支持 HTTP HEAD 与 Range 206 续传（音视频拖拽播放）；
3. 生产环境支持 X-Accel-Redirect 内部重定向给 Web 服务器向内网 RustFS 拉流，不占用 Python 同步进程；
4. 禁用公网长效直链。
"""

import logging
import mimetypes
import os
import re
from urllib.parse import quote
from uuid import UUID
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connections
from django.http import (
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseNotFound,
    FileResponse,
    StreamingHttpResponse,
)
from django.utils.http import http_date, parse_etags, parse_http_date_safe
from storages.backends.s3 import S3Storage
from storages.utils import clean_name
from media_library.access import get_media_asset_by_id, check_media_access, is_active_media_superuser
from media_library.models import CustomRendition, MediaSubtitleTrack, VisibilityChoices
from media_library.storage import has_private_media_prefix, private_rendition_image_id
from media_library.subtitles import get_subtitle_storage

logger = logging.getLogger(__name__)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
STREAM_CHUNK_SIZE = 256 * 1024  # 256 KiB 有界流式读取块，防止 4GB 视频 Range 206 撑爆内存
# 开放式音视频 Range（bytes=start-）单次响应窗口上限（4 MiB，符合 RFC 9110 §14.2），
# 防止浏览器暂停播放时服务端线程长期阻塞、滞留 RustFS 连接与数据库连接。
OPEN_ENDED_AV_RANGE_WINDOW = 4 * 1024 * 1024

# 显式权威 MIME 映射表，避免精简 Linux 镜像缺失 .vtt / .m4a 等扩展名导致浏览器静默拒收
_EXPLICIT_MIME_MAP = {
    ".vtt": "text/vtt; charset=utf-8",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
}

_SINGLE_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _guess_content_type(file_name: str, fallback: str = "application/octet-stream") -> str:
    ext = os.path.splitext(file_name or "")[1].lower()
    if ext in _EXPLICIT_MIME_MAP:
        return _EXPLICIT_MIME_MAP[ext]
    guessed, _ = mimetypes.guess_type(file_name)
    return guessed or fallback


def _release_db_connections_before_stream() -> None:
    """
    在权限核验与元数据查询全部完成后、进入网络流式传输前立即归还数据库连接。
    跳过处于事务块中的连接（保证 TestCase 事务隔离不受影响）。
    """
    for conn in connections.all(initialized_only=True):
        try:
            if not conn.in_atomic_block:
                conn.close()
        except Exception:
            pass


def _parse_single_byte_range(
    range_header: str, file_size: int, *, max_open_ended_window: int | None = None
) -> tuple[str, int | None, int | None]:
    """
    按 RFC 9110 §14 解析单段 HTTP Range 头。
    返回:
      ("ignore", None, None) -> 未知单位 / 畸形 / 多段请求：按 200 完整流式返回
      ("unsatisfiable", None, None) -> 合法范围但超出文件边界或空文件：返回 416
      ("ok", start, end) -> 合法单段闭区间 [start, end]：返回 206
    """
    raw = (range_header or "").strip()
    if not raw or "," in raw:
        return "ignore", None, None
    match = _SINGLE_RANGE_RE.match(raw)
    if not match:
        return "ignore", None, None

    start_str, end_str = match.group(1), match.group(2)
    if not start_str and not end_str:
        return "ignore", None, None
    if file_size <= 0:
        return "unsatisfiable", None, None

    if not start_str:
        # 后缀范围 bytes=-N
        suffix = int(end_str)
        if suffix <= 0:
            return "unsatisfiable", None, None
        start = max(0, file_size - suffix)
        return "ok", start, file_size - 1

    start = int(start_str)
    if start >= file_size:
        return "unsatisfiable", None, None

    if not end_str:
        end = file_size - 1
        if max_open_ended_window and max_open_ended_window > 0:
            end = min(end, start + max_open_ended_window - 1)
        return "ok", start, end

    end = int(end_str)
    if end < start:
        return "unsatisfiable", None, None
    # RFC 9110: end >= file_size 截断到 file_size - 1
    end = min(end, file_size - 1)
    return "ok", start, end


def _if_range_allows_partial(if_range: str | None, *, etag: str | None, last_modified_ts: float | None) -> bool:
    """按 RFC 9110 §13.1.5 校验 If-Range：仅匹配强 ETag 或强日期时允许返回 206，否则回退 200。"""
    raw = (if_range or "").strip()
    if not raw:
        return True
    if raw.startswith("W/"):
        return False
    if raw.startswith('"'):
        return bool(etag and not etag.startswith("W/") and raw == etag)
    parsed_ts = parse_http_date_safe(raw)
    if parsed_ts is None or last_modified_ts is None:
        return False
    # RFC 9110 §13.1.5: HTTP-date 必须精确匹配资源修改时间（秒级）
    return int(last_modified_ts) == int(parsed_ts)


def _is_s3_storage(storage) -> bool:
    return bool(hasattr(storage, "bucket_name") and hasattr(storage, "connection"))


def _resolve_s3_key(storage, file_name: str) -> str:
    if isinstance(storage, S3Storage):
        return storage._normalize_name(clean_name(file_name))
    return (file_name or "").lstrip("/")


def _iter_s3_body_chunks(body, expected_length: int | None = None):
    """逐块读取 boto3 StreamingBody，保证任何异常或提前断开都关闭底层连接。"""
    remaining = expected_length
    try:
        while True:
            to_read = STREAM_CHUNK_SIZE if remaining is None else min(STREAM_CHUNK_SIZE, remaining)
            if to_read <= 0:
                break
            chunk = body.read(to_read)
            if not chunk:
                break
            if remaining is not None:
                remaining -= len(chunk)
            yield chunk
    finally:
        try:
            body.close()
        except Exception:
            pass


def _iter_local_file_chunks(file_obj, start: int, length: int):
    """在生成器内独占持有并关闭本地文件句柄，按 256 KiB 切块输出。"""
    remaining = length
    try:
        if start > 0:
            file_obj.seek(start)
        while remaining > 0:
            chunk = file_obj.read(min(STREAM_CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        try:
            file_obj.close()
        except Exception:
            pass


class _ClosableStreamingHttpResponse(StreamingHttpResponse):
    """即使客户端尚未开始迭代响应流就断开，Django close() 时仍能确保释放底层句柄/连接。"""

    def __init__(self, streaming_content, *args, cleanup_callback=None, **kwargs):
        self._cleanup_callback = cleanup_callback
        super().__init__(streaming_content, *args, **kwargs)

    def close(self):
        try:
            super().close()
        finally:
            cb = self._cleanup_callback
            self._cleanup_callback = None
            if cb is not None:
                try:
                    cb()
                except Exception:
                    pass


def _maybe_record_document_download_conversion(request, asset_type: str, asset_id: UUID, response: HttpResponse) -> None:
    """
    仅当文档通过 /media-gateway/document/<uuid>/ 权限核验并实际返回 200/206（非 HEAD / 403 / 404 / 416）时，
    结合同页短时下载归因令牌与 MediaReferenceRecord 引用关系执行服务端去重记账（自动合并 Range 分段下载与重试）。
    """
    if asset_type != "document" or getattr(request, "method", "GET") == "HEAD":
        return
    if getattr(response, "status_code", 0) not in (200, 206):
        return
    dl_vt = (request.COOKIES.get("myblog_ana_dl_vt") or "").strip()
    if not dl_vt:
        return
    try:
        from analytics.collector import record_server_conversion
        from analytics.tokens import verify_visit_token
        from media_library.models import MediaReferenceRecord

        visit_claims = verify_visit_token(dl_vt)
        if not visit_claims or visit_claims.get("kind") != "detail":
            return
        page_id = visit_claims.get("page_id")
        rev_id = int(visit_claims.get("live_revision_id") or 0)
        if page_id is None or rev_id <= 0:
            return
        if not MediaReferenceRecord.objects.filter(
            asset_id=asset_id,
            asset_type="document",
            page_id=int(page_id),
            revision_id=rev_id,
        ).exists():
            return
        record_server_conversion(
            visit_claims,
            "doc_download",
            target_id=f"doc:{asset_id}",
        )
    except Exception:
        pass


def _sanitize_download_filename(raw_name: str, fallback: str = "document") -> str:
    """清洗下载文件名：仅保留 basename，剥除控制字符、回车换行与引号。"""
    candidate = str(raw_name or "").replace("\\", "/").split("/")[-1]
    candidate = _CONTROL_CHARS_RE.sub("", candidate).replace('"', "").strip()
    return candidate or fallback


def _build_document_content_disposition(asset, file_name: str) -> str:
    """
    构造符合 RFC 5987 的附件强制下载响应头：
    - 同时提供 ASCII 回退 filename 与 UTF-8 百分号编码 filename*；
    - 防止 .md / .txt 等文本在同源标签页直接内联渲染或保存为随机 UUID。
    """
    raw_name = getattr(asset, "filename", "") or file_name or getattr(asset, "title", "") or "document"
    clean_name = _sanitize_download_filename(raw_name, fallback="document")
    stem, ext = os.path.splitext(clean_name)
    ascii_stem = "".join(ch if 32 <= ord(ch) < 127 and ch not in '\\/:*?"<>|;' else "_" for ch in stem).strip("_") or "document"
    ascii_ext = "".join(ch if 32 <= ord(ch) < 127 and ch not in '\\/:*?"<>|;' else "" for ch in ext)
    ascii_name = f"{ascii_stem}{ascii_ext}"
    utf8_name = quote(clean_name, safe="")
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}'


def _apply_document_security_headers(response: HttpResponse, asset_type: str, asset, file_name: str) -> None:
    """统一补充防嗅探头与文档强制附件下载头。"""
    response["X-Content-Type-Options"] = "nosniff"
    if asset_type == "document":
        response["Content-Security-Policy"] = "default-src 'none'"
        response["Content-Disposition"] = _build_document_content_disposition(asset, file_name)
        response["Cache-Control"] = "private, no-store"
    elif getattr(asset, "visibility", None) == VisibilityChoices.RESTRICTED:
        response["Cache-Control"] = "private, no-store"


def _get_object_metadata(storage, file_obj_attr, file_name: str, *, cached_size: int = 0, need_validators: bool = False):
    """
    获取对象大小及可选强校验标识（ETag / Last-Modified）。
    当 Audio/Video 已持久化 file_size 且无 If-Range 校验需求时，避免每次 Range 都多发一次 S3 HeadObject。
    """
    if cached_size > 0 and not need_validators:
        return cached_size, None, None

    if storage is None:
        return int(getattr(file_obj_attr, "size", 0) or 0), None, None

    if _is_s3_storage(storage):
        client = storage.connection.meta.client
        key = _resolve_s3_key(storage, file_name)
        head = client.head_object(Bucket=storage.bucket_name, Key=key)
        size = int(head.get("ContentLength", 0))
        etag = head.get("ETag")
        last_mod = head.get("LastModified")
        last_mod_ts = last_mod.timestamp() if last_mod is not None else None
        return size, etag, last_mod_ts

    full_path = storage.path(file_name)
    st = os.stat(full_path)
    etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
    return int(st.st_size), etag, float(st.st_mtime)


def _build_416_response(file_size: int, asset_type: str, asset, file_name: str) -> HttpResponse:
    response = HttpResponse(status=416)
    response["Content-Range"] = f"bytes */{file_size}"
    response["Accept-Ranges"] = "bytes"
    _apply_document_security_headers(response, asset_type, asset, file_name)
    return _no_store(response)


def _no_store(response):
    response["Cache-Control"] = "private, no-store"
    return response


def _can_accel(storage, name):
    # Nginx's internal location addresses only the configured default bucket.
    if not (
        getattr(settings, "USE_X_ACCEL_REDIRECT", False)
        and not has_private_media_prefix(name)
        and getattr(settings, "S3_BUCKET", "")
        and isinstance(storage, S3Storage)
        and getattr(storage, "bucket_name", None) == settings.S3_BUCKET
    ):
        return False
    return _resolve_s3_key(storage, name).lstrip("/").partition("/")[0] != "p"


def _authorized(asset, request):
    try:
        return check_media_access(asset, request)
    except Exception:
        logger.exception("Media access check failed for %s", getattr(asset, "public_id", None))
        return False


def _private_image_headers(response, *, public, etag):
    response["Cache-Control"] = "private, no-cache, must-revalidate" if public else "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    if response.streaming:
        response["X-Accel-Buffering"] = "yes"
    if etag:
        response["ETag"] = etag
    return response


def _stream_s3_object(
    storage,
    file_name: str,
    *,
    content_type: str,
    start: int | None,
    end: int | None,
    total_size: int,
    expected_etag: str | None = None,
    asset_type: str,
    asset,
) -> StreamingHttpResponse:
    client = storage.connection.meta.client
    key = _resolve_s3_key(storage, file_name)
    params = {"Bucket": storage.bucket_name, "Key": key}
    is_partial = start is not None and end is not None
    if is_partial:
        params["Range"] = f"bytes={start}-{end}"
    if expected_etag and not expected_etag.startswith("W/"):
        params["IfMatch"] = expected_etag

    obj = client.get_object(**params)
    body = obj["Body"]
    content_length = int(obj.get("ContentLength", (end - start + 1) if is_partial else total_size))
    if is_partial:
        backend_cr = obj.get("ContentRange") or ""
        expected_prefix = f"bytes {start}-{end}/"
        if backend_cr and not backend_cr.startswith(expected_prefix):
            try:
                body.close()
            except Exception:
                pass
            raise ValueError(f"S3 ContentRange mismatch: got {backend_cr}, expected prefix {expected_prefix}")
    etag = obj.get("ETag")
    last_mod = obj.get("LastModified")

    response = _ClosableStreamingHttpResponse(
        _iter_s3_body_chunks(body, expected_length=content_length),
        status=206 if is_partial else 200,
        content_type=content_type,
        cleanup_callback=body.close,
    )
    response["Content-Length"] = str(content_length)
    response["Accept-Ranges"] = "bytes"
    if is_partial:
        response["Content-Range"] = obj.get("ContentRange") or f"bytes {start}-{end}/{total_size}"
    if etag:
        response["ETag"] = etag
    if last_mod is not None:
        response["Last-Modified"] = http_date(last_mod.timestamp())
    _apply_document_security_headers(response, asset_type, asset, file_name)
    return response


def _stream_local_object(
    storage,
    file_obj_attr,
    file_name: str,
    *,
    content_type: str,
    start: int | None,
    end: int | None,
    total_size: int,
    etag: str | None,
    last_mod_ts: float | None,
    asset_type: str,
    asset,
) -> StreamingHttpResponse:
    is_partial = start is not None and end is not None
    offset = start if is_partial else 0
    length = (end - start + 1) if is_partial else total_size
    file_obj = storage.open(file_name, "rb") if storage is not None else file_obj_attr.open("rb")
    response = _ClosableStreamingHttpResponse(
        _iter_local_file_chunks(file_obj, offset, length),
        status=206 if is_partial else 200,
        content_type=content_type,
        cleanup_callback=file_obj.close,
    )
    response["Content-Length"] = str(length)
    response["Accept-Ranges"] = "bytes"
    if is_partial:
        response["Content-Range"] = f"bytes {start}-{end}/{total_size}"
    if etag:
        response["ETag"] = etag
    if last_mod_ts is not None:
        response["Last-Modified"] = http_date(last_mod_ts)
    _apply_document_security_headers(response, asset_type, asset, file_name)
    return response


def serve_media_asset(request, asset_type: str, asset_id: UUID):
    """统一媒体资产交付入口"""
    try:
        asset = get_media_asset_by_id(asset_type, asset_id)
    except Exception:
        return _no_store(HttpResponseNotFound("404 Not Found: Media asset does not exist"))

    # 权限核验
    if not _authorized(asset, request):
        return _no_store(HttpResponseForbidden("403 Forbidden: Restricted media asset access denied"))

    if not asset.file:
        return _no_store(HttpResponseNotFound("404 Not Found: File attachment missing"))

    return _serve_file(request, asset_type, asset, asset.file, asset_id=asset_id)


def _serve_file(request, asset_type, asset, file, *, asset_id=None):
    file_name = file.name
    content_type = _guess_content_type(file_name)
    is_head = getattr(request, "method", "GET") == "HEAD"
    private = has_private_media_prefix(file_name)
    public_revalidation = private and not is_active_media_superuser(request)
    storage = file.storage

    # 生产环境：X-Accel-Redirect 内部流式代理 (MEDIA-GATEWAY-02)
    if _can_accel(storage, file_name):
        response = HttpResponse(content_type=content_type)
        encoded_key = quote(_resolve_s3_key(storage, file_name).lstrip("/"), safe="/")
        response["X-Accel-Redirect"] = f"/internal-rustfs/{encoded_key}"
        response["Accept-Ranges"] = "bytes"
        _apply_document_security_headers(response, asset_type, asset, file_name)
        if asset_type != "document" and getattr(asset, "visibility", None) == VisibilityChoices.PUBLIC:
            response.setdefault("Cache-Control", "public, max-age=3600")
        _maybe_record_document_download_conversion(request, asset_type, asset_id, response)
        return response

    range_header = request.META.get("HTTP_RANGE")
    if_range = request.META.get("HTTP_IF_RANGE")
    cached_size = int(getattr(asset, "file_size", 0) or 0) if file is getattr(asset, "file", None) else 0

    try:
        if private:
            route = getattr(storage, "storage_for_name", None)
            if route is None or (storage := route(file_name)) is file.storage:
                raise ImproperlyConfigured("Private media storage is not routed.")
        need_validators = bool(private or if_range or is_head or not _is_s3_storage(storage))
        file_size, etag, last_mod_ts = _get_object_metadata(
            storage,
            file,
            file_name,
            cached_size=cached_size,
            need_validators=need_validators,
        )
    except Exception:
        logger.warning("Failed to stat media asset %s/%s (%s)", asset_type, asset_id, file_name, exc_info=True)
        return _no_store(HttpResponseNotFound("404 Not Found: Unable to read file from storage"))

    if public_revalidation and request.method in ("GET", "HEAD"):
        candidates = parse_etags(request.META.get("HTTP_IF_NONE_MATCH", ""))
        if candidates == ["*"] or (etag and etag.removeprefix("W/") in [t.removeprefix("W/") for t in candidates]):
            return _private_image_headers(HttpResponse(status=304), public=True, etag=etag)

    # RFC 9110: HEAD 忽略 Range，返回 200 与完整元数据头
    if is_head:
        response = HttpResponse(status=200, content_type=content_type)
        response["Content-Length"] = str(file_size)
        response["Accept-Ranges"] = "bytes"
        if etag:
            response["ETag"] = etag
        if last_mod_ts is not None:
            response["Last-Modified"] = http_date(last_mod_ts)
        _apply_document_security_headers(response, asset_type, asset, file_name)
        if private:
            _private_image_headers(response, public=public_revalidation, etag=etag)
        return response

    start: int | None = None
    end: int | None = None
    if range_header and _if_range_allows_partial(if_range, etag=etag, last_modified_ts=last_mod_ts):
        open_window = OPEN_ENDED_AV_RANGE_WINDOW if asset_type in ("audio", "video") else None
        status_kind, parsed_start, parsed_end = _parse_single_byte_range(
            range_header, file_size, max_open_ended_window=open_window
        )
        if status_kind == "unsatisfiable":
            return _build_416_response(file_size, asset_type, asset, file_name)
        if status_kind == "ok":
            start, end = parsed_start, parsed_end

    try:
        if storage is not None and _is_s3_storage(storage):
            response = _stream_s3_object(
                storage,
                file_name,
                content_type=content_type,
                start=start,
                end=end,
                total_size=file_size,
                expected_etag=etag,
                asset_type=asset_type,
                asset=asset,
            )
        else:
            response = _stream_local_object(
                storage,
                file,
                file_name,
                content_type=content_type,
                start=start,
                end=end,
                total_size=file_size,
                etag=etag,
                last_mod_ts=last_mod_ts,
                asset_type=asset_type,
                asset=asset,
            )
        _maybe_record_document_download_conversion(request, asset_type, asset_id, response)
        if private:
            _private_image_headers(response, public=public_revalidation, etag=response.get("ETag") or etag)
        if asset_type in ("audio", "video") or int(response["Content-Length"]) > 2 * 1024 * 1024:
            _release_db_connections_before_stream()
        return response
    except Exception:
        logger.warning("Failed to stream media asset %s/%s (%s)", asset_type, asset_id, file_name, exc_info=True)
        return _no_store(HttpResponse(status=502, content="502 Bad Gateway: Media storage read failed"))


def serve_subtitle_asset(request, public_id: UUID):
    """
    音视频字幕 / 歌词 / 会议记录统一受控交付入口 (/media-gateway/subtitle/<uuid>/)。
    严格继承父 Video/Audio 权限，直接输出 UTF-8 WebVTT（不走 X-Accel-Redirect）。
    """
    try:
        track = MediaSubtitleTrack.objects.select_related("video", "audio").get(public_id=public_id)
    except MediaSubtitleTrack.DoesNotExist:
        return _no_store(HttpResponseNotFound("404 Not Found: Subtitle track does not exist"))

    parent = track.parent_asset
    if not parent or not _authorized(parent, request):
        return _no_store(HttpResponseForbidden("403 Forbidden: Restricted subtitle access denied"))

    if not track.storage_key:
        return _no_store(HttpResponseNotFound("404 Not Found: Subtitle file missing"))

    is_head = getattr(request, "method", "GET") == "HEAD"
    try:
        if is_head:
            response = HttpResponse(status=200, content_type="text/vtt; charset=utf-8")
            # HEAD 绝不打开对象存储文件，直接使用数据库登记的字节数。
            response["Content-Length"] = str(int(track.byte_size or 0))
        else:
            # FileResponse 接管并在响应关闭时释放句柄；不能在这里 read() 全量载入内存。
            file_obj = get_subtitle_storage().open(track.storage_key, "rb")
            try:
                response = FileResponse(file_obj, status=200, content_type="text/vtt; charset=utf-8")
                if track.byte_size:
                    response["Content-Length"] = str(int(track.byte_size))
            except Exception:
                file_obj.close()
                raise
    except Exception:
        logger.warning("Failed to read subtitle track %s (%s)", public_id, track.storage_key, exc_info=True)
        return _no_store(HttpResponseNotFound("404 Not Found: Unable to read subtitle from storage"))

    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


def serve_rendition_asset(request, rendition_id: int):
    """派生图片（缩略图）交付入口：由原图权限控制"""
    try:
        rendition = CustomRendition.objects.select_related("image", "image__collection").get(id=rendition_id)
    except CustomRendition.DoesNotExist:
        return _no_store(HttpResponseNotFound("404 Not Found: Rendition does not exist"))

    # 校验原图访问权限
    if not _authorized(rendition.image, request):
        return _no_store(HttpResponseForbidden("403 Forbidden: Restricted rendition access denied"))

    if not rendition.file:
        return _no_store(HttpResponseNotFound("404 Not Found: Rendition file missing"))

    file_name = getattr(rendition.file, "name", "")
    if has_private_media_prefix(file_name) or has_private_media_prefix(rendition.image.file.name):
        if not (
            has_private_media_prefix(rendition.image.file.name)
            and private_rendition_image_id(file_name) == rendition.image.public_id.hex
        ):
            return _no_store(HttpResponseForbidden("403 Forbidden: Private rendition parent mismatch"))
        return _serve_file(request, "image", rendition.image, rendition.file)
    content_type, _ = mimetypes.guess_type(file_name)
    content_type = content_type or "image/jpeg"
    cache_control = (
        "public, max-age=300, must-revalidate"
        if getattr(rendition.image, "visibility", None) == VisibilityChoices.PUBLIC
        else "private, max-age=300"
    )

    if _can_accel(rendition.file.storage, file_name):
        response = HttpResponse(content_type=content_type)
        encoded_key = quote(_resolve_s3_key(rendition.file.storage, file_name).lstrip("/"), safe="/")
        response["X-Accel-Redirect"] = f"/internal-rustfs/{encoded_key}"
        response["Cache-Control"] = cache_control
        return response

    try:
        file_obj = rendition.file.open("rb")
        response = FileResponse(file_obj, content_type=content_type)
        response["Cache-Control"] = cache_control
        if int(response.get("Content-Length", 0)) > 2 * 1024 * 1024:
            _release_db_connections_before_stream()
        return response
    except Exception:
        return _no_store(HttpResponseNotFound("404 Not Found: Unable to read rendition file"))
