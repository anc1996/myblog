"""只接受逐份审核的离线交互 HTML；不要与普通 HTML 代码块共用。"""

import os
import re
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256

from django.conf import settings
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe
from wagtail import blocks

from content_blocks.contracts import BlockRenderResult, BlockTextExtraction, BlockValidationResult


MAX_HTML_SOURCE_BYTES = 128 * 1024
# 只登记经独立审核的整份 UTF-8 文档摘要（换行统一为 LF），不是文件名或用户权限。
APPROVED_HTML_SHA256: frozenset[str] = frozenset({
    "6d19a50c90d36c0997d85b394eed8d96e36909f0a6872d19bc8f1bbda38f3e48",
    "abac12513f26a3e84162391049d80c505f258735fb4870ca59a1d295c1f7af66",  # 例题10
    "e95de8de5fa026a8bf82f4c25b668ae428340444bac0f65304a405a5dbd44137",  # 2025_3d_11.html
    "391a9ae904a11ec4e4fb428554a197b909613df691369df94c9ddab23637a2c2",  # 2025_3d_12.html
    "2838e4b42b843deac346427c3e8d7ae30fec7a060ff366db23ad2048703fa41f",  # 2020_3d_13.html
    "7d0aee911416de695abd07e932d0f87e029ff5d2761d57663b1cc9f78d8952f5",  # 2021_3d_14.html
    "e70b0a1c5011d7fc1269630bd192471abf153e20d4c74d60fc7563a2a8d469d6",  # 2024_3d_15.html
    "789c74f28e2ede456795ef58d676471bf24f327893aa2fb79aee14d0e4f3b9ab",  # 2025_zhengfangti_3d.html
    "ebac7fe5a8d7f78c79cf4025d3c40d606cf6d5f7d3596d5e6f211875e03dfd44",  # 2025_yuanzhu_3d.html
    "921bd7a12b7e670f41a8d0950c7d577b11d91de1abd2c8f42e48415055ecae64",  # 3d_16.html
    "fd5b52a16b471625fac18dcd9023737a4fddb9d6168a934f3e2ee553d0487003",  # 3d_17.html
    "9896aa927bafef04affac174f2eabd95da904936ba24ca048186e101a269751b",  # 3d_18.html
    "271ab2025f9053cd8bf44a6d79f22afe9e7f97abd5a4ff7558b78c116f7018f3",  # 3d_2024_21.html
    "cd7e87d83ad8fa61b510d5e7c8e4fad0c27a6f91a9292385047d7bbaca3bc1fc",  # 3d_2024_22.html
    "170754e965accf38d78765e24d732a0e91ecd41ea2c19df2af77aee68e909107",  # 3d_2024_23.html
    "4845037b571dde3a8e3d562163becdbe70f9912fb70cc1468b5eb8256a75cea7",  # 3d_2023_27.html
    "fbb4db0ee6817565f6c719837f010dde497c272aecdf269ae5a207612edac9ba",  # 3d_2023_28.html
    "30aac874595c006bf022885028b715dcf38cea3d56051f668d91672fea1a22d9",  # 3d_2024_30.html
    "33c01e1137ce1ddadb18847e32a8ecc926d345839304e04c430778170e4df844",  # 3d_2024_31.html
})


_PRODUCTION_IMPORT_SCOPE = ContextVar("production_interactive_html_import_scope", default=False)


def _enabled_flag(name):
    flag = getattr(settings, name, os.environ.get(name))
    return flag is True or isinstance(flag, str) and flag.strip().lower() in {"1", "true", "yes", "on"}


def production_interactive_html_draft_enabled():
    return settings.DEBUG is False and _enabled_flag("MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED")


def interactive_html_public_enabled():
    """Explicit opt-in for publishing and publicly rendering approved interactive HTML."""
    return _enabled_flag("MYBLOG_HTML_EMBED_PUBLIC_ENABLED")


def interactive_html_dev_trial_enabled():
    return settings.DEBUG is True and _enabled_flag("MYBLOG_HTML_EMBED_IMPORT_ENABLED")


def interactive_html_trial_enabled():
    return interactive_html_dev_trial_enabled() or production_interactive_html_draft_enabled()


@contextmanager
def production_interactive_html_import_scope():
    """Only the approved import commit may enter this process-local scope."""
    token = _PRODUCTION_IMPORT_SCOPE.set(True)
    try:
        yield
    finally:
        _PRODUCTION_IMPORT_SCOPE.reset(token)


