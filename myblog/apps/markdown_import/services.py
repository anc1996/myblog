"""
通用多页面 Markdown 导入核心编排服务：
1. preflight: 纯只读预检，返回规范化元数据、发布阻断提醒、资产清单与签名 plan_token；
2. create_or_get_job: 以 (actor, site, idempotency_key) 保证整单作业建档幂等；
3. upload_asset: 边读边验 SHA-256，创建归属当前作者个人工作区集合的受限媒体资产；
4. commit_job: 锁外写 MongoDB 不可变版本 -> 统一锁序内幂等建未发布草稿并登记媒体引用。
"""

from contextlib import nullcontext
from dataclasses import asdict
from datetime import timedelta
import hashlib
from html.parser import HTMLParser
import json
from pathlib import PurePosixPath
import re
import uuid
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.debug import sensitive_variables
from taggit.models import Tag
from wagtail.documents.forms import get_document_form
from wagtail.images import get_image_model
from wagtail.images.forms import get_image_form
from wagtail.images.utils import get_allowed_image_extensions
from wagtail.models import Page, Site
from wagtail.permissions import policy_registry

from content_blocks.blocks import interactive_html
from content_blocks.blocks.interactive_html import (
    CustomInteractiveHTMLBlock,
    interactive_html_trial_enabled,
    is_interactive_html_superuser,
)
from content_blocks.blocks.markdown import CustomMarkdownBlock
from content_lifecycle.guard import content_mutation_guard
from content_lifecycle.models import bind_linked_person_for_page_owner
from external_content.models import OperationResult
from external_content.store import MongoContentStore
from media_library.forms import ProtectedDocumentForm
from media_library.models import CustomDocument, CustomImage, VisibilityChoices
from people.models import Person

from .auth import sign_plan_token, verify_plan_token
from .contracts import DraftSpec, ImportIssue
from .html_embed import find_html_embed_fences
from .html_embed_payload import (
    HtmlEmbedPayload,
    HtmlEmbedPayloadError,
    production_assets_sha256,
    validate_html_embed_payload,
)
from .models import ImportAsset, ImportJob, ImportJobStatus
from .parser import (
    align_tags_with_vocabulary,
    extract_local_media_refs,
    extract_title_and_strip_h1,
    fallback_title_from_filename,
    normalize_tags_input,
    parse_authored_date,
    parse_front_matter,
    rewrite_asset_links,
    strip_matching_leading_h1,
)
from .permissions import (
    resolve_model_from_label,
    resolve_upload_collection_for_actor,
    validate_import_target_parent,
)
from .registry import get_import_adapter

MAX_MARKDOWN_BYTES = 4 * 1024 * 1024
MAX_ASSETS_PER_JOB = 50
MAX_HTML_EMBED_IMAGES = 160
MAX_TOTAL_ASSETS_BYTES = 300 * 1024 * 1024
MAX_AUTHORS_PER_IMPORT = 20
_RASTER_EXTENSIONS = {"avif", "bmp", "gif", "jpeg", "jpg", "png", "webp"}
JOB_TTL_HOURS = 24
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_PARENT_ID_RE = re.compile(r"[0-9]+")
_MAX_PAGE_ID = 2**31 - 1  # Wagtail Page.id is a PostgreSQL integer (AutoField).
_PRODUCTION_SOURCE_NAME = "第九章.md"
_PRODUCTION_SCOPE_KEY = "production_html_embed_scope"


def _parse_parent_id(value: object) -> int:
    if isinstance(value, str):
        value = value.strip()
        if _PARENT_ID_RE.fullmatch(value):
            digits = value.lstrip("0")
            if 0 < len(digits) <= 10:
                value = int(digits)
    # JSON booleans and floats must not be coerced to a different page ID.
    if type(value) is not int or not 0 < value <= _MAX_PAGE_ID:
        raise ImportServiceError("invalid_parent_id", "目标父栏目 ID 必须是有效的正整数。", status=422)
    return value


def _resolve_explicit_author_ids(
    *,
    actor,
    parent_page: Page,
    target_model: type[Any],
    edits: dict[str, Any],
) -> tuple[list[int], list[str]]:
    """
    校验并解析 edits['author_ids'] 指定的站内公开人物 ID（零页面硬编码，兼容任何带 authors->Person 的页面模型）。
    权限边界：受限作者不可指定他人署名，仍仅由系统自动绑定本人已关联名片。
    """
    if "author_ids" not in edits or edits.get("author_ids") is None:
        return [], []
    raw = edits.get("author_ids")
    if not isinstance(raw, (list, tuple)):
        raise ImportServiceError("invalid_author_ids", "作者 ID 列表必须是整数数组。", status=422)
    if len(raw) == 0:
        return [], []
    if len(raw) > MAX_AUTHORS_PER_IMPORT:
        raise ImportServiceError(
            "invalid_author_ids",
            f"单篇最多指定 {MAX_AUTHORS_PER_IMPORT} 位作者。",
            status=422,
        )
    ordered_ids: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if type(item) is not int or not 0 < item <= _MAX_PAGE_ID:
            raise ImportServiceError("invalid_author_ids", "作者 ID 必须是有效的正整数。", status=422)
        if item not in seen:
            seen.add(item)
            ordered_ids.append(item)

    from content_lifecycle.permissions import user_is_restricted_author_for_page

    if user_is_restricted_author_for_page(actor, parent_page):
        raise ImportServiceError(
            "author_binding_forbidden",
            "受限作者不可手动指定他人署名，系统会自动绑定本人名片。",
            status=403,
        )

    rel_descriptor = getattr(target_model, "authors", None)
    rel_model = getattr(getattr(rel_descriptor, "rel", None), "related_model", None)
    person_field = None
    if rel_model is not None:
        try:
            person_field = rel_model._meta.get_field("person")
        except Exception:
            person_field = None
    if person_field is None or getattr(person_field, "related_model", None) is not Person:
        raise ImportServiceError("authors_unsupported", "目标页面类型不支持作者署名绑定。", status=422)

    persons_by_id = {
        p.pk: p
        for p in Person.objects.filter(pk__in=ordered_ids, is_system_anonymous=False).only("id", "name")
    }
    missing = [pid for pid in ordered_ids if pid not in persons_by_id]
    if missing:
        raise ImportServiceError(
            "invalid_author_ids",
            f"以下作者人物 ID 不存在或不可选：{', '.join(str(pid) for pid in missing)}",
            status=422,
        )
    return ordered_ids, [persons_by_id[pid].name for pid in ordered_ids]


def _bind_explicit_authors(page: Any, author_ids: list[int]) -> bool:
    """按指定顺序向页面 authors 关系写入署名人物；交由后续 save/save_revision 统一落库。"""
    if not author_ids:
        return False
    rel_descriptor = getattr(type(page), "authors", None)
    rel_model = getattr(getattr(rel_descriptor, "rel", None), "related_model", None)
    if rel_model is None:
        raise ImportServiceError("authors_unsupported", "目标页面类型不支持作者署名绑定。", status=422)
    persons_by_id = {
        p.pk: p
        for p in Person.objects.filter(pk__in=author_ids, is_system_anonymous=False)
    }
    missing = [pid for pid in author_ids if pid not in persons_by_id]
    if missing:
        raise ImportServiceError(
            "invalid_author_ids",
            f"以下作者人物 ID 已失效或不可选：{', '.join(str(pid) for pid in missing)}",
            status=422,
        )
    role_kwargs: dict[str, Any] = {}
    try:
        role_field = rel_model._meta.get_field("role")
        if role_field.choices:
            role_kwargs["role"] = "primary_author"
        elif getattr(role_field, "default", None):
            role_kwargs["role"] = role_field.default
        else:
            role_kwargs["role"] = "core_dev"
    except Exception:
        pass
    for sort_idx, pid in enumerate(author_ids):
        page.authors.add(rel_model(person=persons_by_id[pid], sort_order=sort_idx, **role_kwargs))
    return True


