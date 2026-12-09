"""
自定义代码块 (CustomCodeBlock)。

一个 Block 两种模式：
1. 展示模式 (display): 语法高亮、行号、一键复制、超长折叠；
2. 运行模式 (runner): 纯浏览器三层隔离沙箱演练场（支持 Python / JavaScript / HTML），
   前台可临时编辑试跑、后台可边写边验证；严禁在服务器端执行任何不受信代码（严格满足 AC-13）。
"""

import html
import urllib.parse
from typing import Any
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.safestring import mark_safe
from wagtail import blocks
import pygments
from pygments.lexers import get_lexer_by_name, TextLexer
from pygments.formatters import HtmlFormatter

from content_blocks.code_runner import (
    CODE_RUNNER_MAX_CODE_BYTES,
    RUNNABLE_LANGUAGES,
    resolve_ace_base_url,
)
from content_blocks.contracts import (
    BlockContract,
    BlockValidationResult,
    BlockRenderResult,
    BlockTextExtraction,
    MediaReference,
)
from content_blocks.sanitizer import sanitize_html


def highlight_code(raw_code: str, lang: str = "text") -> str:
    """使用 Pygments 生成语法高亮 HTML 片段"""
    if not raw_code:
        return ""
    try:
        lexer = get_lexer_by_name(lang, stripall=True)
    except Exception:
        lexer = TextLexer(stripall=True)
    formatter = HtmlFormatter(nowrap=True, classprefix="hl-")
    return pygments.highlight(raw_code, lexer, formatter)


LANGUAGE_CHOICES = [
    ("python", "Python"),
    ("javascript", "JavaScript"),
    ("typescript", "TypeScript"),
    ("html", "HTML"),
    ("css", "CSS"),
    ("bash", "Bash / Shell"),
    ("sql", "SQL / PostgreSQL"),
    ("json", "JSON"),
    ("yaml", "YAML"),
    ("rust", "Rust"),
    ("go", "Go"),
    ("cpp", "C / C++"),
    ("markdown", "Markdown"),
    ("text", "纯文本 Plain Text"),
]

LANGUAGE_LABEL_MAP = dict(LANGUAGE_CHOICES)

# 历史迁移已冻结以下选项文案，严禁直接修改标签文本以免触发无意义的 AlterField 迁移；
# 后台增强提示由 widgets/code_split.html 与 admin-code-runner.js 呈现。
MODE_CHOICES = [
    ("display", "展示模式（高亮与行号）"),
    ("runner", "运行模式（首期仅界面协议，不执行未授权代码）"),
]


class CustomCodeBlock(blocks.StructBlock):
    type_name = "code"
    schema_version = 1

    title = blocks.CharBlock(required=False, max_length=120, label="代码标题 / 文件名", help_text="例如 main.py")
    language = blocks.ChoiceBlock(choices=LANGUAGE_CHOICES, default="python", label="编程语言")
    code = blocks.TextBlock(label="代码内容", rows=8)
    mode = blocks.ChoiceBlock(choices=MODE_CHOICES, default="display", label="运行模式")

    class Meta:
        icon = "code"
        label = "代码块"
        form_template = "content_blocks/widgets/code_split.html"

    def get_form_context(self, value, prefix="", errors=None):
        context = super().get_form_context(value, prefix=prefix, errors=errors)
        context["sandbox_js_url"] = reverse("content_blocks_code_runner_sandbox_js")
        context["sandbox_py_url"] = reverse("content_blocks_code_runner_sandbox_py")
        context["ace_base_url"] = resolve_ace_base_url()
        context["runnable_languages"] = ",".join(sorted(RUNNABLE_LANGUAGES))
        context["max_code_bytes"] = CODE_RUNNER_MAX_CODE_BYTES
        return context

    def validate_value(self, value: Any, context: Any = None) -> BlockValidationResult:
        if not value or not value.get("code"):
            return BlockValidationResult(is_valid=False, errors=["代码内容不能为空"])
        return BlockValidationResult(is_valid=True)

    def render_clean(self, value: Any, context: Any = None) -> BlockRenderResult:
        if not value or not value.get("code"):
            return BlockRenderResult(html="", is_safe=True)

        raw_title = value.get("title")
        title = str.__str__(raw_title) if isinstance(raw_title, str) else ""
        # 显式转普通 str，避免 SafeString 绕过模板自动转义
        raw_code = str.__str__(value.get("code")) if isinstance(value.get("code"), str) else ""
        lang_raw = (value.get("language") or "text").strip().lower()
        lang = lang_raw if lang_raw in LANGUAGE_LABEL_MAP else "text"
        mode = value.get("mode") or "display"

        highlighted_code = highlight_code(raw_code, lang)

        safe_title = html.escape(title)
        encoded_code = urllib.parse.quote(raw_code)
        if mode == "runner":
            # 运行模式：由受控自动转义模板渲染，不放宽 sanitizer.py 作者 HTML 白名单；
            # 静态初载预览代码片段仍经 sanitize_html 净化，源码原样自动转义，首屏绝不自动执行。
            is_runnable = lang in RUNNABLE_LANGUAGES
            code_bytes = len(raw_code.encode("utf-8"))
            exceeds_limit = code_bytes > CODE_RUNNER_MAX_CODE_BYTES
            static_preview_html = sanitize_html(
                f'<pre class="code-content"><code class="language-{html.escape(lang)}">{highlighted_code}</code></pre>'
            )
            rendered = render_to_string(
                "content_blocks/code_runner.html",
                {
                    "title": title,
                    "display_title": title or LANGUAGE_LABEL_MAP.get(lang, lang),
                    "language": lang,
                    "language_label": LANGUAGE_LABEL_MAP.get(lang, lang),
                    "raw_code": raw_code,
                    "encoded_code": encoded_code,
                    "static_preview_html": mark_safe(static_preview_html),
                    "is_runnable": is_runnable and not exceeds_limit,
                    "is_supported_language": is_runnable,
                    "exceeds_limit": exceeds_limit,
                    "sandbox_js_url": reverse("content_blocks_code_runner_sandbox_js"),
                    "sandbox_py_url": reverse("content_blocks_code_runner_sandbox_py"),
                    "ace_base_url": resolve_ace_base_url(),
                },
            )
            return BlockRenderResult(html=rendered, is_safe=True)
        else:
            # 展示模式：行号、语言与一键复制按钮
            html_output = f"""
            <div class="code-block code-block-display" data-mode="display" data-language="{lang}">
                <div class="code-header">
                    <span class="code-title">{safe_title or lang}</span>
                    <button type="button" class="copy-code-btn" data-clipboard-text="{encoded_code}">复制</button>
                </div>
                <div class="code-body"><pre class="code-content"><code class="language-{html.escape(lang)}">{highlighted_code}</code></pre></div>
            </div>
            """
            return BlockRenderResult(html=sanitize_html(html_output), is_safe=True)

    def render_basic(self, value: Any, context: Any = None):
        """Wagtail 模板原生渲染集成入口"""
        res = self.render_clean(value, context)
        return mark_safe(res.html)

    def extract_text(self, value: Any) -> BlockTextExtraction:
        if not value:
            return BlockTextExtraction(plain_text="", logical_segments=[])
        title = value.get("title") or ""
        code = value.get("code") or ""
        full_text = f"{title}\n{code}".strip()
        return BlockTextExtraction(plain_text=full_text, logical_segments=[title, code] if title else [code])

    def extract_media_refs(self, value: Any, path: str = "") -> list[MediaReference]:
        return []
