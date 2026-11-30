"""
Wagtail 后台“Markdown 导入工具与令牌”管理入口。
创作者可在此生成一次性桌面配对码、创建短期导入 Token 或一键吊销旧令牌。
"""

from pathlib import Path
import re

from django.conf import settings
from django.contrib import messages
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from wagtail import hooks
from wagtail.admin.auth import require_admin_access
from wagtail.admin.menu import MenuItem

from .auth import issue_import_token, issue_pair_code, resolve_request_site
from .models import MarkdownImportToken
from .views import build_userscript_http_response

_USERSCRIPT_VERSION_RE = re.compile(r"^//\s*@version\s+([^\s]+)", re.MULTILINE)
_USERSCRIPT_MATCH_RE = re.compile(r"^//\s*@match\s+", re.MULTILINE)


def _userscript_file_path() -> Path:
    return Path(settings.BASE_DIR) / "tools" / "userscript" / "myblog_markdown_importer.user.js"


def _read_userscript_meta() -> dict[str, object]:
    script_path = _userscript_file_path()
    if not script_path.is_file():
        return {"available": False, "version": "", "match_count": 0}
    text = script_path.read_text(encoding="utf-8")
    m_ver = _USERSCRIPT_VERSION_RE.search(text)
    match_count = len(_USERSCRIPT_MATCH_RE.findall(text))
    return {
        "available": True,
        "version": m_ver.group(1) if m_ver else "1.0.0",
        "match_count": match_count,
    }


@never_cache
@require_GET
@require_admin_access
def admin_userscript_download_view(request):
    """后台登录态镜像入口（复用统一响应构建器，保持旧路径兼容）。"""
    return build_userscript_http_response(request)


@require_admin_access
def admin_import_tokens_view(request):
    site = resolve_request_site(request)
    issued_pair_code = None
    issued_token_plaintext = None

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "create_pair_code":
            _, issued_pair_code = issue_pair_code(user=request.user, site=site)
            messages.success(request, "已生成 10 分钟一次性桌面配对码，请在导入客户端粘贴使用。")
        elif action == "create_token":
            name = (request.POST.get("name") or "本地导入客户端").strip()
            _, issued_token_plaintext = issue_import_token(user=request.user, site=site, name=name)
            messages.success(request, "已签发导入令牌（仅本次展示明文，请立即复制保存）。")
        elif action == "revoke_token":
            token_id = request.POST.get("token_id")
            updated = MarkdownImportToken.objects.filter(
                pk=token_id,
                user=request.user,
                revoked_at__isnull=True,
            ).update(is_active=False, revoked_at=timezone.now())
            if updated:
                messages.success(request, "已吊销选定导入令牌。")
            return redirect("markdown_import_admin_tokens")

    tokens = MarkdownImportToken.objects.filter(user=request.user, site=site).order_by("-created_at")[:30]
    userscript_meta = _read_userscript_meta()
    userscript_public_path = reverse("markdown_import:userscript_public")
    return render(
        request,
        "markdown_import/admin_tokens.html",
        {
            "site": site,
            "tokens": tokens,
            "issued_pair_code": issued_pair_code,
            "issued_token_plaintext": issued_token_plaintext,
            "userscript_meta": userscript_meta,
            "userscript_url": reverse("markdown_import_admin_userscript"),
            "userscript_public_url": request.build_absolute_uri(userscript_public_path),
        },
    )


@hooks.register("register_admin_urls")
def register_markdown_import_admin_urls():
    return [
        path(
            "markdown-import/tokens/",
            admin_import_tokens_view,
            name="markdown_import_admin_tokens",
        ),
        path(
            "markdown-import/userscript/myblog_markdown_importer.user.js",
            admin_userscript_download_view,
            name="markdown_import_admin_userscript",
        ),
    ]


@hooks.register("register_admin_menu_item")
def register_markdown_import_menu_item():
    return MenuItem(
        "Markdown 导入令牌",
        reverse("markdown_import_admin_tokens"),
        icon_name="upload",
        order=650,
    )
