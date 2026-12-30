"""
浏览器油猴导入脚本（tools/userscript）构建一致性、纯 JS SHA-256、
后台一键安装权限与响应头，以及规则 Schema 自动化回归测试。
"""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TestCase

from scripts import build_userscript

User = get_user_model()


class UserscriptBuildAndSecurityTests(TestCase):
    def test_build_script_check_matches_committed_artifact(self):
        """成品 tools/userscript/myblog_markdown_importer.user.js 必须与源码和 sites.json 完全同步。"""
        exit_code = build_userscript.main(["--check"])
        self.assertEqual(exit_code, 0)

        built_text = build_userscript.OUTPUT_PATH.read_text(encoding="utf-8")
        self.assertIn("// ==UserScript==", built_text)
        self.assertIn("// @grant        GM_xmlhttpRequest", built_text)
        self.assertIn("*://mp.weixin.qq.com/s*", built_text)
        self.assertIn("*://theory.people.com.cn/*", built_text)
        self.assertIn("*://www.gov.cn/*", built_text)
        self.assertIn("attachShadow({ mode: 'closed' })", built_text)
        self.assertNotIn("本文摘录自", built_text)
        self.assertIn("采用覆盖", built_text)
        self.assertIn("恢复原值", built_text)
        self.assertIn("// @version      1.0.9", built_text)
        self.assertIn("cutoffFooterPatterns", built_text)
        self.assertIn("_trimFooterByPatterns", built_text)
        self.assertIn("timeout: 65000", built_text)
        self.assertIn("existing_tags", built_text)
        self.assertIn("AI 未生成简介/摘要", built_text)
        self.assertIn("填入原文首段参考", built_text)
        self.assertIn("syncAiButtonState", built_text)

    def test_sites_json_validator_rejects_broken_rules(self):
        """sites.json 校验器必须拦截结构错误和非法站点字段。"""
        base = json.loads(build_userscript.RULES_PATH.read_text(encoding="utf-8"))
        matches = build_userscript.validate_rules_config(base)
        self.assertGreaterEqual(len(matches), 40)

        dup_cfg = json.loads(json.dumps(base))
        dup_cfg["sites"].append(dup_cfg["sites"][0])
        with self.assertRaises(ValueError):
            build_userscript.validate_rules_config(dup_cfg)

        bad_match_cfg = json.loads(json.dumps(base))
        bad_match_cfg["sites"][0]["matches"] = ["javascript:alert(1)"]
        with self.assertRaises(ValueError):
            build_userscript.validate_rules_config(bad_match_cfg)

        empty_sel_cfg = json.loads(json.dumps(base))
        empty_sel_cfg["sites"][0]["variants"][0]["contentSelectors"] = []
        with self.assertRaises(ValueError):
            build_userscript.validate_rules_config(empty_sel_cfg)

        bad_cutoff_type_cfg = json.loads(json.dumps(base))
        bad_cutoff_type_cfg["sites"][0]["cutoffFooterPatterns"] = "not-a-list"
        with self.assertRaisesRegex(ValueError, "cutoffFooterPatterns.*数组"):
            build_userscript.validate_rules_config(bad_cutoff_type_cfg)

        empty_cutoff_cfg = json.loads(json.dumps(base))
        empty_cutoff_cfg["sites"][0]["cutoffFooterPatterns"] = [""]
        with self.assertRaisesRegex(ValueError, "cutoffFooterPatterns.*非空字符串"):
            build_userscript.validate_rules_config(empty_cutoff_cfg)

        if not shutil.which("node"):
            self.skipTest("当前运行环境未安装 node，跳过 JavaScript 正则语法校验")
        bad_js_regex_cfg = json.loads(json.dumps(base))
        bad_js_regex_cfg["sites"][0]["cutoffFooterPatterns"] = ["["]
        with self.assertRaisesRegex(ValueError, "JavaScript 正则"):
            build_userscript.validate_rules_config(bad_js_regex_cfg)

        bad_trim_signature_cfg = json.loads(json.dumps(base))
        bad_trim_signature_cfg["sites"][0]["trimSignatureDividers"] = "true"
        with self.assertRaisesRegex(ValueError, "trimSignatureDividers.*布尔值"):
            build_userscript.validate_rules_config(bad_trim_signature_cfg)

    def test_weixin_mp_trims_signature_dividers(self):
        """微信公众号规则必须启用签名分隔线裁剪。"""
        base = json.loads(build_userscript.RULES_PATH.read_text(encoding="utf-8"))
        weixin_mp = next(site for site in base["sites"] if site["id"] == "weixin_mp")
        self.assertIs(weixin_mp["trimSignatureDividers"], True)

    def test_pure_js_sha256_matches_python_hashlib(self):
        """纯 JS SHA-256 兜底实现必须与标准 FIPS 180-4 / hashlib.sha256 逐字节一致（保障 http:// 网页抓图）。"""
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("当前运行环境未安装 node，跳过纯 JS SHA-256 核对")
        sha_js = Path(settings.BASE_DIR) / "tools" / "userscript" / "src" / "core" / "sha256.js"
        vectors = [b"", b"hello world", b"myblog-wagtail-8.1" * 20]
        js_code = (
            sha_js.read_text(encoding="utf-8")
            + "\nconst inputs = JSON.parse(process.argv[1]);\n"
            + "const out = inputs.map(b64 => _pureJsSha256Hex(new Uint8Array(Buffer.from(b64, 'base64'))));\n"
            + "console.log(JSON.stringify(out));\n"
        )
        import base64
        payload = json.dumps([base64.b64encode(v).decode("ascii") for v in vectors])
        proc = subprocess.run([node_bin, "-e", js_code, payload], capture_output=True, text=True, check=True)
        got = json.loads(proc.stdout.strip())
        expected = [hashlib.sha256(v).hexdigest() for v in vectors]
        self.assertEqual(got, expected)

    def test_admin_userscript_endpoint_permissions_and_headers(self):
        """后台一键安装接口仅允许已登录后台用户访问，且响应头符合 Tampermonkey / 脚本猫触发规范。"""
        url = "/admin/markdown-import/userscript/myblog_markdown_importer.user.js"
        c = Client()

        # 1. 未登录匿名访问必须重定向至后台登录页
        anon = c.get(url)
        self.assertEqual(anon.status_code, 302)
        self.assertIn("/admin/login/", anon["Location"])

        # 2. 已登录管理员访问返回 200 text/javascript + no-store + nosniff，且不带 attachment
        admin = User.objects.create_superuser(username="us_admin", password="PassWord12345!", email="us@example.com")
        c.force_login(admin)
        resp = c.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/javascript; charset=utf-8")
        self.assertIn("no-store", resp["Cache-Control"])
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        self.assertNotIn("Content-Disposition", resp)
        body = resp.content.decode("utf-8")
        self.assertIn("// ==UserScript==", body)

        # 3. 携带 ?download=1 时以附件形式下载
        dl = c.get(f"{url}?download=1")
        self.assertEqual(dl.status_code, 200)
        self.assertIn("attachment", dl["Content-Disposition"])
        self.assertIn("myblog_markdown_importer.user.js", dl["Content-Disposition"])

        # 4. 公开只读直链（专供 AdGuard 后台无 Cookie 拉取/自动更新）匿名亦可返回 200 text/javascript
        pub_url = "/api/markdown-import/userscript/myblog_markdown_importer.user.js"
        anon_client = Client()
        pub_resp = anon_client.get(pub_url)
        self.assertEqual(pub_resp.status_code, 200)
        self.assertEqual(pub_resp["Content-Type"], "text/javascript; charset=utf-8")
        self.assertIn("no-store", pub_resp["Cache-Control"])
        self.assertEqual(pub_resp["X-Content-Type-Options"], "nosniff")
        self.assertIn("// ==UserScript==", pub_resp.content.decode("utf-8"))
        self.assertIn("// @grant        GM.xmlHttpRequest", pub_resp.content.decode("utf-8"))

        # 5. 授权页正确渲染 AdGuard 一键复制安装链接入口
        tok_page = c.get("/admin/markdown-import/tokens/")
        self.assertEqual(tok_page.status_code, 200)
        html = tok_page.content.decode("utf-8")
        self.assertIn("复制安装链接（AdGuard 推荐）", html)
        self.assertIn(pub_url, html)
    def test_catalog_actor_and_json_base64_asset_upload_for_adguard(self):
        """验证 catalog 返回当前令牌账号/AI 权限，且 AdGuard 专用的 JSON Base64 图片上传完整通过 SHA-256 校验并建草稿。"""
        import base64
        from io import BytesIO
        from PIL import Image as PILImage
        from wagtail.models import Site
        from blog.models import BlogIndexPage, BlogPage
        from markdown_import.auth import issue_pair_code

        site = Site.objects.filter(is_default_site=True).first() or Site.objects.first()
        root = site.root_page
        idx = BlogIndexPage(title="油猴JSON上传测试栏", slug="us-json-idx")
        root.add_child(instance=idx)
        idx.save_revision().publish()

        admin = User.objects.create_superuser(username="us_b64_admin", password="PassWord12345!", email="b64@example.com")
        _, pair_code = issue_pair_code(user=admin, site=site)
        c = Client()
        tok = c.post(
            "/api/markdown-import/pair/exchange/",
            data=json.dumps({"pair_code": pair_code}),
            content_type="application/json",
        ).json()["token"]
        auth = {"HTTP_AUTHORIZATION": f"Bearer {tok}"}

        cat = c.get("/api/markdown-import/catalog/?type_key=blog_page", **auth).json()
        self.assertEqual(cat["actor"]["username"], "us_b64_admin")
        self.assertTrue(cat["actor"]["is_superuser"])
        self.assertTrue(cat["actor"]["can_use_ai"])

        buf = BytesIO()
        PILImage.new("RGB", (24, 24), color=(15, 110, 220)).save(buf, format="PNG")
        png_bytes = buf.getvalue()
        sha = hashlib.sha256(png_bytes).hexdigest()
        md_text = "# 人民网图片测试\n\n![现场图](images/web-001.png)\n"
        manifest = [
            {
                "asset_key": "images/web-001.png",
                "media_type": "image",
                "filename": "web-001.png",
                "size": len(png_bytes),
                "sha256": sha,
            }
        ]
        pre = c.post(
            "/api/markdown-import/preflight/",
            data=json.dumps({"type_key": "blog_page", "parent_id": idx.id, "source_name": "jhsjk.md", "markdown": md_text, "assets": manifest, "edits": {}}),
            content_type="application/json",
            **auth,
        ).json()
        self.assertEqual(pre["errors"], [])

        job = c.post(
            "/api/markdown-import/jobs/",
            data=json.dumps({"plan_token": pre["plan_token"], "type_key": "blog_page", "parent_id": idx.id, "source_name": "jhsjk.md", "markdown": md_text, "assets": manifest, "edits": {}}),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="idem-adguard-b64-001",
            **auth,
        ).json()
        job_id = job["job_id"]

        # 1. 非法 base64 必须被拦截
        bad = c.post(
            f"/api/markdown-import/jobs/{job_id}/assets/",
            data=json.dumps({"asset_key": "images/web-001.png", "filename": "web-001.png", "content_type": "image/png", "content_base64": "!!!not-base64!!!"}),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(bad.status_code, 422)

        # 2. 合法 JSON Base64 上传必须返回 200 并产出 public_id
        ok_up = c.post(
            f"/api/markdown-import/jobs/{job_id}/assets/",
            data=json.dumps({
                "asset_key": "images/web-001.png",
                "filename": "web-001.png",
                "content_type": "image/png",
                "content_base64": base64.b64encode(png_bytes).decode("ascii"),
            }),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(ok_up.status_code, 200, ok_up.content)
        self.assertEqual(ok_up.json()["actual_sha256"], sha)

        # 3. 模拟 AdGuard 24 KiB 分片 Base64 上传（把图片切成 3 片上传并校验合并与 SHA-256）
        pre2 = c.post(
            "/api/markdown-import/preflight/",
            data=json.dumps({"type_key": "blog_page", "parent_id": idx.id, "source_name": "jhsjk2.md", "markdown": md_text, "assets": manifest, "edits": {}}),
            content_type="application/json",
            **auth,
        ).json()
        job2_id = c.post(
            "/api/markdown-import/jobs/",
            data=json.dumps({"plan_token": pre2["plan_token"], "type_key": "blog_page", "parent_id": idx.id, "source_name": "jhsjk2.md", "markdown": md_text, "assets": manifest, "edits": {}}),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="idem-adguard-chunked-002",
            **auth,
        ).json()["job_id"]
        step = max(1, len(png_bytes) // 3)
        slices = [png_bytes[i:i + step] for i in range(0, len(png_bytes), step)]
        offset = 0
        for ci, chunk in enumerate(slices):
            r_chunk = c.post(
                f"/api/markdown-import/jobs/{job2_id}/assets/",
                data=json.dumps({
                    "asset_key": "images/web-001.png",
                    "filename": "web-001.png",
                    "content_type": "image/png",
                    "chunk_index": ci,
                    "total_chunks": len(slices),
                    "chunk_offset": offset,
                    "content_base64": base64.b64encode(chunk).decode("ascii"),
                }),
                content_type="application/json",
                **auth,
            )
            self.assertEqual(r_chunk.status_code, 200, r_chunk.content)
            offset += len(chunk)
            if ci + 1 == len(slices):
                self.assertEqual(r_chunk.json()["actual_sha256"], sha)
        cm2 = c.post(f"/api/markdown-import/jobs/{job2_id}/commit/", **auth)
        self.assertEqual(cm2.status_code, 200, cm2.content)

        commit = c.post(f"/api/markdown-import/jobs/{job_id}/commit/", **auth)
        self.assertEqual(commit.status_code, 200, commit.content)
        page = BlogPage.objects.get(id=commit.json()["page_id"])
        hydrated = page.latest_revision.as_object()
        self.assertIn("asset://image/", hydrated.body[0].value)

    def test_blog_ai_suggest_empty_summary_warnings_contract(self):
        """博客页在外部 AI 未开启时遵循严格立足正文策略：返回空 summary 与明确告警，供油猴脚本准确提示。"""
        from wagtail.models import Site
        from blog.models import BlogIndexPage
        from markdown_import.auth import issue_pair_code

        site = Site.objects.filter(is_default_site=True).first() or Site.objects.first()
        root = site.root_page
        idx = BlogIndexPage(title="油猴AI简介契约测试栏", slug="us-ai-summary-idx")
        root.add_child(instance=idx)
        idx.save_revision().publish()

        admin = User.objects.create_superuser(username="us_ai_admin", password="PassWord12345!", email="usai@example.com")
        _, pair_code = issue_pair_code(user=admin, site=site)
        c = Client()
        tok = c.post(
            "/api/markdown-import/pair/exchange/",
            data=json.dumps({"pair_code": pair_code}),
            content_type="application/json",
        ).json()["token"]

        resp = c.post(
            "/api/markdown-import/ai/suggest/",
            data=json.dumps({
                "type_key": "blog_page",
                "parent_id": idx.id,
                "source_name": "weixin.md",
                "markdown": "# 深入理解 PostgreSQL 索引\n\n复合索引遵循最左前缀原则，可避免全表扫描。",
                "existing_title": "深入理解 PostgreSQL 索引",
                "existing_tags": ["PostgreSQL"],
                "allow_external_processing": False,
                "allow_new_tags": True,
            }),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {tok}",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        payload = resp.json()
        self.assertEqual(payload["source"], "local")
        self.assertEqual(payload["suggestions"]["summary"], "")
        self.assertTrue(any("未生成可用简介" in w for w in payload.get("warnings", [])))
