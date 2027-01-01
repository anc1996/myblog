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
from django.test import Client, SimpleTestCase, TestCase, override_settings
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
from content_ai.metadata_input import _truncate_raw_block, extract_metadata_input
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
                        "tags": [
                            {"label": label, "evidence": "PostgreSQL 与 Wagtail 架构使用 NewTagIgnored。"}
                            for label in ("postgresql", "wagtail", "NewTagIgnored")
                        ],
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
                "blocks": [{"type": "markdown", "value": "## 实战正文\n\nPostgreSQL 与 Wagtail 架构使用 NewTagIgnored。"}],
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

    def test_100k_long_text_section_coverage_redaction_and_three_level_halving(self):
        Tag.objects.all().delete()

        def examples(section, count):
            return "".join(
                f"{section}案例{i}。" + "分布式数据库事务锁与异步索引在长篇文章中的分层采样压缩表现稳定。" * 25
                + "\n\n" for i in range(count)
            )

        long_body = "\n".join(
            [
                "## 开篇导言\n\n阐述站点长文处理的核心诉求。\n\n" + examples("开篇", 55),
                "## 中段核心：容灾断点\n\n中段核心口令 MID_SECTION_RESILIENCE_TOKEN 与秘钥 sk-secretleak1234567890ABCD 及 data:image/png;base64,"
                + ("Q" * 90)
                + "\n\n"
                + examples("中段", 55),
                "## 结尾结论\n\n保留章节覆盖与原文顺序，同时解释全新候选标签A和全新候选标签B。\n\n" + examples("末段", 35),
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
                        "tags": [
                            {"label": label, "evidence": "同时解释全新候选标签A和全新候选标签B。"}
                            for label in ("全新候选标签A", "全新候选标签B")
                        ],
                        "search_description": "超长文采样与三级折半降级回归验证。",
                    },
                ),
            ]
        )
        res = generate_page_metadata_suggestion(
            user=self.user,
            site=self.site,
            adapter=blog_adapter,
            payload={"blocks": [{"type": "markdown", "value": long_body}], "allow_new_tags": False},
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
                payload={"blocks": [{"type": "markdown", "value": "## 禁用总开关\n\n验证一票否决后绝不外发。"}]},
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
                payload={"blocks": [{"type": "markdown", "value": "## 限流测试一\n\n第一次调用应成功。"}]},
                llm_client_override=llm_ok,
            )
            self.assertEqual(r1["source"], "ai")
            self.assertEqual(len(llm_ok.seen_requests), 1)

            r2 = generate_page_metadata_suggestion(
                user=self.user,
                site=self.site,
                adapter=blog_adapter,
                payload={"blocks": [{"type": "markdown", "value": "## 限流测试二\n\n第二次调用应触发限流并降级本地。"}]},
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
                payload={"blocks": [{"type": "markdown", "value": "## 缓存故障兜底\n\nRedis 不可用时禁止付费外发。"}]},
                llm_client_override=SimpleNamespace(generate=should_not_call),
            )
            should_not_call.assert_not_called()
            self.assertEqual(r_redis_down["source"], "local")
            self.assertTrue(any("不可用" in w for w in r_redis_down["warnings"]))


