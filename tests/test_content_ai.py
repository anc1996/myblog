"""
全站 AI 创作助手（content_ai）第 1 期全面自动化验收测试。

覆盖范围：
1. 设置与静态架构门禁（autosave=0、AST 零页面硬编码、CSS 零裸色值/transition:all、模板零内联 style、JS 零 innerHTML）；
2. 密钥加密、留空保留、零明文回显、Fail-Closed 与 MultiFernet 零停机轮换；
3. SSRF 全链路防护与 URL 标准化（169.254.169.254 / IPv4-mapped IPv6 / fe80 / DNS Rebinding / 302 阻断 / 私网白名单）；
4. 上游模型动态拉取与单模型真实探针（离线 httpx.MockTransport）；
5. 双层权限隔离（超管专属渠道与路由 vs 作者编辑页助手权限/锁定/回收/别名/未接入页）；
6. 10 套预置模板幂等初始化、version 原子递增与三层栏目自动继承；
7. 多页面适配（BlogPage / GuidePage / ProjectPage）、虚拟第 4 类 XxPage 零改动扩展、10 万字降级与限流/总开关兜底。
"""

from __future__ import annotations

import ast
import base64
import io
from io import StringIO
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
import httpx
from PIL import Image as PILImage
from taggit.models import Tag
from wagtail.models import Page, Site

from blog.models import BlogIndexPage, BlogPage
from content_ai.crypto import (
    AIEncryptionConfigError,
    decrypt_api_key,
    encrypt_api_key,
    generate_fernet_key,
    mask_api_key_hint,
)
from content_ai.engine.contracts import LLMRequest, LLMResult
from content_ai.engine.discovery import fetch_upstream_models, probe_channel_model
from content_ai.engine.errors import LLMProviderError
from content_ai.engine.httpx_provider import HttpxProvider
from content_ai.engine.openai_provider import OpenAISDKProvider
from content_ai.engine.network_guard import normalize_base_url, validate_outbound_url
from content_ai.models import AIChannel, AIPromptBinding, AIPromptTemplate, AIServiceSettings
from content_ai.presets import PRESET_TEMPLATES
from content_ai.ratelimit import acquire_rate_limit, release_inflight_lock
from content_ai.registry import (
    AIFieldSpec,
    AIPageAdapter,
    clear_ai_page_adapters,
    list_ai_page_adapters,
    register_ai_page_adapter,
)
from content_ai.services import (
    generate_page_metadata_suggestion,
    resolve_prompt_template,
    resolve_runtime_ai_config,
)
from content_ai.vision import (
    annotate_library_image,
    annotate_page_block_image,
    preprocess_image_bytes_for_vision,
)
from content_ai.writing import (
    OUTLINE_STYLES,
    REWRITE_ACTIONS,
    check_page_structure,
    generate_page_outline,
    rewrite_page_selection,
)
from content_lifecycle.permissions import ensure_author_role_infrastructure
from content_lifecycle.recycle import RecycleService
from guides.models import GuideIndexPage, GuidePage, GuideTopic
from home.models import HomePage
from identity.models import User
from media_library.models import CustomImage, VisibilityChoices
from portfolio.models import PortfolioIndexPage, ProjectPage

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONTENT_AI_DIR = PROJECT_ROOT / "myblog" / "apps" / "content_ai"
TEST_FERNET_KEY = Fernet.generate_key().decode("ascii")

FORBIDDEN_PAGE_APPS = {"blog", "guides", "portfolio"}
FORBIDDEN_PAGE_SYMBOLS = {
    "BlogPage",
    "BlogIndexPage",
    "GuidePage",
    "GuideIndexPage",
    "ProjectPage",
    "PortfolioIndexPage",
}


class _SequenceMockLLM:
    """按预置序列抛出异常或返回 JSON 结果，并记录每次发送的摘要长度与全文内容。"""

    def __init__(self, steps):
        self.steps = list(steps)
        self.seen_requests: list[LLMRequest] = []

    def generate(self, request: LLMRequest) -> LLMResult:
        self.seen_requests.append(request)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def _ensure_site_and_home() -> tuple[Site, HomePage]:
    site = Site.objects.filter(is_default_site=True).first() or Site.objects.order_by("id").first()
    if site is not None and site.root_page is not None:
        root_specific = site.root_page.specific
        if isinstance(root_specific, HomePage):
            return site, root_specific

    home = HomePage.objects.first()
    if home is None:
        root = Page.get_first_root_node() or Page.add_root(title="Root")
        home = HomePage(title="AI Test Home", slug=f"ai-home-{uuid4().hex[:6]}")
        root.add_child(instance=home)
        home.save_revision().publish()

    if site is None:
        site = Site.objects.create(hostname="localhost", port=80, root_page=home, is_default_site=True)
    else:
        site.root_page = home
        site.save()
    return site, home


def _make_encrypted_channel(
    *,
    name: str | None = None,
    api_key: str = "sk-channel-secret-1234567890",
    base_url: str = "https://llm.example.invalid",
    api_path_prefix: str = "/v1",
    driver: str = "httpx",
    protocol_mode: str = "chat_completions",
    models: list[str] | None = None,
    allow_store_false: bool = True,
    is_active: bool = True,
) -> AIChannel:
    ch = AIChannel(
        name=name or f"ch-{uuid4().hex[:8]}",
        base_url=base_url,
        api_path_prefix=api_path_prefix,
        driver=driver,
        protocol_mode=protocol_mode,
        models=models if models is not None else ["gpt-4o-mini"],
        allow_store_false=allow_store_false,
        is_active=is_active,
    )
    if api_key:
        ch.set_api_key(api_key)
    ch.save()
    return ch


# ==============================================================================
# 1. 设置与静态架构门禁
# ==============================================================================


class ContentAIArchitectureAndStaticGuardsTests(TestCase):
    def test_wagtail_autosave_disabled(self):
        self.assertEqual(settings.WAGTAIL_AUTOSAVE_INTERVAL, 0)

    def test_content_ai_ast_zero_concrete_page_imports_or_references(self):
        violations: list[str] = []
        for py_file in CONTENT_AI_DIR.rglob("*.py"):
            if "__pycache__" in py_file.parts:
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            rel = py_file.relative_to(PROJECT_ROOT).as_posix()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".")[0] in FORBIDDEN_PAGE_APPS:
                            violations.append(f"{rel}:{node.lineno} import {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    if node.module.split(".")[0] in FORBIDDEN_PAGE_APPS:
                        violations.append(f"{rel}:{node.lineno} from {node.module} import ...")
                elif isinstance(node, ast.Name) and node.id in FORBIDDEN_PAGE_SYMBOLS:
                    violations.append(f"{rel}:{node.lineno} references {node.id}")
                elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_PAGE_SYMBOLS:
                    violations.append(f"{rel}:{node.lineno} attribute .{node.attr}")
        self.assertEqual(violations, [], "content_ai 存在具体业务页面硬编码引用:\n" + "\n".join(violations))

    def test_admin_css_zero_hex_colors_and_zero_transition_all(self):
        css_path = CONTENT_AI_DIR / "static" / "content_ai" / "css" / "admin-content-ai.css"
        raw_css = css_path.read_text(encoding="utf-8")
        stripped_comments = re.sub(r"/\*[\s\S]*?\*/", "", raw_css)
        hex_matches = re.findall(r"#[0-9a-fA-F]{3,8}\b", stripped_comments)
        transition_all_matches = re.findall(r"transition\s*:\s*all\b", stripped_comments, flags=re.IGNORECASE)
        self.assertEqual(hex_matches, [], f"禁止裸 hex 色值: {hex_matches}")
        self.assertEqual(transition_all_matches, [], f"禁止 transition: all: {transition_all_matches}")

    def test_admin_templates_zero_inline_style_attributes(self):
        tpl_dir = CONTENT_AI_DIR / "templates" / "content_ai" / "admin"
        html_files = sorted(tpl_dir.glob("*.html"))
        self.assertGreaterEqual(len(html_files), 4)
        violations: list[str] = []
        for html_file in html_files:
            content = html_file.read_text(encoding="utf-8")
            if re.search(r"\bstyle\s*=", content, flags=re.IGNORECASE):
                violations.append(html_file.name)
        self.assertEqual(violations, [], f"模板存在内联 style= 属性: {violations}")

    def test_admin_js_zero_innerhtml_assignment(self):
        js_dir = CONTENT_AI_DIR / "static" / "content_ai" / "js"
        js_files = sorted(js_dir.glob("*.js"))
        self.assertGreaterEqual(len(js_files), 2)
        violations: list[str] = []
        for js_file in js_files:
            content = js_file.read_text(encoding="utf-8")
            if re.search(r"\.innerHTML\s*=", content):
                violations.append(js_file.name)
        self.assertEqual(violations, [], f"JS 文件存在 innerHTML 赋值: {violations}")


# ==============================================================================
# 2. 密钥加密、留空保留、零明文回显与轮换
# ==============================================================================


@override_settings(CONTENT_AI_ENCRYPTION_KEYS=TEST_FERNET_KEY)
class ContentAICryptoAndChannelSecretTests(TestCase):
    def setUp(self):
        super().setUp()
        self.superuser = User.objects.create_superuser(
            username=f"cai_su_{uuid4().hex[:6]}",
            email="cai_su@example.com",
            password="Password123!",
        )
        self.client = Client(HTTP_HOST="localhost")

    def test_channel_encrypts_key_and_hides_secret_in_str_and_repr(self):
        plaintext = "sk-live-secret-abcdef123456"
        ch = _make_encrypted_channel(name="加密渠道", api_key=plaintext)

        raw_db_val = AIChannel.objects.filter(pk=ch.pk).values_list("encrypted_api_key", flat=True).get()
        self.assertTrue(raw_db_val)
        self.assertNotIn(plaintext, raw_db_val)
        self.assertEqual(ch.get_api_key(), plaintext)
        self.assertEqual(ch.api_key_hint, mask_api_key_hint(plaintext))

        for text in (str(ch), repr(ch)):
            self.assertNotIn(plaintext, text)
            self.assertNotIn(raw_db_val, text)

    def test_production_fail_closed_without_encryption_keys(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CONTENT_AI_ENCRYPTION_KEYS", None)
            with override_settings(DEBUG=False, CONTENT_AI_ENCRYPTION_KEYS="", SECRET_KEY="django-secret-should-not-fallback"):
                with self.assertRaises(AIEncryptionConfigError):
                    encrypt_api_key("sk-fail-closed-test")
                with self.assertRaises(AIEncryptionConfigError):
                    decrypt_api_key("gAAAAABfakeToken")

    def test_generate_key_and_multifernet_zero_downtime_rotation(self):
        out = StringIO()
        call_command("generate_ai_encryption_key", stdout=out)
        stdout_text = out.getvalue()
        match = re.search(r"CONTENT_AI_ENCRYPTION_KEYS=([A-Za-z0-9_=+-]+)", stdout_text)
        self.assertIsNotNone(match, stdout_text)
        generated_key = match.group(1)
        Fernet(generated_key.encode("ascii"))

        old_key = generate_fernet_key()
        new_key = generated_key
        plaintext = "sk-rotate-zero-downtime-998877"

        with override_settings(DEBUG=False, CONTENT_AI_ENCRYPTION_KEYS=old_key):
            ch = _make_encrypted_channel(name="待轮换渠道", api_key=plaintext)
            old_cipher = AIChannel.objects.filter(pk=ch.pk).values_list("encrypted_api_key", flat=True).get()

        # 双密钥并存期：新密钥在前、旧密钥在后，旧密文无需重加密即可正常解密
        with override_settings(DEBUG=False, CONTENT_AI_ENCRYPTION_KEYS=f"{new_key},{old_key}"):
            ch.refresh_from_db()
            self.assertEqual(ch.get_api_key(), plaintext)

            # dry-run 只校验不改库
            dry_out = StringIO()
            call_command("rotate_ai_channel_keys", "--dry-run", stdout=dry_out)
            still_old = AIChannel.objects.filter(pk=ch.pk).values_list("encrypted_api_key", flat=True).get()
            self.assertEqual(still_old, old_cipher)

            # 正式轮换写回新密文
            rot_out = StringIO()
            call_command("rotate_ai_channel_keys", stdout=rot_out)
            new_cipher = AIChannel.objects.filter(pk=ch.pk).values_list("encrypted_api_key", flat=True).get()
            self.assertNotEqual(new_cipher, old_cipher)

        # 下线旧密钥后，仅用新密钥即可解密，仅用旧密钥则拒绝解密
        with override_settings(DEBUG=False, CONTENT_AI_ENCRYPTION_KEYS=new_key):
            ch.refresh_from_db()
            self.assertEqual(ch.get_api_key(), plaintext)

        with override_settings(DEBUG=False, CONTENT_AI_ENCRYPTION_KEYS=old_key):
            ch.refresh_from_db()
            with self.assertRaises(AIEncryptionConfigError):
                ch.get_api_key()

    def test_channel_edit_view_blank_key_preserves_secret_and_never_echoes_secret(self):
        plaintext = "sk-secret-preserve-value-xyz123"
        ch = _make_encrypted_channel(name="回显检查渠道", api_key=plaintext, models=["gpt-4o"])
        cipher_before = ch.encrypted_api_key
        edit_url = reverse("content_ai_channel_edit", args=[ch.pk])

        self.client.force_login(self.superuser)
        resp_get = self.client.get(edit_url)
        self.assertEqual(resp_get.status_code, 200)
        html_body = resp_get.content.decode("utf-8")
        self.assertNotIn(plaintext, html_body)
        self.assertNotIn(cipher_before, html_body)
        self.assertIn(ch.api_key_hint, html_body)

        resp_post = self.client.post(
            edit_url,
            data={
                "name": "回显检查渠道-已更新",
                "provider_type": "openai_compatible",
                "driver": "httpx",
                "protocol_mode": "chat_completions",
                "base_url": "https://llm.example.invalid/v1/",
                "api_path_prefix": "/v1",
                "timeout_seconds": "20",
                "max_input_chars": "18000",
                "allow_store_false": "on",
                "is_active": "on",
                "api_key_input": "",
                "models_json": json.dumps(["gpt-4o", "gpt-4o-mini"]),
            },
        )
        self.assertEqual(resp_post.status_code, 302)
        ch.refresh_from_db()
        self.assertEqual(ch.name, "回显检查渠道-已更新")
        self.assertEqual(ch.base_url, "https://llm.example.invalid")
        self.assertEqual(ch.get_api_key(), plaintext)
        self.assertEqual(ch.models, ["gpt-4o", "gpt-4o-mini"])


# ==============================================================================
# 3. SSRF 全链路防护与 URL 标准化
# ==============================================================================


class ContentAINetworkGuardAndSSRFTests(TestCase):
    def test_normalize_base_url_strips_duplicate_prefix_and_rejects_bad_parts(self):
        self.assertEqual(
            normalize_base_url("https://api.example.com/v1/", "/v1"),
            ("https://api.example.com", "/v1", "https://api.example.com/v1"),
        )
        self.assertEqual(
            normalize_base_url("https://api.example.com/coding/v1/", "/coding/v1"),
            ("https://api.example.com", "/coding/v1", "https://api.example.com/coding/v1"),
        )
        self.assertEqual(
            normalize_base_url("https://api.example.com/", ""),
            ("https://api.example.com", "", "https://api.example.com"),
        )
        for bad_url in (
            "https://user:pass@api.example.com",
            "https://api.example.com?token=1",
            "https://api.example.com#section",
        ):
            with self.assertRaises(ValueError):
                normalize_base_url(bad_url, "/v1")

    def test_validate_outbound_url_blocks_ssrf_and_dns_rebinding(self):
        blocked_urls = (
            "https://169.254.169.254/latest/meta-data/",
            "https://[::ffff:169.254.169.254]/v1/models",
            "https://[fe80::1]/v1/models",
            "https://0.0.0.0/v1/models",
            "file:///etc/passwd",
            "http://api.example.com/v1/models",
        )
        with override_settings(CONTENT_AI_ALLOW_PRIVATE_ENDPOINTS=False):
            for bad in blocked_urls:
                with self.assertRaises(LLMProviderError) as ctx:
                    validate_outbound_url(bad)
                self.assertEqual(ctx.exception.category, "ssrf_blocked", bad)

            # DNS Rebinding：同一域名同时返回公网 IP 与私网 IP，整次必须拦截
            with self.assertRaises(LLMProviderError) as ctx:
                validate_outbound_url(
                    "https://rebind.example.com/v1/models",
                    resolver=lambda _h, _p: ["93.184.216.34", "10.0.0.5"],
                )
            self.assertEqual(ctx.exception.category, "ssrf_blocked")

    def test_private_whitelist_allows_lan_http_but_still_blocks_metadata_and_public_http(self):
        with override_settings(
            CONTENT_AI_ALLOW_PRIVATE_ENDPOINTS=True,
            CONTENT_AI_ALLOWED_PRIVATE_CIDRS="192.168.20.0/24",
        ):
            ips = validate_outbound_url("http://192.168.20.2:6050/v1/models")
            self.assertEqual(ips, ["192.168.20.2"])

            for always_blocked in (
                "http://169.254.169.254/latest/meta-data/",
                "https://169.254.169.254/v1/models",
                "https://[::ffff:169.254.169.254]/v1/models",
                "http://192.168.99.2:6050/v1/models",
                "http://api.example.com/v1/models",
            ):
                with self.assertRaises(LLMProviderError) as ctx:
                    validate_outbound_url(
                        always_blocked,
                        resolver=lambda h, _p: ["93.184.216.34"] if h == "api.example.com" else [h],
                    )
                self.assertEqual(ctx.exception.category, "ssrf_blocked", always_blocked)

    def test_httpx_provider_blocks_302_redirect_without_leaking_authorization(self):
        seen_urls: list[str] = []

        def redirect_handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})

        provider = HttpxProvider(
            api_key="sk-do-not-leak",
            base_url="https://llm.example.invalid/v1",
            model="gpt-4o-mini",
            mode="chat_completions",
            transport=httpx.MockTransport(redirect_handler),
        )
        with self.assertRaises(LLMProviderError) as ctx:
            provider.generate(LLMRequest(digest_text="hi", instructions="sys", json_schema={"type": "object"}))
        self.assertEqual(ctx.exception.category, "ssrf_blocked")
        self.assertEqual(len(seen_urls), 1)


