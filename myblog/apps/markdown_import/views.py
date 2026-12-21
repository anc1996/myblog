"""
通用多页面 Markdown 导入 REST API 视图层。

安全规范：
- 携带 Authorization: Bearer <mdimp_...> 时走专用短期令牌鉴权（仅认令牌，不回退 Session）；
- 未携带 Authorization 头时走 Wagtail Session 鉴权并强制执行 Django CSRF 校验；
- 所有错误返回统一结构 {code, message, fields, retryable}，不泄漏内部堆栈或凭据。
"""

import base64
from dataclasses import asdict
from functools import wraps
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import uuid
from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from taggit.models import Tag
from wagtail.models import Site

from content_ai.engine.httpx_provider import HttpxProvider
from content_ai.engine.openai_provider import OpenAISDKProvider
from content_ai.engine.service import generate_metadata_with_fallback
from .auth import (
    authenticate_import_request,
    exchange_pair_code,
    resolve_request_site,
)
from .models import ImportJob
from .permissions import list_allowed_parents, resolve_model_from_label, validate_import_target_parent
from .registry import get_import_adapter, list_import_adapters
from .services import (
    MAX_ASSETS_PER_JOB,
    MAX_MARKDOWN_BYTES,
    MAX_TOTAL_ASSETS_BYTES,
    ImportServiceError,
    build_preflight_payload,
    commit_import_job,
    create_or_get_import_job,
    ensure_import_job_accepts_media,
    get_import_asset_for_upload,
    upload_import_asset,
)


logger = logging.getLogger(__name__)


def _error_response(code: str, message: str, *, status: int = 400, fields: dict[str, Any] | None = None, retryable: bool = False) -> JsonResponse:
    return JsonResponse(
        {
            "code": code,
            "message": message,
            "fields": fields or {},
            "retryable": retryable,
        },
        status=status,
    )


def _check_session_csrf(request):
    has_auth_header = bool((request.META.get("HTTP_AUTHORIZATION") or "").strip())
    if not has_auth_header and request.method not in ("GET", "HEAD", "OPTIONS", "TRACE"):
        csrf_check = CsrfViewMiddleware(lambda r: None).process_view(request, None, (), {})
        if csrf_check is not None:
            raise PermissionDenied("CSRF 校验未通过。")


def _enforce_auth_and_csrf(request, *, require_csrf_for_session: bool = True):
    if require_csrf_for_session:
        _check_session_csrf(request)
    return authenticate_import_request(request)