def _validate_declared_assets(declared_assets: list[dict[str, Any]]) -> int:
    """强校验声明的资源清单：每项必须为正整数大小与合法 64 位小写 SHA-256，防止 0/-1 或空哈希绕过限额。"""
    total_bytes = 0
    seen_keys: set[str] = set()
    for item in declared_assets:
        if not isinstance(item, dict):
            raise ImportServiceError("invalid_asset_manifest", "资源清单条目格式无效。", status=422)
        key = str(item.get("asset_key") or "").strip()
        if not key or key in seen_keys:
            raise ImportServiceError("invalid_asset_manifest", f"资源键无效或重复: {key!r}", status=422)
        seen_keys.add(key)
        raw_size = item.get("size")
        if isinstance(raw_size, bool):
            raise ImportServiceError("invalid_asset_size", f"资源大小无效: {key}", status=422)
        try:
            size_val = int(raw_size)
        except (TypeError, ValueError):
            raise ImportServiceError("invalid_asset_size", f"资源大小必须为正整数: {key}", status=422)
        if size_val <= 0:
            raise ImportServiceError("invalid_asset_size", f"资源大小必须大于 0: {key}", status=422)
        sha = str(item.get("sha256") or "").strip().lower()
        if not _SHA256_HEX_RE.match(sha):
            raise ImportServiceError("invalid_asset_sha256", f"资源必须提供 64 位十六进制 SHA-256 摘要: {key}", status=422)
        total_bytes += size_val
    if total_bytes > MAX_TOTAL_ASSETS_BYTES:
        raise ImportServiceError("assets_too_large", "所有附件总大小超过 300 MiB 上限。", status=413)
    return total_bytes


def _stabilize_stream_block_ids(page: Any, job_id: uuid.UUID) -> None:
    """
    为外置 StreamField 积木注入基于 job_id 与序号的确定性 UUID，
    消除 Wagtail 随机生成 block id 导致的 MongoDB 重试哈希冲突！
    """
    for field_name in ("intro", "body"):
        stream_val = getattr(page, field_name, None)
        if not stream_val:
            continue
        for idx, block_child in enumerate(stream_val):
            stable_id = str(uuid.uuid5(job_id, f"{field_name}:{idx}"))
            try:
                block_child.id = stable_id
            except Exception:
                pass


class ImportServiceError(Exception):
    """携带稳定 HTTP 状态码与错误编码的服务异常。"""

    def __init__(self, code: str, message: str, status: int = 422, fields: dict[str, Any] | None = None):
        self.code = code
        self.message = message
        self.status = status
        self.fields = fields or {}
        super().__init__(message)


def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