def in_production_interactive_html_import_scope():
    return _PRODUCTION_IMPORT_SCOPE.get()


def is_interactive_html_superuser(user):
    return bool(
        getattr(user, "pk", None)
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
        and getattr(user, "is_superuser", False)
    )

# 约定显式的文档壳，确保插入点是 HTML 解析器看到的第一个 head；
# 这不是通用 HTML 校验器，壳内的内容仍须由整份文档的审核保证。
_DOCUMENT_START = re.compile(
    r'<!doctype html>[ \t\n]*<html(?:[ \t\n]+(?:lang|dir)="[a-z0-9-]+")*'
    r"[ \t\n]*>[ \t\n]*<head[ \t\n]*>",
    re.IGNORECASE | re.ASCII,
)
_DOCUMENT_END = re.compile(r"</body>[ \t\n]*</html>[ \t\n]*\Z", re.IGNORECASE | re.ASCII)

# 仅在整份文档摘要匹配后允许内联 script/style，不允许网络子资源、内联事件处理器或 eval。
# CSP 不禁止 iframe 自身导航；审核必须排除跳转/外链，并且模板必须使用不带
# allow-same-origin 的 sandbox，且对 frame_document 和 source 保持自动转义。
_CSP_META = (
    '<meta http-equiv="Content-Security-Policy" content="'
    "default-src 'none'; script-src 'unsafe-inline'; script-src-attr 'none'; "
    "style-src 'unsafe-inline'; base-uri 'none'; form-action 'none';"
    '">'
)

_SAFE_RUNTIME_PREFIX_RE = re.compile(
    r"^https?://[A-Za-z0-9.\-:]+/[A-Za-z0-9._/\-]*/$",
    re.ASCII,
)


def resolve_interactive_html_runtime_prefix(request=None) -> str:
    """Resolve an optional read-only runtime URL prefix for sandboxed iframes (fail-closed)."""
    raw = getattr(settings, "MYBLOG_HTML_EMBED_RUNTIME_URL", None)
    if raw is None:
        raw = os.environ.get("MYBLOG_HTML_EMBED_RUNTIME_URL", "")
    if not isinstance(raw, str):
        return ""
    candidate = raw.strip()
    if not candidate:
        return ""
    if candidate.startswith("/") and not candidate.startswith("//"):
        if request is None or not hasattr(request, "build_absolute_uri"):
            return ""
        candidate = request.build_absolute_uri(candidate)
    if not candidate.endswith("/"):
        candidate += "/"
    if not _SAFE_RUNTIME_PREFIX_RE.fullmatch(candidate):
        return ""
    return candidate


def build_interactive_html_csp_meta(request=None) -> str:
    prefix = resolve_interactive_html_runtime_prefix(request=request)
    if not prefix:
        return _CSP_META
    return (
        '<meta http-equiv="Content-Security-Policy" content="'
        f"default-src 'none'; script-src 'unsafe-inline' {prefix}; script-src-attr 'none'; "
        f"style-src 'unsafe-inline' {prefix}; img-src data: blob: {prefix}; font-src {prefix}; "
        "connect-src 'none'; base-uri 'none'; form-action 'none';"
        '">'
    )


def _plain_text(value: object) -> str:
    # str(SafeString) 仍是 SafeString；明确取普通 str，让模板负责转义。
    return str.__str__(value) if isinstance(value, str) else ""


class InteractiveHTMLSourceError(ValidationError):
    def __init__(self, message: str, *, code: str, size_bytes: int = 0):
        super().__init__(message, code=code)
        self.size_bytes = size_bytes


@dataclass(frozen=True)
class ApprovedInteractiveHTMLPreview:
    source: str
    size_bytes: int
    frame_document: str


def _approved_source(value: object) -> tuple[str, int, int]:
    source = _plain_text(value)
    if not source:
        raise InteractiveHTMLSourceError("请输入经过审核的完整 HTML 文档。", code="empty_source")
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    try:
        encoded = source.encode("utf-8")
    except UnicodeEncodeError as exc:
        # 孤立代理字符无法编码为 UTF-8，没有可报告的 UTF-8 字节数。
        raise InteractiveHTMLSourceError("HTML 源码必须是有效的 UTF-8 文本。", code="invalid_utf8") from exc
    size_bytes = len(encoded)
    if size_bytes > MAX_HTML_SOURCE_BYTES:
        raise InteractiveHTMLSourceError(
            "HTML 源码不能超过 128 KiB。", code="source_too_large", size_bytes=size_bytes,
        )
    head = _DOCUMENT_START.match(source)
    if not head or not _DOCUMENT_END.search(source, head.end()) or "\x00" in source:
        raise InteractiveHTMLSourceError(
            "HTML 源码必须包含完整的文档结构。", code="invalid_structure", size_bytes=size_bytes,
        )
    if sha256(encoded).hexdigest() not in APPROVED_HTML_SHA256:
        raise InteractiveHTMLSourceError(
            "此版本的 HTML 源码尚未审核通过。", code="unapproved_source", size_bytes=size_bytes,
        )
    return source, head.end(), size_bytes