# ==============================================================================
# 4. 上游模型动态拉取与单模型探针（离线 httpx.MockTransport）
# ==============================================================================


@override_settings(CONTENT_AI_ENCRYPTION_KEYS=TEST_FERNET_KEY)
class ContentAIDiscoveryAndProbeTests(TestCase):
    def test_fetch_upstream_models_formats_dedup_oversize_and_404(self):
        ch = _make_encrypted_channel(name="模型发现渠道")

        # 1) 标准 {"data": [{"id": ...}]} 去重排序并缓存至 discovered_models
        res_data = fetch_upstream_models(
            ch,
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    json={"data": [{"id": "gpt-4o"}, {"id": "deepseek-chat"}, {"id": "gpt-4o"}]},
                )
            ),
        )
        self.assertEqual(res_data.models, ["deepseek-chat", "gpt-4o"])
        ch.refresh_from_db()
        self.assertEqual(ch.discovered_models, ["deepseek-chat", "gpt-4o"])
        self.assertIsNotNone(ch.models_synced_at)

        # 2) 兼容 {"models": [...]} 格式
        res_models = fetch_upstream_models(
            ch,
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    json={"models": [{"name": "qwen-max"}, "claude-3-5-sonnet", "qwen-max"]},
                )
            ),
        )
        self.assertEqual(res_models.models, ["claude-3-5-sonnet", "qwen-max"])

        # 3) 拦截超过 2 MiB 的巨包
        oversized_bytes = b'{"data":[{"id":"' + (b"x" * (2 * 1024 * 1024 + 512)) + b'"}]}'
        with self.assertRaises(LLMProviderError) as ctx:
            fetch_upstream_models(
                ch,
                transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=oversized_bytes)),
            )
        self.assertEqual(ctx.exception.category, "payload_too_large")

        # 4) 遇 404 返回友好提示且不报错崩溃
        res_404 = fetch_upstream_models(
            ch,
            transport=httpx.MockTransport(lambda _req: httpx.Response(404, text="Not Found")),
        )
        self.assertTrue(res_404.unsupported_endpoint)
        self.assertEqual(res_404.models, [])
        self.assertIn("未开放模型列表", res_404.message)

    def test_probe_channel_model_success_auth_fail_and_privacy_rejection(self):
        ch = _make_encrypted_channel(name="探针渠道", protocol_mode="chat_completions")

        # 200 成功
        ok_res = probe_channel_model(
            ch,
            "gpt-4o-mini",
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": '{"ok": true}'}}], "usage": {"total_tokens": 12}},
                )
            ),
        )
        self.assertTrue(ok_res.ok)
        self.assertEqual(ok_res.status, "ok")
        self.assertGreaterEqual(ok_res.latency_ms, 1)
        ch.refresh_from_db()
        self.assertEqual(ch.last_test_status, "ok")
        self.assertIn("连通正常", ch.last_test_message)

        # 401 鉴权失败
        auth_res = probe_channel_model(
            ch,
            "gpt-4o-mini",
            transport=httpx.MockTransport(lambda _req: httpx.Response(401, text="Unauthorized")),
        )
        self.assertFalse(auth_res.ok)
        self.assertEqual(auth_res.status, "error")
        self.assertEqual(auth_res.category, "auth_failed")
        ch.refresh_from_db()
        self.assertEqual(ch.last_test_status, "error")
        self.assertIn("鉴权失败", ch.last_test_message)

        # store=False 隐私策略不支持拒绝
        privacy_res = probe_channel_model(
            ch,
            "gpt-4o-mini",
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(400, json={"error": {"message": "Unknown parameter: store"}})
            ),
        )
        self.assertFalse(privacy_res.ok)
        self.assertEqual(privacy_res.status, "error")
        self.assertEqual(privacy_res.category, "privacy_unsupported")
        ch.refresh_from_db()
        self.assertEqual(ch.last_test_status, "error")
        self.assertIn("store=False", ch.last_test_message)


# ==============================================================================
# 5. 双层权限隔离
# ==============================================================================