@sensitive_variables()
def _compute_input_digest(
    *,
    type_key: str,
    parent_id: int,
    source_name: str,
    markdown_text: str,
    declared_assets: list[dict[str, Any]],
    edits: dict[str, Any],
    schema_version: int,
    html_embeds: HtmlEmbedPayload | None = None,
    production_scope: dict[str, Any] | None = None,
    frozen_today: str | None = None,
) -> str:
    input_data = {
        "type_key": type_key,
        "parent_id": parent_id,
        "source_name": source_name,
        "markdown_sha256": _sha256_text(markdown_text),
        "assets": sorted(
            [
                {
                    "asset_key": str(a.get("asset_key") or ""),
                    "media_type": str(a.get("media_type") or ""),
                    "size": int(a.get("size") or 0),
                    "sha256": str(a.get("sha256") or "").lower(),
                }
                for a in declared_assets
            ],
            key=lambda x: x["asset_key"],
        ),
        "edits": edits,
        "schema_version": schema_version,
    }
    # Preserve the digest of ordinary imports and old jobs byte for byte.
    if html_embeds:
        input_data["html_sources"] = {name: _sha256_text(source) for name, source in html_embeds.sources.items()}
    if production_scope is not None:
        input_data[_PRODUCTION_SCOPE_KEY] = production_scope
        input_data["frozen_today"] = frozen_today
    canonical = json.dumps(input_data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _sha256_text(canonical)


def _validate_markdown_size(raw_markdown: str) -> None:
    try:
        size = len(raw_markdown.encode("utf-8"))
    except UnicodeEncodeError:
        raise ImportServiceError("invalid_markdown", "Markdown 正文必须是 UTF-8 文本。") from None
    if size > MAX_MARKDOWN_BYTES:
        raise ImportServiceError(
            "markdown_too_large",
            f"Markdown 正文超过单篇上限（最大 {MAX_MARKDOWN_BYTES // (1024 * 1024)} MiB）。",
            status=413,
        )


def _require_html_embed_permission(actor) -> None:
    if not (interactive_html_trial_enabled() and is_interactive_html_superuser(actor)):
        raise ImportServiceError("html_embed_disabled", "当前环境或账号不允许使用 html-embed 导入。", status=403)


def _require_current_html_embed_writer(actor, *, lock=False) -> None:
    _require_html_embed_permission(actor)
    # Request.user may predate a demotion while the request was parsing or waiting for a lock.
    users = get_user_model()._default_manager
    if lock:
        users = users.select_for_update()
    if not users.filter(pk=actor.pk, is_active=True, is_superuser=True).exists():
        raise ImportServiceError("html_embed_disabled", "当前账号已失去 html-embed 试导权限。", status=403)


def _deny_production_scope():
    raise ImportServiceError(
        "html_embed_production_scope_denied", "请求与批准的《第九章》生产草稿范围不符。", status=403,
    )


@sensitive_variables()
def _validate_production_scope(*, actor, site_id, parent_id, type_key, source_name, raw_markdown, edits,
                               assets, html_embeds):
    if not html_embeds or settings.DEBUG is True:
        return None
    scope = getattr(settings, "MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_SCOPE", None)
    if (
        not interactive_html.production_interactive_html_draft_enabled()
        or not isinstance(scope, dict)
        or scope.keys() != {"site_id", "parent_id", "markdown_sha256", "assets_sha256", "title", "slug"}
        or type(scope["site_id"]) is not int or scope["site_id"] != site_id
        or type(scope["parent_id"]) is not int or scope["parent_id"] != parent_id
        or not isinstance(scope["slug"], str) or not scope["slug"] or len(scope["slug"]) > 220
        or slugify(scope["slug"], allow_unicode=True) != scope["slug"]
        or type_key != "blog_page" or source_name != _PRODUCTION_SOURCE_NAME
        or edits != {} or scope["markdown_sha256"] != _sha256_text(raw_markdown)
        or len(assets) != 129 or html_embeds.count != 19 or len(html_embeds.sources) != 19
        or any(item.get("filename") != PurePosixPath(item["asset_key"]).name for item in assets)
        or scope["assets_sha256"] != production_assets_sha256(assets, html_embeds)
    ):
        _deny_production_scope()
    _require_current_html_embed_writer(actor)
    return scope.copy()


def _validate_production_identity(draft_spec, scope):
    if draft_spec.title != scope["title"] or draft_spec.slug_hint != scope["slug"]:
        _deny_production_scope()


def _reject_duplicate_production_draft(parent_page, scope):
    if Page.objects.filter(
        Q(title=scope["title"]) | Q(slug=scope["slug"]),
        path__startswith=parent_page.path,
        depth=parent_page.depth + 1,
    ).exists():
        _raise_production_duplicate()


def _raise_production_duplicate():
    raise ImportServiceError(
        "html_embed_production_duplicate", "该栏目已有同名页面、相同网址或已领取的《第九章》生产导入作业。", status=409,
    )


def _reject_html_embed_media() -> None:
    raise ImportServiceError("html_embed_media_forbidden", "html-embed 试导只接受正文实际引用的普通图片，不接受文档或 HTML 附件。")


def _require_private_import_storage(*, production=False, force_probe=False):
    from media_library.storage import require_private_media_storage

    try:
        require_private_media_storage(
            default_storage,
            production=production or getattr(settings, "MYBLOG_REQUIRE_PRIVATE_MEDIA_S3", False),
            force_probe=force_probe,
        )
    except Exception as exc:
        raise ImportServiceError(
            "private_media_unavailable", "私有媒体存储未配置或未通过只读检查，已停止受保护导入。", status=503,
        ) from exc


def _verify_private_import_image(job, row, image, *, read=False):
    from media_library.storage import private_original_parts

    name = getattr(getattr(image, "file", None), "name", "")
    if name != row.object_key or private_original_parts(name) != (job.job_id.hex, row.target_public_id.hex):
        raise ImportServiceError(
            "private_media_reupload_required", "试导台账没有对应的私有原图，请新建导入作业重新上传。", status=409,
        )
    if read:
        try:
            with image.file.storage.open(name, "rb") as stream:
                if not stream.read(1):
                    raise ValueError("Empty private original")
        except Exception as exc:
            raise ImportServiceError(
                "private_media_unavailable", "无法读取已登记的私有原图，请核对存储后重试。", status=503,
            ) from exc


def _has_raster_extension(name: str) -> bool:
    ext = PurePosixPath(name).suffix.lower().lstrip(".")
    return ext in _RASTER_EXTENSIONS and ext in get_allowed_image_extensions()


def _validate_asset_manifest(raw_assets: object, html_embeds: HtmlEmbedPayload | None) -> list[dict[str, Any]]:
    if html_embeds and not isinstance(raw_assets, list):
        _reject_html_embed_media()
    assets = raw_assets if isinstance(raw_assets, list) else []
    limit = MAX_HTML_EMBED_IMAGES if html_embeds else MAX_ASSETS_PER_JOB
    if len(assets) > limit:
        raise ImportServiceError("too_many_assets", f"单篇最多允许携带 {limit} 个本地资源。", status=413)
    _validate_declared_assets(assets)
    if html_embeds:
        image_limit = min(getattr(settings, "WAGTAILIMAGES_MAX_UPLOAD_SIZE", None) or 10 * 1024 * 1024, 10 * 1024 * 1024)
        for item in assets:
            key = item.get("asset_key")
            filename = item.get("filename") or key
            if (
                item.get("media_type") != "image"
                or not isinstance(key, str) or len(key) > 255 or key != key.strip()
                or not isinstance(filename, str) or not _has_raster_extension(filename)
                or not _has_raster_extension(key)
                or type(item.get("size")) is not int
                or not isinstance(item.get("sha256"), str)
                or not _SHA256_HEX_RE.fullmatch(item["sha256"].lower())
            ):
                _reject_html_embed_media()
            if item["size"] > image_limit:
                raise ImportServiceError("image_too_large", "试导图片超过单文件大小上限。", status=413)
    return assets


@sensitive_variables()
def _prepare_html_embeds(*, actor, adapter, raw_markdown: str, data: dict) -> HtmlEmbedPayload | None:
    has_sources = "html_sources" in data
    if not has_sources and "html-embed" not in raw_markdown:
        return None
    _validate_markdown_size(raw_markdown)
    _, body, _ = parse_front_matter(raw_markdown)
    fences = find_html_embed_fences(body)
    if not fences and not has_sources:
        return None
    _require_html_embed_permission(actor)

    get_block = getattr(adapter, "get_interactive_html_block", None)
    block = get_block() if get_block else None
    if not isinstance(block, CustomInteractiveHTMLBlock):
        raise ImportServiceError("html_embed_unsupported", "目标页面类型未装配 html-embed 积木。")
    try:
        return validate_html_embed_payload(fences, data.get("html_sources"), block)
    except HtmlEmbedPayloadError as exc:
        raise ImportServiceError("invalid_html_embed", str(exc), status=exc.status) from None


class _RenderedMediaTargets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = set()

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            url = dict(attrs).get("src")
            if url:
                self.urls.add(url)


def _active_html_embed_image_refs(media_refs, stream_blocks, *, markdown_cover_refs):
    # The import scanner's line regex can also see images in indented/nested code,
    # comments and escaped markup. Probe the normal rewrite + rendered URL, never
    # an interactive HTML block, so only destinations that really work qualify.
    if len(media_refs) > MAX_HTML_EMBED_IMAGES:
        raise ImportServiceError("too_many_assets", f"试导正文最多允许引用 {MAX_HTML_EMBED_IMAGES} 张本地图片。", status=413)
    if any(ref.media_type != "image" or not _has_raster_extension(ref.asset_key) for ref in media_refs):
        _reject_html_embed_media()
    probes = {ref.asset_key: ("image", str(uuid.uuid4())) for ref in media_refs}
    targets = _RenderedMediaTargets()
    if probes:
        block = CustomMarkdownBlock()
        for entry in stream_blocks:
            if entry["type"] == "markdown":
                targets.feed(block.render_clean(rewrite_asset_links(entry["value"], probes)).html)
        targets.close()
    active = [
        ref for ref in media_refs
        if reverse("media_gateway_asset", kwargs={"asset_type": "image", "asset_id": probes[ref.asset_key][1]}) in targets.urls
        or ref.context == "cover" and ref.asset_key in markdown_cover_refs
    ]
    if any(ref.context == "cover" and ref not in active for ref in media_refs):
        _reject_html_embed_media()
    return active


def _validate_html_embed_refs(draft_spec, assets, *, require_complete=False):
    referenced = {ref.asset_key for ref in draft_spec.media_refs}
    declared = {item["asset_key"] for item in assets}
    if declared - referenced:
        _reject_html_embed_media()
    if require_complete and (referenced - declared or any(issue.severity == "error" for issue in draft_spec.issues)):
        raise ImportServiceError("invalid_asset_manifest", "试导图片清单未完整覆盖正文中的有效引用。")


@sensitive_variables()
def _parse_and_normalize_spec(
    *,
    adapter,
    raw_markdown: str,
    source_name: str,
    edits: dict[str, Any],
    frozen_today_iso: str | None = None,
    link_replacements: dict[str, tuple[str, str]] | None = None,
    html_embeds: HtmlEmbedPayload | None = None,
) -> tuple[DraftSpec, str]:
    _validate_markdown_size(raw_markdown or "")

    front_matter, body_text, fm_issues = parse_front_matter(raw_markdown or "")
    title, title_source, stripped_body = extract_title_and_strip_h1(front_matter, body_text, source_name)

    edited_title = str(edits.get("title") or "").strip()
    if edited_title:
        title = edited_title[:255]
        title_source = str(edits.get("title_source") or "user")
        stripped_body = strip_matching_leading_h1(body_text, title)
    elif not title:
        title = fallback_title_from_filename(source_name, body_text)[:255]
        title_source = "filename"

    default_date = (
        timezone.datetime.fromisoformat(frozen_today_iso).date()
        if frozen_today_iso
        else timezone.localdate()
    )
    raw_date = edits.get("authored_on") if "authored_on" in edits and edits.get("authored_on") else front_matter.get("date")
    authored_on, date_issues = parse_authored_date(raw_date, default_date)

    raw_tags = edits.get("tags") if "tags" in edits and edits.get("tags") is not None else front_matter.get("tags")
    normalized_tags = normalize_tags_input(raw_tags)
    vocab_names = list(Tag.objects.order_by("name").values_list("name", flat=True)[:2000])
    aligned_tags, unmatched_tags = align_tags_with_vocabulary(normalized_tags, vocab_names)
    allow_new_tags = bool(edits.get("allow_new_tags", False))
    final_tags = (aligned_tags + unmatched_tags)[:10] if allow_new_tags else aligned_tags[:10]

    cover_override = str(edits.get("cover")).strip() if ("cover" in edits and edits.get("cover") is not None) else None
    media_refs, ref_issues = extract_local_media_refs(
        stripped_body,
        front_matter,
        cover_override=cover_override,
    )

    parsed_doc = {
        "front_matter": front_matter,
        "body_markdown": stripped_body,
        "source_name": source_name,
        "title": title,
        "title_source": title_source,
        "authored_on": authored_on,
        "tags": final_tags,
        "unmatched_tags": unmatched_tags,
        "media_refs": media_refs,
        "pre_issues": fm_issues + date_issues + ref_issues,
        "link_replacements": link_replacements or {},
    }
    if not allow_new_tags and unmatched_tags:
        parsed_doc["pre_issues"].append(
            ImportIssue(
                code="unmatched_tags_ignored",
                message=f"以下标签不在站内词库中，未勾选“允许新建标签”时将略过：{', '.join(unmatched_tags)}",
                field="tags",
                severity="warning",
            )
        )

    if html_embeds:
        try:
            stream_blocks = html_embeds.stream_blocks(stripped_body)
        except HtmlEmbedPayloadError as exc:
            raise ImportServiceError("invalid_html_embed", str(exc), status=exc.status) from None
        cover_refs, _ = extract_local_media_refs("", front_matter)
        parsed_doc["media_refs"] = _active_html_embed_image_refs(
            media_refs, stream_blocks, markdown_cover_refs={ref.asset_key for ref in cover_refs},
        )
        if link_replacements:
            for entry in stream_blocks:
                if entry["type"] == "markdown":
                    entry["value"] = rewrite_asset_links(entry["value"], link_replacements)
        parsed_doc["html_embed_stream_blocks"] = stream_blocks

    draft_spec = adapter.normalize(parsed_doc, edits, {"default_date": default_date})
    if html_embeds and sum(block.get("type") == "interactive_html" for block in draft_spec.stream_blocks) != html_embeds.count:
        raise ImportServiceError("html_embed_unsupported", "目标页面未能构造全部 html-embed 积木。")
    return draft_spec, default_date.isoformat()


@sensitive_variables()
def build_preflight_payload(*, actor, site: Site, data: dict[str, Any]) -> dict[str, Any]:
    type_key = str(data.get("type_key") or "").strip()
    adapter = get_import_adapter(type_key)
    if not adapter:
        raise ImportServiceError("unknown_type_key", f"未注册的页面类型: {type_key}", status=422)

    parent_id = _parse_parent_id(data.get("parent_id"))

    target_model = resolve_model_from_label(adapter.model_label)
    parent_page = validate_import_target_parent(actor, parent_id, target_model, site)

    source_name = str(data.get("source_name") or "untitled.md").strip() or "untitled.md"
    raw_markdown = str(data.get("markdown") or "")
    edits = data.get("edits") if isinstance(data.get("edits"), dict) else {}
    explicit_author_ids, explicit_author_names = _resolve_explicit_author_ids(
        actor=actor,
        parent_page=parent_page,
        target_model=target_model,
        edits=edits,
    )
    html_embeds = _prepare_html_embeds(
        actor=actor, adapter=adapter, raw_markdown=raw_markdown, data=data,
    )
    declared_assets = _validate_asset_manifest(data.get("assets", []), html_embeds)
    production_scope = _validate_production_scope(
        actor=actor, site_id=site.pk, parent_id=parent_id, type_key=type_key, source_name=source_name,
        raw_markdown=raw_markdown, edits=edits, assets=declared_assets, html_embeds=html_embeds,
    )

    draft_spec, frozen_today = _parse_and_normalize_spec(
        adapter=adapter,
        raw_markdown=raw_markdown,
        source_name=source_name,
        edits=edits,
        html_embeds=html_embeds,
    )
    if html_embeds:
        _validate_html_embed_refs(draft_spec, declared_assets, require_complete=bool(production_scope))
    if production_scope:
        _validate_production_identity(draft_spec, production_scope)
        _reject_duplicate_production_draft(parent_page, production_scope)
    if html_embeds:
        _require_private_import_storage(production=bool(production_scope))
    publish_blockers = adapter.publish_warnings(draft_spec)

    # 核对客户端上传清单是否覆盖了 Markdown 引用的所有本地资源
    declared_map = {str(a.get("asset_key") or ""): a for a in declared_assets}
    missing_assets = [
        ref.asset_key for ref in draft_spec.media_refs if ref.asset_key not in declared_map
    ]
    issues = list(draft_spec.issues)
    for missing_key in missing_assets:
        issues.append(
            ImportIssue(
                code="missing_local_asset",
                message=f"文中引用的本地文件未在上传清单中：{missing_key}",
                field="assets",
                severity="error",
            )
        )

    errors = [asdict(i) for i in issues if i.severity == "error"]
    warnings = [asdict(i) for i in issues if i.severity == "warning"]
    blockers = [asdict(i) for i in publish_blockers]

    # 同父节点同名标题提示（不阻断，仅提醒将自动生成唯一 slug）
    if not production_scope and Page.objects.filter(
        path__startswith=parent_page.path,
        depth=parent_page.depth + 1,
        title=draft_spec.title,
    ).exists():
        warnings.append(
            asdict(
                ImportIssue(
                    code="duplicate_title_warning",
                    message=f"栏目“{parent_page.title}”下已存在同名页面《{draft_spec.title}》，导入草稿会自动分配新网址后缀，绝不覆盖旧文章。",
                    field="title",
                    severity="warning",
                )
            )
        )

    input_digest = _compute_input_digest(
        type_key=type_key,
        parent_id=parent_page.id,
        source_name=source_name,
        markdown_text=raw_markdown,
        declared_assets=declared_assets,
        edits=edits,
        schema_version=adapter.schema_version,
        html_embeds=html_embeds,
        production_scope=production_scope,
        frozen_today=frozen_today,
    )

    plan_token = ""
    if not errors:
        plan_token = sign_plan_token(
            {
                "actor_id": actor.pk,
                "site_id": site.pk,
                "type_key": type_key,
                "parent_id": parent_page.id,
                "schema_version": adapter.schema_version,
                "input_digest": input_digest,
                "frozen_today": frozen_today,
            }
        )

    return {
        "normalized_metadata": {
            "title": draft_spec.title,
            "title_source": draft_spec.title_source,
            "authored_on": draft_spec.authored_on.isoformat(),
            "summary_text": draft_spec.summary_text,
            "tags": list(draft_spec.tags),
            "extra_fields": draft_spec.extra_fields,
            **(
                {"author_ids": explicit_author_ids, "author_names": explicit_author_names}
                if explicit_author_ids
                else {}
            ),
        },
        "block_summary": {
            "total_blocks": len(draft_spec.stream_blocks),
            "block_types": [b.get("type") for b in draft_spec.stream_blocks],
            "media_count": len(draft_spec.media_refs),
        },
        "errors": errors,
        "warnings": warnings,
        "publish_blockers": blockers,
        "plan_token": plan_token,
        **({"html_embed_count": html_embeds.count} if plan_token and html_embeds else {}),
        **({"html_embed_media_supported": True} if plan_token and html_embeds and declared_assets else {}),
    }


@sensitive_variables()
def create_or_get_import_job(*, actor, site: Site, data: dict[str, Any], idempotency_key: str) -> tuple[ImportJob, bool]:
    idem = (idempotency_key or "").strip()
    if not idem:
        raise ImportServiceError("missing_idempotency_key", "必须提供 Idempotency-Key。", status=422)

    parent_id = _parse_parent_id(data.get("parent_id"))
    plan_token = str(data.get("plan_token") or "").strip()
    try:
        plan = verify_plan_token(plan_token)
    except ValueError as exc:
        raise ImportServiceError("invalid_plan_token", str(exc), status=422)

    if int(plan.get("actor_id", 0)) != actor.pk or int(plan.get("site_id", 0)) != site.pk:
        raise ImportServiceError("plan_actor_mismatch", "预检令牌与当前账号或站点不匹配。", status=403)

    type_key = str(data.get("type_key") or "").strip()
    adapter = get_import_adapter(type_key)
    if not adapter:
        raise ImportServiceError("unknown_type_key", f"未知页面类型: {type_key}", status=422)

    source_name = str(data.get("source_name") or "untitled.md").strip() or "untitled.md"
    raw_markdown = str(data.get("markdown") or "")
    edits = data.get("edits") if isinstance(data.get("edits"), dict) else {}
    target_model = resolve_model_from_label(adapter.model_label)
    parent_page = validate_import_target_parent(actor, parent_id, target_model, site)
    _resolve_explicit_author_ids(
        actor=actor,
        parent_page=parent_page,
        target_model=target_model,
        edits=edits,
    )
    html_embeds = _prepare_html_embeds(
        actor=actor, adapter=adapter, raw_markdown=raw_markdown, data=data,
    )
    declared_assets = _validate_asset_manifest(data.get("assets", []), html_embeds)
    production_scope = _validate_production_scope(
        actor=actor, site_id=site.pk, parent_id=parent_id, type_key=type_key, source_name=source_name,
        raw_markdown=raw_markdown, edits=edits, assets=declared_assets, html_embeds=html_embeds,
    )
    frozen_today = plan.get("frozen_today")

    input_digest = _compute_input_digest(
        type_key=type_key,
        parent_id=parent_id,
        source_name=source_name,
        markdown_text=raw_markdown,
        declared_assets=declared_assets,
        edits=edits,
        schema_version=adapter.schema_version,
        html_embeds=html_embeds,
        production_scope=production_scope,
        frozen_today=frozen_today,
    )
    if input_digest != plan.get("input_digest") or type_key != plan.get("type_key") or parent_id != int(plan.get("parent_id", 0)):
        raise ImportServiceError("plan_input_changed", "文件内容或目标选项自预检后发生变化，请重新预检。", status=409)
    if html_embeds:
        draft_spec, _ = _parse_and_normalize_spec(
            adapter=adapter, raw_markdown=raw_markdown, source_name=source_name, edits=edits,
            frozen_today_iso=frozen_today, html_embeds=html_embeds,
        )
        _validate_html_embed_refs(draft_spec, declared_assets, require_complete=True)
    if production_scope:
        _validate_production_identity(draft_spec, production_scope)
    if html_embeds:
        _require_private_import_storage(production=bool(production_scope))

    frozen_payload = {
        "source_name": source_name,
        "markdown": raw_markdown,
        "edits": edits,
        "frozen_today": frozen_today,
        "declared_assets": declared_assets,
        **({"html_sources": html_embeds.sources} if html_embeds else {}),
        **({_PRODUCTION_SCOPE_KEY: production_scope} if production_scope else {}),
    }

    # The global guard serializes reservation and commit across uploaders and
    # idempotency keys, not merely the request's actor/site/key tuple.
    with (content_mutation_guard() if production_scope else nullcontext()), transaction.atomic():
        existing = ImportJob.objects.select_for_update().filter(
            actor=actor, site=site, idempotency_key=idem
        ).first()
        if html_embeds:
            parent_page = validate_import_target_parent(actor, parent_id, target_model, site)
            _prepare_html_embeds(actor=actor, adapter=adapter, raw_markdown=raw_markdown, data=data)
            _require_current_html_embed_writer(actor, lock=bool(production_scope))
        if production_scope:
            if _validate_production_scope(
                actor=actor, site_id=site.pk, parent_id=parent_id, type_key=type_key, source_name=source_name,
                raw_markdown=raw_markdown, edits=edits, assets=declared_assets, html_embeds=html_embeds,
            ) != production_scope:
                _deny_production_scope()
        if existing:
            if existing.input_digest != input_digest:
                raise ImportServiceError(
                    "idempotency_conflict",
                    "该 Idempotency-Key 已绑定其他内容，请使用新的幂等键。",
                    status=409,
                )
            if production_scope:
                _verify_html_embed_job(actor=actor, job=existing, adapter=adapter)
            return existing, False
        if production_scope:
            _reject_duplicate_production_draft(parent_page, production_scope)
            if ImportJob.objects.filter(
                site=site, parent_page_id=parent_id, type_key=type_key, source_name=source_name,
                payload_json__has_key=_PRODUCTION_SCOPE_KEY,
            ).exists():
                _raise_production_duplicate()

        initial_status = ImportJobStatus.UPLOADING if declared_assets else ImportJobStatus.READY
        job = ImportJob.objects.create(
            actor=actor,
            site=site,
            idempotency_key=idem,
            input_digest=input_digest,
            type_key=type_key,
            parent_page_id=parent_id,
            source_name=source_name[:255],
            payload_json=frozen_payload,
            status=initial_status,
            expires_at=timezone.now() + timedelta(hours=JOB_TTL_HOURS),
        )
        for item in declared_assets:
            ImportAsset.objects.create(
                job=job,
                asset_key=str(item.get("asset_key") or "")[:255],
                media_type="image" if item.get("media_type") == "image" else "document",
                filename=(PurePosixPath(item["asset_key"]).name if html_embeds
                          else str(item.get("filename") or item.get("asset_key") or "file")[:255]),
                expected_size=int(item.get("size") or 0),
                expected_sha256=str(item.get("sha256") or "").lower(),
                is_staging=True,
            )
        return job, True


@sensitive_variables()
def _verify_html_embed_job(*, actor, job, adapter):
    payload = job.payload_json or {}
    raw_markdown = payload.get("markdown", "")
    html_embeds = _prepare_html_embeds(actor=actor, adapter=adapter, raw_markdown=raw_markdown, data=payload)
    if not html_embeds:
        if _PRODUCTION_SCOPE_KEY in payload:
            _deny_production_scope()
        # If both the scope marker and embeds were stripped, the frozen hash
        # still cannot be treated as that of an ordinary import of this file.
        if settings.DEBUG is True or job.source_name != _PRODUCTION_SOURCE_NAME or not adapter:
            return None, {}
    assets = _validate_asset_manifest(payload.get("declared_assets", []), html_embeds)
    production_scope = _validate_production_scope(
        actor=actor, site_id=job.site_id, parent_id=job.parent_page_id, type_key=job.type_key,
        source_name=payload.get("source_name", ""), raw_markdown=raw_markdown, edits=payload.get("edits") or {},
        assets=assets, html_embeds=html_embeds,
    )
    if production_scope != payload.get(_PRODUCTION_SCOPE_KEY):
        _deny_production_scope()
    if job.input_digest != _compute_input_digest(
        type_key=job.type_key,
        parent_id=job.parent_page_id,
        source_name=payload.get("source_name", ""),
        markdown_text=raw_markdown,
        declared_assets=assets,
        edits=payload.get("edits") or {},
        schema_version=adapter.schema_version,
        html_embeds=html_embeds,
        production_scope=production_scope,
        frozen_today=payload.get("frozen_today"),
    ):
        raise ImportServiceError("plan_input_changed", "冻结的导入内容已变化，请重新预检。", status=409)
    return html_embeds, {item["asset_key"]: item for item in assets}


def _check_job_owner(job, actor, site):
    if not job or job.actor_id != actor.pk or job.site_id != site.pk:
        raise ImportServiceError("job_not_found", "导入作业不存在。", status=404)


def ensure_import_job_accepts_media(*, actor, site, job, before_write=False):
    _check_job_owner(job, actor, site)
    if before_write:
        _check_asset_upload_status(job)
    payload = job.payload_json or {}
    if (
        "html_sources" not in payload and "html-embed" not in payload.get("markdown", "")
        and _PRODUCTION_SCOPE_KEY not in payload
        and (settings.DEBUG is True or job.source_name != _PRODUCTION_SOURCE_NAME)
    ):
        return None
    adapter = get_import_adapter(job.type_key)
    html_embeds, manifest = _verify_html_embed_job(actor=actor, job=job, adapter=adapter)
    if not html_embeds:
        return None
    if not manifest:
        _reject_html_embed_media()
    production_scope = payload.get(_PRODUCTION_SCOPE_KEY)
    if before_write or production_scope:
        validate_import_target_parent(actor, job.parent_page_id, resolve_model_from_label(adapter.model_label), site)
    if before_write:
        _require_current_html_embed_writer(actor, lock=bool(production_scope))
    else:
        _check_asset_upload_status(job)
    _require_private_import_storage(production=bool(production_scope))
    return manifest


def _check_asset_upload_status(job):
    if job.status == ImportJobStatus.DRAFT_CREATED:
        raise ImportServiceError("job_already_committed", "作业已完成提交，无需重复上传。", status=409)
    if job.status == ImportJobStatus.ABORTED:
        raise ImportServiceError("job_aborted", "导入作业已中止，请重新预检创建。", status=409)
    if job.status == ImportJobStatus.EXPIRED or job.expires_at <= timezone.now():
        raise ImportServiceError("job_expired", "导入作业已过期，请重新预检创建。", status=409)


def get_import_asset_for_upload(job, asset_key, manifest, *, filename, lock=False):
    if manifest is not None:
        if asset_key not in manifest:
            raise ImportServiceError("asset_not_in_manifest", f"资源不在已确认清单中: {asset_key}", status=422)
        if not _has_raster_extension(filename):
            _reject_html_embed_media()
        if (job.payload_json or {}).get(_PRODUCTION_SCOPE_KEY) and filename != manifest[asset_key]["filename"]:
            _reject_html_embed_media()
    assets = ImportAsset.objects.select_for_update() if lock else ImportAsset.objects
    row = assets.filter(job=job, asset_key=asset_key).first()
    if not row:
        raise ImportServiceError("asset_not_in_manifest", f"资源不在已确认清单中: {asset_key}", status=422)
    if manifest is not None:
        _validate_trial_asset_row(row, manifest[asset_key])
    return row


def _validate_trial_asset_row(row, item):
    if not item or (
        row.media_type != "image"
        or row.expected_size != item["size"]
        or row.expected_sha256 != item["sha256"].lower()
        or row.filename != PurePosixPath(item["asset_key"]).name
    ):
        _reject_html_embed_media()


@sensitive_variables()
def upload_import_asset(*, actor, site: Site, job_id: uuid.UUID, asset_key: str, uploaded_file) -> ImportAsset:
    if not uploaded_file:
        raise ImportServiceError("missing_file", "未收到上传文件。", status=422)

    # 锁外流式读取并计算实际字节与 SHA-256
    hasher = hashlib.sha256()
    actual_size = 0
    for chunk in uploaded_file.chunks():
        actual_size += len(chunk)
        hasher.update(chunk)
    actual_sha256 = hasher.hexdigest()
    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(0)

    with transaction.atomic():
        job = ImportJob.objects.select_for_update().filter(job_id=job_id).first()
        manifest = ensure_import_job_accepts_media(actor=actor, site=site, job=job, before_write=True)
        asset_row = get_import_asset_for_upload(job, asset_key, manifest, filename=uploaded_file.name, lock=True)

        if actual_size <= 0 or actual_size != asset_row.expected_size:
            raise ImportServiceError("asset_size_mismatch", f"文件大小与预检不一致: {asset_key}", status=422)
        if not _SHA256_HEX_RE.match(asset_row.expected_sha256 or "") or actual_sha256 != asset_row.expected_sha256:
            raise ImportServiceError("asset_hash_mismatch", f"文件 SHA-256 与预检不一致: {asset_key}", status=422)

        uploaded_so_far = sum(
            int(sz)
            for sz in ImportAsset.objects.filter(job=job, actual_size__isnull=False)
            .exclude(pk=asset_row.pk)
            .values_list("actual_size", flat=True)
        )
        if uploaded_so_far + actual_size > MAX_TOTAL_ASSETS_BYTES:
            raise ImportServiceError("assets_too_large", "作业累计上传资源总大小超过 300 MiB 上限。", status=413)

        if asset_row.target_public_id and asset_row.actual_sha256 == actual_sha256:
            if manifest is not None:
                image = CustomImage.objects.filter(public_id=asset_row.target_public_id).first()
                _verify_private_import_image(job, asset_row, image, read=True)
            return asset_row

        if asset_row.media_type == "image":
            ImageModel = get_image_model()
            collection = resolve_upload_collection_for_actor(actor, ImageModel)
            ImageForm = get_image_form(ImageModel)
            form = ImageForm(
                data={"title": asset_row.filename[:120], "collection": str(collection.pk)},
                files={"file": uploaded_file},
                user=actor,
            )
            if not form.is_valid():
                raise ImportServiceError("invalid_image", f"图片校验失败: {form.errors.as_json()}", status=422)
            media_obj = form.save(commit=False)
            media_obj.uploaded_by_user = actor
            media_obj.visibility = VisibilityChoices.RESTRICTED
            if manifest is not None:
                _require_current_html_embed_writer(actor)
                ext = PurePosixPath(uploaded_file.name).suffix.lower()
                media_obj._private_upload_key = f"p/o/{job.job_id.hex}/{media_obj.public_id.hex}{ext}"
            media_obj.save()
            object_key = getattr(media_obj.file, "name", "") or ""
        else:
            collection = resolve_upload_collection_for_actor(actor, CustomDocument)
            DocumentForm = get_document_form(CustomDocument)
            form = DocumentForm(
                data={"title": asset_row.filename[:120], "collection": str(collection.pk)},
                files={"file": uploaded_file},
                user=actor,
            )
            if not form.is_valid():
                raise ImportServiceError("invalid_document", f"文档校验失败: {form.errors.as_json()}", status=422)
            media_obj = form.save(commit=False)
            media_obj.uploaded_by_user = actor
            media_obj.visibility = VisibilityChoices.RESTRICTED
            media_obj.save()
            object_key = getattr(media_obj.file, "name", "") or ""

        asset_row.actual_size = actual_size
        asset_row.actual_sha256 = actual_sha256
        asset_row.object_key = object_key[:512]
        asset_row.target_public_id = media_obj.public_id
        asset_row.uploaded_at = timezone.now()
        asset_row.save()

        pending = ImportAsset.objects.filter(job=job, target_public_id__isnull=True).exists()
        if not pending:
            job.status = ImportJobStatus.READY
            job.save(update_fields=["status", "updated_at"])
        return asset_row


def _generate_unique_child_slug(parent_page: Page, title: str, slug_hint: str) -> str:
    base = slugify(slug_hint or title, allow_unicode=True)[:220].strip("-")
    if not base:
        base = f"draft-{uuid.uuid4().hex[:8]}"
    existing_slugs = set(
        Page.objects.filter(
            path__startswith=parent_page.path,
            depth=parent_page.depth + 1,
        ).values_list("slug", flat=True)
    )
    if base not in existing_slugs:
        return base
    idx = 2
    while f"{base}-{idx}" in existing_slugs:
        idx += 1
    return f"{base}-{idx}"[:255]


def _resolve_job_media_objects(actor, job: ImportJob, trial_manifest=None) -> tuple[dict[str, Any], dict[str, tuple[str, str]]]:
    if trial_manifest == {}:
        if job.assets.exists():
            _reject_html_embed_media()
        return {}, {}
    assets = list(job.assets.all().order_by("id"))
    if trial_manifest is not None:
        if {row.asset_key for row in assets} != trial_manifest.keys():
            _reject_html_embed_media()
        for row in assets:
            _validate_trial_asset_row(row, trial_manifest.get(row.asset_key))
            if row.target_public_id and (row.actual_size != row.expected_size or row.actual_sha256 != row.expected_sha256):
                _reject_html_embed_media()
    missing = [a.asset_key for a in assets if not a.target_public_id]
    if missing:
        raise ImportServiceError(
            "assets_incomplete",
            f"尚有未上传完成的媒体资源：{', '.join(missing)}",
            status=422,
        )
    img_ids = [a.target_public_id for a in assets if a.media_type == "image"]
    doc_ids = [a.target_public_id for a in assets if a.media_type == "document"]
    production_scope = (job.payload_json or {}).get(_PRODUCTION_SCOPE_KEY)
    if production_scope and (
        [row.asset_key for row in assets] != list(trial_manifest)
        or len(set(img_ids)) != len(img_ids)
    ):
        _reject_html_embed_media()
    img_map = {img.public_id: img for img in CustomImage.objects.filter(public_id__in=img_ids)}
    doc_map = {doc.public_id: doc for doc in CustomDocument.objects.filter(public_id__in=doc_ids)}

    img_policy = policy_registry.get_by_type(CustomImage)
    doc_policy = policy_registry.get_by_type(CustomDocument)

    resolved_objs: dict[str, Any] = {}
    link_replacements: dict[str, tuple[str, str]] = {}
    for a in assets:
        if a.media_type == "image":
            obj = img_map.get(a.target_public_id)
            if not obj or not img_policy.user_has_permission_for_instance(actor, "choose", obj):
                raise ImportServiceError("asset_permission_denied", f"无权选用图片资源: {a.asset_key}", status=403)
            if trial_manifest is not None:
                _verify_private_import_image(job, a, obj)
            if production_scope and (
                not a.is_staging or not a.object_key or obj.file.name != a.object_key
                or obj.uploaded_by_user_id != actor.pk or obj.visibility != VisibilityChoices.RESTRICTED
            ):
                _reject_html_embed_media()
            resolved_objs[a.asset_key] = obj
            link_replacements[a.asset_key] = ("image", str(obj.public_id))
        else:
            obj = doc_map.get(a.target_public_id)
            if not obj or not doc_policy.user_has_permission_for_instance(actor, "choose", obj):
                raise ImportServiceError("asset_permission_denied", f"无权选用文档资源: {a.asset_key}", status=403)
            resolved_objs[a.asset_key] = obj
            link_replacements[a.asset_key] = ("document", str(obj.public_id))
    return resolved_objs, link_replacements


def _commit_result_payload(job, *, preview=False):
    page_id = job.result_page_id
    url = reverse("wagtailadmin_pages:view_draft" if preview else "wagtailadmin_pages:edit", args=[page_id])
    return {
        "job_id": str(job.job_id),
        "page_id": page_id,
        "revision_id": job.result_revision_id,
        # Existing clients use edit_url; a production trial can only be previewed.
        "edit_url": url,
        **({"preview_url": url} if preview else {}),
        "status": "draft_created",
    }


def _production_commit_replay(job, actor, parent_page, scope):
    page = Page.objects.filter(id=job.result_page_id).first()
    if not (
        page and not page.live and not page.alias_of_id and job.result_revision_id
        and page.depth == parent_page.depth + 1 and page.path.startswith(parent_page.path)
        and page.title == scope["title"] and page.slug == scope["slug"]
        and page.specific.permissions_for_user(actor).can_edit()
    ):
        raise ImportServiceError("permission_denied", "原生产草稿已不符合导入范围。", status=403)
    return _commit_result_payload(job, preview=True)


@sensitive_variables()
def commit_import_job(*, actor, site: Site, job_id: uuid.UUID) -> dict[str, Any]:
    """
    提交导入作业创建未发布草稿：
    1. 锁外准备内容并写入 MongoDB 不可变版本（使用稳定幂等 operation_id）；
    2. 在 ContentMutationGuard -> ImportJob 行锁 -> 页面树锁序内原子建草稿、登记引用并签发回执。
    """
    job = ImportJob.objects.filter(job_id=job_id).first()
    _check_job_owner(job, actor, site)

    adapter = get_import_adapter(job.type_key)
    payload = job.payload_json or {}
    raw_markdown = payload.get("markdown", "")
    html_embeds, manifest = _verify_html_embed_job(actor=actor, job=job, adapter=adapter)
    production_scope = payload.get(_PRODUCTION_SCOPE_KEY)
    if html_embeds:
        # A previously issued token/job is not authority to write a Mongo version.
        parent_page = validate_import_target_parent(actor, job.parent_page_id, resolve_model_from_label(adapter.model_label), site)
        _require_current_html_embed_writer(actor)
        _require_private_import_storage(production=bool(production_scope), force_probe=True)

    if job.status == ImportJobStatus.DRAFT_CREATED and job.result_page_id:
        if production_scope:
            return _production_commit_replay(job, actor, parent_page, production_scope)
        page_obj = Page.objects.filter(id=job.result_page_id).first()
        if page_obj and page_obj.specific.permissions_for_user(actor).can_edit():
            return {
                "job_id": str(job.job_id),
                "page_id": job.result_page_id,
                "revision_id": job.result_revision_id,
                "edit_url": reverse("wagtailadmin_pages:edit", args=[job.result_page_id]),
                "status": "draft_created",
            }
        raise ImportServiceError("permission_denied", "当前账号已失去该草稿编辑权限。", status=403)

    if html_embeds:
        _check_asset_upload_status(job)
    elif job.expires_at <= timezone.now():
        raise ImportServiceError("job_expired", "导入作业已过期，请重新预检创建。", status=409)

    if not adapter:
        raise ImportServiceError("unknown_type_key", f"页面类型不可用: {job.type_key}", status=422)

    if production_scope:
        _reject_duplicate_production_draft(parent_page, production_scope)

    # 锁外预备资产替换与 MongoDB 写入
    resolved_objs, link_replacements = _resolve_job_media_objects(actor, job, manifest if html_embeds else None)
    draft_spec, _ = _parse_and_normalize_spec(
        adapter=adapter,
        raw_markdown=raw_markdown,
        source_name=payload.get("source_name", job.source_name) if html_embeds else job.source_name,
        edits=payload.get("edits") or {},
        frozen_today_iso=payload.get("frozen_today"),
        link_replacements=link_replacements,
        html_embeds=html_embeds,
    )
    if production_scope:
        _validate_production_identity(draft_spec, production_scope)

    temp_page = adapter.build(draft_spec, resolved_objs)
    _stabilize_stream_block_ids(temp_page, job.job_id)
    prepared_body = None
    if html_embeds:
        _validate_html_embed_refs(draft_spec, manifest.values(), require_complete=True)
        if not callable(getattr(temp_page, "interactive_html_write_as", None)):
            raise ImportServiceError("html_embed_unsupported", "目标页面未装配试导写入权限校验。")
        # Wagtail can drop unrecognised StreamField types during to_python().
        # Verify what will actually be stored, before even writing the intro.
        body = getattr(temp_page, "body", None)
        prepared_body = body.get_prep_value() if hasattr(body, "get_prep_value") else []
        relevant = {"markdown", "interactive_html"} if manifest else {"interactive_html"}
        expected = [(entry["type"], entry["value"]) for entry in draft_spec.stream_blocks if entry["type"] in relevant]
        actual = [(entry["type"], entry["value"]) for entry in prepared_body if entry["type"] in relevant]
        if actual != expected:
            raise ImportServiceError("html_embed_unsupported", "目标页面未能完整保留试导正文积木。")
        _verify_html_embed_job(actor=actor, job=job, adapter=adapter)
        validate_import_target_parent(actor, job.parent_page_id, resolve_model_from_label(adapter.model_label), site)
        _require_current_html_embed_writer(actor)
    mongo_pointers = []
    store = None
    try:
        store = MongoContentStore()
        if hasattr(temp_page, "intro") and getattr(temp_page, "intro", None):
            intro_val = temp_page.intro.get_prep_value() if hasattr(temp_page.intro, "get_prep_value") else list(temp_page.intro)
            if intro_val:
                mongo_pointers.append(
                    store.save_field_version(
                        document_uuid=job.document_uuid,
                        field_name="intro",
                        payload=intro_val,
                        model_label=adapter.model_label,
                        operation_id=f"import:{job.job_id}:intro",
                    )
                )
        if hasattr(temp_page, "body") and getattr(temp_page, "body", None):
            body_val = prepared_body if html_embeds else (
                temp_page.body.get_prep_value() if hasattr(temp_page.body, "get_prep_value") else list(temp_page.body)
            )
            if body_val:
                mongo_pointers.append(
                    store.save_field_version(
                        document_uuid=job.document_uuid,
                        field_name="body",
                        payload=body_val,
                        model_label=adapter.model_label,
                        operation_id=f"import:{job.job_id}:body",
                    )
                )
    finally:
        if store:
            store.close()

    target_model = resolve_model_from_label(adapter.model_label)

    # 统一锁序：ContentMutationGuard -> ImportJob 行锁 -> 父页树与资产
    with content_mutation_guard(timeout_seconds=5):
        with transaction.atomic():
            locked_job = ImportJob.objects.select_for_update().get(pk=job.pk)
            if html_embeds:
                _check_job_owner(locked_job, actor, site)
                locked_embeds, locked_manifest = _verify_html_embed_job(actor=actor, job=locked_job, adapter=adapter)
                if (
                    not locked_embeds or locked_job.input_digest != job.input_digest
                    or locked_job.payload_json != payload or locked_job.document_uuid != job.document_uuid
                ):
                    raise ImportServiceError("plan_input_changed", "冻结的导入内容已变化，请重新预检。", status=409)
                _require_current_html_embed_writer(actor, lock=bool(production_scope))
            if production_scope:
                parent_page = validate_import_target_parent(actor, locked_job.parent_page_id, target_model, site)
            if locked_job.status == ImportJobStatus.DRAFT_CREATED and locked_job.result_page_id:
                if production_scope:
                    return _production_commit_replay(locked_job, actor, parent_page, production_scope)
                return {
                    "job_id": str(locked_job.job_id),
                    "page_id": locked_job.result_page_id,
                    "revision_id": locked_job.result_revision_id,
                    "edit_url": reverse("wagtailadmin_pages:edit", args=[locked_job.result_page_id]),
                    "status": "draft_created",
                }

            if production_scope:
                _reject_duplicate_production_draft(parent_page, production_scope)
            else:
                parent_page = validate_import_target_parent(actor, locked_job.parent_page_id, target_model, site)
            explicit_author_ids, _ = _resolve_explicit_author_ids(
                actor=actor,
                parent_page=parent_page,
                target_model=target_model,
                edits=payload.get("edits") or {},
            )
            if html_embeds:
                _check_asset_upload_status(locked_job)
            resolved_objs_in_lock, current_replacements = _resolve_job_media_objects(
                actor, locked_job, locked_manifest if html_embeds else None,
            )
            if html_embeds and current_replacements != link_replacements:
                raise ImportServiceError("plan_input_changed", "试导图片记录已变化，请重新检查作业。", status=409)
            page = adapter.build(draft_spec, resolved_objs_in_lock)
            _stabilize_stream_block_ids(page, locked_job.job_id)
            page.document_uuid = locked_job.document_uuid
            page.owner = actor
            page.live = False
            page.has_unpublished_changes = True
            if production_scope and page.title != production_scope["title"]:
                _deny_production_scope()
            page.slug = (production_scope["slug"] if production_scope
                         else _generate_unique_child_slug(parent_page, page.title, draft_spec.slug_hint))

            # Grant production write access only to the validated Wagtail draft
            # writes, not to preflight, uploads or any other admin save path.
            from media_library.references import bind_private_import_images
            with (
                interactive_html.production_interactive_html_import_scope() if production_scope else nullcontext(),
                bind_private_import_images(page, locked_job.job_id, resolved_objs_in_lock.values())
                if html_embeds and locked_manifest else nullcontext(),
            ):
                # add_child() saves the model before save_revision() can bind its user.
                with page.interactive_html_write_as(actor) if html_embeds else nullcontext():
                    parent_page.add_child(instance=page)
                    # 显式作者绑定优先（仅非受限角色允许）；否则受限作者自动绑定本人名片，超管/主编默认留空。
                    from content_lifecycle.permissions import user_is_restricted_author_for_page
                    bound_person = False
                    if explicit_author_ids:
                        bound_person = _bind_explicit_authors(page, explicit_author_ids)
                    elif user_is_restricted_author_for_page(actor, parent_page):
                        bound_person = bind_linked_person_for_page_owner(page)
                    has_tags = bool(draft_spec.tags and hasattr(page, "tags"))
                    if has_tags:
                        page.tags.set(list(draft_spec.tags))
                    if bound_person or has_tags:
                        page.save(clean=False)

                page._prepared_external_pointers = mongo_pointers
                try:
                    revision = page.save_revision(user=actor, log_action=True)
                finally:
                    page._prepared_external_pointers = None

            if not html_embeds or manifest:
                ImportAsset.objects.filter(job=locked_job).update(is_staging=False)
            locked_job.status = ImportJobStatus.DRAFT_CREATED
            locked_job.result_page_id = page.id
            locked_job.result_revision_id = revision.id
            locked_job.save(update_fields=["status", "result_page_id", "result_revision_id", "updated_at"])

            result_payload = _commit_result_payload(locked_job, preview=bool(production_scope))
            OperationResult.objects.get_or_create(
                operation_id=f"markdown_import:{locked_job.job_id}",
                defaults={
                    "actor_id": actor.pk,
                    "action": "markdown_import.commit",
                    "page_id": page.id,
                    "input_hash": locked_job.input_digest,
                    "result_json": result_payload,
                },
            )
            return result_payload