def build_approved_interactive_html_preview(value: object, *, request=None) -> ApprovedInteractiveHTMLPreview:
    """构建审核通过的 srcdoc；调用方负责权限控制和 iframe 沙箱。"""
    source, head_end, size_bytes = _approved_source(value)
    csp_meta = build_interactive_html_csp_meta(request=request)
    return ApprovedInteractiveHTMLPreview(
        source=source,
        size_bytes=size_bytes,
        frame_document=source[:head_end] + csp_meta + source[head_end:],
    )


class CustomInteractiveHTMLBlock(blocks.StructBlock):
    type_name = "interactive_html"
    schema_version = 1
    is_previewable = False

    title = blocks.CharBlock(required=False, max_length=120, label="标题")
    caption = blocks.TextBlock(required=False, label="静态说明")
    html_source = blocks.TextBlock(
        rows=8, label="经审核的 HTML 源码", help_text="完整文档，最多 128 KiB。",
        search_index=False,
    )
    show_source = blocks.BooleanBlock(required=False, default=False, label="显示源码")

    class Meta:
        icon = "code"
        label = "交互式 HTML"

    def __init__(self, local_blocks=None, **kwargs):
        super().__init__(local_blocks=local_blocks, **kwargs)
        from content_blocks.widgets import InteractiveHTMLSplitWidget

        # 只替换后台表单控件，不改变 StreamField 的序列化定义。
        if "html_source" in self.child_blocks:
            field = self.child_blocks["html_source"]
            field.field_options["widget"] = InteractiveHTMLSplitWidget(attrs={"rows": field.rows})

    def clean(self, value):
        # 草稿调用的也是 clean；信任检查不能跟随 Wagtail 的必填校验延迟。
        try:
            source, _, _ = _approved_source(value.get("html_source"))
        except ValidationError as exc:
            raise blocks.StructBlockValidationError(block_errors={"html_source": exc}) from exc
        cleaned = super().clean(value)
        # Wagtail TextBlock 的表单清理会去掉两端空白；源码只允许规范化换行。
        cleaned["html_source"] = source
        return cleaned

    def validate_value(self, value, context=None) -> BlockValidationResult:
        fields = value if isinstance(value, Mapping) else {}
        try:
            _approved_source(fields.get("html_source"))
        except ValidationError as exc:
            return BlockValidationResult(is_valid=False, errors=exc.messages)
        return BlockValidationResult(is_valid=True)

    def render_clean(self, value, context=None) -> BlockRenderResult:
        fields = value if isinstance(value, Mapping) else {}
        source = document = ""
        request = context.get("request") if context is not None else None
        can_render = interactive_html_public_enabled() or (
            interactive_html_trial_enabled()
            and getattr(request, "is_preview", False)
            and is_interactive_html_superuser(getattr(request, "user", None))
        )
        if can_render:
            try:
                preview = build_approved_interactive_html_preview(fields.get("html_source"), request=request)
            except InteractiveHTMLSourceError:
                pass  # 旧修订未必走过 clean；降级时不传出任何源码。
            else:
                document = preview.frame_document
                if fields.get("show_source") is True:
                    source = preview.source

        html = render_to_string(
            "content_blocks/interactive_html.html",
            {
                "title": _plain_text(fields.get("title")),
                "caption": _plain_text(fields.get("caption")),
                "frame_document": document,
                "source": source,
            },
        )
        return BlockRenderResult(html=html)

    def render_basic(self, value, context=None):
        return mark_safe(self.render_clean(value, context).html)

    def extract_text(self, value) -> BlockTextExtraction:
        fields = value if isinstance(value, Mapping) else {}
        segments = [
            text for key in ("title", "caption") if (text := _plain_text(fields.get(key)).strip())
        ]
        return BlockTextExtraction(plain_text="\n".join(segments), logical_segments=segments)

    def extract_media_refs(self, value, path="") -> list:
        return []