@override_settings(
    CONTENT_AI_ENCRYPTION_KEYS=TEST_FERNET_KEY,
    CONTENT_AI_RATE_LIMIT_TEXT_PER_MINUTE=40,
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                       "LOCATION": "blog-metadata-input-regressions"}},
)
class ContentAIBlogMetadataTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.site, home = _ensure_site_and_home()
        cls.user = User.objects.create_superuser(username="blog-metadata-regression")
        cls.index = BlogIndexPage(title="元数据测试栏目", slug="blog-metadata-regression")
        home.add_child(instance=cls.index)
        cls.channel = _make_encrypted_channel()
        AIServiceSettings.objects.create(
            site=cls.site, ai_enabled=True, text_channel=cls.channel, text_model="gpt-4o-mini",
        )

    def setUp(self):
        cache.clear()

    def model(self, **changes):
        return _SequenceMockLLM([LLMResult(raw_text="{}", parsed_json={
            "title": "正文提取结果",
            "summary": "本篇解释正文和表格中的有效信息。",
            "tags": [],
            "search_description": "正文提取结果。",
            "difficulty": "入门",
            "estimated_minutes": "15-25分钟",
            **changes,
        })])

    def generate(self, blocks, *, llm=None, type_key="blog_page", **extra):
        adapter = next(a for a in list_ai_page_adapters() if a.type_key == type_key)
        llm = llm or self.model()
        result = generate_page_metadata_suggestion(
            user=self.user, site=self.site, adapter=adapter,
            payload={"blocks": blocks, **extra}, llm_client_override=llm,
        )
        self.assertEqual(result["source"], "ai", result["warnings"])
        self.assertTrue(llm.seen_requests)
        return result, llm.seen_requests[-1]

    def test_metadata_keeps_prose_but_drops_media_and_serialized_payloads(self):
        _, req = self.generate([
            {"type": "rich_text", "value": "## 编辑器标题\n编辑器正文\n- 编辑器列表项"},
            {"type": "rich_text", "value": (
                '<p>富文本正文 <img alt="富文本替代探针" src="/test-image">'
                '<a href="https://example.invalid/probe-link">可见链接文字</a></p>'
                '<script>脚本探针</script>'
            )},
            {"type": "markdown", "value": (
                "Markdown正文 https://example.invalid/plain-url\n\n"
                "![Markdown替代探针][pic]\n\n[pic]: https://example.invalid/image\n\n"
                '```json\n{"probe":"围栏序列探针"}\n```\n\n'
                '{"probe":"行内序列探针"}'
            )},
            {"type": "media_text", "value": {
                "body": '<p>配图旁正文<img alt="配图内替代探针" src="/test-body"></p>',
                "caption": "配图图注探针", "alt_text": "配图字段探针", "image": "配图引用探针",
            }},
            {"type": "embed", "value": {"title": "嵌入标题探针"}},
            {"type": "interactive_html", "value": {"title": "互动标题探针"}},
        ], raw_markdown="额外正文探针", metadata_input_policy=None)
        for marker in ("编辑器标题", "编辑器正文", "编辑器列表项", "富文本正文",
                       "Markdown正文", "可见链接文字", "配图旁正文"):
            self.assertIn(marker, req.digest_text)
        upstream = req.digest_text + req.instructions
        for marker in ("富文本替代探针", "脚本探针", "Markdown替代探针", "配图内替代探针",
                       "配图图注探针", "配图字段探针", "配图引用探针", "嵌入标题探针",
                       "互动标题探针", "额外正文探针", "example.invalid", "围栏序列探针",
                       "行内序列探针"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, upstream)

    def test_editor_requires_compliant_body_after_authorization(self):
        page = self.index.add_child(instance=BlogPage(title="草稿", slug="metadata-draft", live=False))
        self.client.force_login(self.user)
        url = reverse("content_ai_editor_generate")
        bootstrap = self.client.get(reverse("content_ai_editor_bootstrap"), {"page_id": page.pk},
                                    HTTP_HOST="localhost").json()["adapter"]
        self.assertEqual(bootstrap["metadata_input_policy"]["block_fields"], {
            "rich_text": None, "markdown": None, "media_text": ["body"],
            "code": ["title", "language", "code"],
            "table": ["caption", "has_header_row", "has_header_col", "table_data"],
        })
        self.assertNotIn("metadata_output_policy", bootstrap)
        for payload in (
            {"raw_markdown": "不能走旁路的正文", "metadata_input_policy": None},
            {"blocks": [{"type": "image", "value": {"caption": "不合规图注"}}]},
        ):
            with self.subTest(payload=payload):
                llm = self.model()
                with mock.patch("content_ai.services.build_llm_client_from_config", return_value=llm):
                    response = self.client.post(url, json.dumps({"page_id": page.pk, **payload}),
                                                content_type="application/json", HTTP_HOST="localhost")
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json()["ok"])
                self.assertEqual(llm.seen_requests, [])

    def test_blog_author_hint_preserves_style_not_embedded_article_payload(self):
        _, req = self.generate(
            [{"type": "markdown", "value": "有效正文。网址 example.invalid/path 之后继续讲解。"}],
            user_instruction=(
                '请平实讲解。<img alt="微调图注探针" src="/sample"> '
                '{"probe":"微调序列探针"} https://example.invalid/no-hint'
            ),
        )
        self.assertIn("请平实讲解", req.instructions)
        self.assertIn("之后继续讲解", req.digest_text)
        for marker in ("微调图注探针", "微调序列探针", "example.invalid"):
            self.assertNotIn(marker, req.instructions + req.digest_text)

    def test_numeric_brackets_and_code_arrays_are_not_serialized_payloads(self):
        _, req = self.generate([{"type": "markdown", "value": (
            "图形题区间 [1, 2) 后仍然有解题步骤，见参考 [1] 的后文。\n\n"
            '```python\ncoords = [1, 2]\nprint(coords)\n```\n\n'
            '```json\n{"probe":"损坏围栏探针"\n```\n\n围栏之后的正文保留。\n\n'
            '{\n"probe":"多段对象甲",\n\n"text":"多段对象乙"\n}\n\n'
            '{"probe":"损坏序列探针"\n\n独立后续段落保留。'
        )}])
        for marker in ("[1, 2)", "见参考 [1] 的后文", "coords = [1, 2]",
                       "独立后续段落保留", "围栏之后的正文保留"):
            self.assertIn(marker, req.digest_text)
        for marker in ("损坏序列探针", "损坏围栏探针", "多段对象甲", "多段对象乙"):
            self.assertNotIn(marker, req.digest_text)

    def test_raw_and_effective_block_limits_are_distinct(self):
        image = {"type": "image", "value": {"caption": "不能占名额"}}
        empty = {"type": "markdown", "value": "![只有媒体](https://example.invalid/a)"}
        text = lambda value: {"type": "markdown", "value": value}
        for prefix, kept_count, has_warning in (
            ([image, empty] * 150, 2, False),
            ([image] * 1999, 1, True),
            ([text("常规正文。")] * 299, 300, True),
        ):
            with self.subTest(raw_prefix=len(prefix)):
                result, req = self.generate(prefix + [text("保留正文锚点"), text("后续正文锚点")])
                self.assertIn("保留正文锚点", req.digest_text)
                self.assertEqual("后续正文锚点" in req.digest_text, not has_warning)
                self.assertEqual(result["extraction_stats"]["extracted_blocks"], kept_count)
                self.assertEqual(bool(result["warnings"]), has_warning)

    def test_oversize_single_line_rich_bodies_keep_only_complete_html_blocks(self):
        prefix = "<h2>第一编 总则</h2><p>第一条 生态环境保护核心正文。</p><ul><li>完整列表条目</li></ul>"
        for partial in (
            '<p>未闭合段落<!-- </p>',
            "<blockquote><p>答案与解析</p><p>未闭合引用的题解</p><p>",
            '<p>未闭合段落<a title="</p>',
            '<div title="未闭合属性>后缀"/><p>',
        ):
            body = prefix + partial + "延" * 200_000 + "超限尾巴"
            for kind, value in (("rich_text", body), ("media_text", {"body": body, "caption": "图注不发"})):
                with self.subTest(kind=kind, partial=partial):
                    result, req = self.generate([
                        {"type": "markdown", "value": "独立正文。"},
                        {"type": kind, "value": value},
                    ])
                    self.assertIn("第一条 生态环境保护核心正文。", req.digest_text)
                    self.assertIn("完整列表条目", req.digest_text)
                    for marker in ("未闭合", "答案与解析", "延", "超限尾巴", "图注不发"):
                        self.assertNotIn(marker, req.digest_text)
                    self.assertTrue(result["digest_stats"]["input_incomplete"])
                    self.assertTrue(any("上限" in w for w in result["warnings"]))

    def test_oversize_rich_body_keeps_complete_blocks_inside_content_wrappers(self):
        body = (
            "<div><section><article><h2>章节标题</h2><p>第一个完整段落。</p><p>最后一个完整段落。</p>"
            + "<p>未闭合段落" + "延" * 200_000 + "</p></article></section></div>"
        )
        for kind, value in (("rich_text", body), ("media_text", {"body": body})):
            with self.subTest(kind=kind):
                result, req = self.generate([
                    {"type": "markdown", "value": "独立正文。"},
                    {"type": kind, "value": value},
                ])
                for marker in ("章节标题", "第一个完整段落。", "最后一个完整段落。"):
                    self.assertIn(marker, req.digest_text)
                self.assertNotIn("未闭合段落", req.digest_text)
                self.assertTrue(result["digest_stats"]["input_incomplete"])
                self.assertTrue(any("上限" in w for w in result["warnings"]))

    def test_rich_html_boundary_never_advances_inside_unfinished_nonprose(self):
        # The projection drops these containers anyway; check the cut itself so
        # that later filtering cannot mask an unsafe boundary.
        prefix = "<article>\n<p>完整段落。</p>"
        for partial in ("<table><tr><td><p>单元格</p>", "<pre><p>代码</p>",
                        "<figure><div><p>媒体说明</p></div>"):
            with self.subTest(partial=partial):
                head = prefix + partial + "延" * 200_000
                self.assertEqual(_truncate_raw_block(head, max_chars=200_000, kind="rich_text"), prefix)

    def test_oversize_rich_body_keeps_preceding_prose_but_abandons_malformed_answer_close(self):
        prefix = "<p>第一段保留。</p><p>第二段也保留。</P >"
        quote = '<blockquote><p>答案与解析</p><p>未闭合引用的题解。</p></blockquote title="内>外">'
        for following in ("", "<p>不应越过坏边界。</p>", "<p>不应越过坏边界。</p></blockquote>"):
            with self.subTest(following=following):
                body = prefix + quote + following + "<p>" + "延" * 200_000
                result, req = self.generate([{"type": "rich_text", "value": body}])
                self.assertIn("第一段保留。", req.digest_text)
                self.assertIn("第二段也保留。", req.digest_text)
                for marker in ("答案与解析", "未闭合引用的题解", "不应越过坏边界"):
                    self.assertNotIn(marker, req.digest_text)
                self.assertTrue(result["digest_stats"]["input_incomplete"])

    def test_oversize_markdown_and_code_discard_incomplete_lines(self):
        first = "完整的首行。"
        single_line = "句号不构成截断边界。" + "延" * 500_000
        for raw, retained in (
            (single_line, ""),
            (first + "\n" + single_line, first),
        ):
            with self.subTest(retained=retained):
                editor = extract_metadata_input([{"type": "markdown", "value": raw}], policy={"markdown": None})
                imported = extract_metadata_input([], policy={"markdown": None}, raw_markdown=raw)
                code = extract_metadata_input([{"type": "code", "value": {"code": raw}}],
                                              policy={"code": ["code"]})
                self.assertEqual(editor.markdown_text, retained)
                self.assertEqual(imported.markdown_text, retained)
                self.assertEqual([(p.kind, p.text) for p in code.pieces], [("code", first)] if retained else [])
                self.assertTrue(all(projected.input_incomplete for projected in (editor, imported, code)))

    @staticmethod
    def table(kind, rows, row_headers=False):
        if kind == "standalone":
            return {"type": "table", "value": {
                "caption": "题注样本", "has_header_row": True, "has_header_col": row_headers,
                "table_data": json.dumps({"rows": [[{"value": c} for c in r] for r in rows]}),
            }}
        if kind == "markdown":
            lines = ["| " + " | ".join(row) + " |" for row in rows]
            lines.insert(1, "| :--- | ---: |")
            return {"type": "markdown", "value": "\n".join(lines)}
        row_tag = 'th scope="row"' if row_headers else "td"
        end_tag = "th" if row_headers else "td"
        body = "".join(f"<tr><{row_tag}>{a}</{end_tag}><td>{b}</td></tr>" for a, b in rows[1:])
        return {"type": "rich_text", "value": (
            '<table class="layout-probe"><caption>题注样本</caption>'
            '<thead><tr><th>指标</th><th>数值</th></tr></thead>'
            f"<tbody>{body}</tbody></table>"
        )}

    def test_table_row_and_character_boundaries(self):
        prose = {"type": "markdown", "value": "表格旁的正文。"}
        data_rows = [[f"分类{k}", f"明细{k}"] for k in "甲乙丙丁戊己庚辛壬癸子"]
        for kind in ("standalone", "markdown", "html"):
            for count in (10, 11):
                with self.subTest(kind=kind, count=count):
                    block = self.table(kind, [["指标", "数值"], *data_rows[:count]])
                    _, req = self.generate([prose, block])
                    self.assertIn("指标", req.digest_text)
                    for label, detail in data_rows[:count]:
                        self.assertEqual(label in req.digest_text, count == 10)
                        self.assertEqual(detail in req.digest_text, count == 10)
                    if count == 11:
                        self.assertIn("明细未纳入", req.digest_text)
                        self.assertRegex(req.digest_text, r"(?<!\d)11(?!\d)")
            for size in (1200, 1201):
                with self.subTest(kind=kind, size=size):
                    fixed = 7 if kind == "markdown" else 11
                    cell = "甲" * (size - fixed - 4) + "表末锚点"
                    _, req = self.generate([prose, self.table(kind, [["指标", "数值"], ["行名一", cell]])])
                    self.assertEqual(cell in req.digest_text, size == 1200)
                    self.assertEqual("表末锚点" in req.digest_text, size == 1200)
                    self.assertEqual("明细未纳入" in req.digest_text, size == 1201)
            if kind != "markdown":
                _, req = self.generate([prose, self.table(kind, [["指标", "数值"], *data_rows], True)])
                self.assertIn("分类子", req.digest_text)
                self.assertNotIn("明细子", req.digest_text)

    def test_invalid_tables_do_not_send_details(self):
        for block in (
            {"type": "table", "value": {"table_data": '{"rows": [["坏表探针"]]'}},
            {"type": "markdown", "value": "| 表头甲 | 表头乙 |\n| --- |\n| 坏表探针 | 值 |"},
            {"type": "rich_text", "value": "<table><tr><td rowspan=4>坏表探针</td></tr></table>"},
        ):
            with self.subTest(kind=block["type"]):
                _, req = self.generate([{"type": "markdown", "value": "相邻正文保留。"}, block])
                self.assertIn("相邻正文保留", req.digest_text)
                self.assertNotIn("坏表探针", req.digest_text)

    def test_standalone_and_html_count_merged_cell_once(self):
        cell = "值" * 1192 + "合并锚点"
        blocks = (
            {"type": "table", "value": {
                "has_header_row": True, "table_data": json.dumps({
                    "rows": [["字段", "数值"], [{"value": cell, "colspan": 2}]],
                }),
            }},
            {"type": "rich_text", "value": (
                "<table><thead><tr><th>字段</th><th>数值</th></tr></thead>"
                f'<tr><td colspan="2">{cell}</td></tr></table>'
            )},
        )
        for block in blocks:
            with self.subTest(kind=block["type"]):
                _, req = self.generate([{"type": "markdown", "value": "正文"}, block])
                self.assertEqual(req.digest_text.count(cell), 1)
                self.assertNotIn("明细未纳入", req.digest_text)

    def test_long_standalone_table_uses_logical_first_column_for_row_labels(self):
        rows = [
            ["分类", "说明"],
            [{"value": "跨行分类", "rowspan": 2}, "普通明细甲"],
            ["普通明细乙"],
            *[[f"独立分类{i}", "普通明细丙"] for i in range(9)],
        ]
        _, req = self.generate([
            {"type": "markdown", "value": "合并表格的上下文。"},
            {"type": "table", "value": {"has_header_row": True, "has_header_col": True,
                                        "table_data": json.dumps({"rows": rows})}},
        ])
        self.assertIn("跨行分类", req.digest_text)
        self.assertIn("独立分类8", req.digest_text)
        self.assertNotIn("普通明细乙", req.digest_text)

    def test_code_preview_limits_lines_and_chars_before_model(self):
        code = "\n".join([f"例子{i}" for i in range(8)] + ["不能保留的第九行"])
        _, req = self.generate([
            {"type": "markdown", "value": "代码旁正文。\n\n```python\n" + code + "\n```"},
            {"type": "code", "value": {
                "title": "独立示例", "language": "python",
                "code": "超长行探针" + "延" * 600 + "\n保留完整短行",
            }},
        ])
        for marker in ("例子7", "独立示例", "保留完整短行"):
            self.assertIn(marker, req.digest_text)
        self.assertNotIn("不能保留的第九行", req.digest_text)
        self.assertNotIn("超长行探针", req.digest_text)

    def test_guide_keeps_legacy_input(self):
        result, req = self.generate([
            {"type": "step", "value": {"content": "<p>指南步骤正文</p>", "image_caption": "步骤图注"}},
            {"type": "image", "value": {"alt_text": "指南替代文字"}},
        ], type_key="guide_page", raw_markdown="指南补充正文")
        for marker in ("指南步骤正文", "步骤图注", "指南替代文字", "指南补充正文"):
            self.assertIn(marker, req.digest_text)
        self.assertEqual(result["suggestions"]["difficulty"], "beginner")
        self.assertEqual(result["suggestions"]["estimated_minutes"], 20)

    def test_guide_keeps_legacy_output_length_and_tag_cap(self):
        text = "甲" * 199 + "。"
        result, req = self.generate(
            [{"type": "step", "value": {"content": "指南步骤正文"}}],
            llm=self.model(summary=text, tags=["事务处理", "索引维护", "权限设置", "字段映射", "数据管理", "查询统计"]),
            type_key="guide_page", allow_new_tags=True,
        )
        self.assertEqual(result["suggestions"]["summary"], text[:180])
        self.assertEqual(len(result["suggestions"]["tags"]), 5)
        self.assertEqual(req.max_output_tokens, 700)

    def test_long_articles_cover_sections_before_filling_details(self):
        blocks = [{"type": "markdown", "value": (
            "## 开篇\n\n开篇锚点。" + "反复展开开篇材料。" * 1800
            + "\n\n```python\n## 围栏伪标题\nprint(1)\n```"
            + "\n\n## 中段\n\n中段知识锚点。"
            + "\n\n## 末段\n\n末段知识锚点。"
        )}]
        result, req = self.generate(blocks)
        self.assertIn("中段知识锚点", req.digest_text)
        self.assertLess(req.digest_text.index("开篇锚点"), req.digest_text.index("中段知识锚点"))
        self.assertLess(req.digest_text.index("中段知识锚点"), req.digest_text.index("末段知识锚点"))
        stats = result["digest_stats"]
        self.assertEqual(stats["sections_total"], 3)
        self.assertEqual(stats["sections_included"], 3)
        self.assertEqual(stats["missing_section_ids"], [])
        self.assertFalse(stats["input_incomplete"])

    def test_context_retry_reports_final_coverage_and_unread_tail(self):
        self.channel.max_input_chars = 4000
        self.channel.save(update_fields=["max_input_chars"])
        blocks = [
            {"type": "markdown", "value": f"## 章节{i:03d}\n\n知识锚点{i:03d}。" + "此处有独立论据。" * 25}
            for i in range(1, 51)
        ]
        blocks.extend([{"type": "image", "value": {}}] * 1950)
        blocks.append({"type": "markdown", "value": "## 未读取章\n\n保密于输入上限之外。"})
        llm = self.model()
        llm.steps.insert(0, LLMProviderError(category="context_limit", message="too long"))
        result, req = self.generate(blocks, llm=llm)
        self.assertEqual(len(llm.seen_requests), 2)
        self.assertNotIn("未读取章", req.digest_text)
        stats = result["digest_stats"]
        missing = sorted(i for i in range(1, 51) if f"知识锚点{i:03d}" not in req.digest_text)
        self.assertTrue(missing)
        self.assertEqual(stats["missing_section_ids"], missing)
        self.assertEqual(stats["sections_total"], 50)
        self.assertEqual(stats["sections_included"], 50 - len(missing))
        self.assertTrue(stats["input_incomplete"])
        self.assertGreater(len(llm.seen_requests[0].digest_text), len(req.digest_text))

    def test_headingless_article_retains_middle_and_tail(self):
        lines = ["开头论点锚点。" + "甲" * 5000, "中间论点锚点。" + "乙" * 5000,
                 "最后论点锚点。" + "丙" * 5000, "补充论点锚点。" + "丁" * 5000]
        for kind, separator in (("markdown", "\n\n"), ("rich_text", "\n")):
            with self.subTest(kind=kind):
                result, req = self.generate([{"type": kind, "value": separator.join(lines)}])
                self.assertIn("中间论点锚点", req.digest_text)
                self.assertIn("最后论点锚点", req.digest_text)
                self.assertGreater(result["digest_stats"]["sections_total"], 1)

    def test_intro_length_is_independent_of_input_budget(self):
        long = "\n\n".join(f"## 知识节{i}\n\n{('论证材料' + str(i)) * 1600}" for i in range(5))
        for budget in (16_000, 60_000):
            self.channel.max_input_chars = budget
            self.channel.save(update_fields=["max_input_chars"])
            for body, limit, output_tokens in (("短正文有知识点。", 300, 1500), (long, 500, 1800)):
                with self.subTest(budget=budget, limit=limit):
                    summary = "甲" * (limit - 2) + "。”"
                    llm = self.model(summary=summary)
                    result, req = self.generate([{"type": "markdown", "value": body}], llm=llm)
                    self.assertEqual(result["suggestions"]["intro"], summary)
                    self.assertEqual(req.max_output_tokens, output_tokens)
                    self.assertIn("summary", req.json_schema["required"])
                    self.assertEqual(req.json_schema["properties"]["summary"]["type"], "string")
                    self.assertEqual(len(llm.seen_requests), 1)

    def test_bad_intro_rewrites_only_summary_once_and_never_truncates(self):
        cases = (
            ("短正文有知识点。", "甲" * 300 + "。", "重写完成！’"),
            ("长文依据。" * 2200, "甲" * 500 + "。", "重写完成？）"),
            ("短正文有知识点。", "没有结束的简介《标题》", "仍不完整"),
        )
        for body, first, second in cases:
            with self.subTest(length=len(first)):
                evidence = "本节讲解事务隔离与索引设计。"
                llm = self.model(summary=first, tags=[
                    {"label": label, "evidence": evidence} for label in ("事务隔离", "索引设计")
                ])
                llm.steps.append(LLMResult(raw_text="{}", parsed_json={"summary": second}))
                result, req = self.generate(
                    [{"type": "markdown", "value": evidence + "\n\n" + body}], llm=llm, allow_new_tags=True,
                )
                self.assertEqual(len(llm.seen_requests), 2)
                self.assertEqual(req.json_schema["required"], ["summary"])
                self.assertEqual(set(req.json_schema["properties"]), {"summary"})
                self.assertEqual(result["suggestions"]["intro"], second if second != "仍不完整" else None)
                self.assertEqual(result["suggestions"]["tags"], ["事务隔离", "索引设计"])

    def test_unparseable_model_output_has_no_intro_and_is_not_retried(self):
        llm = _SequenceMockLLM([LLMResult(raw_text='{"summary":"不可采纳残段"')])
        adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        result = generate_page_metadata_suggestion(
            user=self.user, site=self.site, adapter=adapter,
            payload={"blocks": [{"type": "markdown", "value": "不得用本文开头冒充简介。"}]},
            llm_client_override=llm,
        )
        self.assertIsNone(result["suggestions"]["intro"])
        self.assertEqual(len(llm.seen_requests), 1)
        self.assertTrue(result["warnings"])

    def test_less_than_five_seconds_does_not_rewrite_summary(self):
        llm = self.model(summary="无结句")
        with mock.patch("content_ai.engine.service.time", SimpleNamespace(
            monotonic=mock.Mock(side_effect=[0.0, 0.0, 16.0]),
        )):
            result, _ = self.generate([{"type": "markdown", "value": "正文。"}], llm=llm)
        self.assertIsNone(result["suggestions"]["intro"])
        self.assertEqual(len(llm.seen_requests), 1)

    def test_local_tags_use_only_cleaned_body_hits_and_keep_intro_empty(self):
        Tag.objects.get_or_create(name="PostgreSQL")
        Tag.objects.get_or_create(name="Wagtail")
        Tag.objects.get_or_create(name="媒体标签")
        other_tags = [f"主题{key}" for key in "甲乙丙丁戊己庚辛壬癸"]
        for name in other_tags:
            Tag.objects.get_or_create(name=name)
        llm = _SequenceMockLLM([])
        adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        base_payload = {"blocks": [{"type": "markdown", "value": (
            "Ｗａｇｔａｉｌ 与 Wagtail，用于介绍 postgresql。\n\n"
            + "、".join(other_tags)
            + "\n\n![媒体标签](https://example.invalid/chart) 未登记知识点。"
        )}], "allow_external_ai": False, "allow_new_tags": True}
        result = generate_page_metadata_suggestion(
            user=self.user, site=self.site, adapter=adapter,
            payload=base_payload, llm_client_override=llm,
        )
        self.assertEqual(result["source"], "local")
        self.assertIsNone(result["suggestions"]["intro"])
        self.assertEqual(result["suggestions"]["tags"][:2], ["Wagtail", "PostgreSQL"])
        self.assertEqual(len(result["suggestions"]["tags"]), 10)
        self.assertEqual(result["suggestions"]["tags"], result["matched_tags"])
        self.assertNotIn("媒体标签", result["suggestions"]["tags"])
        self.assertEqual(result["suggested_new_tags"], [])
        self.assertEqual(llm.seen_requests, [])

    def test_local_tags_do_not_fill_from_unmatched_or_empty_vocabulary(self):
        Tag.objects.all().delete()
        adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        for site_tag, allow_new in ((None, True), ("PostgreSQL", False)):
            if site_tag:
                Tag.objects.create(name=site_tag)
            with self.subTest(site_tag=site_tag, allow_new=allow_new):
                llm = _SequenceMockLLM([])
                result = generate_page_metadata_suggestion(
                    user=self.user, site=self.site, adapter=adapter,
                    payload={"blocks": [{"type": "markdown", "value": "PostgreSQLExtra 不是规范词；未登记主题。"}],
                             "allow_external_ai": False, "allow_new_tags": allow_new},
                    llm_client_override=llm,
                )
                self.assertEqual(result["suggestions"]["tags"], [])
                self.assertEqual(result["suggested_new_tags"], [])
                self.assertEqual(llm.seen_requests, [])

    def test_ranked_tags_preserve_order_and_exact_canonical_matches(self):
        Tag.objects.get_or_create(name="Wagtail")
        Tag.objects.get_or_create(name="PostgreSQL")
        candidates = ["锁粒度", "ＷＡＧＴＡＩＬ", "新索引", "wagtail", "postgresql",
                      "外键", "回滚", "命名规范", "分布式事务", "读写隔离", "事务日志", "数据库连接"]
        expected = ["锁粒度", "Wagtail", "新索引", "PostgreSQL",
                    "外键", "回滚", "命名规范", "分布式事务", "读写隔离", "事务日志"]
        evidence = ("锁粒度与数据库连接。Wagtail 和 PostgreSQL 的示例包括新索引、外键、回滚、"
                    "命名规范、分布式事务、读写隔离及事务日志。")
        for allow in (True, False):
            with self.subTest(allow=allow):
                result, _ = self.generate(
                    [{"type": "markdown", "value": evidence}],
                    llm=self.model(tags=[{"label": name, "evidence": evidence} for name in candidates]),
                    allow_new_tags=allow,
                )
                self.assertEqual(result["suggestions"]["tags"], expected if allow else ["Wagtail", "PostgreSQL"])
                self.assertEqual(result["matched_tags"], ["Wagtail", "PostgreSQL"])
                self.assertIn("锁粒度", result["suggested_new_tags"])

    def test_chapter_prompt_does_not_pad_candidates_from_site_vocabulary(self):
        # Excerpt from Chapter 9: the irrelevant terms appeared only in the site vocabulary.
        body = ("看到特殊外观时，快速从大框架切入对应小专题："
                "背景图类、分割图类、对称图类、汉字类、六提示、立体图形。")
        irrelevant = ("申论", "政治", "创新", "巡视", "整改")
        for name in (*irrelevant, "背景图类", "分割图类", "汉字类"):
            Tag.objects.get_or_create(name=name)
        _, req = self.generate([{"type": "markdown", "value": body}], allow_new_tags=False)
        for name in irrelevant:
            self.assertNotIn(name, req.instructions)
        for name in ("背景图类", "分割图类", "汉字类"):
            self.assertIn(name, req.instructions)

    def test_numeric_section_heading_recovers_tag_only_with_sent_prose(self):
        for marker in ("3. ", "3、", "(3) ", "（3）"):
            with self.subTest(marker=marker):
                body = (
                    f"## {marker}最短路径\n\n本章归纳最短路径的对称镜像解法。\n\n"
                    f"## {marker}计算几何\n\n下文演示作图方法。"
                )
                tags = [
                    {"label": "最短路径", "evidence": "原理：两点之间线段最短。"},
                    {"label": "计算几何", "evidence": "这里讲解计算几何。"},
                ]
                result, req = self.generate([{"type": "markdown", "value": body}],
                                            llm=self.model(tags=tags), allow_new_tags=True)
                self.assertIn(f"## {marker}最短路径", req.digest_text)
                self.assertIn("本章归纳最短路径的对称镜像解法。", req.digest_text)
                self.assertEqual(result["suggestions"]["tags"], ["最短路径"])

    def test_decimal_and_unnumbered_headings_do_not_allow_tag_recovery(self):
        body = (
            "## 3.14 圆周率测算\n\n"
            "本文交代 14 圆周率测算的记录方式。\n\n"
            "## 相关报道 — 专项报告\n\n"
            "后文提到相关报道及专项报告的内容。"
        )
        llm = self.model(tags=[
            {"label": "14 圆周率测算", "evidence": "未引用正文的证据。"},
            {"label": "相关报道", "evidence": "未引用正文的证据。"},
            {"label": "专项报告", "evidence": "相关报道 — 专项报告"},
        ])
        result, req = self.generate([{"type": "markdown", "value": body}], llm=llm, allow_new_tags=True)
        self.assertIn("## 3.14 圆周率测算", req.digest_text)
        self.assertIn("## 相关报道 — 专项报告", req.digest_text)
        self.assertEqual(result["suggestions"]["tags"], [])

    def test_chapter_returns_only_three_grounded_tags_and_keeps_intro(self):
        evidence = ("看到特殊外观时，快速从大框架切入对应小专题："
                    "背景图类、分割图类、对称图类、汉字类、六提示、立体图形。")
        irrelevant = ("申论", "政治", "创新", "巡视", "整改")
        expected = ["背景图类", "分割图类", "汉字类"]
        for name in (*irrelevant, *expected):
            Tag.objects.get_or_create(name=name)
        llm = self.model(summary="本章用特殊外观定位图形推理考点。", tags=[
            {"label": "申论", "evidence": evidence},   # real quotation, wrong label
            "政治",                                  # old string format
            {"label": "创新"},                       # absent evidence
            {"label": "巡视", "evidence": "本章解释巡视工作。"},
            {"label": "整改", "evidence": 42},
            *[{"label": name, "evidence": evidence} for name in expected],
        ])
        result, req = self.generate(
            [{"type": "markdown", "value": evidence}], llm=llm, allow_new_tags=False,
        )
        self.assertEqual(result["suggestions"]["tags"], expected)
        self.assertEqual(result["matched_tags"], expected)
        self.assertEqual(result["suggested_new_tags"], [])
        self.assertEqual(result["suggestions"]["intro"], "本章用特殊外观定位图形推理考点。")
        self.assertEqual(len(llm.seen_requests), 1)
        self.assertEqual(req.json_schema["properties"]["tags"]["items"], {
            "type": "object", "additionalProperties": False,
            "properties": {"label": {"type": "string"}, "evidence": {"type": "string"}},
            "required": ["label", "evidence"],
        })

    def test_chapter_recovers_three_exact_section_labels_from_sent_prose(self):
        # The recorded model selected these labels but paraphrased or omitted them in its quotes.
        llm = self.model(tags=[
            {"label": "图形推理", "evidence": "承接第七章：第七章已经搭好了定性、定量、位置的总框架。"},
            {"label": "背景图类", "evidence": "背景图中所有图形轮廓相同且元素数量基本一致，可以优先考虑背景图中的移动。"},
            {"label": "分割图类", "evidence": "适用场景：外部轮廓清晰，内部被线条分割为若干区域。"},
            {"label": "背景图类", "evidence": "先移动再叠加。"},
            {"label": "汉字类", "evidence": "适用场景：题干汉字外观差异明显，左右/上下/包围结构混合。"},
            {"label": "立体图形", "evidence": "总原则：立体题不要一上来在脑中硬转。"},
        ])
        result, req = self.generate([{"type": "markdown", "value": (
            "# 图形推理\n\n"
            "> **本章定位**：看到特殊外观时，快速从大框架切入对应小专题："
            "背景图类、分割图类、对称图类、汉字类、六提示、立体图形。\n\n"
            "## 🧩 第一节 背景图类 —— “同底板先想移叠部”\n\n同底板注意移动。\n\n"
            "## ✂️ 第二节 分割图类 —— “不只数面，还要看面”\n\n不只数面，还得看外形。\n\n"
            "## 🈶 第三节 汉字类 —— “把汉字当图形，不当语文题”\n\n辨别外观与笔画。\n\n"
            "## 🧊 第五节 立体图形 —— “排除优先，分层优先”\n\n按相对面排查。"
        )}], llm=llm, allow_new_tags=True)
        self.assertIn("对应小专题：背景图类、分割图类", req.digest_text)
        self.assertEqual(result["suggestions"]["tags"], ["背景图类", "分割图类", "汉字类"])
        self.assertEqual(result["suggested_new_tags"], ["背景图类", "分割图类", "汉字类"])
        self.assertEqual(len(llm.seen_requests), 1)

    def test_tag_recovery_requires_nonempty_evidence_and_both_independent_matches(self):
        for name in ("待核词库", "图注专题", "解答专题"):
            Tag.objects.get_or_create(name=name)
        result, req = self.generate([{"type": "markdown", "value": (
            "# 文章主标题\n\n文章主标题可以同时出现在正文里。\n\n"
            "## 第一节 空白证据\n\n这里讲解空白证据的可靠性。\n\n"
            "## 第二节 待核词库\n\n没有其他命中。\n\n"
            "## 第三节 图注专题\n\n![此处讨论图注专题](https://example.invalid/pic)\n\n"
            "## 第四节 解答专题\n\n> 答案与解析\n>\n> 此处讨论解答专题。\n\n"
            "## 第五节 无上下文\n\n无上下文。\n\n这是另一句话，不能作为它的上下文。\n\n"
            "## 第六节 易误认专题扩展\n\n此处讨论易误认专题的用法。\n\n"
            "## 第七节 可验证专题\n\n这里讲解可验证专题的可靠性。"
        )}], llm=self.model(tags=[
            {"label": "空白证据", "evidence": " \t "},
            {"label": "空白证据"},
            {"label": "空白证据", "evidence": 42},
            {"label": "文章主标题", "evidence": "文章主标题提出未来的工作计划。"},
            {"label": "待核词库", "evidence": "原文列举了待核词库。"},
            {"label": "图注专题", "evidence": "此处讨论图注专题"},
            {"label": "解答专题", "evidence": "此处讨论解答专题"},
            {"label": "无上下文", "evidence": "无上下文是主要内容。"},
            {"label": "易误认专题", "evidence": "原文提到易误认专题。"},
            {"label": "可验证专题", "evidence": "作者介绍了另一章的新观点。"},
        ]), allow_new_tags=True)
        self.assertIn("第四节 解答专题", req.digest_text)
        self.assertIn("此处讨论解答专题", req.digest_text)
        self.assertEqual(result["suggestions"]["tags"], ["可验证专题"])

    def test_tag_recovery_only_fills_eligible_shortfall_in_model_order(self):
        for name in ("已验证甲", "已验证乙", "可补章节", "备选章节"):
            Tag.objects.get_or_create(name=name)
        body = (
            "本文首先介绍已验证甲和已验证乙。\n\n"
            "## 第一节 未登记章节\n\n这里说明未登记章节、可补章节和备选章节。\n\n"
            "## 第二节 可补章节\n\n这里举例讲解设计。\n\n"
            "## 第三节 备选章节\n\n后文请参照举例。"
        )
        for enough in (False, True):
            with self.subTest(enough=enough):
                tags = [
                    {"label": "未登记章节", "evidence": "没有照抄的旁证。"},
                    {"label": "可补章节", "evidence": "没有照抄的旁证。"},
                    {"label": "已验证甲", "evidence": "本文首先介绍已验证甲和已验证乙。"},
                    {"label": "已验证乙", "evidence": "本文首先介绍已验证甲和已验证乙。"},
                    {"label": "备选章节", "evidence": (
                        "这里说明未登记章节、可补章节和备选章节。" if enough else "没有照抄的旁证。"
                    )},
                ]
                result, _ = self.generate([{"type": "markdown", "value": body}],
                                          llm=self.model(tags=tags), allow_new_tags=False)
                expected = ["已验证甲", "已验证乙", "备选章节"] if enough else ["可补章节", "已验证甲", "已验证乙"]
                self.assertEqual(result["suggestions"]["tags"], expected)
                self.assertEqual(result["matched_tags"], expected)
                self.assertEqual(result["suggested_new_tags"], [])

    def test_blog_speech_prompt_preserves_genre_and_rejects_invented_template(self):
        _, req = self.generate([{"type": "markdown", "value": "同志们，今天我想谈两点意见。"}])
        self.assertIn("若原文是讲话，标题和导读仍按讲话写，不改成会议报道或介绍会议召开情况。", req.instructions)
        self.assertIn("不要虚构正文没有的模板。", req.instructions)

    def test_speech_title_triggers_genre_prompt_and_rewrites_recorded_event_summary(self):
        title = "在纪念朱德同志诞辰140周年座谈会上的讲话"
        recorded = ("本文介绍了纪念朱德同志诞辰140周年座谈会的盛况，深切缅怀朱德同志为"
                    "中国人民解放事业和我国社会主义革命与建设事业建立的不朽功勋。")
        proper = "讲话回顾朱德同志的不朽功勋，号召学习其坚定信念与强军风范。"
        evidence = "讲话强调推进政治建军和改革强军。"
        llm = self.model(title=title, summary=recorded,
                         tags=[{"label": "政治建军", "evidence": evidence}])
        llm.steps.append(LLMResult(raw_text="{}", parsed_json={"summary": proper}))
        result, req = self.generate(
            [{"type": "markdown", "value": f"同志们，让我们回顾朱德同志的不朽功勋。\n\n{evidence}"}],
            llm=llm, existing_title=f" 《{title}》 ", allow_new_tags=True,
        )
        self.assertEqual(result["suggestions"]["intro"], proper)
        self.assertEqual(result["suggestions"]["title"], title)
        self.assertEqual(result["suggestions"]["tags"], ["政治建军"])
        self.assertEqual(len(llm.seen_requests), 2)
        self.assertEqual(req.json_schema["required"], ["summary"])
        self.assertRegex(llm.seen_requests[0].instructions, r"(?m)^1\. title: .*标题必须保持讲话体裁")
        for request in llm.seen_requests:
            self.assertIn("这是讲话主文", request.instructions)
            self.assertIn("以“讲话……”切入", request.instructions)

    def test_speech_summary_rewrite_still_rejects_event_report_without_further_calls(self):
        for rewrite in ("本文报道了技术交流座谈会的召开。", "报道了召开技术交流座谈会。"):
            with self.subTest(rewrite=rewrite):
                llm = self.model(summary="本文介绍了技术交流座谈会的召开情况。")
                llm.steps.append(LLMResult(raw_text="{}", parsed_json={"summary": rewrite}))
                result, _ = self.generate(
                    [{"type": "markdown", "value": "同志们，今天谈谈技术交流的重点。"}],
                    llm=llm, existing_title="技术交流座谈会上的讲话",
                )
                self.assertIsNone(result["suggestions"]["intro"])
                self.assertEqual(len(llm.seen_requests), 2)
                self.assertTrue(any("未生成可用简介" in warning for warning in result["warnings"]))

    def test_speech_style_guard_allows_legitimate_meeting_context_and_spares_other_genres(self):
        cases = (
            ("技术交流座谈会上的讲话",
             "作者在座谈会上发表讲话，说明召开座谈会的目的，并提出加强技术交流的建议。", True),
            ("技术交流座谈会简报", "本文报道了技术交流座谈会的召开。", False),
            ("学习笔记：《技术交流座谈会上的讲话》", "这篇笔记介绍了座谈会的召开情况。", False),
        )
        for title, intro, speech in cases:
            with self.subTest(title=title):
                llm = self.model(summary=intro)
                result, req = self.generate(
                    [{"type": "markdown", "value": "本次讨论技术交流与协作。"}], llm=llm, existing_title=title,
                )
                self.assertEqual(result["suggestions"]["intro"], intro)
                self.assertEqual(len(llm.seen_requests), 1)
                self.assertEqual("这是讲话主文" in req.instructions, speech)
                self.assertEqual("标题必须保持讲话体裁" in req.instructions, speech)

    def test_speech_rejects_broad_tag_and_material_outside_prose(self):
        # The public page had a related article about 巡视, not part of the speech.
        prose = "全面推进政治建军、改革强军、科技强军、人才强军、依法治军"
        for name in ("政治", "政治建军", "全面从严治党", "巡视", "整改", "创新"):
            Tag.objects.get_or_create(name=name)
        result, req = self.generate([{"type": "markdown", "value": (
            f"## 相关报道：审议巡视情况报告\n\n{prose}。\n\n"
            "持之以恒推进全面从严治党，发扬光大党的优秀特质。\n\n"
            "![聚焦整改成果](https://example.invalid/speech.jpg)\n\n"
            "> **答案与解析**\n>\n> 不应使用创新题解。"
        )}], llm=self.model(tags=[
            {"label": "巡视", "evidence": "审议巡视情况报告"},
            {"label": "政治", "evidence": prose},
            {"label": "政治建军", "evidence": prose},
            {"label": "整改", "evidence": "聚焦整改成果"},
            {"label": "创新", "evidence": "不应使用创新题解"},
            {"label": "全面从严治党", "evidence": "持之以恒推进全面从严治党"},
        ]), allow_new_tags=True)
        self.assertIn("审议巡视情况报告", req.digest_text)
        self.assertIn("不应使用创新题解", req.digest_text)
        for name in ("巡视", "整改", "创新"):
            self.assertNotIn(name, req.instructions)
        self.assertEqual(result["suggestions"]["tags"], ["政治建军", "全面从严治党"])
        self.assertEqual(result["suggested_new_tags"], [])

    def test_tag_evidence_is_a_single_contiguous_excerpt(self):
        result, _ = self.generate([{"type": "markdown", "value": (
            "使用 Ｗａｇｔａｉｌ　编排页面。\n\n"
            "索引设计。\n\n事务隔离。\n\n互相独立的关键词不能拼接。\n\n"
            "PostgreSQLExtra 有独立的名称。"
        )}], llm=self.model(tags=[
            {"label": "WAGTAIL", "evidence": "使用 Wagtail\t编排页面。"},
            {"label": "索引设计", "evidence": "索引设计。"},
            {"label": "事务隔离", "evidence": "事务隔离。 互相独立的关键词"},
            {"label": "关键词", "evidence": "互相独立的关键词拼接"},
            {"label": "PostgreSQL", "evidence": "PostgreSQLExtra 有独立的名称。"},
        ]), allow_new_tags=True)
        self.assertEqual(result["suggestions"]["tags"], ["WAGTAIL"])

    def test_invalid_tags_container_does_not_lose_intro(self):
        llm = self.model(tags=None)
        result, _ = self.generate([{"type": "markdown", "value": "正文。"}], llm=llm)
        self.assertEqual(result["suggestions"]["tags"], [])
        self.assertEqual(result["suggestions"]["intro"], "本篇解释正文和表格中的有效信息。")
        self.assertEqual(len(llm.seen_requests), 1)

    def test_context_retry_grounds_only_in_the_new_digest(self):
        self.channel.max_input_chars = 4000
        self.channel.save(update_fields=["max_input_chars"])
        retained = "这里讲解图形推理的方法。"
        omitted = "这里详述偏旁部首的辨析方法。"
        Tag.objects.get_or_create(name="偏旁部首")
        llm = self.model(tags=[
            {"label": "偏旁部首", "evidence": omitted},
            {"label": "图形推理", "evidence": retained},
        ])
        llm.steps.insert(0, LLMProviderError(category="context_limit", message="retry"))
        result, req = self.generate([{"type": "markdown", "value": (
            retained + "详述一段。" * 500 + omitted
        )}], llm=llm, allow_new_tags=True)
        self.assertEqual(len(llm.seen_requests), 2)
        self.assertIn(omitted, llm.seen_requests[0].digest_text)
        self.assertIn("偏旁部首", llm.seen_requests[0].instructions)
        self.assertNotIn(omitted, req.digest_text)
        self.assertNotIn("偏旁部首", req.instructions)
        self.assertEqual(result["suggestions"]["tags"], ["图形推理"])

    def test_import_and_editor_share_policy_and_template(self):
        tpl = AIPromptTemplate.objects.create(
            name="两入口共用模板", template_key="metadata-parity", ability_key="metadata",
            system_persona="核对同一栏目的文章。",
        )
        AIPromptBinding.objects.create(site=self.site, template=tpl, scope_type="column", column_page=self.index)
        page = self.index.add_child(instance=BlogPage(title="草稿", slug="metadata-parity", live=False))
        self.client.force_login(self.user)
        summary = "介" * 279 + "。"
        markdown = "同一段正文解释章节组织。\n\n![导入替代探针](https://example.invalid/import-img)"
        Tag.objects.get_or_create(name="章节组织")
        tags = [{"label": "章节组织", "evidence": "同一段正文解释章节组织。"}]
        editor_llm, import_llm = self.model(summary=summary, tags=tags), self.model(summary=summary, tags=tags)
        kwargs = dict(content_type="application/json", HTTP_HOST="localhost")
        with mock.patch("content_ai.services.build_llm_client_from_config", side_effect=[editor_llm, import_llm]):
            editor = self.client.post(reverse("content_ai_editor_generate"), json.dumps({
                "page_id": page.pk, "blocks": [{"type": "markdown", "value": markdown}],
            }), **kwargs)
            imported = self.client.post(reverse("markdown_import:ai_suggest"), json.dumps({
                "type_key": "blog_page", "parent_id": self.index.pk, "markdown": markdown,
                "allow_external_processing": True,
            }), **kwargs)
        self.assertEqual(editor.status_code, 200, editor.content)
        self.assertEqual(imported.status_code, 200, imported.content)
        self.assertEqual(editor.json()["template"]["template_key"], tpl.template_key)
        self.assertEqual(imported.json()["template_key"], tpl.template_key)
        self.assertEqual(editor.json()["suggestions"]["intro"], summary)
        self.assertEqual(imported.json()["suggestions"]["summary"], summary)
        self.assertEqual(editor.json()["suggestions"]["tags"], ["章节组织"])
        self.assertEqual(imported.json()["suggestions"]["tags"], ["章节组织"])
        self.assertEqual(editor_llm.seen_requests[0].digest_text, import_llm.seen_requests[0].digest_text)
        self.assertNotIn("导入替代探针", import_llm.seen_requests[0].digest_text)
        page.refresh_from_db()
        self.assertEqual(page.title, "草稿")
        self.assertFalse(page.body)

    def test_import_no_intro_stays_empty_and_media_only_does_not_call_model(self):
        self.client.force_login(self.user)
        url = reverse("markdown_import:ai_suggest")
        for markdown, expected_calls in (
            ("待导入正文。", 1),
            ("![仅有图片](https://example.invalid/pic)", 0),
        ):
            with self.subTest(expected_calls=expected_calls):
                llm = _SequenceMockLLM([LLMResult(raw_text='{"summary":"截断片段"')])
                with mock.patch("content_ai.services.build_llm_client_from_config", return_value=llm):
                    response = self.client.post(url, json.dumps({
                        "type_key": "blog_page", "parent_id": self.index.pk, "markdown": markdown,
                        "allow_external_processing": True,
                    }), content_type="application/json", HTTP_HOST="localhost")
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()["suggestions"]["summary"], "")
                self.assertEqual(len(llm.seen_requests), expected_calls)


    def test_list_prefix_only_accompanies_cleaned_text(self):
        adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        llm = _SequenceMockLLM([])
        for kind, value in (
            ("markdown", "- ![图注](https://example.invalid/img)\n\n- ![图注](https://example.invalid/b)"),
            ("rich_text", '<ol><li><img alt="图注" src="/image"></li></ol>'),
        ):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                generate_page_metadata_suggestion(
                    user=self.user, site=self.site, adapter=adapter,
                    payload={"blocks": [{"type": kind, "value": value}]}, llm_client_override=llm,
                )
        self.assertEqual(llm.seen_requests, [])
        _, req = self.generate([{
            "type": "markdown",
            "value": "## 松散列表\n\n1. 正文锚点。\n\n   续段。\n\n2. ![图注](https://example.invalid/img)",
        }])
        self.assertIn("1. 正文锚点。", req.digest_text)
        self.assertNotRegex(req.digest_text, r"(?m)^\s*(?:1\.|-)\s*$")

    def test_digest_uses_actual_anchor_costs_at_and_over_budget(self):
        from content_ai.engine.digest import build_metadata_digest
        from content_ai.metadata_input import MetadataInput, MetadataPiece

        pieces = []
        headings = ["## 较长章节", "## 中段甲", "## 中段乙", "## 到结尾"]
        bodies = ["首段锚点。" + "详" * 900, "知识甲", "知识乙", "知识丙"]
        for heading, body in zip(headings, bodies):
            pieces.extend((MetadataPiece("heading", heading, 2), MetadataPiece("text", body)))
        source = MetadataInput(tuple(pieces), 1, 1, {"markdown": 1}, False)
        for budget, expected_missing in ((200, []), (60, [1])):
            with self.subTest(budget=budget):
                digest = build_metadata_digest(source, budget_chars=budget)
                self.assertLessEqual(len(digest.text), budget)
                self.assertEqual(digest.stats["missing_section_ids"], expected_missing)
                for marker in bodies[1:]:
                    self.assertIn(marker, digest.text)

    def test_digest_counts_sent_table_and_code_but_not_code_label(self):
        from content_ai.engine.digest import build_metadata_digest
        from content_ai.metadata_input import MetadataInput, MetadataPiece

        source = MetadataInput((
            MetadataPiece("heading", "## 正文", 2),
            MetadataPiece("text", "正文锚点。" + "详" * 900),
            MetadataPiece("heading", "## 表格", 2),
            MetadataPiece("table", "指标\n表格明细锚点"),
            MetadataPiece("heading", "## 示例", 2),
            MetadataPiece("code", "read()", label="代码示例"),
            MetadataPiece("heading", "## 仅标题", 2),
            MetadataPiece("code", "", label="独立代码标题"),
        ), 4, 4, {}, False)
        for budget in (2000, 240):
            with self.subTest(budget=budget):
                digest = build_metadata_digest(source, budget_chars=budget)
                self.assertIn("表格明细锚点", digest.text)
                self.assertIn("read()", digest.text)
                self.assertEqual(digest.stats["sections_included"], 3)
                self.assertEqual(digest.stats["missing_section_ids"], [4])

    def test_tag_groups_only_offer_ranked_and_eligible_tags(self):
        Tag.objects.get_or_create(name="数据库索引")
        new = [f"分析主题{key}" for key in "甲乙丙丁戊己庚辛壬癸"]
        evidence = "本节比较数据库索引与以下主题：" + "、".join(new) + "。"
        tags = [{"label": name, "evidence": evidence} for name in [*new, "数据库索引"]]
        for allow_new in (True, False):
            with self.subTest(allow_new=allow_new):
                result, _ = self.generate(
                    [{"type": "markdown", "value": evidence}],
                    llm=self.model(tags=tags), allow_new_tags=allow_new,
                )
                self.assertEqual(result["suggestions"]["tags"], new if allow_new else ["数据库索引"])
                self.assertEqual(result["matched_tags"], [] if allow_new else ["数据库索引"])
                self.assertEqual(result["suggested_new_tags"], new)
        result, _ = self.generate(
            [{"type": "markdown", "value": evidence}],
            llm=self.model(tags=[tags[-1], *tags[:-1]]), allow_new_tags=True,
        )
        self.assertEqual(result["suggested_new_tags"], new[:9])

    def test_configured_request_timeout_caps_both_entrypoints_and_rewrite(self):
        self.client.force_login(self.user)
        page = self.index.add_child(instance=BlogPage(title="测试稿", slug="metadata-timeout", live=False))
        endpoints = (
            ("content_ai_editor_generate", {"page_id": page.pk, "blocks": [{"type": "markdown", "value": "正文。"}]}),
            ("markdown_import:ai_suggest", {"type_key": "blog_page", "parent_id": self.index.pk,
                                            "markdown": "正文。", "allow_external_processing": True}),
        )
        for name, payload in endpoints:
            for configured, elapsed, expected in ((3, 2.0, [3.0, 3.0]), (60, 20.0, [45.0, 25.0])):
                with self.subTest(endpoint=name, configured=configured):
                    self.channel.timeout_seconds = configured
                    self.channel.save(update_fields=["timeout_seconds"])
                    llm = self.model(summary="待重写")
                    llm.steps.append(LLMResult(raw_text="{}", parsed_json={"summary": "重写完成。"}))
                    clock = mock.Mock(side_effect=[0.0, 0.0, elapsed])
                    with (
                        mock.patch("content_ai.services.build_llm_client_from_config", return_value=llm),
                        mock.patch("content_ai.engine.service.time", SimpleNamespace(monotonic=clock)),
                    ):
                        response = self.client.post(reverse(name), json.dumps(payload),
                                                    content_type="application/json", HTTP_HOST="localhost")
                    self.assertEqual(response.status_code, 200, response.content)
                    self.assertEqual([req.timeout_seconds for req in llm.seen_requests], expected)

    def test_deadline_exhaustion_does_not_claim_a_digest_was_sent(self):
        self.channel.timeout_seconds = 3
        self.channel.save(update_fields=["timeout_seconds"])
        adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        llm = _SequenceMockLLM([])
        with mock.patch("content_ai.engine.service.time", SimpleNamespace(
            monotonic=mock.Mock(side_effect=[0.0, 10.0]),
        )):
            result = generate_page_metadata_suggestion(
                user=self.user, site=self.site, adapter=adapter,
                payload={"blocks": [{"type": "markdown", "value": "本次不会外发。"}]},
                llm_client_override=llm,
            )
        self.assertEqual(llm.seen_requests, [])
        self.assertEqual(result["digest_stats"]["digest_chars"], 0)
        self.assertIsNone(result["suggestions"]["intro"])
        self.assertTrue(any("总时长" in w for w in result["warnings"]))
        self.assertFalse(any("回退本地提取" in w for w in result["warnings"]))

    def test_standalone_table_accepts_valid_header_span_and_null_defaults(self):
        rows = [[{"value": "跨行表头", "rowspan": 2}, {"value": "列说明", "colspan": None}],
                ["次级表头"], ["条目", "保留明细锚点"]]
        for payload in ({"rows": rows}, rows):
            with self.subTest(shape=type(payload).__name__):
                _, req = self.generate([{"type": "markdown", "value": "保留相邻正文。"}, {
                    "type": "table", "value": {"has_header_row": True, "table_data": json.dumps(payload)},
                }])
                self.assertIn("跨行表头", req.digest_text)
                self.assertIn("次级表头", req.digest_text)
                self.assertIn("保留明细锚点", req.digest_text)

    def test_only_long_table_has_useful_digest_at_2000_and_on_retry(self):
        block = {"type": "table", "value": {
            "caption": "长表题注锚点", "has_header_row": True, "has_header_col": True,
            "table_data": json.dumps({
                "rows": [["字段锚点" + "甲" * 1000, "数值"]]
                + [[f"分类{i}" + "乙" * 130, f"禁发明细{i}"] for i in range(11)],
            }, ensure_ascii=False),
        }}
        for budget, retry in ((2000, False), (4000, True)):
            with self.subTest(budget=budget):
                self.channel.max_input_chars = budget
                self.channel.save(update_fields=["max_input_chars"])
                llm = self.model()
                if retry:
                    llm.steps.insert(0, LLMProviderError(category="context_limit", message="retry"))
                result, req = self.generate([block], llm=llm)
                self.assertEqual(len(llm.seen_requests), 2 if retry else 1)
                self.assertEqual(result["digest_stats"]["budget_chars"], 2000)
                self.assertEqual(result["digest_stats"]["sections_included"], 1)
                self.assertLessEqual(result["digest_stats"]["digest_chars"], 2000)
                self.assertIn("长表题注锚点", req.digest_text)
                self.assertIn("字段锚点", req.digest_text)
                self.assertIn("省略", req.digest_text)
                self.assertNotIn("禁发明细", req.digest_text)

    def test_metadata_does_not_send_only_labels_even_after_retry(self):
        adapter = next(a for a in list_ai_page_adapters() if a.type_key == "blog_page")
        for has_code, budget in ((False, 2000), (True, 5000)):
            with self.subTest(has_code=has_code):
                self.channel.max_input_chars = budget
                self.channel.save(update_fields=["max_input_chars"])
                blocks = [{"type": "markdown", "value": "## 仅有章节标题"}]
                llm = _SequenceMockLLM([])
                if has_code:
                    blocks.append({"type": "code", "value": {"title": "示例", "code": "甲" * 450}})
                    llm.steps.append(LLMProviderError(category="context_limit", message="retry"))
                result = generate_page_metadata_suggestion(
                    user=self.user, site=self.site, adapter=adapter,
                    payload={"blocks": blocks}, llm_client_override=llm,
                )
                self.assertEqual(result["source"], "local")
                self.assertEqual(len(llm.seen_requests), int(has_code))
                self.assertEqual(result["digest_stats"]["sections_included"], int(has_code))
                if has_code:
                    self.assertIn("甲" * 450, llm.seen_requests[0].digest_text)
                else:
                    self.assertEqual(result["digest_stats"]["digest_chars"], 0)

    def test_summary_allows_generics_but_rejects_html_markup(self):
        body = [{"type": "markdown", "value": "跨语言泛型介绍。"}]
        for summary in ("讲解 Rust Result<T,E>。", "讲解 Java List<String>。", "讲解 C++ vector<int>。",
                        "讲解 Java List<S>。", "讲解 Rust Vec<B>。"):
            with self.subTest(summary=summary):
                llm = self.model(summary=summary)
                result, _ = self.generate(body, llm=llm)
                self.assertEqual(result["suggestions"]["intro"], summary)
                self.assertEqual(len(llm.seen_requests), 1)
        for summary in ('<div class="probe">介绍</div>。', '介绍<img src="/no">。', "介绍<br/>。",
                        'List<B class="hint">属性。', "List<B>标记</B>。", "正文 <B>提示。"):
            with self.subTest(summary=summary):
                llm = self.model(summary=summary)
                llm.steps.append(LLMResult(raw_text="{}", parsed_json={"summary": "改为纯文字。"}))
                result, _ = self.generate(body, llm=llm)
                self.assertEqual(result["suggestions"]["intro"], "改为纯文字。")
                self.assertEqual(len(llm.seen_requests), 2)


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

    def test_new_author_without_analytics_access_gets_no_workbench_link(self):
        self.client.force_login(self.author_b)
        response = self.client.get(
            reverse("content_ai_editor_bootstrap"),
            {"parent_id": self.blog_idx.pk, "type_key": "blog_page"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["supported"])
        self.assertEqual(response.json()["analytics_operations_url"], "")
        self.assertEqual(self.client.get(reverse("analytics_admin_operations")).status_code, 403)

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
        self.assertEqual(blog_data["adapter"]["structure_target_fields"], ["featured_image"])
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
        self.assertEqual(
            blog_data["analytics_operations_url"],
            reverse("analytics_admin_operations"),
        )

        self.client.force_login(self.superuser)
        r_guide = self.client.get(bootstrap_url, {"page_id": guide_page.pk})
        self.assertEqual(r_guide.status_code, 200, r_guide.content)
        guide_data = r_guide.json()
        self.assertTrue(guide_data["supported"])
        self.assertTrue(guide_data["adapter"]["supports_guide_steps"])
        self.assertEqual(guide_data["adapter"]["structure_target_fields"], ["featured_image", "topic"])
        project_page = self._create_project_for(self.superuser)
        r_project = self.client.get(bootstrap_url, {"page_id": project_page.pk})
        self.assertEqual(r_project.status_code, 200, r_project.content)
        self.assertEqual(r_project.json()["adapter"]["structure_target_fields"], ["featured_image", "repo_url"])

    def test_structure_check_endpoint_serializes_snippet_targets(self):
        page = self._create_blog_for(self.author_a)
        self.client.force_login(self.author_a)
        block_id = str(uuid4())
        response = self.client.post(
            reverse("content_ai_editor_structure_check"),
            data=json.dumps({
                "page_id": page.pk,
                "blocks": [{"type": "markdown", "value": "\n## 检查\n\nTODO 待补充",
                            "field": "body", "index": 0, "id": block_id}],
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        issue = next(item for item in response.json()["issues"] if item["title"] == "存在未完成占位词")
        self.assertEqual(issue["target"], {
            "kind": "snippet", "field": "body", "block_id": block_id, "block_index": 0,
            "block_type": "markdown", "subfield": None, "line": 4, "heading": "检查", "snippet": "TODO 待补充",
        })

    def test_structure_check_endpoint_returns_study_findings_only_to_authorized_editor(self):
        page = self._create_blog_for(self.author_a)
        block_id = str(uuid4())
        data = json.dumps({
            "page_id": page.pk,
            "blocks": [{"type": "markdown", "field": "body", "index": 0, "id": block_id,
                        "value": {"markdown": "\r\n\r\n**例题** 2\r\n\r\n> **正确答案：D**"}}],
        })
        url = reverse("content_ai_editor_structure_check")
        for denied_user in (self.editor_no_ai, self.author_b):
            self.client.force_login(denied_user)
            response = self.client.post(url, data=data, content_type="application/json")
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("study_answer_first_line", response.content.decode())

        self.client.force_login(self.author_a)
        response = self.client.post(url, data=data, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        issue = next(item for item in result["issues"] if item["category"] == "study_answer_first_line")
        self.assertEqual(result["source"], "local")
        self.assertEqual(issue["severity"], "warning")
        self.assertEqual(issue["target"], {
            "kind": "snippet", "field": "body", "block_id": block_id, "block_index": 0,
            "block_type": "markdown", "subfield": "markdown", "line": 5, "heading": "", "snippet": "正确答案",
        })
        self.assertNotIn("正确答案：D", json.dumps(issue, ensure_ascii=False))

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
        self.assertEqual(long_by_title["文章标题偏长"]["target"], {"kind": "field", "field": "title"})
        self.assertEqual(long_by_title["存在单段过长"]["severity"], "suggestion")
        self.assertIsNone(long_by_title["存在单段过长"]["target"])  # 旧请求不假造积木来源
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
                                "target": {"kind": "field", "field": "title"},
                                "field": "title",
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
        self.assertIsNone(ai_items[0]["target"])
        self.assertTrue(all(item["target"] is None for item in with_ai["issues"] if item["severity"] == "pass"))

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


class ContentAIStructureTargetTests(SimpleTestCase):
    def check(self, adapter=None, **payload):
        if adapter is None:
            adapter = next(item for item in list_ai_page_adapters() if item.type_key == "blog_page")
        result = check_page_structure(user=None, site=None, adapter=adapter, payload=payload)
        return {item["title"]: item["target"] for item in result["issues"]}

    def test_page_field_targets_are_registered_by_adapter(self):
        by_type = {item.type_key: item for item in list_ai_page_adapters()}
        for type_key, summary_field, custom_title, custom_field in (
            ("blog_page", "intro", "缺少简介导语", "intro"),
            ("guide_page", "summary", "未绑定专栏主题", "topic"),
            ("project_page", "summary", "未填写代码仓库链接", "repo_url"),
        ):
            with self.subTest(type_key=type_key):
                issues = self.check(by_type[type_key], meta={"has_cover": False})
                for title, field in {
                    "文章标题为空": "title", "简介/摘要为空": summary_field, "尚未设置标签": "tags",
                    "尚未设置封面图": "featured_image", "正文内容为空": "body", custom_title: custom_field,
                }.items():
                    self.assertEqual(issues[title], {"kind": "field", "field": field})

    def test_cross_block_findings_use_original_lines_and_not_duplicate_text_search(self):
        ids = [str(uuid4()) for _ in range(3)]
        issues = self.check(blocks=[
            {"type": "markdown", "field": "body", "index": 0, "id": ids[0],
             "value": "\r\n\r\n## 同名标题\r\n\r\nTODO 相同待补事项\r\n\r\n## 空节\r\n"},
            {"type": "ignored_custom", "field": "body", "index": 1, "value": "#### 不参与检查"},
            {"type": "markdown", "field": "body", "index": 2, "id": ids[1],
             "value": "\r\n![](/decorative.png)\r\n\r\n#### 同名标题\r\n\r\nTODO 相同待补事项"},
            {"type": "markdown", "field": "body", "index": 3, "id": ids[2],
             "value": "\n## 长段节\n\n  段落开头。\n" + "本文主要说明如何使用页面体检定位明显问题。" * 30},
        ])
        for title, block_id, index, line, heading, snippet in (
            ("标题层级存在跳级", ids[1], 2, 4, "同名标题", "#### 同名标题"),
            ("存在空章节", ids[0], 0, 7, "空节", "## 空节"),
            ("存在未完成占位词", ids[0], 0, 5, "同名标题", "TODO 相同待补事项"),
            ("存在单段过长", ids[2], 3, 4, "长段节", "段落开头。"),
        ):
            with self.subTest(title=title):
                self.assertEqual(issues[title], {
                    "kind": "snippet", "field": "body", "block_id": block_id, "block_index": index,
                    "block_type": "markdown", "subfield": None, "line": line, "heading": heading, "snippet": snippet,
                })

    def test_multi_field_order_and_untrusted_metadata(self):
        adapter = AIPageAdapter(
            type_key="extra", model_label="wagtailcore.Page", label="扩展",
            source_fields=("main_text", "appendix"), supported_abilities=("structure_check",),
            structure_check_rules=lambda _: [
                {"severity": "warning", "title": "未注册", "field": "https://example.test/"},
                {"severity": "pass", "title": "通过", "field": "appendix"},
                {"severity": "suggestion", "title": "仿冒审读", "field": "appendix", "category": "ai_review"},
            ],
        )
        issues = self.check(adapter, blocks=[
            {"type": "markdown", "field": "main_text", "index": 0, "value": "普通文字"},
            {"type": "markdown", "field": "appendix", "index": 0, "id": "#not-a-uuid", "value": "\n待补充"},
        ])
        self.assertEqual(issues["正文内容偏短"], {"kind": "field", "field": "main_text"})
        self.assertEqual(issues["存在未完成占位词"], {
            "kind": "snippet", "field": "appendix", "block_index": 0, "block_id": None,
            "block_type": "markdown", "subfield": None, "line": 2, "heading": "", "snippet": "待补充",
        })
        for title in ("未注册", "通过", "仿冒审读"):
            self.assertIsNone(issues[title])

        for block in (
            {"type": "markdown", "value": "TODO"},
            {"type": "markdown", "value": "TODO", "field": "#bad-field", "index": 0},
            {"type": "markdown", "value": "TODO", "field": "main_text", "index": 42},
            {"type": "markdown", "value": "TODO", "field": "main_text", "index": False},
        ):
            with self.subTest(block=block):
                self.assertIsNone(self.check(adapter, blocks=[block])["存在未完成占位词"])
        self.assertIsNone(self.check(adapter, raw_markdown="\nTODO")["存在未完成占位词"])

    def test_text_previews_are_bounded_and_never_include_markup_or_urls(self):
        issues = self.check(blocks=[{
            "type": "markdown", "field": "body",
            "value": "## " + "长标题" * 30 + "\n\n"
                     "TODO &lt;b&gt;待补充&lt;/b&gt; https://example.test/private?token=abc admin.example.test/path",
        }])
        target = issues["存在未完成占位词"]
        self.assertEqual(target["snippet"], "TODO 待补充")
        self.assertEqual(len(target["heading"]), 80)

    def test_extractor_tracking_is_opt_in_and_never_maps_truncated_or_transformed_lines(self):
        from content_ai.text_extractor import extract_text_from_blocks

        blocks = [
            {"type": "unknown", "field": "body", "value": "跳过"},
            {"type": "markdown", "field": "body", "value": {"markdown": "\r\n正文"}},
            {"type": "rich_text", "field": "body", "value": "<p>段落</p><p>TODO</p>"},
        ]
        untracked = extract_text_from_blocks(blocks)
        tracked = extract_text_from_blocks(blocks, track_spans=True, source_fields=("body",))
        self.assertEqual(untracked.spans, ())
        self.assertEqual(untracked.markdown_text, tracked.markdown_text)
        self.assertEqual(untracked.plain_text, tracked.plain_text)
        self.assertEqual(untracked.warnings, tracked.warnings)
        start, end = tracked.spans
        self.assertEqual((start.input_index, start.source.block_index, start.subfield, start.first_line),
                         (1, 1, "markdown", 2))
        self.assertEqual(tracked.markdown_text[start.start:start.end], "正文")
        self.assertIsNone(end.first_line)
        self.assertEqual(self.check(blocks=blocks)["存在未完成占位词"]["kind"], "block")

        clipped = extract_text_from_blocks(
            blocks, max_total_chars=3, track_spans=True, source_fields=("body",),
        )
        self.assertEqual(len(clipped.spans), 1)
        self.assertNotIn(2, clipped.block_sources)
        # 保留的最后一行正好截在占位词后，仍统计疑似问题，但不能给出不可靠的目标。
        giant_block = {"type": "markdown", "field": "body", "value": "文" * 199_995 + " TODO继续写"}
        self.assertIsNone(self.check(blocks=[giant_block])["存在未完成占位词"])


class ContentAIStudyStructureCheckTests(SimpleTestCase):
    def check(self, adapter=None, **payload):
        adapter = adapter or self.adapters["blog_page"]
        return check_page_structure(user=None, site=None, adapter=adapter, payload=payload)

    def setUp(self):
        self.adapters = {item.type_key: item for item in list_ai_page_adapters()}

    @staticmethod
    def study_issues(result):
        return [item for item in result["issues"] if item["category"].startswith("study_")]

    def test_study_scan_reuses_sources_and_never_pairs_across_blocks(self):
        block_id = str(uuid4())
        blocks = [
            {"type": "code", "field": "body", "index": 0, "value": "**习题** 99"},
            {"type": "markdown", "field": "body", "index": 1, "id": block_id, "value": "\n**习题** 1"},
            {"type": "markdown", "field": "body", "index": 2, "id": block_id,
             "value": "\n\n> **正确答案：D**"},
            {"type": "markdown", "field": "body", "index": 3, "value": "**习题 2**\n\n> **参考答案**"},
        ]
        result = self.check(blocks=json.dumps(blocks))
        missing, format_issue = self.study_issues(result)
        self.assertEqual(missing["severity"], "warning")
        self.assertEqual(missing["target"], {
            "kind": "snippet", "field": "body", "block_id": None, "block_index": 1,
            "block_type": "markdown", "subfield": None, "line": 2, "heading": "", "snippet": "习题",
        })
        self.assertEqual(format_issue["category"], "study_answer_first_line")
        self.assertEqual(format_issue["target"]["block_index"], 3)
        self.assertEqual(result["source"], "local")
        self.assertIn("正文内容偏短", {item["title"] for item in result["issues"]})

    def test_only_verified_markdown_in_enabled_source_fields_is_checked(self):
        question = "**习题** 1"
        blocks = [
            {"type": "markdown", "field": "intro", "index": 0, "value": question},
            {"type": "markdown", "field": "body", "index": 99, "value": question},
            {"type": "markdown", "field": "body", "index": True, "value": question},
            {"type": "raw_markdown", "field": "body", "index": 2, "value": question},
            {"type": "markdown", "value": question},
        ]
        self.assertEqual(self.study_issues(self.check(blocks=blocks, raw_markdown=question)), [])
        for key in ("guide_page", "project_page"):
            with self.subTest(key=key):
                self.assertEqual(self.study_issues(self.check(
                    self.adapters[key], blocks=[{"type": "markdown", "field": "body", "value": question}],
                )), [])
        extension = AIPageAdapter(
            type_key="extra", model_label="wagtailcore.Page", label="扩展",
            source_fields=("body", "exercise"), study_check_fields=("exercise", "intro"),
            supported_abilities=("structure_check",),
        )
        issues = self.study_issues(self.check(extension, blocks=[
            {"type": "markdown", "field": "intro", "value": question},
            {"type": "markdown", "field": "body", "value": question},
            {"type": "markdown", "field": "exercise", "value": question},
        ]))
        self.assertEqual([item["target"]["field"] for item in issues], ["exercise"])

    def test_study_issues_are_capped_independently_and_included_in_summary(self):
        result = self.check(blocks=[{
            "type": "markdown", "field": "body",
            "value": "\n\n".join(f"**习题** {i}" for i in range(1, 53)),
        }])
        study_issues = self.study_issues(result)
        self.assertEqual(len(study_issues), 50)
        self.assertEqual([item["target"]["line"] for item in study_issues], list(range(1, 100, 2)))
        self.assertTrue(any("学习材料" in notice and "50" in notice for notice in result["warnings"]))
        self.assertGreater(len(result["issues"]), 50)
        for severity, count in result["summary_counts"].items():
            self.assertEqual(count, sum(item["severity"] == severity for item in result["issues"]))

    def test_study_scan_skips_oversized_or_extraction_truncated_blocks(self):
        blocks = [
            {"type": "markdown", "field": "body", "value": "**习题** 1\n\n" + "文" * 200_000},
            {"type": "markdown", "field": "body", "value": "文" * 190_000},
            {"type": "markdown", "field": "body", "value": "**习题** 2\n\n" + "文" * 140_000},
        ]
        result = self.check(blocks=blocks)
        self.assertEqual(self.study_issues(result), [])
        self.assertTrue(any("学习材料" in notice and "未完整检查" in notice for notice in result["warnings"]))

    def test_study_notice_when_last_block_is_skipped_after_exact_extraction_limit(self):
        result = self.check(blocks=[
            {"type": "text", "field": "body", "value": "文" * size}
            for size in (180_000, 180_000, 140_000)
        ] + [{"type": "markdown", "field": "body", "value": "**习题** 1"}])
        self.assertEqual(self.study_issues(result), [])
        self.assertTrue(any("学习材料" in notice and "未完整检查" in notice for notice in result["warnings"]))

    def test_answer_target_uses_line_only_if_preview_would_match_the_previous_line(self):
        result = self.check(blocks=[{
            "type": "markdown", "field": "body",
            "value": "**习题 1**\n查看正确答案前先完成题目。\n> **正确答案：D**",
        }])
        [issue] = self.study_issues(result)
        self.assertEqual((issue["target"]["line"], issue["target"]["snippet"]), (3, ""))

    def test_one_study_parser_failure_keeps_other_checks_and_hides_exception_text(self):
        from content_ai.study_check import inspect_study_markdown

        def inspect(markdown):
            if markdown.startswith("TODO"):
                raise RuntimeError("private draft text")
            return inspect_study_markdown(markdown)

        with mock.patch("content_ai.writing.inspect_study_markdown", side_effect=inspect):
            result = self.check(blocks=[
                {"type": "markdown", "field": "body", "value": "TODO"},
                {"type": "markdown", "field": "body", "value": "## 例题 2"},
            ])
        self.assertEqual([item["category"] for item in self.study_issues(result)], ["study_question_heading"])
        self.assertIn("存在未完成占位词", {item["title"] for item in result["issues"]})
        self.assertTrue(any("学习材料" in notice and "未完整检查" in notice for notice in result["warnings"]))
        self.assertNotIn("private draft text", str(result))


@override_settings(CONTENT_AI_ENCRYPTION_KEYS=TEST_FERNET_KEY)
class ContentAIImageAltStructureCheckTests(SimpleTestCase):
    def image_alt_issues(self, **payload):
        adapter = AIPageAdapter(
            type_key="ux04_probe", model_label="wagtailcore.Page", label="图片描述体检",
            supported_abilities=("structure_check",),
        )
        result = check_page_structure(user=None, site=None, adapter=adapter, payload=payload)
        self.assertEqual(result["source"], "local")
        return [item for item in result["issues"] if item["title"] == "部分图片缺少有效替代文字"]

    def test_one_combined_nonblocking_issue_from_original_blocks_and_raw_markdown(self):
        issues = self.image_alt_issues(
            blocks=[
                {"type": "markdown", "value": "![](https://example.test/not-in-report)"},
                {"type": "markdown_block", "value": {"markdown": "![ＩＭＧ＿１２．ＰＮＧ|320](https://example.test/a)"}},
                {"type": "md", "value": '<img src="/local.png" alt=" 　">'},
                {"type": "raw_markdown", "value": "![３－１２.jpg][ref]\n\n[ref]: https://example.test/ref"},
                {"type": "image", "value": {"image": 1, "alt_text": ""}},
                {"type": "media_text", "value": {"image": 2, "alt_text": "微信截图_12.png"}},
                {"type": "step", "value": {"image": 3, "title": "截图"}},
                {"type": "image", "value": {"alt_text": ""}},  # 尚未选择图片
            ],
            raw_markdown="![|320](https://example.test/other)\n\n![图形推理第 12 题](https://example.test/p)",
        )
        self.assertEqual(len(issues), 1)
        issue = issues[0]
        self.assertEqual(issue["severity"], "suggestion")
        self.assertEqual(issue["category"], "readability")
        self.assertIn("缺失 4 张，疑似文件名 4 张", issue["detail"])
        self.assertIn(
            "行测/习题配图描述应概括图形特征，不要提前透露正确选项、答案或解题规律。纯装饰图片可保留空描述。",
            issue["detail"],
        )
        self.assertNotIn("example.test", issue["detail"])
        self.assertNotIn("微信截图_12.png", issue["detail"])
        self.assertIsNone(issue["target"])

    def test_first_abnormal_image_uses_block_and_subfield(self):
        for block_type, subfield in (("image", "alt_text"), ("media_text", "alt_text"), ("step", "title")):
            with self.subTest(block_type=block_type):
                block_id = str(uuid4())
                issues = self.image_alt_issues(blocks=[
                    {"type": "image", "field": "body", "index": 0, "value": {"image": 1, "alt_text": "示意图"}},
                    {"type": block_type, "field": "body", "index": 1, "id": block_id, "value": {"image": 2}},
                    {"type": "image", "field": "body", "index": 2, "value": {"image": 3, "alt_text": "IMG12"}},
                ])
                self.assertEqual(len(issues), 1)
                self.assertIn("缺失 1 张，疑似文件名 1 张", issues[0]["detail"])
                self.assertEqual(issues[0]["target"], {
                    "kind": "block", "field": "body", "block_id": block_id, "block_index": 1,
                    "block_type": block_type, "subfield": subfield,
                })

    def test_markdown_image_target_ignores_matching_code_and_falls_back_for_reference(self):
        block_id = str(uuid4())
        for raw, location in (
            ("\r\n~~~\r\n![IMG12](/image.png)\r\n~~~\r\n\r\n![IMG12](/image.png)", {"kind": "snippet", "line": 6}),
            ("![IMG12][ref]\n\n[ref]: /image.png", {"kind": "block"}),
        ):
            with self.subTest(location=location):
                issues = self.image_alt_issues(blocks=[
                    {"type": "markdown", "field": "body", "id": block_id, "index": 0, "value": raw},
                ])
                self.assertEqual(len(issues), 1)
                target = issues[0]["target"]
                self.assertEqual((target["block_id"], target["block_index"]), (block_id, 0))
                self.assertEqual({key: target[key] for key in location}, location)
                self.assertNotIn("/image.png", str(target))

    def test_descriptive_labels_and_nonarticle_images_are_ignored(self):
        markdown = """
![图形推理第 12 题](https://example.test/a)
![系统设置截图|full](https://example.test/b)
![组合中的 12 个方格|h=240](https://example.test/c)

`![](https://example.test/inline)`

~~~text
![](https://example.test/fence)
<img src="/fenced.png">
~~~

    ![](https://example.test/indented)

```mermaid
graph LR
A["![](https://example.test/mermaid)"]
```

<pre><img src="/raw-code.png"></pre>
<iframe srcdoc='<img src="/iframe.png">'><img src="/fallback.png"></iframe>
<div class="cb-ih-widget"><div><img src="/demo.png"></div></div>
<img src="/real.png" alt="系统设置截图">
"""
        issues = self.image_alt_issues(
            raw_markdown=markdown,
            blocks=[
                {"type": "interactive_html", "value": {"html_source": '<img src="/interactive.png">'}},
                {"type": "step", "value": {"image": 1, "title": "查看系统设置截图"}},
                {"type": "media_text", "value": {"image": 2, "alt_text": "左右对称图形"}},
            ],
        )
        self.assertEqual(issues, [])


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
