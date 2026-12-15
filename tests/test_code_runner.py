"""
第二期：公共代码演练场（Python / JavaScript / HTML）后端契约、沙箱安全头、
离线资产锁定、零迁移兼容与前后台模板/CSS 卫生测试。
"""

from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from content_blocks.blocks.code import CustomCodeBlock, MODE_CHOICES
from content_blocks.code_runner import (
    CODE_RUNNER_MAX_CODE_BYTES,
    PYODIDE_ALLOWED_FILES,
    PYODIDE_VERSION,
    SANDBOX_BOOTSTRAP_SCRIPT,
    SANDBOX_SCRIPT_SHA256,
    resolve_pyodide_runtime_prefix,
)
from content_blocks.sanitizer import ALLOWED_TAGS, sanitize_html
from scripts import sync_vendor_assets


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class CodeRunnerSandboxViewTests(SimpleTestCase):
    """核验隔离引导页 HTTP CSP、零 Set-Cookie、零用户输入反射与开发态 Pyodide 白名单。"""

    def test_sandbox_js_view_headers_and_strict_csp(self):
        url = reverse("content_blocks_code_runner_sandbox_js")
        resp = self.client.get(url + "?evil=<script>alert(1)</script>")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp["Referrer-Policy"], "no-referrer")
        self.assertEqual(resp["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(len(resp.cookies), 0)

        csp = resp["Content-Security-Policy"]
        self.assertIn("sandbox allow-scripts", csp)
        self.assertNotIn("allow-same-origin", csp)
        self.assertIn("default-src 'none'", csp)
        self.assertIn(f"'{SANDBOX_SCRIPT_SHA256}'", csp)
        self.assertIn("connect-src 'none'", csp)
        self.assertIn("worker-src blob:", csp)
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertNotIn("'unsafe-eval'", csp)
        self.assertNotIn("'unsafe-inline'", csp)

        body = resp.content.decode("utf-8")
        self.assertIn('data-runner-mode="js"', body)
        self.assertNotIn("alert(1)", body)

    def test_sandbox_py_view_headers_exact_prefix_csp_no_self(self):
        url = reverse("content_blocks_code_runner_sandbox_py")
        resp = self.client.get(url, HTTP_HOST="192.168.20.5:6060")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(len(resp.cookies), 0)

        expected_prefix = f"http://192.168.20.5:6060/embed-runtime/pyodide/{PYODIDE_VERSION}/"
        csp = resp["Content-Security-Policy"]
        self.assertIn("sandbox allow-scripts", csp)
        self.assertNotIn("allow-same-origin", csp)
        self.assertIn(f"connect-src {expected_prefix} blob:", csp)
        self.assertIn("'wasm-unsafe-eval'", csp)
        self.assertNotIn("connect-src 'self'", csp)
        self.assertNotIn("'unsafe-eval'", csp)
        self.assertNotIn("'unsafe-inline'", csp)
        self.assertIn("Host", resp.get("Vary", ""))

        body = resp.content.decode("utf-8")
        self.assertIn(f'data-pyodide-base="{expected_prefix}"', body)

    def test_sandbox_views_reject_post_method(self):
        self.assertEqual(
            self.client.post(reverse("content_blocks_code_runner_sandbox_js")).status_code,
            405,
        )
        self.assertEqual(
            self.client.post(reverse("content_blocks_code_runner_sandbox_py")).status_code,
            405,
        )

    @override_settings(MYBLOG_CODE_RUNNER_PYODIDE_URL="javascript:alert(1)")
    def test_resolve_pyodide_runtime_prefix_fail_closed_on_unsafe_url(self):
        self.assertEqual(resolve_pyodide_runtime_prefix(), "")
        resp = self.client.get(reverse("content_blocks_code_runner_sandbox_py"))
        self.assertEqual(resp.status_code, 503)

    def test_resolve_pyodide_runtime_prefix_rejects_dotdot_segments(self):
        for bad_url in (
            "/embed-runtime/pyodide/../api/",
            "/embed-runtime/pyodide/314.0.8/../../admin/",
            "http://192.168.20.5:6060/embed-runtime/pyodide/../secret/",
        ):
            with override_settings(MYBLOG_CODE_RUNNER_PYODIDE_URL=bad_url):
                self.assertEqual(resolve_pyodide_runtime_prefix(), "", f"应拒绝路径穿越前缀: {bad_url}")

    def test_sandbox_bootstrap_hardening_invariants(self):
        # JS Worker 必须在 finally 中发送 done（兼容顶层 return），空 stdin 返回空数组
        self.assertIn("finally {", SANDBOX_BOOTSTRAP_SCRIPT)
        self.assertIn("__RAW_STDIN.length ?", SANDBOX_BOOTSTRAP_SCRIPT)
        # Worker 锁定必须沿原型链递归清理
        self.assertIn("Object.getPrototypeOf(_obj)", SANDBOX_BOOTSTRAP_SCRIPT)
        # Python py_ready 必须携带 runId，异常/截断需上报 workerReset
        self.assertIn("self.postMessage({ runId, kind: 'py_ready'", SANDBOX_BOOTSTRAP_SCRIPT)
        self.assertIn("workerReset: true", SANDBOX_BOOTSTRAP_SCRIPT)

    @override_settings(DEBUG=True)
    def test_dev_pyodide_runtime_view_allowlist_and_cors(self):
        from content_blocks.code_runner import dev_pyodide_runtime_view
        from django.test import RequestFactory

        rf = RequestFactory()
        req = rf.get(f"/embed-runtime/pyodide/{PYODIDE_VERSION}/pyodide.js")
        resp = dev_pyodide_runtime_view(req, "pyodide.js")
        try:
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp["Access-Control-Allow-Origin"], "*")
            self.assertEqual(resp["Cross-Origin-Resource-Policy"], "cross-origin")
            self.assertIn("javascript", resp["Content-Type"])
        finally:
            resp.close()

        req_wasm = rf.get(f"/embed-runtime/pyodide/{PYODIDE_VERSION}/pyodide.asm.wasm")
        resp_wasm = dev_pyodide_runtime_view(req_wasm, "pyodide.asm.wasm")
        try:
            self.assertEqual(resp_wasm.status_code, 200)
            self.assertEqual(resp_wasm["Content-Type"], "application/wasm")
        finally:
            resp_wasm.close()

        from django.http import Http404

        with self.assertRaises(Http404):
            dev_pyodide_runtime_view(rf.get("/"), "../vendor.lock.json")
        with self.assertRaises(Http404):
            dev_pyodide_runtime_view(rf.get("/"), "README.md")

    @override_settings(DEBUG=False)
    def test_dev_pyodide_runtime_view_disabled_when_debug_false(self):
        from content_blocks.code_runner import dev_pyodide_runtime_view
        from django.http import Http404
        from django.test import RequestFactory

        with self.assertRaises(Http404):
            dev_pyodide_runtime_view(RequestFactory().get("/"), "pyodide.js")


class CustomCodeBlockRunnerContractTests(SimpleTestCase):
    """核验 CustomCodeBlock 运行模式渲染契约、转义安全、超限降级与零迁移冻结。"""

    def test_mode_choices_preserved_for_zero_migrations(self):
        self.assertEqual(
            MODE_CHOICES,
            [
                ("display", "展示模式（高亮与行号）"),
                ("runner", "运行模式（首期仅界面协议，不执行未授权代码）"),
            ],
        )

    def test_runnable_languages_escape_xss_and_preserve_raw_source(self):
        block = CustomCodeBlock()
        payload = "</textarea><script>alert('xss')</script><img src=x onerror=alert(1)>"
        for lang in ("python", "javascript", "html"):
            res = block.render_clean(
                {
                    "title": f"sample.{lang}",
                    "language": lang,
                    "code": payload,
                    "mode": "runner",
                }
            )
            self.assertTrue(res.is_safe)
            self.assertIn("code-block-runner", res.html)
            self.assertIn('data-cb-cr-runnable="1"', res.html)
            self.assertIn(f'data-language="{lang}"', res.html)
            # 严禁未转义脚本或闭合 textarea 注入
            self.assertNotIn("<script>alert('xss')</script>", res.html)
            self.assertNotIn("</textarea><script>", res.html)
            self.assertIn("&lt;/textarea&gt;&lt;script&gt;", res.html)

    def test_runner_strips_safestring_from_title_and_code(self):
        from django.utils.safestring import mark_safe

        block = CustomCodeBlock()
        res = block.render_clean(
            {
                "title": mark_safe('<img src=x onerror=alert(1)>'),
                "language": "python",
                "code": mark_safe('</textarea><script>alert(2)</script>'),
                "mode": "runner",
            }
        )
        self.assertNotIn("<img src=x onerror=alert(1)>", res.html)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", res.html)
        self.assertNotIn("<script>alert(2)</script>", res.html)

    def test_unsupported_language_and_oversize_code_degrade_safely(self):
        block = CustomCodeBlock()
        res_bash = block.render_clean(
            {
                "title": "deploy.sh",
                "language": "bash",
                "code": "echo hello",
                "mode": "runner",
            }
        )
        self.assertIn('data-cb-cr-runnable="0"', res_bash.html)

        huge_code = "x = 1\n" * ((CODE_RUNNER_MAX_CODE_BYTES // 6) + 20)
        res_huge = block.render_clean(
            {
                "title": "huge.py",
                "language": "python",
                "code": huge_code,
                "mode": "runner",
            }
        )
        self.assertIn('data-cb-cr-runnable="0"', res_huge.html)

    def test_sanitizer_not_weakened_for_author_html(self):
        self.assertNotIn("iframe", ALLOWED_TAGS)
        self.assertNotIn("textarea", ALLOWED_TAGS)
        self.assertNotIn("dialog", ALLOWED_TAGS)
        cleaned = sanitize_html(
            '<div data-cb-code-runner="1"><textarea>x</textarea><iframe src="https://evil.test"></iframe></div>'
        )
        self.assertNotIn("data-cb-code-runner", cleaned)
        self.assertNotIn("<textarea", cleaned)
        self.assertNotIn("<iframe", cleaned)

    def test_ai_metadata_extraction_still_reads_runner_code_value(self):
        from content_ai.metadata_input import extract_metadata_input

        stream_data = [
            {
                "type": "code",
                "value": {
                    "title": "fib.py",
                    "language": "python",
                    "code": "def fib(n):\n    return n if n < 2 else fib(n-1) + fib(n-2)\n",
                    "mode": "runner",
                },
            }
        ]
        extracted = extract_metadata_input(stream_data, policy={"code": ["title", "code", "language"]})
        code_pieces = [p.text for p in extracted.pieces if p.kind == "code"]
        self.assertTrue(any("def fib" in txt for txt in code_pieces))
        block_text = CustomCodeBlock().extract_text(stream_data[0]["value"]).plain_text
        self.assertIn("fib.py", block_text)
        self.assertIn("def fib", block_text)

    def test_vendor_lock_contains_ace_and_pyodide_and_passes_check(self):
        lock = sync_vendor_assets.load_lock(sync_vendor_assets.DEFAULT_LOCK_FILE)
        packages = lock.get("packages", {})
        self.assertIn("ace", packages)
        self.assertEqual(packages["ace"]["npm_package"], "ace-builds")
        self.assertEqual(packages["ace"]["version"], "1.45.2")
        self.assertIn("pyodide", packages)
        self.assertEqual(packages["pyodide"]["npm_package"], "pyodide")
        self.assertEqual(packages["pyodide"]["version"], PYODIDE_VERSION)
        self.assertEqual(
            sync_vendor_assets.cmd_check(sync_vendor_assets.DEFAULT_LOCK_FILE), 0
        )
        py_dir = PROJECT_ROOT / "myblog" / "static" / "vendor" / "pyodide"
        for fname in PYODIDE_ALLOWED_FILES:
            self.assertTrue((py_dir / fname).is_file(), f"缺少 Pyodide 核心文件 {fname}")


class CodeRunnerFrontendHygieneTests(SimpleTestCase):
    """静态守卫：模板零内联 style=、CSS 零裸 #hex 与零 transition: all、零页面类型硬编码。"""

    def test_templates_zero_inline_style_and_zero_page_hardcoding(self):
        tpl_paths = (
            PROJECT_ROOT / "myblog/apps/content_blocks/templates/content_blocks/code_runner.html",
            PROJECT_ROOT / "myblog/apps/content_blocks/templates/content_blocks/widgets/code_split.html",
        )
        for path in tpl_paths:
            self.assertTrue(path.is_file(), f"缺少模板: {path}")
            content = path.read_text(encoding="utf-8")
            self.assertNotRegex(content, r"\bstyle\s*=", f"{path.name} 不得包含内联 style=")
            self.assertNotIn("<style", content.lower(), f"{path.name} 不得包含 <style> 块")

    def test_css_zero_raw_hex_and_zero_transition_all(self):
        css_path = PROJECT_ROOT / "myblog/apps/content_blocks/static/content_blocks/css/code-runner.css"
        self.assertTrue(css_path.is_file(), f"缺少样式文件: {css_path}")
        css = css_path.read_text(encoding="utf-8")
        # 剥离注释后再检查裸 #hex
        css_no_comments = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        self.assertNotRegex(
            css_no_comments,
            r"#[0-9a-fA-F]{3,8}\b",
            "code-runner.css 不得出现裸 #hex 色值，必须消费 tokens.css / Wagtail 语义变量",
        )
        self.assertNotRegex(
            css_no_comments,
            r"transition\s*:\s*all\b",
            "code-runner.css 严禁使用 transition: all",
        )
        self.assertIn("textarea:not(.ace_text-input)", css)

    def test_frontend_and_admin_js_review_invariants(self):
        engine_js = (
            PROJECT_ROOT / "myblog/apps/content_blocks/static/content_blocks/js/code-runner-engine.js"
        ).read_text(encoding="utf-8")
        self.assertIn('"<!DOCTYPE html>" + HTML_PREVIEW_CSP', engine_js)
        self.assertIn("document.currentScript.remove()", engine_js)
        self.assertIn("activeWorkerSession", engine_js)
        self.assertIn("activeHtmlSessions", engine_js)

        admin_js = (
            PROJECT_ROOT / "myblog/apps/content_blocks/static/content_blocks/js/admin-code-runner.js"
        ).read_text(encoding="utf-8")
        self.assertIn("textarea:not(.ace_text-input)", admin_js)
        self.assertIn("AbortController", admin_js)
        self.assertIn("el.isConnected", admin_js)
        self.assertIn("aria-hidden", admin_js)

        tpl = (
            PROJECT_ROOT / "myblog/apps/content_blocks/templates/content_blocks/code_runner.html"
        ).read_text(encoding="utf-8")
        self.assertIn('role="heading" aria-level="2"', tpl)

    def test_content_blocks_zero_page_model_hardcoding(self):
        py_files = (
            PROJECT_ROOT / "myblog/apps/content_blocks/code_runner.py",
            PROJECT_ROOT / "myblog/apps/content_blocks/blocks/code.py",
            PROJECT_ROOT / "myblog/apps/content_blocks/widget_adapters.py",
        )
        for path in py_files:
            text = path.read_text(encoding="utf-8")
            for forbidden in ("BlogPage", "GuidePage", "ProjectPage"):
                self.assertNotIn(forbidden, text, f"{path.name} 不得硬编码 {forbidden}")


class CodeRunnerBlogRenderIntegrationTests(TestCase):
    """核验真实博客页面渲染包含运行模式代码块时，HTML 完整且无首屏自动执行脚本。"""

    def test_blog_page_renders_runner_code_block_safely(self):
        from datetime import date
        from uuid import uuid4
        from wagtail.models import Page
        from blog.models import BlogIndexPage, BlogPage
        from home.models import HomePage

        root = Page.get_first_root_node()
        home = HomePage.objects.first()
        if home is None:
            home = HomePage(title="Home", slug=f"home-{uuid4().hex[:6]}")
            root.add_child(instance=home)
        index = BlogIndexPage(title="编程笔记", slug=f"code-notes-{uuid4().hex[:6]}")
        home.add_child(instance=index)
        index.save_revision().publish()

        post = BlogPage(
            title="Python 交互示例",
            slug=f"py-runner-{uuid4().hex[:6]}",
            authored_on=date(2026, 12, 9),
            body=[
                (
                    "code",
                    {
                        "title": "hello.py",
                        "language": "python",
                        "code": 'print("hello world")',
                        "mode": "runner",
                    },
                )
            ],
        )
        index.add_child(instance=post)
        post.save_revision().publish()

        resp = self.client.get(post.get_url())
        self.assertEqual(resp.status_code, 200)
        html_text = resp.content.decode("utf-8")
        self.assertIn("code-block-runner", html_text)
        self.assertIn("code-runner-engine.js", html_text)
        self.assertIn("code-runner-ui.js", html_text)
        self.assertIn("code-runner.css", html_text)
        self.assertIn("hello.py", html_text)
        self.assertIn("/code-runner/sandbox/py/", html_text)

    def test_ux16_runner_error_mapping_reset_and_html_error_status_guards(self):
        resp = self.client.get("/code-runner/sandbox/js/")
        self.assertEqual(resp.status_code, 200)
        sandbox_html = resp.content.decode("utf-8")
        self.assertIn("remapJsErrorText", sandbox_html)
        self.assertIn("jsLineOffset", sandbox_html)
        self.assertIn("<user>:", sandbox_html)

        ui_js = (
            Path(__file__).resolve().parent.parent
            / "myblog"
            / "apps"
            / "content_blocks"
            / "static"
            / "content_blocks"
            / "js"
            / "code-runner-ui.js"
        ).read_text(encoding="utf-8")
        self.assertIn("clearOutput(target, true);", ui_js)
        self.assertIn("预览含脚本错误", ui_js)