def _import_json_error_boundary(view):
    @wraps(view)
    @sensitive_post_parameters()
    @sensitive_variables()
    def wrapped(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except Exception as exc:
            return _unexpected_import_error(view.__name__, exc)

    return wrapped


def _unexpected_import_error(operation, exc):
    # DEBUG ignores normal traceback redaction. Do not report raw JSON, DB
    # error text (which can contain it), or locals.
    logger.error("Markdown import operation %s failed (%s).", operation, type(exc).__name__)
    return _error_response("import_failed", "导入暂未完成，请联系管理员确认作业状态。", status=500)


@sensitive_variables()
def _parse_json_body(request) -> dict[str, Any]:
    try:
        raw = (request.body or b"{}").decode("utf-8")
        data = json.loads(raw)
    except Exception:
        raise ImportServiceError("invalid_json", "请求体必须是合法 UTF-8 JSON。", status=422)
    if not isinstance(data, dict):
        raise ImportServiceError("invalid_json", "请求 JSON 根节点必须是对象。", status=422)
    return data


@never_cache
@require_GET
def catalog_view(request):
    """返回已注册页面类型、字段 Schema、可选目标父栏目与上传限制。"""
    try:
        actor, site, _ = _enforce_auth_and_csrf(request, require_csrf_for_session=False)
    except PermissionDenied as exc:
        return _error_response("permission_denied", str(exc), status=403)

    requested_type = (request.GET.get("type_key") or "").strip()
    search_q = (request.GET.get("q") or "").strip()
    mode = (request.GET.get("mode") or "full").strip().lower()
    raw_include_child_types = (request.GET.get("include_child_types") or "1").strip().lower()
    include_child_types = raw_include_child_types not in {"0", "false", "no"}
    raw_containers_only = (request.GET.get("containers_only") or "1").strip().lower()
    containers_only = raw_containers_only not in {"0", "false", "no"}
    try:
        limit = max(1, min(200, int(request.GET.get("limit", "100"))))
        offset = max(0, int(request.GET.get("offset", "0")))
    except ValueError:
        return _error_response("invalid_pagination", "分页参数必须为整数。", status=422)

    types_out = []
    selected_parents = []
    has_more_parents = False
    total_parents = 0
    all_adapters = list_import_adapters()

    if mode == "parents":
        selected_adapter = get_import_adapter(requested_type) if requested_type else None
        if selected_adapter is not None:
            target_model = resolve_model_from_label(selected_adapter.model_label)
            selected_parents, has_more_parents, total_parents = list_allowed_parents(
                actor,
                target_model,
                site,
                limit=limit,
                offset=offset,
                query=search_q,
                containers_only=containers_only,
                all_adapters=all_adapters,
                include_child_types=include_child_types,
            )
        return JsonResponse(
            {
                "api_version": 1,
                "mode": "parents",
                "parents": selected_parents,
                "parents_has_more": has_more_parents,
                "parents_total": total_parents,
            }
        )

    for adapter in all_adapters:
        schema = adapter.describe(actor=actor)
        types_out.append(
            {
                "type_key": schema.type_key,
                "label": schema.label,
                "model_label": schema.model_label,
                "schema_version": schema.schema_version,
                "allowed_parent_models": list(schema.allowed_parent_models),
                "fields": [asdict(f) for f in schema.fields],
                "template_markdown": schema.template_markdown,
            }
        )
        if requested_type == adapter.type_key:
            target_model = resolve_model_from_label(adapter.model_label)
            selected_parents, has_more_parents, total_parents = list_allowed_parents(
                actor,
                target_model,
                site,
                limit=limit,
                offset=offset,
                query=search_q,
                containers_only=containers_only,
                all_adapters=all_adapters,
                include_child_types=include_child_types,
            )

    ai_enabled = _is_markdown_import_ai_enabled(site)
    can_use_ai = (
        bool(getattr(actor, "is_superuser", False) or actor.has_perm("content_ai.use_ai_assistant"))
        if apps.is_installed("content_ai")
        else True
    )

    return JsonResponse(
        {
            "api_version": 1,
            "actor": {
                "username": str(getattr(actor, "username", "") or ""),
                "is_superuser": bool(getattr(actor, "is_superuser", False)),
                "can_use_ai": can_use_ai,
            },
            "types": types_out,
            "parents": selected_parents,
            "parents_has_more": has_more_parents,
            "parents_total": total_parents,
            "ai_enabled": ai_enabled,
            "limits": {
                "max_markdown_bytes": MAX_MARKDOWN_BYTES,
                "max_assets_per_job": MAX_ASSETS_PER_JOB,
                "max_total_assets_bytes": MAX_TOTAL_ASSETS_BYTES,
                "max_document_bytes": int(getattr(settings, "WAGTAILDOCS_MAX_UPLOAD_SIZE", 50 * 1024 * 1024)),
                "max_image_bytes": int(getattr(settings, "WAGTAILIMAGES_MAX_UPLOAD_SIZE", 10 * 1024 * 1024)),
            },
        }
    )


@csrf_exempt
@never_cache
@require_POST
def pair_exchange_view(request):
    """一次性短期配对码兑换专用导入 Bearer Token（仅此一次返回明文）。"""
    try:
        site = resolve_request_site(request)
        data = _parse_json_body(request)
        raw_code = str(data.get("pair_code") or "")
        client_name = str(data.get("client_name") or "桌面导入向导")
        token_obj, plaintext = exchange_pair_code(raw_code=raw_code, site=site, client_name=client_name)
        return JsonResponse(
            {
                "token": plaintext,
                "prefix": token_obj.prefix,
                "expires_at": token_obj.expires_at.isoformat(),
                "site_id": site.pk,
            }
        )
    except PermissionDenied as exc:
        return _error_response("pair_exchange_denied", str(exc), status=403)
    except ImportServiceError as exc:
        return _error_response(exc.code, exc.message, status=exc.status, fields=exc.fields)


def build_userscript_http_response(request) -> HttpResponse:
    """
    读取并返回纯开源客户端脚本 tools/userscript/myblog_markdown_importer.user.js：
    - 脚本本身不含任何凭据或站点私密数据，实际导入仍严格受 Bearer 令牌或配对码鉴权；
    - 默认不附带 attachment，兼容 AdGuard「通过 URL 添加/自动更新扩展」以及 Tampermonkey/脚本猫一键安装；
    - 携带 ?download=1 时以附件形式下载。
    """
    script_path = Path(settings.BASE_DIR) / "tools" / "userscript" / "myblog_markdown_importer.user.js"
    if not script_path.is_file():
        raise Http404("油猴脚本成品文件不存在，请先运行 scripts/build_userscript.py 生成。")
    content = script_path.read_text(encoding="utf-8")
    resp = HttpResponse(content, content_type="text/javascript; charset=utf-8")
    resp["Cache-Control"] = "no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    if (request.GET.get("download") or "").strip() == "1":
        resp["Content-Disposition"] = 'attachment; filename="myblog_markdown_importer.user.js"'
    return resp


@never_cache
@require_GET
def userscript_public_view(request):
    """公开只读脚本安装/更新直链，专为 AdGuard 后台无 Cookie 拉取 URL 与一键更新设计。"""
    return build_userscript_http_response(request)


@csrf_exempt
@never_cache
@require_POST
@_import_json_error_boundary
@sensitive_variables()
def preflight_view(request):
    try:
        actor, site, _ = _enforce_auth_and_csrf(request)
        data = _parse_json_body(request)
        result = build_preflight_payload(actor=actor, site=site, data=data)
        return JsonResponse(result)
    except PermissionDenied as exc:
        return _error_response("permission_denied", str(exc), status=403)
    except ImportServiceError as exc:
        return _error_response(exc.code, exc.message, status=exc.status, fields=exc.fields)


@csrf_exempt
@never_cache
@require_POST
@_import_json_error_boundary
@sensitive_variables()
def jobs_create_view(request):
    try:
        actor, site, _ = _enforce_auth_and_csrf(request)
        data = _parse_json_body(request)
        idem_key = request.META.get("HTTP_IDEMPOTENCY_KEY") or str(data.get("idempotency_key") or "")
        job, created = create_or_get_import_job(actor=actor, site=site, data=data, idempotency_key=idem_key)
        assets = [
            {
                "asset_key": a.asset_key,
                "media_type": a.media_type,
                "uploaded": bool(a.target_public_id),
                "public_id": str(a.target_public_id) if a.target_public_id else None,
            }
            for a in job.assets.all().order_by("id")
        ]
        return JsonResponse(
            {
                "job_id": str(job.job_id),
                "status": job.status,
                "created": created,
                "assets": assets,
                "page_id": job.result_page_id,
            },
            status=201 if created else 200,
        )
    except PermissionDenied as exc:
        return _error_response("permission_denied", str(exc), status=403)
    except ImportServiceError as exc:
        return _error_response(exc.code, exc.message, status=exc.status, fields=exc.fields)


@csrf_exempt
@never_cache
@require_GET
def job_detail_view(request, job_id: uuid.UUID):
    try:
        actor, site, _ = _enforce_auth_and_csrf(request, require_csrf_for_session=False)
        job = ImportJob.objects.filter(job_id=job_id, actor=actor, site=site).first()
        if not job:
            return _error_response("job_not_found", "导入作业不存在。", status=404)
        assets = [
            {
                "asset_key": a.asset_key,
                "media_type": a.media_type,
                "uploaded": bool(a.target_public_id),
                "public_id": str(a.target_public_id) if a.target_public_id else None,
            }
            for a in job.assets.all().order_by("id")
        ]
        return JsonResponse(
            {
                "job_id": str(job.job_id),
                "status": job.status,
                "page_id": job.result_page_id,
                "revision_id": job.result_revision_id,
                "assets": assets,
            }
        )
    except PermissionDenied as exc:
        return _error_response("permission_denied", str(exc), status=403)


@csrf_exempt
@never_cache
@require_http_methods(["PUT", "POST"])
@_import_json_error_boundary
@sensitive_variables()
def job_asset_upload_view(request, job_id: uuid.UUID):
    try:
        # Session CSRF checks can themselves parse multipart and spool a file.
        # Check ownership, trial eligibility and private storage before any upload body
        # (including the first Base64 chunk) can be staged.
        actor, site, _ = _enforce_auth_and_csrf(request, require_csrf_for_session=False)
        job = ImportJob.objects.filter(job_id=job_id, actor=actor).first()
        trial_manifest = ensure_import_job_accepts_media(actor=actor, site=site, job=job)
        _check_session_csrf(request)

        content_type = (request.content_type or "").lower()
        if "application/json" in content_type:
            # 兼容 AdGuard 等既无法可靠序列化 FormData、单次 GM_xmlhttpRequest 又有约 64 KiB 负载上限的扩展环境：
            # 支持单次或分片（每片 <= 24 KiB 原始字节）JSON Base64 上传，
            # 解码后仍完整进入 upload_import_asset 执行精确大小、SHA-256 与图片/文档表单安全校验。
            data = _parse_json_body(request)
            asset_key = str(data.get("asset_key") or request.GET.get("asset_key") or "").strip()
            if not asset_key:
                return _error_response("missing_asset_key", "必须指定 asset_key。", status=422)
            raw_b64 = str(data.get("content_base64") or "").strip()
            if not raw_b64:
                return _error_response("missing_file", "未收到上传文件（缺少 content_base64）。", status=422)
            try:
                raw_bytes = base64.b64decode(raw_b64, validate=True)
            except Exception:
                return _error_response("invalid_base64", "上传文件的 Base64 编码无效。", status=422)
            filename = str(data.get("filename") or asset_key.split("/")[-1] or "asset.bin").strip()[:255]
            file_ct = str(data.get("content_type") or "application/octet-stream").strip()[:120]

            try:
                total_chunks = int(data.get("total_chunks") or 1)
                chunk_index = int(data.get("chunk_index") or 0)
                chunk_offset = int(data.get("chunk_offset") or 0)
            except (TypeError, ValueError):
                return _error_response("invalid_chunk_params", "分片参数必须为整数。", status=422)

            if total_chunks > 1:
                if chunk_index < 0 or chunk_index >= total_chunks or total_chunks > 600:
                    return _error_response("invalid_chunk_index", "分片索引超出合法范围。", status=422)
                if len(raw_bytes) > 64 * 1024:
                    return _error_response("chunk_too_large", "单个 Base64 分片大小超过 64 KiB 上限。", status=413)
                # Trial parts also write to disk. Use the same job-first lock order as final upload.
                with transaction.atomic():
                    locked_job = ImportJob.objects.select_for_update().filter(job_id=job_id).first()
                    locked_manifest = ensure_import_job_accepts_media(
                        actor=actor, site=site, job=locked_job, before_write=True,
                    )
                    if locked_manifest != trial_manifest:
                        raise ImportServiceError("plan_input_changed", "冻结的导入内容已变化，请重新预检。", status=409)
                    asset_meta = get_import_asset_for_upload(locked_job, asset_key, locked_manifest, filename=filename)
                    if chunk_index == 0 and len(raw_bytes) > asset_meta.expected_size:
                        return _error_response("asset_size_mismatch", f"文件大小超出预检声明: {asset_key}", status=422)

                    chunk_dir = Path(tempfile.gettempdir()) / "myblog_md_import_chunks"
                    chunk_dir.mkdir(parents=True, exist_ok=True)
                    key_hash = hashlib.sha256(asset_key.encode("utf-8")).hexdigest()[:24]
                    part_path = chunk_dir / f"{job.job_id.hex}_{key_hash}.part"

                    if chunk_index == 0:
                        part_path.write_bytes(raw_bytes)
                        current_size = len(raw_bytes)
                    else:
                        if not part_path.is_file():
                            return _error_response("chunk_missing_prefix", "缺少前置分片，请重新上传该资源。", status=409)
                        existing_size = part_path.stat().st_size
                        if chunk_offset != existing_size:
                            part_path.unlink(missing_ok=True)
                            return _error_response("chunk_offset_mismatch", "分片偏移不一致，请重试上传。", status=409)
                        if existing_size + len(raw_bytes) > asset_meta.expected_size:
                            part_path.unlink(missing_ok=True)
                            return _error_response("asset_size_mismatch", f"累计分片大小超出预检声明: {asset_key}", status=422)
                        with part_path.open("ab") as fh:
                            fh.write(raw_bytes)
                        current_size = existing_size + len(raw_bytes)

                    if chunk_index + 1 < total_chunks:
                        return JsonResponse(
                            {
                                "asset_key": asset_key,
                                "chunk_received": chunk_index,
                                "total_chunks": total_chunks,
                                "bytes_received": current_size,
                            }
                        )
                    try:
                        raw_bytes = part_path.read_bytes()
                    finally:
                        part_path.unlink(missing_ok=True)

            uploaded_file = SimpleUploadedFile(filename, raw_bytes, content_type=file_ct)
        else:
            asset_key = (request.POST.get("asset_key") or request.GET.get("asset_key") or "").strip()
            if not asset_key:
                return _error_response("missing_asset_key", "必须指定 asset_key。", status=422)
            uploaded_file = request.FILES.get("file")
        asset_row = upload_import_asset(
            actor=actor,
            site=site,
            job_id=job_id,
            asset_key=asset_key,
            uploaded_file=uploaded_file,
        )
        return JsonResponse(
            {
                "asset_key": asset_row.asset_key,
                "media_type": asset_row.media_type,
                "public_id": str(asset_row.target_public_id),
                "actual_size": asset_row.actual_size,
                "actual_sha256": asset_row.actual_sha256,
            }
        )
    except PermissionDenied as exc:
        return _error_response("permission_denied", str(exc), status=403)
    except ImportServiceError as exc:
        return _error_response(exc.code, exc.message, status=exc.status, fields=exc.fields)


@csrf_exempt
@never_cache
@require_POST
@sensitive_post_parameters()
@sensitive_variables()
def job_commit_view(request, job_id: uuid.UUID):
    actor = site = None
    try:
        actor, site, _ = _enforce_auth_and_csrf(request)
        res = commit_import_job(actor=actor, site=site, job_id=job_id)
        return JsonResponse(res)
    except PermissionDenied as exc:
        return _error_response("permission_denied", str(exc), status=403)
    except ImportServiceError as exc:
        return _error_response(exc.code, exc.message, status=exc.status, fields=exc.fields)
    except Exception as exc:
        if actor is not None and site is not None:
            # Only probe on failure. The frozen job marks HTML-embed imports
            # without loading their source or trusting the commit request body.
            try:
                has_html_sources = ImportJob.objects.filter(
                    job_id=job_id, actor_id=actor.pk, site_id=site.pk, payload_json__has_key="html_sources",
                ).exists()
            except Exception:
                # If the lookup also fails, we cannot rule out sensitive HTML.
                pass
            else:
                if not has_html_sources:
                    raise
        return _unexpected_import_error(job_commit_view.__name__, exc)


@never_cache
@require_GET
def ai_templates_view(request):
    try:
        _, site, _ = _enforce_auth_and_csrf(request, require_csrf_for_session=False)
    except PermissionDenied as exc:
        return _error_response("permission_denied", str(exc), status=403)

    runtime_info = _resolve_import_ai_runtime(site)
    templates_out = _list_import_ai_templates()
    return JsonResponse(
        {
            "provider_enabled": runtime_info["enabled"],
            "templates": templates_out,
            "limits": {
                "max_digest_chars": runtime_info["max_input_chars"],
                "max_markdown_bytes": MAX_MARKDOWN_BYTES,
            },
        }
    )


def _resolve_env_only_ai_runtime() -> dict[str, Any]:
    """在 content_ai 尚未启用或无数据库渠道时的环境变量兼容回退读取。"""
    def _pick(*names: str, default: str = "") -> str:
        for n in names:
            val = getattr(settings, n, None)
            if val is not None and str(val).strip():
                return str(val).strip()
            ev = os.environ.get(n, "")
            if ev.strip():
                return ev.strip()
        return default

    api_key = _pick("CONTENT_AI_API_KEY", "MARKDOWN_IMPORT_AI_API_KEY", "AI_METADATA_API_KEY")
    base_url = _pick("CONTENT_AI_BASE_URL", "MARKDOWN_IMPORT_AI_BASE_URL", "AI_METADATA_BASE_URL")
    model = _pick("CONTENT_AI_MODEL", "MARKDOWN_IMPORT_AI_MODEL", "AI_METADATA_MODEL")
    if not (api_key and base_url and model):
        return {
            "enabled": False,
            "source": "unconfigured",
            "client": None,
            "max_input_chars": 16_000,
            "timeout_seconds": 15,
            "channel_name": "",
            "model": "",
            "reason": "",
        }
    driver = _pick("CONTENT_AI_DRIVER", "MARKDOWN_IMPORT_AI_DRIVER", "AI_METADATA_DRIVER", default="openai_sdk").lower()
    mode = _pick("CONTENT_AI_PROTOCOL_MODE", "MARKDOWN_IMPORT_AI_MODE", "AI_METADATA_MODE", default="responses").lower()
    allow_store_false = bool(getattr(settings, "AI_METADATA_ALLOW_STORE_FALSE", True))
    client = (
        HttpxProvider(
            api_key=api_key,
            base_url=base_url,
            model=model,
            mode=mode,
            allow_store_false=allow_store_false,
        )
        if driver == "httpx"
        else OpenAISDKProvider(
            api_key=api_key,
            base_url=base_url,
            model=model,
            mode=mode,
            allow_store_false=allow_store_false,
        )
    )
    return {
        "enabled": True,
        "source": "env_fallback",
        "client": client,
        "max_input_chars": 16_000,
        "timeout_seconds": 15,
        "channel_name": "环境变量兼容通道",
        "model": model,
        "reason": "",
    }


def _resolve_import_ai_runtime(site, *, template=None, build_client: bool = False) -> dict[str, Any]:
    """
    优先共享 content_ai 数据库渠道与站点总开关配置，平滑兼容旧环境变量。
    安全边界：当 content_ai 已安装且站点总开关关闭（disabled）或读取配置异常（config_error / DatabaseError）时，
    严格 Fail-Closed 禁止外发，绝不回退读取环境变量。
    """
    if apps.is_installed("content_ai"):
        try:
            from content_ai.services import build_llm_client_from_config, resolve_runtime_ai_config

            cfg = resolve_runtime_ai_config(
                site,
                ability_key="metadata",
                template=template,
                allow_env_when_no_site_settings=True,
            )
            if cfg.source in {"disabled", "config_error"}:
                return {
                    "enabled": False,
                    "source": cfg.source,
                    "client": None,
                    "max_input_chars": int(cfg.max_input_chars or 16_000),
                    "timeout_seconds": int(cfg.timeout_seconds or 15),
                    "channel_name": "",
                    "model": "",
                    "reason": cfg.reason,
                }
            return {
                "enabled": cfg.enabled,
                "source": cfg.source,
                "client": build_llm_client_from_config(cfg) if (build_client and cfg.enabled) else None,
                "max_input_chars": int(cfg.max_input_chars or 16_000),
                "timeout_seconds": int(cfg.timeout_seconds or 15),
                "channel_name": cfg.channel_name,
                "model": cfg.model,
                "reason": cfg.reason,
            }
        except DatabaseError:
            return {
                "enabled": False,
                "source": "config_error",
                "client": None,
                "max_input_chars": 16_000,
                "timeout_seconds": 15,
                "channel_name": "",
                "model": "",
                "reason": "读取站点 AI 配置失败，已禁止外部请求并切换本地兜底。",
            }
    env_info = _resolve_env_only_ai_runtime()
    if not build_client:
        env_info["client"] = None
    return env_info


def _is_markdown_import_ai_enabled(site) -> bool:
    return bool(_resolve_import_ai_runtime(site, build_client=False)["enabled"])


def _list_import_ai_templates() -> list[dict[str, Any]]:
    if apps.is_installed("content_ai"):
        try:
            from content_ai.models import AIPromptTemplate

            rows = list(
                AIPromptTemplate.objects.filter(ability_key="metadata", is_active=True)
                .order_by("name")
                .values("template_key", "version", "name", "description")
            )
            if rows:
                return [
                    {
                        "id": row["template_key"],
                        "version": int(row["version"]),
                        "label": row["name"],
                        "description": row["description"],
                        "supported_fields": ["title", "summary", "tags"],
                    }
                    for row in rows
                ]
        except DatabaseError:
            pass
    return [
        {
            "id": "tech_guide",
            "version": 1,
            "label": "技术文章核心讲解与导读（推荐）",
            "supported_fields": ["title", "summary", "tags"],
        },
        {
            "id": "beginner_friendly",
            "version": 1,
            "label": "通俗易懂新手导读风",
            "supported_fields": ["title", "summary", "tags"],
        },
    ]


def _build_configured_llm_client(site=None, *, template=None):
    """兼容辅助函数：按全站共享 AI 配置构建底层大模型驱动。"""
    return _resolve_import_ai_runtime(site, template=template, build_client=True)["client"]


@csrf_exempt
@never_cache
@require_POST
def ai_suggest_view(request):
    """
    为无头/无简介/缺标签的超长文提供 AI（或自动降级本地）元数据建议。
    安全约束：
    - 强制校验有效的目标父栏目 parent_id 及创建权限，防止绕过父栏目校验直接消耗付费 AI 额度；
    - 复用 content_ai 数据库加密渠道配置、栏目提示词模板与轻量化限流；
    - 当 vocabulary_tags 为空且 allow_new_tags=False 时严格返回空标签，绝不放行模型自由造词。
    """
    try:
        actor, site, _ = _enforce_auth_and_csrf(request)
        if apps.is_installed("content_ai") and not (
            getattr(actor, "is_superuser", False) or actor.has_perm("content_ai.use_ai_assistant")
        ):
            return _error_response(
                "permission_denied",
                "当前账号没有使用后台 AI 创作助手的权限（需授予 content_ai.use_ai_assistant）。",
                status=403,
            )
        data = _parse_json_body(request)
        type_key = str(data.get("type_key") or "blog_page").strip()
        adapter = get_import_adapter(type_key)
        if not adapter:
            return _error_response("unknown_type_key", f"未知页面类型: {type_key}", status=422)

        try:
            parent_id = int(data.get("parent_id") or 0)
        except (TypeError, ValueError):
            return _error_response("invalid_parent_id", "目标父栏目 ID 必须为正整数。", status=422)
        if parent_id <= 0:
            return _error_response(
                "parent_required",
                "调用元数据建议前必须指定有效的目标父栏目（parent_id）。",
                status=422,
            )

        target_model = resolve_model_from_label(adapter.model_label)
        parent_page = validate_import_target_parent(actor, parent_id, target_model, site)

        raw_markdown = str(data.get("markdown") or "")
        if len(raw_markdown.encode("utf-8")) > MAX_MARKDOWN_BYTES:
            return _error_response("markdown_too_large", "待分析正文超过 4 MiB 上限。", status=413)

        metadata_adapter = None
        metadata_input = None
        ai_markdown = raw_markdown
        extra_warnings: list[str] = []
        if apps.is_installed("content_ai"):
            from content_ai.registry import get_ai_page_adapter_for_model

            metadata_adapter = get_ai_page_adapter_for_model(target_model)
            if metadata_adapter is not None and metadata_adapter.metadata_input_policy is not None:
                from content_ai.metadata_input import extract_metadata_input

                # This projection is only for suggestions. The import pipeline keeps the original Markdown.
                metadata_input = extract_metadata_input(
                    [], policy=metadata_adapter.metadata_input_policy, raw_markdown=raw_markdown,
                )
                ai_markdown = metadata_input.markdown_text
                extra_warnings.extend(metadata_input.warnings)

        source_name = str(data.get("source_name") or "untitled.md")
        existing_title = str(data.get("existing_title") or "")
        existing_tags = data.get("existing_tags") if isinstance(data.get("existing_tags"), list) else []
        allow_external = bool(data.get("allow_external_processing", False))
        if metadata_input is not None and not ai_markdown.strip():
            allow_external = False
            extra_warnings.append("没有可用于生成元数据的正文文字。")
        allow_new_tags = bool(data.get("allow_new_tags", False))
        explicit_template_key = str(data.get("template_key") or "").strip() or None
        user_instruction = str(data.get("user_instruction") or "").strip()[:300]
        vocab_names = list(Tag.objects.order_by("name").values_list("name", flat=True)[:2000])

        resolved_tpl = None
        if apps.is_installed("content_ai"):
            try:
                from content_ai.services import resolve_prompt_template

                tpl_res = resolve_prompt_template(
                    site,
                    ability_key="metadata",
                    page_model=target_model,
                    parent_page=parent_page,
                    explicit_template_key=explicit_template_key,
                )
                resolved_tpl = tpl_res.template
            except DatabaseError:
                resolved_tpl = None

        runtime_info = _resolve_import_ai_runtime(site, template=resolved_tpl, build_client=allow_external)
        policy_blocked = runtime_info.get("source") in {"disabled", "config_error"}
        client = runtime_info["client"] if (allow_external and not policy_blocked) else None
        rate_decision = None
        output_policy = bool(metadata_adapter and metadata_adapter.metadata_output_policy)
        extra_schema, extra_required = metadata_adapter.build_extra_schema() if output_policy else ({}, [])
        effective_allow_external = bool(allow_external and not policy_blocked and client is not None)
        total_deadline_seconds = float(min(max(runtime_info["timeout_seconds"] + 5, 10), 45))

        if effective_allow_external and apps.is_installed("content_ai"):
            from content_ai.ratelimit import acquire_rate_limit

            rate_decision = acquire_rate_limit(
                site_id=int(getattr(site, "id", 0) or 0),
                user_id=int(getattr(actor, "id", 0) or 0),
                ability_key="metadata",
                lock_ttl_seconds=int(total_deadline_seconds) + 5,
            )
            if not rate_decision.allowed:
                effective_allow_external = False
                client = None
                extra_warnings.append(rate_decision.message)
        elif allow_external and not runtime_info["enabled"] and runtime_info.get("reason"):
            extra_warnings.append(runtime_info["reason"])

        try:
            sug = generate_metadata_with_fallback(
                ai_markdown,
                source_name=source_name,
                existing_title=existing_title,
                existing_tags=existing_tags,
                allow_external_ai=effective_allow_external,
                llm_client=client,
                vocabulary_tags=vocab_names,
                allow_new_tags=allow_new_tags,
                total_deadline_seconds=total_deadline_seconds,
                request_timeout_seconds=runtime_info["timeout_seconds"],
                initial_budget_chars=int(runtime_info["max_input_chars"] or 16_000),
                system_persona=(resolved_tpl.system_persona if resolved_tpl is not None else ""),
                field_prompts=(resolved_tpl.field_prompts if resolved_tpl is not None else None),
                user_instruction=user_instruction,
                extra_schema_properties=extra_schema or None,
                extra_required_fields=extra_required or None,
                template_key=(resolved_tpl.template_key if resolved_tpl is not None else ""),
                template_version=(int(resolved_tpl.version) if resolved_tpl is not None else 1),
                channel_name=runtime_info.get("channel_name", ""),
                model_name=runtime_info.get("model", ""),
                metadata_input=metadata_input,
                metadata_output_policy=output_policy,
            )
        finally:
            if rate_decision is not None:
                from content_ai.ratelimit import release_inflight_lock

                release_inflight_lock(rate_decision)

        return JsonResponse(
            {
                "suggestions": {
                    "title": sug.title,
                    "summary": sug.summary,
                    "tags": sug.tags,
                },
                "matched_tags": sug.matched_tags,
                "suggested_new_tags": sug.suggested_new_tags,
                "template_key": sug.template_key,
                "template_version": sug.template_version,
                "source": sug.source,
                "warnings": extra_warnings + list(sug.warnings),
                "digest_stats": sug.digest_stats,
            }
        )
    except PermissionDenied as exc:
        return _error_response("permission_denied", str(exc), status=403)
    except ImportServiceError as exc:
        return _error_response(exc.code, exc.message, status=exc.status, fields=exc.fields)