@override_settings(CONTENT_AI_ENCRYPTION_KEYS=TEST_FERNET_KEY)
class ContentAIPermissionIsolationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.infra = ensure_author_role_infrastructure()
        cls.authors_group = cls.infra["authors_group"]
        cls.editors_group, _ = Group.objects.get_or_create(name="ContentAITestEditors")
        access_admin_perm = Permission.objects.get(
            content_type__app_label="wagtailadmin",
            codename="access_admin",
        )
        cls.use_ai_perm = Permission.objects.get(
            content_type__app_label="content_ai",
            codename="use_ai_assistant",
        )
        cls.manage_prompt_perm = Permission.objects.get(
            content_type__app_label="content_ai",
            codename="manage_prompt_templates",
        )
        cls.editors_group.permissions.add(access_admin_perm)
        cls.authors_group.permissions.add(cls.use_ai_perm)

        cls.site, cls.home = _ensure_site_and_home()
        cls.blog_idx = BlogIndexPage(title="权限测试栏目", slug=f"perm-col-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.blog_idx)
        cls.blog_idx.save_revision().publish()

    def setUp(self):
        super().setUp()
        suffix = uuid4().hex[:6]
        self.superuser = User.objects.create_superuser(
            username=f"perm_su_{suffix}",
            email=f"perm_su_{suffix}@example.com",
            password="Password123!",
        )
        self.editor_no_ai = User.objects.create_user(
            username=f"perm_ed_{suffix}",
            password="Password123!",
            is_staff=True,
        )
        self.editor_no_ai.groups.add(self.editors_group)
        # 即便赋予模板管理权但不给超管、不给 use_ai_assistant
        self.editor_no_ai.user_permissions.add(self.manage_prompt_perm)

        self.author_a = User.objects.create_user(
            username=f"perm_auth_a_{suffix}",
            password="Password123!",
        )
        self.author_a.groups.add(self.authors_group)

        self.author_b = User.objects.create_user(
            username=f"perm_auth_b_{suffix}",
            password="Password123!",
        )
        self.author_b.groups.add(self.authors_group)

        self.channel = _make_encrypted_channel(name=f"权限渠道-{suffix}")
        self.client = Client(HTTP_HOST="localhost")

    def _create_blog_for(self, owner: User, title: str) -> BlogPage:
        page = BlogPage(
            title=title,
            slug=f"perm-blog-{uuid4().hex[:6]}",
            owner=owner,
            live=False,
            body=[("markdown", {"markdown": "## 正文\n\nPostgreSQL 权限隔离测试正文。"})],
        )
        self.blog_idx.add_child(instance=page)
        page.save_revision(user=owner)
        page.refresh_from_db()
        return page

    def test_non_superuser_forbidden_from_all_channel_and_settings_endpoints(self):
        self.client.force_login(self.editor_no_ai)
        get_urls = (
            reverse("content_ai_channel_list"),
            reverse("content_ai_channel_create"),
            reverse("content_ai_channel_edit", args=[self.channel.pk]),
            reverse("content_ai_settings"),
        )
        for url in get_urls:
            resp_ajax = self.client.get(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            self.assertEqual(resp_ajax.status_code, 403, f"AJAX GET {url} should be 403")
            resp_html = self.client.get(url)
            self.assertEqual(resp_html.status_code, 302, f"HTML GET {url} should redirect via Wagtail require_admin_access")
            self.assertEqual(resp_html["Location"], "/admin/")

        html_post_urls = (
            reverse("content_ai_channel_create"),
            reverse("content_ai_channel_edit", args=[self.channel.pk]),
            reverse("content_ai_channel_delete", args=[self.channel.pk]),
            reverse("content_ai_settings"),
        )
        for url in html_post_urls:
            resp_ajax = self.client.post(url, data={}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            self.assertEqual(resp_ajax.status_code, 403, f"AJAX POST {url} should be 403")
            resp_html = self.client.post(url, data={})
            self.assertEqual(resp_html.status_code, 302, f"HTML POST {url} should redirect via Wagtail require_admin_access")
            self.assertEqual(resp_html["Location"], "/admin/")

        json_post_urls = (
            reverse("content_ai_channel_fetch_models", args=[self.channel.pk]),
            reverse("content_ai_channel_test", args=[self.channel.pk]),
        )
        for url in json_post_urls:
            resp = self.client.post(url, data={})
            self.assertEqual(resp.status_code, 403, f"POST {url} should be 403")

    def test_author_editor_bootstrap_and_generate_object_isolation(self):
        page_a = self._create_blog_for(self.author_a, "作者A的文章")
        page_b = self._create_blog_for(self.author_b, "作者B的文章")
        bootstrap_url = reverse("content_ai_editor_bootstrap")
        generate_url = reverse("content_ai_editor_generate")

        # 1) 持有 use_ai_assistant 的作者对自己有编辑权的 BlogPage 成功
        self.client.force_login(self.author_a)
        r_boot_ok = self.client.get(bootstrap_url, {"page_id": page_a.pk})
        self.assertEqual(r_boot_ok.status_code, 200, r_boot_ok.content)
        self.assertTrue(r_boot_ok.json()["supported"])
        self.assertEqual(r_boot_ok.json()["adapter"]["type_key"], "blog_page")

        r_gen_ok = self.client.post(
            generate_url,
            data=json.dumps(
                {
                    "page_id": page_a.pk,
                    "blocks": [{"type": "markdown", "value": "## 权限测试\n\nPostgreSQL 与 Wagtail 细粒度权限控制。"}],
                    "allow_external_ai": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(r_gen_ok.status_code, 200, r_gen_ok.content)
        self.assertTrue(r_gen_ok.json()["ok"])
        self.assertEqual(r_gen_ok.json()["source"], "local")

        # 2) 无权页面（他人草稿）返回 403
        self.assertEqual(self.client.get(bootstrap_url, {"page_id": page_b.pk}).status_code, 403)
        self.assertEqual(
            self.client.post(
                generate_url,
                data=json.dumps({"page_id": page_b.pk, "raw_markdown": "越权测试"}),
                content_type="application/json",
            ).status_code,
            403,
        )

        # 3) 已锁定页面返回 403
        page_a.locked = True
        page_a.locked_by = self.superuser
        page_a.save(update_fields=["locked", "locked_by"])
        self.assertEqual(self.client.get(bootstrap_url, {"page_id": page_a.pk}).status_code, 403)
        self.assertEqual(
            self.client.post(
                generate_url,
                data=json.dumps({"page_id": page_a.pk, "raw_markdown": "锁定测试"}),
                content_type="application/json",
            ).status_code,
            403,
        )
        page_a.locked = False
        page_a.locked_by = None
        page_a.save(update_fields=["locked", "locked_by"])

        # 4) 已回收页面返回 403
        RecycleService.recycle_page_or_subtree(page_a, system_authorized=True)
        self.assertEqual(self.client.get(bootstrap_url, {"page_id": page_a.pk}).status_code, 403)
        self.assertEqual(
            self.client.post(
                generate_url,
                data=json.dumps({"page_id": page_a.pk, "raw_markdown": "回收测试"}),
                content_type="application/json",
            ).status_code,
            403,
        )

        # 5) 别名页面返回 403（由超管与作者校验同样被拒）
        page_src = self._create_blog_for(self.author_a, "源页面")
        alias_page = page_src.create_alias(recursive=False, parent=self.blog_idx, update_slug=f"alias-{uuid4().hex[:6]}")
        self.assertEqual(self.client.get(bootstrap_url, {"page_id": alias_page.pk}).status_code, 403)
        self.assertEqual(
            self.client.post(
                generate_url,
                data=json.dumps({"page_id": alias_page.pk, "raw_markdown": "别名测试"}),
                content_type="application/json",
            ).status_code,
            403,
        )

        # 6) 未接入 AI 注册表的 HomePage：bootstrap 返回 {"supported": false}（200）
        self.client.force_login(self.superuser)
        r_home = self.client.get(bootstrap_url, {"page_id": self.home.pk})
        self.assertEqual(r_home.status_code, 200)
        self.assertEqual(r_home.json(), {"supported": False})

        # 7) 无 content_ai.use_ai_assistant 权限的非超管用户返回 403
        self.client.force_login(self.editor_no_ai)
        self.assertEqual(self.client.get(bootstrap_url, {"page_id": page_src.pk}).status_code, 403)
        self.assertEqual(
            self.client.post(
                generate_url,
                data=json.dumps({"page_id": page_src.pk, "raw_markdown": "无权限测试"}),
                content_type="application/json",
            ).status_code,
            403,
        )


# ==============================================================================
# 6. 10 套预置模板、版本自增与三层栏目自动继承
# ==============================================================================


class ContentAIPresetVersioningAndBindingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.site, cls.home = _ensure_site_and_home()
        cls.parent_col = BlogIndexPage(title="父栏目技术", slug=f"parent-col-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.parent_col)
        cls.parent_col.save_revision().publish()

        cls.child_col = BlogIndexPage(title="子栏目数据库", slug=f"child-col-{uuid4().hex[:6]}")
        cls.parent_col.add_child(instance=cls.child_col)
        cls.child_col.save_revision().publish()

        cls.other_col = BlogIndexPage(title="无绑定栏目", slug=f"other-col-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.other_col)
        cls.other_col.save_revision().publish()

        cls.parent_post = BlogPage(title="专栏总览文章", slug=f"p-post-{uuid4().hex[:6]}")
        cls.child_col.add_child(instance=cls.parent_post)
        cls.parent_post.save_revision().publish()

        cls.nested_post = BlogPage(title="嵌套子文章", slug=f"n-post-{uuid4().hex[:6]}")
        cls.parent_post.add_child(instance=cls.nested_post)
        cls.nested_post.save_revision().publish()

        cls.guide_idx = GuideIndexPage(title="指南栏目", slug=f"g-idx-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.guide_idx)
        cls.guide_idx.save_revision().publish()

        cls.topic = GuideTopic.objects.create(name="绑定测试专题", slug=f"bind-topic-{uuid4().hex[:6]}")
        cls.guide_page = GuidePage(
            title="实操指南",
            slug=f"g-page-{uuid4().hex[:6]}",
            topic=cls.topic,
            body=[("step", {"step_number": "1", "title": "步骤一", "content": "<p>ok</p>"})],
        )
        cls.guide_idx.add_child(instance=cls.guide_page)
        cls.guide_page.save_revision().publish()

    def test_init_presets_idempotent_and_never_overwrites_manual_edits(self):
        self.assertEqual(len(PRESET_TEMPLATES), 10)
        call_command("init_ai_prompt_presets", stdout=StringIO())
        self.assertEqual(AIPromptTemplate.objects.count(), 10)

        tpl = AIPromptTemplate.objects.get(template_key="tech_database")
        tpl.name = "管理员定制数据库模板"
        tpl.system_persona = "人工定制人设指令"
        tpl.save()

        # 二次重跑绝不覆盖人工修改
        call_command("init_ai_prompt_presets", stdout=StringIO())
        tpl.refresh_from_db()
        self.assertEqual(AIPromptTemplate.objects.count(), 10)
        self.assertEqual(tpl.name, "管理员定制数据库模板")
        self.assertEqual(tpl.system_persona, "人工定制人设指令")

    def test_template_version_increments_only_on_persona_or_field_prompts_change(self):
        tpl = AIPromptTemplate.objects.create(
            template_key=f"ver-{uuid4().hex[:6]}",
            ability_key="metadata",
            name="版本测试模板",
            description="初始说明",
            system_persona="初始人设",
            field_prompts={"title": "初始标题要求"},
        )
        self.assertEqual(tpl.version, 1)

        # 仅改 description 不递增版本
        tpl.description = "调整了说明文案"
        tpl.save()
        tpl.refresh_from_db()
        self.assertEqual(tpl.version, 1)

        # 修改 system_persona 递增版本
        tpl.system_persona = "更新后的人设"
        tpl.save()
        tpl.refresh_from_db()
        self.assertEqual(tpl.version, 2)

        # 修改 field_prompts 再次递增版本
        tpl.field_prompts = {"title": "更新标题要求", "summary": "新增摘要要求"}
        tpl.save()
        tpl.refresh_from_db()
        self.assertEqual(tpl.version, 3)

    def test_three_tier_binding_precedence_and_skips_recycled_or_alias_columns(self):
        call_command("init_ai_prompt_presets", stdout=StringIO())
        tpl_site = AIPromptTemplate.objects.get(template_key="theory_study")
        tpl_type = AIPromptTemplate.objects.get(template_key="tech_sysops")
        tpl_parent_col = AIPromptTemplate.objects.get(template_key="tech_network")
        tpl_child_col = AIPromptTemplate.objects.get(template_key="tech_database")

        blog_ct = ContentType.objects.get_for_model(BlogPage)
        AIPromptBinding.objects.create(
            site=self.site,
            ability_key="metadata",
            scope_type="site_default",
            template=tpl_site,
        )
        type_binding = AIPromptBinding.objects.create(
            site=self.site,
            ability_key="metadata",
            scope_type="page_type",
            page_content_type=blog_ct,
            template=tpl_type,
        )
        AIPromptBinding.objects.create(
            site=self.site,
            ability_key="metadata",
            scope_type="column",
            column_page=self.parent_col,
            template=tpl_parent_col,
        )
        child_binding = AIPromptBinding.objects.create(
            site=self.site,
            ability_key="metadata",
            scope_type="column",
            column_page=self.child_col,
            template=tpl_child_col,
        )

        # 1) 多级子栏目 + 嵌套 BlogPage 命中最近祖先栏目 child_col
        res_nested = resolve_prompt_template(self.site, page=self.nested_post)
        self.assertEqual(res_nested.match_scope, "column")
        self.assertEqual(res_nested.template.template_key, "tech_database")
        self.assertEqual(res_nested.matched_column_id, self.child_col.id)

        # 2) 新建子页传 parent_page=parent_post 同样沿祖先链继承 child_col
        res_new_under_nested = resolve_prompt_template(
            self.site,
            page_model=BlogPage,
            parent_page=self.parent_post,
        )
        self.assertEqual(res_new_under_nested.match_scope, "column")
        self.assertEqual(res_new_under_nested.template.template_key, "tech_database")

        # 3) 回收 child_col 后，自动跳过回收栏目绑定，回退到祖先 parent_col 绑定
        RecycleService.recycle_page_or_subtree(self.child_col, system_authorized=True)
        res_after_recycle = resolve_prompt_template(self.site, page=self.nested_post)
        self.assertEqual(res_after_recycle.match_scope, "column")
        self.assertEqual(res_after_recycle.template.template_key, "tech_network")
        self.assertEqual(res_after_recycle.matched_column_id, self.parent_col.id)
        child_binding.delete()

        # 4) 别名栏目绑定也必须被跳过（即使数据库中强行存在绑定行）
        alias_col = self.parent_col.create_alias(
            recursive=False,
            parent=self.home,
            update_slug=f"alias-col-{uuid4().hex[:6]}",
        )
        AIPromptBinding.objects.create(
            site=self.site,
            ability_key="metadata",
            scope_type="column",
            column_page=alias_col,
            template=tpl_child_col,
        )
        res_alias_col = resolve_prompt_template(self.site, page_model=BlogPage, parent_page=alias_col)
        self.assertNotEqual(res_alias_col.match_scope, "column")
        self.assertEqual(res_alias_col.match_scope, "page_type")

        # 5) 无栏目绑定时：页面类型默认 > 站点默认 > 适配器默认 > 内置默认
        post_other = BlogPage(title="无绑定栏目文章", slug=f"other-p-{uuid4().hex[:6]}")
        self.other_col.add_child(instance=post_other)
        res_type = resolve_prompt_template(self.site, page=post_other)
        self.assertEqual(res_type.match_scope, "page_type")
        self.assertEqual(res_type.template.template_key, "tech_sysops")

        type_binding.delete()
        res_site = resolve_prompt_template(self.site, page=post_other)
        self.assertEqual(res_site.match_scope, "site_default")
        self.assertEqual(res_site.template.template_key, "theory_study")

        # GuidePage 在无 site_default 时命中 adapter_default（此处先禁用 site_default 验证）
        AIPromptBinding.objects.filter(site=self.site, scope_type="site_default").update(is_active=False)
        res_guide = resolve_prompt_template(self.site, page=self.guide_page)
        self.assertEqual(res_guide.match_scope, "adapter_default")
        self.assertEqual(res_guide.template.template_key, "guide_practical")


# ==============================================================================
# 7. 多页面适配、虚拟第 4 类扩展、长文降级与限流/总开关兜底
# ==============================================================================


@override_settings(CONTENT_AI_ENCRYPTION_KEYS=TEST_FERNET_KEY)
class ContentAIMultiPageAdapterAndResilienceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.site, cls.home = _ensure_site_and_home()
        cls.user = User.objects.create_superuser(
            username=f"ai_flow_su_{uuid4().hex[:6]}",
            email="ai_flow@example.com",
            password="Password123!",
        )
        cls.blog_idx = BlogIndexPage(title="适配博客", slug=f"ad-blog-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.blog_idx)
        cls.guide_idx = GuideIndexPage(title="适配指南", slug=f"ad-guide-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.guide_idx)
        cls.port_idx = PortfolioIndexPage(title="适配项目", slug=f"ad-port-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.port_idx)
        cls.topic = GuideTopic.objects.create(name="适配专题", slug=f"ad-topic-{uuid4().hex[:6]}")

    def setUp(self):
        super().setUp()
        cache.clear()
        self.channel = _make_encrypted_channel(name=f"运行渠道-{uuid4().hex[:6]}", models=["gpt-4o-mini"])
        self.site_cfg = AIServiceSettings.objects.create(
            site=self.site,
            ai_enabled=True,
            text_channel=self.channel,
            text_model="gpt-4o-mini",
        )

    def test_blog_guide_project_end_to_end_and_blog_intro_not_reused(self):
        Tag.objects.get_or_create(name="PostgreSQL")
        Tag.objects.get_or_create(name="Wagtail")

        # 1) BlogPage：intro 策略为 insert_when_empty_else_preview，且旧 intro 绝不喂给模型
        blog_page = BlogPage(
            title="旧博客标题",
            slug=f"b-e2e-{uuid4().hex[:6]}",
            intro=[("markdown", "OLD_INTRO_MARKER_NEVER_SEND_TO_LLM")],
            body=[("markdown", "## 正文标题\n\n使用 PostgreSQL 与 Wagtail 构建高可靠博客。")],
        )
        self.blog_idx.add_child(instance=blog_page)

        blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        self.assertEqual(blog_adapter.field_map()["intro"].overwrite_policy, "insert_when_empty_else_preview")
        self.assertEqual(blog_adapter.source_fields, ("body",))

        blog_llm = _SequenceMockLLM(
            [
                LLMResult(
                    raw_text="{}",
                    parsed_json={
                        "title": "Wagtail 与 PostgreSQL 实战",
                        "summary": "本文介绍如何基于 PostgreSQL 与 Wagtail 搭建稳定可扩展的内容系统。",
                        "tags": ["postgresql", "wagtail", "NewTagIgnored"],
                        "search_description": "基于 PostgreSQL 与 Wagtail 的架构实战总结。",
                    },
                )
            ]
        )
        blog_res = generate_page_metadata_suggestion(
            user=self.user,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={
                "blocks": [{"type": "markdown", "value": "## 实战正文\n\nPostgreSQL 与 Wagtail 架构。"}],
                "allow_new_tags": False,
            },
            llm_client_override=blog_llm,
        )
        self.assertEqual(blog_res["source"], "ai")
        self.assertEqual(blog_res["suggestions"]["intro"], "本文介绍如何基于 PostgreSQL 与 Wagtail 搭建稳定可扩展的内容系统。")
        self.assertEqual(blog_res["suggestions"]["tags"], ["PostgreSQL", "Wagtail"])
        self.assertEqual(blog_res["suggested_new_tags"], ["NewTagIgnored"])
        self.assertNotIn("OLD_INTRO_MARKER_NEVER_SEND_TO_LLM", blog_llm.seen_requests[0].digest_text)

        # 2) GuidePage：中文难度 "入门" -> "beginner"，范围时长 "15-25分钟" -> 20
        guide_page = GuidePage(
            title="旧指南",
            slug=f"g-e2e-{uuid4().hex[:6]}",
            topic=self.topic,
            body=[("step", {"step_number": "1", "title": "步骤一", "content": "<p>ok</p>"})],
        )
        self.guide_idx.add_child(instance=guide_page)
        guide_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "guide_page")
        guide_llm = _SequenceMockLLM(
            [
                LLMResult(
                    raw_text="{}",
                    parsed_json={
                        "title": "PostgreSQL 入门安装指南",
                        "summary": "一步步完成本地 PostgreSQL 数据库安装、角色授权与连接验证。",
                        "tags": ["PostgreSQL"],
                        "search_description": "PostgreSQL 零基础安装与配置指南。",
                        "difficulty": "入门",
                        "estimated_minutes": "15-25分钟",
                    },
                )
            ]
        )
        guide_res = generate_page_metadata_suggestion(
            user=self.user,
            site=self.site,
            adapter=guide_adapter,
            page=guide_page,
            payload={
                "blocks": [
                    {"type": "step", "value": {"step_number": "1", "title": "安装", "content": "<p>安装服务</p>"}},
                    {"type": "step", "value": {"step_number": "2", "title": "验证", "content": "<p>验证连接</p>"}},
                ]
            },
            llm_client_override=guide_llm,
        )
        self.assertEqual(guide_res["suggestions"]["difficulty"], "beginner")
        self.assertEqual(guide_res["suggestions"]["estimated_minutes"], 20)

        # GuidePage 无模型返回耗时时，触发确定性本地估算兜底（2 steps * 5 + 5 = 15）
        guide_local_res = generate_page_metadata_suggestion(
            user=self.user,
            site=self.site,
            adapter=guide_adapter,
            page=guide_page,
            payload={
                "allow_external_ai": False,
                "blocks": [
                    {"type": "step", "value": {"step_number": "1", "title": "安装", "content": "<p>准备环境</p>"}},
                    {"type": "step", "value": {"step_number": "2", "title": "初始化", "content": "<p>初始化库</p>"}},
                ],
            },
        )
        self.assertEqual(guide_local_res["source"], "local")
        self.assertEqual(guide_local_res["suggestions"]["estimated_minutes"], 15)

        # 3) ProjectPage 端到端生成
        proj_page = ProjectPage(title="旧项目", slug=f"p-e2e-{uuid4().hex[:6]}", primary_language="Python")
        self.port_idx.add_child(instance=proj_page)
        proj_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "project_page")
        proj_llm = _SequenceMockLLM(
            [
                LLMResult(
                    raw_text="{}",
                    parsed_json={
                        "title": "MyBlog AI 助手插件",
                        "summary": "基于 Wagtail 注册表与多层安全防线构建的全站内容 AI 辅助平台。",
                        "tags": ["Wagtail"],
                        "search_description": "Wagtail 全站 AI 内容创作助手开源项目介绍。",
                    },
                )
            ]
        )
        proj_res = generate_page_metadata_suggestion(
            user=self.user,
            site=self.site,
            adapter=proj_adapter,
            page=proj_page,
            payload={"blocks": [{"type": "markdown", "value": "## 项目架构\n\n基于 Wagtail 与 PostgreSQL。"}]},
            llm_client_override=proj_llm,
        )
        self.assertEqual(proj_res["source"], "ai")
        self.assertEqual(proj_res["suggestions"]["title"], "MyBlog AI 助手插件")
        self.assertIn("search_description", proj_res["suggestions"])

    def test_virtual_fourth_page_type_extension_zero_shared_changes(self):
        snapshot = list_ai_page_adapters()
        virtual_adapter = AIPageAdapter(
            type_key="virtual_xx_page",
            model_label="content_ai.VirtualXxPage",
            label="虚拟第四类页面",
            source_fields=("body",),
            target_fields=(
                AIFieldSpec(field_name="title", label="标题", kind="text", max_length=120),
                AIFieldSpec(field_name="summary", label="摘要", kind="textarea", max_length=300),
                AIFieldSpec(field_name="tags", label="标签", kind="tags"),
                AIFieldSpec(
                    field_name="review_tier",
                    label="评级",
                    kind="choice",
                    choices=(("bronze", "铜"), ("gold", "金")),
                    default_value="bronze",
                ),
                AIFieldSpec(
                    field_name="score",
                    label="评分",
                    kind="integer",
                    min_value=1,
                    max_value=100,
                    default_value=60,
                ),
            ),
        )
        try:
            register_ai_page_adapter(virtual_adapter)
            mock_llm = _SequenceMockLLM(
                [
                    LLMResult(
                        raw_text="{}",
                        parsed_json={
                            "title": "第四类页面自动适配",
                            "summary": "无需改动共享层即可为新增页面类型输出结构化字段建议。",
                            "tags": [],
                            "review_tier": "gold",
                            "score": 92,
                        },
                    )
                ]
            )
            res = generate_page_metadata_suggestion(
                user=self.user,
                site=self.site,
                adapter=virtual_adapter,
                payload={"raw_markdown": "## 扩展验证\n\n通过注册表接入第四类页面。"},
                llm_client_override=mock_llm,
            )
            self.assertEqual(res["source"], "ai")
            self.assertEqual(res["suggestions"]["title"], "第四类页面自动适配")
            self.assertEqual(res["suggestions"]["review_tier"], "gold")
            self.assertEqual(res["suggestions"]["score"], 92)
        finally:
            clear_ai_page_adapters()
            for adapter in snapshot:
                register_ai_page_adapter(adapter)

    def test_100k_long_text_four_zone_sampling_redaction_and_three_level_halving(self):
        Tag.objects.all().delete()
        filler = ("分布式数据库事务锁与异步索引在长篇文章中的分层采样压缩表现稳定。" * 25) + "\n\n"
        long_body = "\n".join(
            [
                "## 开篇导言\n\n阐述百万级站点下长文处理的核心诉求。\n\n" + (filler * 55),
                "## 中段核心：容灾断点\n\n中段核心口令 MID_SECTION_RESILIENCE_TOKEN 与秘钥 sk-secretleak1234567890ABCD 及 data:image/png;base64,"
                + ("Q" * 90)
                + "\n\n"
                + (filler * 55),
                "## 结尾结论\n\n通过四区采样与三级折半降级保障高成功率。\n\n" + (filler * 35),
            ]
        )
        self.assertGreater(len(long_body), 100_000)

        blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        llm_ladder = _SequenceMockLLM(
            [
                LLMProviderError(category="context_limit", message="too long 1", status_code=400, is_retriable=True),
                LLMProviderError(category="payload_limit", message="too large 2", status_code=413, is_retriable=True),
                LLMResult(
                    raw_text="{}",
                    parsed_json={
                        "title": "超长文三级降级成功",
                        "summary": "经过四区采样与两次预算折半后成功提炼全篇核心思想与结论。",
                        "tags": ["全新候选标签A", "全新候选标签B"],
                        "search_description": "超长文采样与三级折半降级回归验证。",
                    },
                ),
            ]
        )
        res = generate_page_metadata_suggestion(
            user=self.user,
            site=self.site,
            adapter=blog_adapter,
            payload={"raw_markdown": long_body, "allow_new_tags": False},
            llm_client_override=llm_ladder,
        )
        self.assertEqual(res["source"], "ai")
        self.assertEqual(len(llm_ladder.seen_requests), 3)
        l1, l2, l3 = (len(req.digest_text) for req in llm_ladder.seen_requests)
        self.assertGreater(l1, l2)
        self.assertGreater(l2, l3)

        first_digest = llm_ladder.seen_requests[0].digest_text
        self.assertIn("MID_SECTION_RESILIENCE_TOKEN", first_digest)
        self.assertNotIn("sk-secretleak1234567890ABCD", first_digest)
        self.assertIn("[REDACTED]", first_digest)
        self.assertIn("[BASE64_DATA_OMITTED]", first_digest)

        # vocabulary_tags=[] 且 allow_new_tags=False 时严格返回空 tags，新词归入 suggested_new_tags
        self.assertEqual(res["suggestions"]["tags"], [])
        self.assertEqual(res["suggested_new_tags"], ["全新候选标签A", "全新候选标签B"])

    def test_site_ai_disabled_vetoes_even_with_env_keys(self):
        self.site_cfg.ai_enabled = False
        self.site_cfg.save()

        env_patch = {
            "CONTENT_AI_API_KEY": "sk-env-should-be-vetoed",
            "CONTENT_AI_BASE_URL": "https://env.example.invalid/v1",
            "CONTENT_AI_MODEL": "gpt-env",
        }
        with mock.patch.dict(os.environ, env_patch, clear=False):
            cfg = resolve_runtime_ai_config(self.site, allow_env_when_no_site_settings=True)
            self.assertFalse(cfg.enabled)
            self.assertEqual(cfg.source, "disabled")

            blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
            should_not_call = mock.Mock()
            res = generate_page_metadata_suggestion(
                user=self.user,
                site=self.site,
                adapter=blog_adapter,
                payload={"raw_markdown": "## 禁用总开关\n\n验证一票否决后绝不外发。"},
                llm_client_override=SimpleNamespace(generate=should_not_call),
            )
            should_not_call.assert_not_called()
            self.assertEqual(res["source"], "local")

    def test_rate_limit_and_redis_unavailable_fallback_to_local(self):
        blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        llm_ok = _SequenceMockLLM(
            [
                LLMResult(
                    raw_text="{}",
                    parsed_json={
                        "title": "首次调用成功",
                        "summary": "首次在配额内调用外部 AI 成功返回结果。",
                        "tags": [],
                        "search_description": "首次配额调用验证。",
                    },
                ),
                LLMResult(
                    raw_text="{}",
                    parsed_json={"title": "不应被调用", "summary": "不应被调用", "tags": []},
                ),
            ]
        )

        # 1) 触发每分钟限流后第 2 次禁止外发并切本地兜底
        with override_settings(CONTENT_AI_RATE_LIMIT_TEXT_PER_MINUTE=1):
            r1 = generate_page_metadata_suggestion(
                user=self.user,
                site=self.site,
                adapter=blog_adapter,
                payload={"raw_markdown": "## 限流测试一\n\n第一次调用应成功。"},
                llm_client_override=llm_ok,
            )
            self.assertEqual(r1["source"], "ai")
            self.assertEqual(len(llm_ok.seen_requests), 1)

            r2 = generate_page_metadata_suggestion(
                user=self.user,
                site=self.site,
                adapter=blog_adapter,
                payload={"raw_markdown": "## 限流测试二\n\n第二次调用应触发限流并降级本地。"},
                llm_client_override=llm_ok,
            )
            self.assertEqual(r2["source"], "local")
            self.assertEqual(len(llm_ok.seen_requests), 1)
            self.assertTrue(any("频繁" in w or "上限" in w for w in r2["warnings"]))

        # 2) Redis / 缓存不可用时禁止外发并自动切本地兜底
        cache.clear()
        with mock.patch("content_ai.ratelimit.cache.add", side_effect=RuntimeError("redis connection refused")):
            decision = acquire_rate_limit(site_id=self.site.id, user_id=self.user.id, ability_key="metadata")
            self.assertFalse(decision.allowed)
            self.assertTrue(decision.redis_unavailable)
            release_inflight_lock(decision)

            should_not_call = mock.Mock()
            r_redis_down = generate_page_metadata_suggestion(
                user=self.user,
                site=self.site,
                adapter=blog_adapter,
                payload={"raw_markdown": "## 缓存故障兜底\n\nRedis 不可用时禁止付费外发。"},
                llm_client_override=SimpleNamespace(generate=should_not_call),
            )
            should_not_call.assert_not_called()
            self.assertEqual(r_redis_down["source"], "local")
            self.assertTrue(any("不可用" in w for w in r_redis_down["warnings"]))


class ContentAISecurityHardeningRegressionTests(TestCase):
    """针对独立代码审查（P1/P2 安全与并发加固）的专项回归断言。"""

    def setUp(self):
        self.site, self.home = _ensure_site_and_home()
        self.superuser = User.objects.create_superuser(
            username=f"sec_su_{uuid4().hex[:6]}",
            email="secsu@example.com",
            password="PassWord12345!",
        )
        self.editor = User.objects.create_user(
            username=f"sec_ed_{uuid4().hex[:6]}",
            email="seced@example.com",
            password="PassWord12345!",
        )
        access_admin_perm = Permission.objects.get(
            content_type__app_label="wagtailadmin",
            codename="access_admin",
        )
        self.editor.user_permissions.add(access_admin_perm)
        # 显式赋予 change_aiservicesettings 模拟“拥有站点设置权限但非超管”的场景
        change_setting_perm = Permission.objects.filter(
            content_type__app_label="content_ai",
            codename="change_aiservicesettings",
        ).first()
        if change_setting_perm:
            self.editor.user_permissions.add(change_setting_perm)

    def test_native_wagtail_settings_route_disabled_for_non_superuser(self):
        """P1-1: AIServiceSettings 已移除原生 @register_setting，非超管直访原生路径必须 404/403。"""
        from wagtail.contrib.settings.registry import registry

        self.assertNotIn(AIServiceSettings, list(registry))
        client = Client()
        client.force_login(self.editor)
        for url in (
            "/admin/settings/content_ai/aiservicesettings/",
            f"/admin/settings/content_ai/aiservicesettings/{self.site.id}/",
        ):
            resp = client.get(url)
            self.assertIn(resp.status_code, (403, 404), f"原生设置入口不应放行非超管: {url}")

    @override_settings(
        AI_METADATA_API_KEY="sk-env-legacy-should-not-trigger",
        AI_METADATA_BASE_URL="https://legacy.example.com/v1",
        AI_METADATA_MODEL="legacy-model",
    )
    def test_database_error_fails_closed_without_env_fallback(self):
        """P1-2: 查询 AIServiceSettings 抛 DatabaseError 时必须 Fail-Closed，严禁回退环境变量。"""
        from django.db import DatabaseError

        with mock.patch.object(
            AIServiceSettings,
            "get_for_site_strict",
            side_effect=DatabaseError("simulated db outage"),
        ):
            cfg = resolve_runtime_ai_config(self.site, ability_key="metadata")
            self.assertFalse(cfg.enabled)
            self.assertEqual(cfg.source, "config_error")

    def test_markdown_import_ai_suggest_requires_use_ai_assistant_permission(self):
        """P1-4: /api/markdown-import/ai/suggest/ 必须校验 content_ai.use_ai_assistant。"""
        blog_idx = BlogIndexPage(title="权限栏目", slug=f"perm-idx-{uuid4().hex[:6]}")
        self.home.add_child(instance=blog_idx)
        client = Client()
        client.force_login(self.editor)
        resp = client.post(
            "/api/markdown-import/ai/suggest/",
            data=json.dumps(
                {
                    "type_key": "blog_page",
                    "parent_id": blog_idx.id,
                    "markdown": "# 越权测试\n\n无 AI 权限的用户不应通过导入接口触发 AI。",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json().get("code"), "permission_denied")

    def test_sensitive_post_parameters_redacts_api_key_in_exception_report(self):
        """P1-5: 渠道保存视图发生异常时，Django SafeExceptionReporterFilter 必须脱敏 api_key_input。"""
        from django.test import RequestFactory
        from django.views.debug import SafeExceptionReporterFilter
        from content_ai.admin_views import channel_create_view

        rf = RequestFactory()
        secret_val = "sk-super-secret-exception-probe-9876"
        request = rf.post(
            "/admin/content-ai/channels/new/",
            data={"name": "probe", "api_key_input": secret_val},
        )
        request.user = self.superuser
        # 触发 sensitive_post_parameters 装饰器写入 request.sensitive_post_parameters
        with mock.patch("content_ai.admin_views.AIChannelForm", side_effect=RuntimeError("db_boom")):
            with self.assertRaises(RuntimeError):
                channel_create_view(request)

        filtered_post = SafeExceptionReporterFilter().get_post_parameters(request)
        self.assertNotIn(secret_val, str(filtered_post))
        self.assertEqual(filtered_post.get("api_key_input"), "********************")

    def test_html_media_urls_and_signed_links_redacted_before_external_ai(self):
        """P1-6: HTML <img src>/<a href>、X-Amz-Signature 签名链接与 asset:// 对象键全部脱敏。"""
        from content_ai.engine.digest import redact_sensitive_tokens
        from content_ai.text_extractor import extract_text_from_blocks

        signed_url = "https://s3.internal.local/bucket/doc.pdf?X-Amz-Credential=abc&X-Amz-Signature=deadbeef9999"
        raw_md = (
            '架构图说明：<img src="https://cdn.example.com/media-gateway/images/uuid-1/?X-Amz-Signature=sig123" alt="拓扑总览"> '
            f'<a href="{signed_url}">下载私有附件</a> '
            "内联路径 asset://image/11111111-2222-3333-4444-555555555555 与 /media-gateway/documents/abc-def/"
        )
        extraction = extract_text_from_blocks([{"type": "markdown", "value": raw_md}])
        cleaned = redact_sensitive_tokens(extraction.markdown_text)
        self.assertIn("拓扑总览", cleaned)
        self.assertIn("下载私有附件", cleaned)
        self.assertNotIn("deadbeef9999", cleaned)
        self.assertNotIn("sig123", cleaned)
        self.assertNotIn("X-Amz-Signature", cleaned)
        self.assertNotIn("asset://image/", cleaned)
        self.assertNotIn("/media-gateway/documents/", cleaned)

    def test_prompt_template_version_never_regresses_on_stale_instance_save(self):
        """P2-10: 旧内存实例以相同提示词二次保存时，版本号绝不从 v2 倒退回 v1。"""
        tpl = AIPromptTemplate.objects.create(
            template_key=f"ver_race_{uuid4().hex[:6]}",
            ability_key="metadata",
            name="版本防倒退测试",
            system_persona="初版人设",
            field_prompts={"title": "初版标题"},
        )
        self.assertEqual(tpl.version, 1)

        inst_a = AIPromptTemplate.objects.get(pk=tpl.pk)
        inst_b = AIPromptTemplate.objects.get(pk=tpl.pk)

        inst_a.system_persona = "新版人设"
        inst_a.save()
        inst_a.refresh_from_db()
        self.assertEqual(inst_a.version, 2)

        # inst_b 内存仍持有 version=1，提交与数据库相同的新人设
        inst_b.system_persona = "新版人设"
        inst_b.save()
        tpl.refresh_from_db()
        self.assertEqual(tpl.version, 2)
        self.assertEqual(inst_b.version, 2)

    def test_bootstrap_blocks_unauthorized_page_enumeration_and_empty_binding_ctypes(self):
        """P2-13: 无权页面调 bootstrap 先返回 403 不泄漏存在性；无适配器时绑定表单不暴露全库 ContentType。"""
        from content_ai.forms import AIPromptBindingAdminForm

        ai_perm = Permission.objects.get(content_type__app_label="content_ai", codename="use_ai_assistant")
        self.editor.user_permissions.add(ai_perm)
        client = Client()
        client.force_login(self.editor)

        # self.editor 对 HomePage（未授权且未接入适配器）没有编辑权，必须先被 403 拒绝而非返回 supported=false
        resp = client.get(f"/admin/content-ai/editor/bootstrap/?page_id={self.home.id}")
        self.assertEqual(resp.status_code, 403)

        # 不存在的 page_id 同样返回 403
        resp_missing = client.get("/admin/content-ai/editor/bootstrap/?page_id=99999999")
        self.assertEqual(resp_missing.status_code, 403)

        # 适配器列表为空时，AIPromptBindingAdminForm 不应回退全库 ContentType
        with mock.patch("content_ai.forms.list_ai_page_adapters", return_value=[]):
            form = AIPromptBindingAdminForm()
            self.assertEqual(form.fields["page_content_type"].queryset.count(), 0)

    def test_page_edit_view_loads_content_ai_css_and_js(self):
        """真机回归锁：Wagtail 8.1 编辑页必须通过 insert_global_admin_css 加载 admin-content-ai.css。"""
        blog_idx = BlogIndexPage(title="编辑资产检查", slug=f"asset-idx-{uuid4().hex[:6]}")
        self.home.add_child(instance=blog_idx)
        blog = BlogPage(title="编辑页样式检查", slug=f"asset-blog-{uuid4().hex[:6]}")
        blog_idx.add_child(instance=blog)

        client = Client()
        client.force_login(self.superuser)
        resp = client.get(f"/admin/pages/{blog.id}/edit/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("admin-content-ai.css", html)
        self.assertIn("admin-ai-assistant.js", html)


# ==============================================================================
# 8. 第 2 期：大纲骨架、局部改写双栏 Diff 与发布前结构体检
# ==============================================================================


@override_settings(CONTENT_AI_ENCRYPTION_KEYS=TEST_FERNET_KEY)
class ContentAIPhase2WritingAssistantTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.infra = ensure_author_role_infrastructure()
        cls.authors_group = cls.infra["authors_group"]
        cls.editors_group, _ = Group.objects.get_or_create(name="ContentAIPhase2Editors")
        access_admin_perm = Permission.objects.get(
            content_type__app_label="wagtailadmin",
            codename="access_admin",
        )
        cls.use_ai_perm = Permission.objects.get(
            content_type__app_label="content_ai",
            codename="use_ai_assistant",
        )
        cls.editors_group.permissions.add(access_admin_perm)
        cls.authors_group.permissions.add(cls.use_ai_perm)

        cls.site, cls.home = _ensure_site_and_home()
        cls.blog_idx = BlogIndexPage(title="二期测试博客栏目", slug=f"p2-blog-idx-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.blog_idx)
        cls.blog_idx.save_revision().publish()

        cls.guide_idx = GuideIndexPage(title="二期测试指南栏目", slug=f"p2-guide-idx-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.guide_idx)
        cls.guide_idx.save_revision().publish()

        cls.port_idx = PortfolioIndexPage(title="二期测试项目栏目", slug=f"p2-port-idx-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.port_idx)
        cls.port_idx.save_revision().publish()

        cls.topic = GuideTopic.objects.create(name="二期测试专题", slug=f"p2-topic-{uuid4().hex[:6]}")

    def setUp(self):
        super().setUp()
        cache.clear()
        suffix = uuid4().hex[:6]
        self.superuser = User.objects.create_superuser(
            username=f"p2_su_{suffix}",
            email=f"p2_su_{suffix}@example.com",
            password="Password123!",
        )
        self.editor_no_ai = User.objects.create_user(
            username=f"p2_ed_{suffix}",
            password="Password123!",
            is_staff=True,
        )
        self.editor_no_ai.groups.add(self.editors_group)

        self.author_a = User.objects.create_user(
            username=f"p2_auth_a_{suffix}",
            password="Password123!",
        )
        self.author_a.groups.add(self.authors_group)

        self.author_b = User.objects.create_user(
            username=f"p2_auth_b_{suffix}",
            password="Password123!",
        )
        self.author_b.groups.add(self.authors_group)

        self.channel = _make_encrypted_channel(name=f"二期运行渠道-{suffix}", models=["gpt-4o-mini"])
        self.site_cfg = AIServiceSettings.objects.create(
            site=self.site,
            ai_enabled=True,
            text_channel=self.channel,
            text_model="gpt-4o-mini",
        )
        self.client = Client(HTTP_HOST="localhost")

    def _create_blog_for(self, owner: User, title: str = "二期博客文章") -> BlogPage:
        page = BlogPage(
            title=title,
            slug=f"p2-blog-{uuid4().hex[:6]}",
            owner=owner,
            live=False,
            body=[("markdown", {"markdown": "## 正文小节\n\n" + ("这是用于二期自动化回归测试的充足正文说明内容。" * 4)})],
        )
        self.blog_idx.add_child(instance=page)
        page.save_revision(user=owner)
        page.refresh_from_db()
        return page

    def _create_guide_for(self, owner: User, title: str = "二期实操指南") -> GuidePage:
        page = GuidePage(
            title=title,
            slug=f"p2-guide-{uuid4().hex[:6]}",
            owner=owner,
            live=False,
            topic=self.topic,
            body=[("step", {"step_number": "1", "title": "初始化", "content": "<p>完成环境检查与初始化步骤。</p>"})],
        )
        self.guide_idx.add_child(instance=page)
        page.save_revision(user=owner)
        page.refresh_from_db()
        return page

    def _create_project_for(self, owner: User, title: str = "二期开源项目") -> ProjectPage:
        page = ProjectPage(
            title=title,
            slug=f"p2-proj-{uuid4().hex[:6]}",
            owner=owner,
            live=False,
            body=[("markdown", {"markdown": "## 项目简介\n\n" + ("围绕 PostgreSQL 与 Wagtail 打造的开源组件。" * 4)})],
        )
        self.port_idx.add_child(instance=page)
        page.save_revision(user=owner)
        page.refresh_from_db()
        return page

    def test_bootstrap_phase2_payload_and_adapter_capabilities(self):
        blog_page = self._create_blog_for(self.author_a)
        guide_page = self._create_guide_for(self.superuser)
        bootstrap_url = reverse("content_ai_editor_bootstrap")

        self.client.force_login(self.author_a)
        r_blog = self.client.get(bootstrap_url, {"page_id": blog_page.pk})
        self.assertEqual(r_blog.status_code, 200, r_blog.content)
        blog_data = r_blog.json()
        self.assertTrue(blog_data["supported"])
        self.assertFalse(blog_data["adapter"]["supports_guide_steps"])
        self.assertEqual(len(blog_data["outline_styles"]), 5)
        self.assertEqual([item["id"] for item in blog_data["outline_styles"]], [item["id"] for item in OUTLINE_STYLES])
        self.assertEqual(len(blog_data["rewrite_actions"]), 6)
        self.assertEqual([item["id"] for item in blog_data["rewrite_actions"]], [item["id"] for item in REWRITE_ACTIONS])
        self.assertEqual(
            set(blog_data["endpoints"].keys()),
            {"generate", "outline", "rewrite", "structure_check", "image_annotate"},
        )
        self.assertEqual(blog_data["endpoints"]["outline"], reverse("content_ai_editor_outline"))
        self.assertEqual(blog_data["endpoints"]["rewrite"], reverse("content_ai_editor_rewrite"))
        self.assertEqual(blog_data["endpoints"]["structure_check"], reverse("content_ai_editor_structure_check"))
        self.assertEqual(blog_data["endpoints"]["image_annotate"], reverse("content_ai_editor_image_annotate"))

        self.client.force_login(self.superuser)
        r_guide = self.client.get(bootstrap_url, {"page_id": guide_page.pk})
        self.assertEqual(r_guide.status_code, 200, r_guide.content)
        guide_data = r_guide.json()
        self.assertTrue(guide_data["supported"])
        self.assertTrue(guide_data["adapter"]["supports_guide_steps"])

    def test_phase2_endpoints_permission_csrf_and_unsupported_adapter(self):
        page_a = self._create_blog_for(self.author_a, "作者A文章")
        page_b = self._create_blog_for(self.author_b, "作者B文章")
        endpoint_payloads = (
            (reverse("content_ai_editor_outline"), {"topic": "架构演进大纲", "allow_external_ai": False}),
            (
                reverse("content_ai_editor_rewrite"),
                {"selected_text": "原始待润色段落文本内容。", "action": "proofread", "allow_external_ai": False},
            ),
            (
                reverse("content_ai_editor_structure_check"),
                {
                    "blocks": [{"type": "markdown", "value": "## 第一节\n\n" + ("有效正文说明。" * 25)}],
                    "meta": {"title": "体检标题", "summary_or_intro": "体检简介", "tags": ["测试"], "has_cover": True},
                },
            ),
        )

        # 1) 无 content_ai.use_ai_assistant 权限返回 403
        self.client.force_login(self.editor_no_ai)
        for url, base_body in endpoint_payloads:
            resp = self.client.post(
                url,
                data=json.dumps({"page_id": page_a.pk, **base_body}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 403, f"无权限访问 {url} 应返回 403")

        # 2) 无页面编辑权限（他人草稿）返回 403
        self.client.force_login(self.author_a)
        for url, base_body in endpoint_payloads:
            resp = self.client.post(
                url,
                data=json.dumps({"page_id": page_b.pk, **base_body}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 403, f"越权编辑 {url} 应返回 403")

        # 3) 锁定页返回 403
        page_a.locked = True
        page_a.locked_by = self.superuser
        page_a.save(update_fields=["locked", "locked_by"])
        for url, base_body in endpoint_payloads:
            resp = self.client.post(
                url,
                data=json.dumps({"page_id": page_a.pk, **base_body}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 403, f"锁定页 {url} 应返回 403")
        page_a.locked = False
        page_a.locked_by = None
        page_a.save(update_fields=["locked", "locked_by"])

        # 4) 回收站页返回 403
        RecycleService.recycle_page_or_subtree(page_a, system_authorized=True)
        for url, base_body in endpoint_payloads:
            resp = self.client.post(
                url,
                data=json.dumps({"page_id": page_a.pk, **base_body}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 403, f"回收站页 {url} 应返回 403")

        # 5) CSRF 严格校验：缺省 token 拦截为 403，携带 token 放行 200
        page_ok = self._create_blog_for(self.author_a, "CSRF校验文章")
        csrf_client = Client(HTTP_HOST="localhost", enforce_csrf_checks=True)
        csrf_client.force_login(self.author_a)
        for url, base_body in endpoint_payloads:
            resp_no_csrf = csrf_client.post(
                url,
                data=json.dumps({"page_id": page_ok.pk, **base_body}),
                content_type="application/json",
            )
            self.assertEqual(resp_no_csrf.status_code, 403, f"缺少 CSRF Token 访问 {url} 应返回 403")

        edit_page_resp = csrf_client.get(f"/admin/pages/{page_ok.pk}/edit/")
        self.assertEqual(edit_page_resp.status_code, 200)
        csrf_token = csrf_client.cookies["csrftoken"].value
        for url, base_body in endpoint_payloads:
            resp_with_csrf = csrf_client.post(
                url,
                data=json.dumps({"page_id": page_ok.pk, **base_body}),
                content_type="application/json",
                HTTP_X_CSRFTOKEN=csrf_token,
            )
            self.assertEqual(resp_with_csrf.status_code, 200, f"携带 CSRF Token 访问 {url} 失败: {resp_with_csrf.content}")
            self.assertTrue(resp_with_csrf.json()["ok"])

        # 6) 未注册页面类型（HomePage）返回 403；仅声明 metadata 能力的虚拟适配器返回受控 400
        self.client.force_login(self.superuser)
        for url, base_body in endpoint_payloads:
            resp_unreg = self.client.post(
                url,
                data=json.dumps({"page_id": self.home.pk, **base_body}),
                content_type="application/json",
            )
            self.assertEqual(resp_unreg.status_code, 403)

        snapshot = list_ai_page_adapters()
        virtual_metadata_only = AIPageAdapter(
            type_key="virtual_metadata_only_home",
            model_label="home.HomePage",
            label="仅元数据虚拟首页",
            supported_abilities=("metadata",),
        )
        try:
            register_ai_page_adapter(virtual_metadata_only)
            for url, base_body in endpoint_payloads:
                resp_400 = self.client.post(
                    url,
                    data=json.dumps({"page_id": self.home.pk, **base_body}),
                    content_type="application/json",
                )
                self.assertEqual(resp_400.status_code, 400, f"不支持对应能力的适配器应返回 400: {url}")
                self.assertFalse(resp_400.json()["ok"])

            with self.assertRaises(ValueError):
                generate_page_outline(
                    user=self.superuser,
                    site=self.site,
                    adapter=virtual_metadata_only,
                    payload={"topic": "能力拦截测试"},
                )
            with self.assertRaises(ValueError):
                rewrite_page_selection(
                    user=self.superuser,
                    site=self.site,
                    adapter=virtual_metadata_only,
                    payload={"selected_text": "待改写文本", "action": "polish"},
                )
            with self.assertRaises(ValueError):
                check_page_structure(
                    user=self.superuser,
                    site=self.site,
                    adapter=virtual_metadata_only,
                    payload={"raw_markdown": "## 标题\n\n正文"},
                )
        finally:
            clear_ai_page_adapters()
            for item in snapshot:
                register_ai_page_adapter(item)

    def test_outline_local_five_styles_and_guide_steps_vs_blog_downgrade(self):
        blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        guide_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "guide_page")
        blog_page = self._create_blog_for(self.superuser)
        guide_page = self._create_guide_for(self.superuser)

        for style_item in OUTLINE_STYLES:
            res = generate_page_outline(
                user=self.superuser,
                site=self.site,
                adapter=blog_adapter,
                page=blog_page,
                payload={
                    "topic": "PostgreSQL 索引与查询优化",
                    "key_points": "- B-Tree 复合索引前缀\n- 避免全表扫描与游标分页",
                    "style_key": style_item["id"],
                    "allow_external_ai": False,
                },
            )
            self.assertEqual(res["source"], "local")
            self.assertEqual(res["style_key"], style_item["id"])
            self.assertTrue(res["outline_markdown"].strip())
            self.assertGreaterEqual(len(res["sections"]), 4)
            self.assertEqual(res["blocks_to_insert"][0]["type"], "markdown")

        # GuidePage 请求 guide_steps 返回 lead + step 积木数组
        guide_res = generate_page_outline(
            user=self.superuser,
            site=self.site,
            adapter=guide_adapter,
            page=guide_page,
            payload={
                "topic": "Docker 部署 Wagtail 生产环境",
                "key_points": "准备镜像\n配置 PostgreSQL\n反向代理验证",
                "style_key": "practical_guide",
                "insert_mode": "guide_steps",
                "allow_external_ai": False,
            },
        )
        self.assertEqual(guide_res["source"], "local")
        self.assertEqual(guide_res["insert_mode"], "guide_steps")
        self.assertEqual(guide_res["blocks_to_insert"][0]["type"], "lead")
        step_blocks = [b for b in guide_res["blocks_to_insert"] if b["type"] == "step"]
        self.assertGreaterEqual(len(step_blocks), 3)
        self.assertEqual(step_blocks[0]["value"]["step_number"], "1")

        # BlogPage 请求 guide_steps 自动降级为 markdown
        blog_downgrade = generate_page_outline(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={
                "topic": "缓存穿透治理",
                "insert_mode": "guide_steps",
                "allow_external_ai": False,
            },
        )
        self.assertEqual(blog_downgrade["insert_mode"], "markdown")
        self.assertEqual(blog_downgrade["blocks_to_insert"][0]["type"], "markdown")
        self.assertTrue(any("降级为 Markdown" in w for w in blog_downgrade["warnings"]))

        # 通过视图接口验证 guide_steps 响应
        self.client.force_login(self.superuser)
        resp = self.client.post(
            reverse("content_ai_editor_outline"),
            data=json.dumps(
                {
                    "page_id": guide_page.pk,
                    "topic": "Redis 哨兵切换演练",
                    "insert_mode": "guide_steps",
                    "allow_external_ai": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["insert_mode"], "guide_steps")

    def test_outline_external_ai_strips_scripts_redacts_secrets_and_respects_kill_switch(self):
        blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        blog_page = self._create_blog_for(self.superuser)

        mock_llm = _SequenceMockLLM(
            [
                LLMResult(
                    raw_text="{}",
                    parsed_json={
                        "title_suggestion": "<script>alert(1)</script>安全加固大纲",
                        "sections": [
                            {
                                "heading": "## <script>evil()</script>一、边界隔离",
                                "level": 2,
                                "bullets": [
                                    "<img src=x onerror=alert(2)>隔离密钥并脱敏凭据",
                                    "- 校验<b>权限边界</b>",
                                ],
                            },
                            {
                                "heading": "二、审计与降级",
                                "level": 3,
                                "bullets": ["记录延迟与来源状态"],
                            },
                        ],
                    },
                )
            ]
        )

        res = generate_page_outline(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={
                "topic": "API 密钥托管设计",
                "key_points": "- 禁止泄露测试密钥 sk-secret-key-99999\n- 支持多密钥轮换",
                "style_key": "structured_essay",
            },
            llm_client_override=mock_llm,
        )
        self.assertEqual(res["source"], "ai")
        self.assertEqual(len(mock_llm.seen_requests), 1)
        sent_digest = mock_llm.seen_requests[0].digest_text
        self.assertNotIn("sk-secret-key-99999", sent_digest)
        self.assertIn("[REDACTED]", sent_digest)

        self.assertEqual(res["title_suggestion"], "安全加固大纲")
        self.assertNotIn("<script", res["outline_markdown"].lower())
        self.assertNotIn("alert(", res["outline_markdown"])
        self.assertNotIn("<img", res["outline_markdown"].lower())
        self.assertNotIn("sk-secret-key-99999", res["outline_markdown"])
        self.assertEqual(res["sections"][0]["heading"], "一、边界隔离")
        self.assertIn("隔离密钥并脱敏凭据", res["sections"][0]["bullets"])

        # 总开关 ai_enabled=False 一票否决：即使传 llm_client_override 也绝不外发
        self.site_cfg.ai_enabled = False
        self.site_cfg.save(update_fields=["ai_enabled"])
        never_called = mock.Mock()
        vetoed_res = generate_page_outline(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={
                "topic": "总开关测试",
                "key_points": "包含密钥 sk-secret-key-99999 的要点",
            },
            llm_client_override=SimpleNamespace(generate=never_called),
        )
        never_called.assert_not_called()
        self.assertEqual(vetoed_res["source"], "local")
        self.assertNotIn("sk-secret-key-99999", vetoed_res["outline_markdown"])

    def test_rewrite_actions_media_protection_redaction_and_diff_lines(self):
        blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        blog_page = self._create_blog_for(self.superuser)

        # 1) 6 种合法动作全部通过校验，非法动作返回 400
        for action_item in REWRITE_ACTIONS:
            local_res = rewrite_page_selection(
                user=self.superuser,
                site=self.site,
                adapter=blog_adapter,
                page=blog_page,
                payload={
                    "selected_text": "这是一段用于动作校验的测试文本。",
                    "action": action_item["id"],
                    "allow_external_ai": False,
                },
            )
            self.assertEqual(local_res["action"], action_item["id"])
            self.assertEqual(local_res["source"], "local")

        with self.assertRaises(ValueError):
            rewrite_page_selection(
                user=self.superuser,
                site=self.site,
                adapter=blog_adapter,
                page=blog_page,
                payload={"selected_text": "测试文本", "action": "unknown_action"},
            )

        self.client.force_login(self.superuser)
        r_bad_action = self.client.post(
            reverse("content_ai_editor_rewrite"),
            data=json.dumps({"page_id": blog_page.pk, "selected_text": "测试文本", "action": "unknown_action"}),
            content_type="application/json",
        )
        self.assertEqual(r_bad_action.status_code, 400)
        self.assertFalse(r_bad_action.json()["ok"])

        # 2) 媒体引用占位防损 + sk- 密钥脱敏 + 双栏 Diff + 丢图告警
        img_ref = "![架构图](asset://image/11111111-2222-3333-4444-555555555555)"
        doc_ref = "[下载](asset://document/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee)"
        selected_with_media = "\n".join(
            [
                "第一行保持不变。",
                f"系统架构如下图所示：{img_ref}",
                "请勿泄漏密钥 sk-secret-key-99999 给模型。",
                f"参考资料请点击 {doc_ref}。",
            ]
        )

        # 2a) 模型完整保留两个占位符：无损还原，diff_lines 包含 equal/delete/insert
        llm_preserve = _SequenceMockLLM(
            [
                LLMResult(
                    raw_text="{}",
                    parsed_json={
                        "rewritten_text": "\n".join(
                            [
                                "第一行保持不变。",
                                "整体架构图如下：[[CB_MEDIA_REF_0]]",
                                "请严格托管密钥，禁止明文外传。",
                                "完整附件见 [[CB_MEDIA_REF_1]]。",
                            ]
                        ),
                        "change_summary": "优化了架构图与附件说明表述，并保留全部媒体引用。",
                    },
                )
            ]
        )
        ok_res = rewrite_page_selection(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={"selected_text": selected_with_media, "action": "polish"},
            llm_client_override=llm_preserve,
        )
        self.assertEqual(ok_res["source"], "ai")
        sent_prompt = llm_preserve.seen_requests[0].digest_text
        self.assertNotIn("asset://image/", sent_prompt)
        self.assertNotIn("asset://document/", sent_prompt)
        self.assertNotIn("sk-secret-key-99999", sent_prompt)
        self.assertIn("[[CB_MEDIA_REF_0]]", sent_prompt)
        self.assertIn("[[CB_MEDIA_REF_1]]", sent_prompt)
        self.assertIn("[REDACTED]", sent_prompt)

        self.assertTrue(ok_res["preserved_media_refs"])
        self.assertEqual(ok_res["missing_media_count"], 0)
        self.assertIn(img_ref, ok_res["rewritten_text"])
        self.assertIn(doc_ref, ok_res["rewritten_text"])
        diff_types = {item["type"] for item in ok_res["diff_lines"]}
        self.assertEqual(diff_types, {"equal", "delete", "insert"})

        # 2b) 模型意外丢失第二个占位符：标记 preserved_media_refs=False 并给出遗漏告警
        llm_drop_media = _SequenceMockLLM(
            [
                LLMResult(
                    raw_text="{}",
                    parsed_json={
                        "rewritten_text": "第一行保持不变。\n架构图展示如下：[[CB_MEDIA_REF_0]]\n附件占位符被遗漏。",
                        "change_summary": "简化段落。",
                    },
                )
            ]
        )
        drop_res = rewrite_page_selection(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={"selected_text": selected_with_media, "action": "concise"},
            llm_client_override=llm_drop_media,
        )
        self.assertEqual(drop_res["source"], "ai")
        self.assertFalse(drop_res["preserved_media_refs"])
        self.assertGreaterEqual(drop_res["missing_media_count"], 1)
        self.assertIn(img_ref, drop_res["rewritten_text"])
        self.assertNotIn(doc_ref, drop_res["rewritten_text"])
        self.assertTrue(any("遗漏" in w for w in drop_res["warnings"]))

    def test_rewrite_local_fallback_proofread_list_and_kill_switch(self):
        blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        blog_page = self._create_blog_for(self.superuser)

        proofread_res = rewrite_page_selection(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={
                "selected_text": "中文标点,需要规整   \n\n\n\n`code,keep` ![图](asset://image/11111111-2222-3333-4444-555555555555)",
                "action": "proofread",
                "allow_external_ai": False,
            },
        )
        self.assertEqual(proofread_res["source"], "local")
        self.assertIn("未调用外部 AI 模型", proofread_res["change_summary"])
        self.assertIn("中文标点，需要规整", proofread_res["rewritten_text"])
        self.assertIn("`code,keep`", proofread_res["rewritten_text"])
        self.assertIn("![图](asset://image/11111111-2222-3333-4444-555555555555)", proofread_res["rewritten_text"])

        list_res = rewrite_page_selection(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={
                "selected_text": "第一点检查数据库连接。第二点校验缓存状态！\n![架构图](asset://image/11111111-2222-3333-4444-555555555555)",
                "action": "to_table_or_list",
                "allow_external_ai": False,
            },
        )
        self.assertEqual(list_res["source"], "local")
        self.assertIn("未调用外部 AI 模型", list_res["change_summary"])
        self.assertIn("- 第一点检查数据库连接。", list_res["rewritten_text"])
        self.assertIn("- 第二点校验缓存状态！", list_res["rewritten_text"])
        self.assertIn("- ![架构图](asset://image/11111111-2222-3333-4444-555555555555)", list_res["rewritten_text"])

        # 总开关关闭时一票否决，严禁外发
        self.site_cfg.ai_enabled = False
        self.site_cfg.save(update_fields=["ai_enabled"])
        never_called = mock.Mock()
        vetoed = rewrite_page_selection(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={"selected_text": "禁止外发的选区正文。", "action": "polish"},
            llm_client_override=SimpleNamespace(generate=never_called),
        )
        never_called.assert_not_called()
        self.assertEqual(vetoed["source"], "local")

    def test_structure_check_local_rules_and_code_block_heading_guard(self):
        blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        blog_page = self._create_blog_for(self.superuser)

        # 1) 短正文 + 缺标题/缺简介/无标签/无封面 + 跳级(H2->H4) + 空章节 + TODO/待补充 + 代码块 # 注释不误报
        short_check = check_page_structure(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={
                "blocks": [
                    {
                        "type": "markdown",
                        "value": "\n".join(
                            [
                                "## 空节",
                                "#### 跳级",
                                "```python",
                                "# c1",
                                "x = 1",
                                "```",
                                "TODO 待补充。",
                            ]
                        ),
                    },
                    {
                        "type": "code",
                        "value": {"language": "bash", "code": "# c2\nok"},
                    },
                ],
                "meta": {"title": "", "summary_or_intro": "", "tags": [], "has_cover": False},
            },
        )
        self.assertEqual(short_check["source"], "local")
        self.assertLess(short_check["stats"]["plain_text_chars"], 120)
        issues_by_title = {item["title"]: item for item in short_check["issues"]}
        self.assertEqual(issues_by_title["文章标题为空"]["severity"], "warning")
        self.assertEqual(issues_by_title["简介/摘要为空"]["severity"], "warning")
        self.assertEqual(issues_by_title["尚未设置标签"]["severity"], "suggestion")
        self.assertEqual(issues_by_title["尚未设置封面图"]["severity"], "suggestion")
        self.assertEqual(issues_by_title["正文内容偏短"]["severity"], "warning")
        self.assertEqual(issues_by_title["标题层级存在跳级"]["severity"], "warning")
        self.assertIn("H2 → H4", issues_by_title["标题层级存在跳级"]["detail"])
        self.assertNotIn("c1", issues_by_title["标题层级存在跳级"]["detail"])
        self.assertNotIn("c2", issues_by_title["标题层级存在跳级"]["detail"])
        self.assertEqual(issues_by_title["存在空章节"]["severity"], "warning")
        self.assertIn("空节", issues_by_title["存在空章节"]["detail"])
        self.assertEqual(issues_by_title["存在未完成占位词"]["severity"], "warning")
        self.assertIn("TODO", issues_by_title["存在未完成占位词"]["detail"])
        self.assertIn("待补充", issues_by_title["存在未完成占位词"]["detail"])

        # 2) 超长标题(>60) + 超长自然段(>500) + 正常层级与代码块注释不误报
        long_para = "这是一段用于测试超长段落识别的连续中文技术说明正文。" * 25
        self.assertGreater(len(long_para), 500)
        long_check = check_page_structure(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={
                "blocks": [
                    {
                        "type": "markdown",
                        "value": (
                            "## 二级标题\n\n"
                            "### 三级标题\n\n"
                            "```python\n# fenced comment\n```\n\n"
                            f"{long_para}"
                        ),
                    },
                    {
                        "type": "code",
                        "value": {"language": "python", "code": "# code block comment\nprint(1)"},
                    },
                ],
                "meta": {
                    "title": "超" * 65,
                    "summary_or_intro": "已有完整简介导语",
                    "tags": ["Python"],
                    "has_cover": True,
                    "extra": {"intro": "已有完整简介导语"},
                },
            },
        )
        long_by_title = {item["title"]: item for item in long_check["issues"]}
        self.assertEqual(long_by_title["文章标题偏长"]["severity"], "suggestion")
        self.assertEqual(long_by_title["存在单段过长"]["severity"], "suggestion")
        self.assertEqual(long_by_title["标题层级连续规范"]["severity"], "pass")
        self.assertNotIn("标题层级存在跳级", long_by_title)

    def test_structure_check_adapter_rules_and_ai_review_graceful_degradation(self):
        blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        guide_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "guide_page")
        project_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "project_page")

        blog_page = self._create_blog_for(self.superuser)
        guide_page = self._create_guide_for(self.superuser)
        project_page = self._create_project_for(self.superuser)

        base_body_blocks = [
            {"type": "markdown", "value": "## 架构概述\n\n" + ("使用 Django 与 PostgreSQL 构建可扩展的博客内容底座。" * 5)}
        ]
        base_meta = {
            "title": "合规页面标题",
            "summary_or_intro": "完整的导读简介信息。",
            "tags": ["Wagtail"],
            "has_cover": True,
        }

        # 1a) GuidePage 缺 step 积木和缺 topic -> 返回两条 warning
        guide_missing = check_page_structure(
            user=self.superuser,
            site=self.site,
            adapter=guide_adapter,
            page=guide_page,
            payload={"blocks": base_body_blocks, "meta": {**base_meta, "extra": {}}},
        )
        guide_missing_map = {item["title"]: item for item in guide_missing["issues"]}
        self.assertEqual(guide_missing_map["缺少实操步骤积木"]["severity"], "warning")
        self.assertEqual(guide_missing_map["未绑定专栏主题"]["severity"], "warning")

        # 1b) GuidePage 补齐 step 积木和 topic -> 返回 pass
        guide_ready = check_page_structure(
            user=self.superuser,
            site=self.site,
            adapter=guide_adapter,
            page=guide_page,
            payload={
                "blocks": [
                    {
                        "type": "step",
                        "value": {"step_number": "1", "title": "部署准备", "content": "<p>" + ("完成依赖安装与环境变量校验。" * 6) + "</p>"},
                    }
                ],
                "meta": {**base_meta, "extra": {"topic": str(self.topic.id)}},
            },
        )
        guide_ready_map = {item["title"]: item for item in guide_ready["issues"]}
        self.assertEqual(guide_ready_map["专题指南门禁预检通过"]["severity"], "pass")

        # 2) BlogPage 缺 intro 返回 suggestion
        blog_missing_intro = check_page_structure(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={"blocks": base_body_blocks, "meta": {**base_meta, "summary_or_intro": "", "extra": {}}},
        )
        blog_map = {item["title"]: item for item in blog_missing_intro["issues"]}
        self.assertEqual(blog_map["缺少简介导语"]["severity"], "suggestion")

        # 3) ProjectPage 缺 repo_url 返回 suggestion
        proj_missing_repo = check_page_structure(
            user=self.superuser,
            site=self.site,
            adapter=project_adapter,
            page=project_page,
            payload={"blocks": base_body_blocks, "meta": {**base_meta, "extra": {"repo_url": ""}}},
        )
        proj_map = {item["title"]: item for item in proj_missing_repo["issues"]}
        self.assertEqual(proj_map["未填写代码仓库链接"]["severity"], "suggestion")

        # 4) 开启 include_ai_review=True：正常合并 AI 审读建议 (category="ai_review")
        llm_review_ok = _SequenceMockLLM(
            [
                LLMResult(
                    raw_text="{}",
                    parsed_json={
                        "review_items": [
                            {
                                "severity": "suggestion",
                                "title": "<script>alert(1)</script>建议补充性能压测对比",
                                "detail": "在架构概述之后补充 <b>基准测试</b> 数据可增强说服力。",
                            }
                        ]
                    },
                )
            ]
        )
        with_ai = check_page_structure(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={"blocks": base_body_blocks, "meta": base_meta, "include_ai_review": True},
            llm_client_override=llm_review_ok,
        )
        self.assertEqual(with_ai["source"], "local+ai")
        ai_items = [item for item in with_ai["issues"] if item["category"] == "ai_review"]
        self.assertEqual(len(ai_items), 1)
        self.assertEqual(ai_items[0]["title"], "建议补充性能压测对比")
        self.assertNotIn("<script", ai_items[0]["title"])
        self.assertNotIn("<b>", ai_items[0]["detail"])

        # 5) 外部模型异常时优雅降级，仍完整返回本地体检结果
        llm_review_fail = _SequenceMockLLM(
            [LLMProviderError(category="timeout", message="upstream timeout", is_retriable=False)]
        )
        degraded = check_page_structure(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={"blocks": base_body_blocks, "meta": base_meta, "include_ai_review": True},
            llm_client_override=llm_review_fail,
        )
        self.assertEqual(degraded["source"], "local")
        self.assertGreater(len(degraded["issues"]), 0)
        self.assertEqual(
            degraded["summary_counts"]["warning"] + degraded["summary_counts"]["suggestion"] + degraded["summary_counts"]["pass"],
            len(degraded["issues"]),
        )
        self.assertTrue(any("AI 深度审读未完成" in w for w in degraded["warnings"]))

        # 6) 总开关关闭时即使 include_ai_review=True 也绝不外发
        self.site_cfg.ai_enabled = False
        self.site_cfg.save(update_fields=["ai_enabled"])
        never_called = mock.Mock()
        vetoed = check_page_structure(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            page=blog_page,
            payload={"blocks": base_body_blocks, "meta": base_meta, "include_ai_review": True},
            llm_client_override=SimpleNamespace(generate=never_called),
        )
        never_called.assert_not_called()
        self.assertEqual(vetoed["source"], "local")


# ==============================================================================
# 9. 第 3 期：图片 AI 辅助注释、Pillow 安全预处理与私有媒体隔离
# ==============================================================================


@override_settings(CONTENT_AI_ENCRYPTION_KEYS=TEST_FERNET_KEY)
class ContentAIPhase3ImageAnnotationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.infra = ensure_author_role_infrastructure()
        cls.authors_group = cls.infra["authors_group"]
        cls.workspace_collection = cls.infra["workspace_collection"]
        cls.public_collection = cls.infra["public_collection"]

        cls.editors_group, _ = Group.objects.get_or_create(name="ContentAIPhase3Editors")
        access_admin_perm = Permission.objects.get(
            content_type__app_label="wagtailadmin",
            codename="access_admin",
        )
        cls.use_ai_perm = Permission.objects.get(
            content_type__app_label="content_ai",
            codename="use_ai_assistant",
        )
        cls.editors_group.permissions.add(access_admin_perm)
        cls.authors_group.permissions.add(cls.use_ai_perm)

        cls.site, cls.home = _ensure_site_and_home()
        cls.blog_idx = BlogIndexPage(title="三期测试博客栏目", slug=f"p3-blog-idx-{uuid4().hex[:6]}")
        cls.home.add_child(instance=cls.blog_idx)
        cls.blog_idx.save_revision().publish()

    def setUp(self):
        super().setUp()
        cache.clear()
        suffix = uuid4().hex[:6]
        self.superuser = User.objects.create_superuser(
            username=f"p3_su_{suffix}",
            email=f"p3_su_{suffix}@example.com",
            password="Password123!",
        )
        self.editor_no_ai = User.objects.create_user(
            username=f"p3_ed_{suffix}",
            password="Password123!",
            is_staff=True,
        )
        self.editor_no_ai.groups.add(self.editors_group)

        self.author_a = User.objects.create_user(
            username=f"p3_auth_a_{suffix}",
            password="Password123!",
        )
        self.author_a.groups.add(self.authors_group)

        self.author_b = User.objects.create_user(
            username=f"p3_auth_b_{suffix}",
            password="Password123!",
        )
        self.author_b.groups.add(self.authors_group)

        self.text_channel = _make_encrypted_channel(name=f"三期文本渠道-{suffix}", models=["gpt-4o-mini"])
        self.vision_channel = _make_encrypted_channel(
            name=f"三期视觉渠道-{suffix}",
            driver="httpx",
            protocol_mode="chat_completions",
            models=["gpt-4o"],
        )
        self.site_cfg = AIServiceSettings.objects.create(
            site=self.site,
            ai_enabled=True,
            text_channel=self.text_channel,
            text_model="gpt-4o-mini",
            vision_enabled=True,
            vision_channel=self.vision_channel,
            vision_model="gpt-4o",
        )
        self.client = Client(HTTP_HOST="localhost")

    def _create_blog_for(self, owner: User, title: str = "三期博客文章") -> BlogPage:
        page = BlogPage(
            title=title,
            slug=f"p3-blog-{uuid4().hex[:6]}",
            owner=owner,
            live=False,
            body=[("markdown", {"markdown": "## 图片测试\n\n" + ("正文段落说明内容。" * 5)})],
        )
        self.blog_idx.add_child(instance=page)
        page.save_revision(user=owner)
        page.refresh_from_db()
        return page

    def _create_image(
        self,
        *,
        owner: User,
        collection,
        visibility: str,
        title: str,
        description: str = "",
        caption: str = "",
        size: tuple[int, int] = (160, 100),
    ) -> CustomImage:
        buf = io.BytesIO()
        PILImage.new("RGB", size, color=(36, 112, 198)).save(buf, format="PNG")
        upload = SimpleUploadedFile(f"{uuid4().hex[:8]}.png", buf.getvalue(), content_type="image/png")
        return CustomImage.objects.create(
            title=title,
            file=upload,
            collection=collection,
            uploaded_by_user=owner,
            visibility=visibility,
            description=description,
            caption=caption,
        )

    def test_preprocess_image_bytes_for_vision_exif_strip_alpha_resize_and_malicious_guards(self):
        # 1) 2400x1600 带伪造 EXIF GPS 与 Orientation=6 旋转标记的 JPEG：
        # 归正+缩放后最长边 <= 1024，且重新打开后 getexif() 为空并彻底剥离 GPS 与软件标记
        large_img = PILImage.new("RGB", (2400, 1600), color=(40, 120, 210))
        exif = PILImage.Exif()
        exif[0x0112] = 6  # Rotate 90 CW -> 归正后为 1600x2400
        exif[0x0131] = "SecretCameraFirmware-999"
        exif[0x8825] = {1: "N", 2: (39.0, 54.0, 12.0), 3: "E", 4: (116.0, 23.0, 45.0)}
        jpeg_buf = io.BytesIO()
        large_img.save(jpeg_buf, format="JPEG", exif=exif, quality=85)

        res_jpeg = preprocess_image_bytes_for_vision(jpeg_buf.getvalue())
        self.assertTrue(res_jpeg["data_url"].startswith("data:image/jpeg;base64,"))
        self.assertLessEqual(max(res_jpeg["width"], res_jpeg["height"]), 1024)
        self.assertEqual(max(res_jpeg["width"], res_jpeg["height"]), 1024)

        decoded_jpeg = base64.b64decode(res_jpeg["data_url"].split(",", 1)[1])
        self.assertNotIn(b"SecretCameraFirmware-999", decoded_jpeg)
        with PILImage.open(io.BytesIO(decoded_jpeg)) as reopened:
            self.assertEqual(reopened.format, "JPEG")
            self.assertEqual(reopened.mode, "RGB")
            self.assertEqual(len(reopened.getexif()), 0)
            self.assertEqual(len(reopened.getexif().get_ifd(0x8825)), 0)

        # 2) 透明 RGBA PNG 合成白底转 RGB，且小图不放大
        rgba_img = PILImage.new("RGBA", (200, 100), (0, 0, 0, 0))
        for x in range(80, 120):
            for y in range(30, 70):
                rgba_img.putpixel((x, y), (255, 0, 0, 255))
        png_buf = io.BytesIO()
        rgba_img.save(png_buf, format="PNG")

        res_png = preprocess_image_bytes_for_vision(png_buf.getvalue())
        self.assertEqual(res_png["width"], 200)
        self.assertEqual(res_png["height"], 100)
        decoded_png = base64.b64decode(res_png["data_url"].split(",", 1)[1])
        with PILImage.open(io.BytesIO(decoded_png)) as reopened_png:
            self.assertEqual(reopened_png.mode, "RGB")
            self.assertEqual(reopened_png.size, (200, 100))
            bg_r, bg_g, bg_b = reopened_png.getpixel((5, 5))
            self.assertGreaterEqual(bg_r, 245)
            self.assertGreaterEqual(bg_g, 245)
            self.assertGreaterEqual(bg_b, 245)
            fg_r, fg_g, fg_b = reopened_png.getpixel((100, 50))
            self.assertGreaterEqual(fg_r, 230)
            self.assertLessEqual(fg_g, 25)
            self.assertLessEqual(fg_b, 25)

        # 3) 伪装 SVG、损坏字节、超像素上限（max_pixels）均抛出 ValueError 被拦截
        with self.assertRaises(ValueError):
            preprocess_image_bytes_for_vision(
                b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>'
            )
        with self.assertRaises(ValueError):
            preprocess_image_bytes_for_vision(b"\xff\xd8\xff\xe0corrupted-not-a-valid-jpeg-payload")
        with self.assertRaises(ValueError):
            preprocess_image_bytes_for_vision(png_buf.getvalue(), max_pixels=10_000)

    def test_multimodal_provider_contracts_httpx_and_openai_sdk_store_false_and_repr_safe(self):
        sample_data_url = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAA=="
        req = LLMRequest(
            digest_text="请分析这张架构截图。",
            instructions="返回严格 JSON。",
            json_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {"caption": {"type": "string"}},
                "required": ["caption"],
            },
            model="gpt-4o",
            schema_name="vision_contract_test",
            image_data_urls=(sample_data_url,),
        )
        # 严禁在 repr 中泄露 base64 图像载荷
        self.assertNotIn("base64,", repr(req))
        self.assertNotIn("/9j/4AAQSkZJRg", repr(req))

        for mode in ("chat_completions", "chat_json_object", "responses"):
            # 1) HttpxProvider
            httpx_seen: list[tuple[str, dict]] = []

            def _httpx_handler(request: httpx.Request) -> httpx.Response:
                httpx_seen.append((request.url.path, json.loads(request.content.decode("utf-8"))))
                if mode == "responses":
                    return httpx.Response(200, json={"output_text": json.dumps({"caption": "httpx视觉图注"})})
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": json.dumps({"caption": "httpx视觉图注"})}}]},
                )

            hp = HttpxProvider(
                api_key="sk-vision-httpx-test",
                base_url="https://llm.example.invalid/v1",
                model="gpt-4o",
                mode=mode,
                transport=httpx.MockTransport(_httpx_handler),
            )
            h_res = hp.generate(req)
            self.assertEqual(h_res.parsed_json, {"caption": "httpx视觉图注"})
            self.assertEqual(len(httpx_seen), 1)
            h_path, h_body = httpx_seen[0]
            self.assertIs(h_body.get("store"), False)
            if mode == "responses":
                self.assertEqual(h_path, "/v1/responses")
                self.assertEqual(h_body["input"][0]["role"], "user")
                self.assertEqual(
                    h_body["input"][0]["content"],
                    [
                        {"type": "input_text", "text": "请分析这张架构截图。"},
                        {"type": "input_image", "image_url": sample_data_url},
                    ],
                )
            else:
                self.assertEqual(h_path, "/v1/chat/completions")
                self.assertEqual(
                    h_body["messages"][1]["content"],
                    [
                        {"type": "text", "text": "请分析这张架构截图。"},
                        {"type": "image_url", "image_url": {"url": sample_data_url, "detail": "auto"}},
                    ],
                )

            # 2) OpenAISDKProvider
            sdk_seen: list[tuple[str, dict]] = []

            def _sdk_handler(request: httpx.Request) -> httpx.Response:
                sdk_seen.append((request.url.path, json.loads(request.content.decode("utf-8"))))
                if mode == "responses":
                    return httpx.Response(
                        200,
                        json={
                            "id": "resp_vision_1",
                            "created_at": 1700000000,
                            "model": "gpt-4o",
                            "object": "response",
                            "output": [
                                {
                                    "id": "msg_vision_1",
                                    "type": "message",
                                    "role": "assistant",
                                    "status": "completed",
                                    "content": [
                                        {
                                            "type": "output_text",
                                            "text": json.dumps({"caption": "sdk视觉图注"}),
                                            "annotations": [],
                                        }
                                    ],
                                }
                            ],
                            "parallel_tool_calls": False,
                            "tool_choice": "none",
                            "tools": [],
                            "status": "completed",
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "id": "chatcmpl_vision_1",
                        "created_at": 1700000000,
                        "model": "gpt-4o",
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": json.dumps({"caption": "sdk视觉图注"}),
                                },
                            }
                        ],
                    },
                )

            sp = OpenAISDKProvider(
                api_key="sk-vision-sdk-test",
                base_url="https://llm.example.invalid/v1",
                model="gpt-4o",
                mode=mode,
                transport=httpx.MockTransport(_sdk_handler),
            )
            s_res = sp.generate(req)
            self.assertEqual(s_res.parsed_json, {"caption": "sdk视觉图注"})
            self.assertEqual(len(sdk_seen), 1)
            s_path, s_body = sdk_seen[0]
            self.assertIs(s_body.get("store"), False)
            if mode == "responses":
                self.assertEqual(s_path, "/v1/responses")
                self.assertEqual(
                    s_body["input"][0]["content"],
                    [
                        {"type": "input_text", "text": "请分析这张架构截图。"},
                        {"type": "input_image", "image_url": sample_data_url},
                    ],
                )
            else:
                self.assertEqual(s_path, "/v1/chat/completions")
                self.assertEqual(
                    s_body["messages"][1]["content"],
                    [
                        {"type": "text", "text": "请分析这张架构截图。"},
                        {"type": "image_url", "image_url": {"url": sample_data_url, "detail": "auto"}},
                    ],
                )

    def test_restricted_image_confirmation_gate_vision_kill_switch_and_readonly_db(self):
        restricted_img = self._create_image(
            owner=self.author_a,
            collection=self.workspace_collection,
            visibility=VisibilityChoices.RESTRICTED,
            title="受限原图标题",
            description="原始无障碍描述",
            caption="原始图注",
        )
        blog_a = self._create_blog_for(self.author_a, "作者A受限图测试文章")
        self.client.force_login(self.author_a)

        # 1) 未传 confirm_restricted_outbound=True：两个端点均返回 HTTP 409 + restricted_confirmation_required，且外部模型零调用
        with mock.patch("content_ai.vision.build_llm_client_from_config") as spy_builder:
            r_lib_409 = self.client.post(
                reverse("content_ai_image_annotate"),
                data=json.dumps({"image_id": restricted_img.pk}),
                content_type="application/json",
            )
            self.assertEqual(r_lib_409.status_code, 409)
            self.assertFalse(r_lib_409.json()["ok"])
            self.assertEqual(r_lib_409.json()["code"], "restricted_confirmation_required")

            r_ed_409 = self.client.post(
                reverse("content_ai_editor_image_annotate"),
                data=json.dumps({"page_id": blog_a.pk, "image_id": restricted_img.pk}),
                content_type="application/json",
            )
            self.assertEqual(r_ed_409.status_code, 409)
            self.assertFalse(r_ed_409.json()["ok"])
            self.assertEqual(r_ed_409.json()["code"], "restricted_confirmation_required")
            spy_builder.assert_not_called()

        # 2) 显式传入 confirm_restricted_outbound=True：放行调用视觉模型，返回结构化建议且绝不静默改写数据库记录
        lib_payload = {
            "title": "PostgreSQL 主从同步拓扑",
            "description": "主库通过流复制向两个只读从库同步 WAL 日志的架构图",
            "caption": "图 1：PostgreSQL 物理流复制架构",
            "is_decorative": False,
            "decorative_reason": "",
        }
        ed_payload = {
            "caption": "文章语境图注：主库写入后经 WAL 异步复制到只读节点",
            "alt_text": "包含主节点、WAL 发送进程与双从节点的数据流向示意图",
            "is_decorative": True,
            "decorative_reason": "该分隔配图仅作版式装饰，可按需留空 Alt",
        }
        mock_vision_client = _SequenceMockLLM(
            [
                LLMResult(raw_text=json.dumps(lib_payload), parsed_json=lib_payload),
                LLMResult(raw_text=json.dumps(ed_payload), parsed_json=ed_payload),
            ]
        )
        with mock.patch("content_ai.vision.build_llm_client_from_config", return_value=mock_vision_client):
            r_lib_ok = self.client.post(
                reverse("content_ai_image_annotate"),
                data=json.dumps({"image_id": restricted_img.pk, "confirm_restricted_outbound": True}),
                content_type="application/json",
            )
            self.assertEqual(r_lib_ok.status_code, 200, r_lib_ok.content)
            lib_data = r_lib_ok.json()
            self.assertTrue(lib_data["ok"])
            self.assertEqual(lib_data["source"], "ai")
            self.assertEqual(lib_data["suggestions"]["title"], lib_payload["title"])
            self.assertEqual(lib_data["suggestions"]["description"], lib_payload["description"])
            self.assertEqual(lib_data["suggestions"]["caption"], lib_payload["caption"])
            self.assertFalse(lib_data["suggestions"]["is_decorative"])

            r_ed_ok = self.client.post(
                reverse("content_ai_editor_image_annotate"),
                data=json.dumps(
                    {
                        "page_id": blog_a.pk,
                        "image_id": restricted_img.pk,
                        "confirm_restricted_outbound": True,
                    }
                ),
                content_type="application/json",
            )
            self.assertEqual(r_ed_ok.status_code, 200, r_ed_ok.content)
            ed_data = r_ed_ok.json()
            self.assertTrue(ed_data["ok"])
            self.assertEqual(ed_data["source"], "ai")
            self.assertEqual(ed_data["suggestions"]["caption"], ed_payload["caption"])
            self.assertEqual(ed_data["suggestions"]["alt_text"], ed_payload["alt_text"])
            self.assertTrue(ed_data["suggestions"]["is_decorative"])
            self.assertTrue(ed_data["suggestions"]["decorative_reason"])

        self.assertEqual(len(mock_vision_client.seen_requests), 2)
        restricted_img.refresh_from_db()
        self.assertEqual(restricted_img.title, "受限原图标题")
        self.assertEqual(restricted_img.description, "原始无障碍描述")
        self.assertEqual(restricted_img.caption, "原始图注")
        self.assertEqual(restricted_img.visibility, VisibilityChoices.RESTRICTED)

        # 3) vision_enabled=False 与 ai_enabled=False 一票否决：即使传 llm_client_override 也绝不外发
        blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        never_called = mock.Mock()

        self.site_cfg.vision_enabled = False
        self.site_cfg.save(update_fields=["vision_enabled"])
        lib_vetoed_v = annotate_library_image(
            user=self.author_a,
            site=self.site,
            image=restricted_img,
            confirm_restricted_outbound=True,
            llm_client_override=SimpleNamespace(generate=never_called),
        )
        ed_vetoed_v = annotate_page_block_image(
            user=self.author_a,
            site=self.site,
            adapter=blog_adapter,
            image=restricted_img,
            payload={"confirm_restricted_outbound": True},
            page=blog_a,
            llm_client_override=SimpleNamespace(generate=never_called),
        )
        never_called.assert_not_called()
        self.assertEqual(lib_vetoed_v["source"], "local")
        self.assertEqual(ed_vetoed_v["source"], "local")

        self.site_cfg.vision_enabled = True
        self.site_cfg.ai_enabled = False
        self.site_cfg.save(update_fields=["vision_enabled", "ai_enabled"])
        lib_vetoed_ai = annotate_library_image(
            user=self.author_a,
            site=self.site,
            image=restricted_img,
            confirm_restricted_outbound=True,
            llm_client_override=SimpleNamespace(generate=never_called),
        )
        ed_vetoed_ai = annotate_page_block_image(
            user=self.author_a,
            site=self.site,
            adapter=blog_adapter,
            image=restricted_img,
            payload={"confirm_restricted_outbound": True},
            page=blog_a,
            llm_client_override=SimpleNamespace(generate=never_called),
        )
        never_called.assert_not_called()
        self.assertEqual(lib_vetoed_ai["source"], "local")
        self.assertEqual(ed_vetoed_ai["source"], "local")

    def test_cross_author_image_isolation_permissions_and_csrf(self):
        img_a_restricted = self._create_image(
            owner=self.author_a,
            collection=self.workspace_collection,
            visibility=VisibilityChoices.RESTRICTED,
            title="作者A私有受限图",
        )
        img_public = self._create_image(
            owner=self.superuser,
            collection=self.public_collection,
            visibility=VisibilityChoices.PUBLIC,
            title="全站公共公开图",
        )
        page_a = self._create_blog_for(self.author_a, "作者A草稿")
        page_b = self._create_blog_for(self.author_b, "作者B草稿")

        # 1) 作者 B 拥有 use_ai_assistant 且对自己草稿 page_b 有编辑权，
        # 但传入作者 A 的 RESTRICTED 图片 ID 必须返回 403；传入 PUBLIC 图片放行
        self.client.force_login(self.author_b)
        r_ed_cross = self.client.post(
            reverse("content_ai_editor_image_annotate"),
            data=json.dumps(
                {
                    "page_id": page_b.pk,
                    "image_id": img_a_restricted.pk,
                    "allow_external_ai": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(r_ed_cross.status_code, 403)

        r_ed_pub = self.client.post(
            reverse("content_ai_editor_image_annotate"),
            data=json.dumps(
                {
                    "page_id": page_b.pk,
                    "image_id": img_public.pk,
                    "allow_external_ai": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(r_ed_pub.status_code, 200, r_ed_pub.content)
        self.assertTrue(r_ed_pub.json()["ok"])
        self.assertEqual(r_ed_pub.json()["source"], "local")

        # 2) 作者 B 通过媒体库 status 或 annotate 探测作者 A 私有图片必须返回 403
        r_status_cross = self.client.get(
            reverse("content_ai_image_status"),
            {"image_id": img_a_restricted.pk},
        )
        self.assertEqual(r_status_cross.status_code, 403)

        r_lib_cross = self.client.post(
            reverse("content_ai_image_annotate"),
            data=json.dumps({"image_id": img_a_restricted.pk, "allow_external_ai": False}),
            content_type="application/json",
        )
        self.assertEqual(r_lib_cross.status_code, 403)

        # 3) 无 use_ai_assistant 权限的非超管用户：status 返回 {"supported": False}，annotate 返回 403
        self.client.force_login(self.editor_no_ai)
        r_no_ai_status = self.client.get(reverse("content_ai_image_status"))
        self.assertEqual(r_no_ai_status.status_code, 200)
        self.assertEqual(r_no_ai_status.json(), {"supported": False})

        r_no_ai_lib = self.client.post(
            reverse("content_ai_image_annotate"),
            data=json.dumps({"image_id": img_public.pk, "allow_external_ai": False}),
            content_type="application/json",
        )
        self.assertEqual(r_no_ai_lib.status_code, 403)

        r_no_ai_ed = self.client.post(
            reverse("content_ai_editor_image_annotate"),
            data=json.dumps({"page_id": page_a.pk, "image_id": img_public.pk, "allow_external_ai": False}),
            content_type="application/json",
        )
        self.assertEqual(r_no_ai_ed.status_code, 403)

        # 4) 缺少 CSRF Token 的 POST 返回 403，携带合法 CSRF Token 放行 200
        csrf_client = Client(HTTP_HOST="localhost", enforce_csrf_checks=True)
        csrf_client.force_login(self.author_a)
        r_lib_no_csrf = csrf_client.post(
            reverse("content_ai_image_annotate"),
            data=json.dumps({"image_id": img_a_restricted.pk, "allow_external_ai": False}),
            content_type="application/json",
        )
        self.assertEqual(r_lib_no_csrf.status_code, 403)

        r_ed_no_csrf = csrf_client.post(
            reverse("content_ai_editor_image_annotate"),
            data=json.dumps({"page_id": page_a.pk, "image_id": img_a_restricted.pk, "allow_external_ai": False}),
            content_type="application/json",
        )
        self.assertEqual(r_ed_no_csrf.status_code, 403)

        img_edit_resp = csrf_client.get(reverse("wagtailimages:edit", args=[img_a_restricted.pk]))
        self.assertEqual(img_edit_resp.status_code, 200)
        csrf_token = csrf_client.cookies["csrftoken"].value

        r_lib_csrf_ok = csrf_client.post(
            reverse("content_ai_image_annotate"),
            data=json.dumps({"image_id": img_a_restricted.pk, "allow_external_ai": False}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(r_lib_csrf_ok.status_code, 200, r_lib_csrf_ok.content)
        self.assertTrue(r_lib_csrf_ok.json()["ok"])

        r_ed_csrf_ok = csrf_client.post(
            reverse("content_ai_editor_image_annotate"),
            data=json.dumps({"page_id": page_a.pk, "image_id": img_a_restricted.pk, "allow_external_ai": False}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(r_ed_csrf_ok.status_code, 200, r_ed_csrf_ok.content)
        self.assertTrue(r_ed_csrf_ok.json()["ok"])

    def test_page_block_context_redaction_vision_rate_limit_and_admin_image_assets(self):
        public_img = self._create_image(
            owner=self.superuser,
            collection=self.public_collection,
            visibility=VisibilityChoices.PUBLIC,
            title="脱敏与限流测试图",
        )
        blog_page = self._create_blog_for(self.superuser, "上下文脱敏测试页")
        blog_adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")

        # 1) 上下文自动剥离 sk-secret-key-99999、asset://image/... 与 X-Amz-Signature 签名链接
        valid_block_json = {
            "caption": "数据库集群监控图表",
            "alt_text": "展示主从延迟低于 5 毫秒的折线监控图",
            "is_decorative": False,
            "decorative_reason": "",
        }
        mock_llm = _SequenceMockLLM(
            [
                LLMResult(raw_text=json.dumps(valid_block_json), parsed_json=valid_block_json),
                LLMResult(raw_text=json.dumps(valid_block_json), parsed_json=valid_block_json),
                LLMResult(raw_text=json.dumps(valid_block_json), parsed_json=valid_block_json),
            ]
        )
        ctx_res = annotate_page_block_image(
            user=self.superuser,
            site=self.site,
            adapter=blog_adapter,
            image=public_img,
            page=blog_page,
            payload={
                "page_title": "排查指南 sk-secret-key-99999",
                "context_before": "先看旧截图 ![旧图](asset://image/11111111-2222-3333-4444-555555555555) 并排查 sk-secret-key-99999。",
                "context_after": "下载原件 https://cdn.example.invalid/raw.png?X-Amz-Signature=deadbeef123456&Expires=999999",
                "user_instruction": "重点说明延迟指标，忽略 sk-secret-key-99999",
            },
            llm_client_override=mock_llm,
        )
        self.assertEqual(ctx_res["source"], "ai")
        sent_prompt = mock_llm.seen_requests[0].digest_text
        self.assertNotIn("sk-secret-key-99999", sent_prompt)
        self.assertNotIn("asset://image/", sent_prompt)
        self.assertNotIn("X-Amz-Signature", sent_prompt)
        self.assertNotIn("deadbeef123456", sent_prompt)

        # 2) image_annotation 独立视觉限流（每分钟上限 2 次，第 3 次触发限流并优雅降级 local）
        cache.clear()
        lib_json = {
            "title": "监控趋势图",
            "description": "展示写入吞吐与响应延时曲线的图表",
            "caption": "吞吐与延时趋势",
            "is_decorative": False,
            "decorative_reason": "",
        }
        vision_rl_llm = _SequenceMockLLM(
            [
                LLMResult(raw_text=json.dumps(lib_json), parsed_json=lib_json),
                LLMResult(raw_text=json.dumps(lib_json), parsed_json=lib_json),
                LLMResult(raw_text=json.dumps(lib_json), parsed_json=lib_json),
            ]
        )
        r1 = annotate_library_image(
            user=self.author_a,
            site=self.site,
            image=public_img,
            llm_client_override=vision_rl_llm,
        )
        r2 = annotate_library_image(
            user=self.author_a,
            site=self.site,
            image=public_img,
            llm_client_override=vision_rl_llm,
        )
        r3 = annotate_library_image(
            user=self.author_a,
            site=self.site,
            image=public_img,
            llm_client_override=vision_rl_llm,
        )
        self.assertEqual(r1["source"], "ai")
        self.assertEqual(r2["source"], "ai")
        self.assertEqual(r3["source"], "local")
        self.assertEqual(len(vision_rl_llm.seen_requests), 2)
        self.assertTrue(any("每分钟上限 2 次" in w for w in r3["warnings"]))

        # 独立配额验证：image_annotation 耗尽后，同一用户的 metadata 文本限流仍可用
        meta_quota = acquire_rate_limit(
            site_id=int(self.site.id),
            user_id=int(self.author_a.id),
            ability_key="metadata",
        )
        try:
            self.assertTrue(meta_quota.allowed)
        finally:
            release_inflight_lock(meta_quota)

        # 3) 媒体库编辑页 /admin/images/<id>/ HTML 包含 admin-ai-image.js 与 admin-content-ai.css
        self.client.force_login(self.superuser)
        resp_img_edit = self.client.get(reverse("wagtailimages:edit", args=[public_img.pk]))
        self.assertEqual(resp_img_edit.status_code, 200)
        html = resp_img_edit.content.decode("utf-8")
        self.assertIn("admin-ai-image.js", html)
        self.assertIn("admin-content-ai.css", html)
        self.assertIn("CONTENT_AI_IMAGE_CONFIG", html)

    def test_phase3_redteam_security_hardening_regressions(self):
        """锁定第 3 期红队复核 P1-1/P1-2/P2-4/P2-5/P2-6/P2-7 六项安全加固。"""
        from io import BytesIO
        from django.core.exceptions import PermissionDenied
        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image as PILImage
        from wagtail.models import Collection
        from content_ai.engine.httpx_provider import _normalize_image_data_urls
        from content_ai.registry import get_ai_page_adapter
        from content_ai.vision import (
            RestrictedImageConfirmationError,
            annotate_library_image,
            annotate_page_block_image,
            authorize_page_block_image_access,
        )
        from media_library.models import VisibilityChoices

        buf = BytesIO()
        PILImage.new("RGBA", (160, 120), (20, 120, 200, 180)).save(buf, format="PNG")
        raw_png = buf.getvalue()

        # P1-1: 新上传临时图片默认按受限处理，未确认必须拦截 409
        upload_file = SimpleUploadedFile("fresh.png", raw_png, content_type="image/png")
        with self.assertRaises(RestrictedImageConfirmationError):
            annotate_library_image(
                user=self.author_a,
                site=self.site,
                uploaded_file=upload_file,
                confirm_restricted_outbound=False,
                llm_client_override=mock.Mock(),
            )

        # P1-2: 上传者的受限图片被移入无权访问的集合后，即使仍拥有其他集合权限也必须被 403 拦截
        root_col = Collection.get_first_root_node()
        other_col = root_col.add_child(name=f"隔离集合-{uuid4().hex[:6]}")
        moved_img = self._create_image(
            title="移出工作区的图",
            owner=self.author_a,
            collection=other_col,
            visibility=VisibilityChoices.RESTRICTED,
        )
        with self.assertRaises(PermissionDenied) as ctx_denied:
            authorize_page_block_image_access(self.author_a, image_id=moved_img.pk)

        # P2-4: 不存在与无权访问统一异常文案，杜绝枚举
        with self.assertRaises(PermissionDenied) as ctx_missing:
            authorize_page_block_image_access(self.author_a, image_id=99999998)
        self.assertEqual(str(ctx_denied.exception), str(ctx_missing.exception))

        # P2-5: Provider 仅允许内存 JPEG Base64 Data URL，拒绝远程 HTTP/云元数据/非法前缀
        for bad_url in (
            "http://169.254.169.254/latest/meta-data/",
            "https://evil.example.com/a.jpg",
            "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
            "data:image/jpeg;base64,!!!not-valid-base64!!!",
        ):
            with self.assertRaises(LLMProviderError) as ctx_url:
                _normalize_image_data_urls((bad_url,))
            self.assertEqual(ctx_url.exception.category, "invalid_input")

        # P2-6: JSON 字符串 "false" / "0" 绝不被 bool() 当成已确认
        own_restricted = self._create_image(
            title="布尔校验图",
            owner=self.author_a,
            collection=self.workspace_collection,
            visibility=VisibilityChoices.RESTRICTED,
        )
        blog_adapter = get_ai_page_adapter("blog_page")
        blog_a = self._create_blog_for(self.author_a, title="三期红队测试博客")
        for falsy_str in ("false", "0", "true", 1):
            with self.assertRaises(RestrictedImageConfirmationError):
                annotate_page_block_image(
                    user=self.author_a,
                    site=self.site,
                    adapter=blog_adapter,
                    image=own_restricted,
                    payload={"confirm_restricted_outbound": falsy_str},
                    page=blog_a,
                    llm_client_override=mock.Mock(),
                )

        # P2-7: 限流触发时必须在 Pillow 解码前直接拦截，不消耗解码资源
        public_img = self._create_image(
            title="限流前拦截图",
            owner=self.author_a,
            collection=self.public_collection,
            visibility=VisibilityChoices.PUBLIC,
        )
        cache.clear()
        Tag.objects.get_or_create(name="风景摄影")
        tags_llm = _SequenceMockLLM(
            [
                LLMResult(
                    raw_text="{}",
                    parsed_json={
                        "title": "晨雾山巅古堡",
                        "description": "朝阳映照晨雾与山巅古城堡的航拍画面。",
                        "caption": "金色晨光中的山巅城堡。",
                        "tags": ["风景摄影", "古城堡", "#航拍"],
                        "is_decorative": False,
                        "decorative_reason": "",
                    },
                )
            ]
        )
        res_tags = annotate_library_image(
            user=self.author_a,
            site=self.site,
            image=public_img,
            llm_client_override=tags_llm,
        )
        self.assertEqual(res_tags["source"], "ai")
        self.assertEqual(res_tags["matched_tags"], ["风景摄影"])
        self.assertEqual(res_tags["suggested_new_tags"], ["古城堡", "航拍"])
        self.assertEqual(res_tags["suggestions"]["tags"], ["风景摄影", "古城堡", "航拍"])

        cache.clear()
        with mock.patch(
            "content_ai.vision.acquire_rate_limit",
            return_value=SimpleNamespace(
                allowed=False,
                reason="user_minute_limit",
                message="每分钟上限 2 次",
                lock_key="",
                lock_token="",
            ),
        ), mock.patch(
            "content_ai.vision.preprocess_image_bytes_for_vision",
            side_effect=AssertionError("限流拦截时不应执行 Pillow 图片解码"),
        ):
            res_rl = annotate_library_image(
                user=self.author_a,
                site=self.site,
                image=public_img,
                llm_client_override=mock.Mock(),
            )
            self.assertEqual(res_rl["source"], "local")

    def test_text_extractor_handles_interactive_html_and_gallery_without_leaking_source(self):
        """interactive_html 仅提取 title/caption 语义，绝不泄漏 html_source；gallery 提取标题与子图说明"""
        from content_ai.text_extractor import extract_text_from_blocks

        blocks = [
            {"type": "markdown", "value": "## 空间立体几何\n\n观察正方体斜截面规律。"},
            {
                "type": "interactive_html",
                "value": {
                    "title": "例题 10 正方体斜截面 3D 演示",
                    "caption": "拖动旋转查看六边形截面",
                    "html_source": "<!doctype html><html><body><script>const SECRET_JS_TOKEN=12345;</script></body></html>",
                },
            },
            {
                "type": "gallery",
                "value": {
                    "title": "常见截面对比图集",
                    "images": [
                        {"caption": "等腰梯形截面", "alt_text": "正方体斜切"},
                        {"caption": "正六边形截面", "alt_text": ""},
                    ],
                },
            },
        ]
        res = extract_text_from_blocks(blocks)
        self.assertEqual(res.extracted_blocks, 3)
        self.assertEqual(res.skipped_blocks, 0)
        self.assertIn("例题 10 正方体斜截面 3D 演示", res.markdown_text)
        self.assertIn("拖动旋转查看六边形截面", res.markdown_text)
        self.assertNotIn("SECRET_JS_TOKEN", res.markdown_text)
        self.assertNotIn("<!doctype html>", res.markdown_text)
        self.assertIn("常见截面对比图集", res.markdown_text)
        self.assertIn("等腰梯形截面", res.markdown_text)
