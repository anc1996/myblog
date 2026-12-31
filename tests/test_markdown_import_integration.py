"""
通用多页面 Markdown 导入全链路集成测试（含权限、幂等、脱水与对账隔离）。
"""

import hashlib
import io
import json
from pathlib import Path
import tempfile
from unittest import mock
import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from PIL import Image as PILImage
from requests import Timeout
from wagtail.models import Page, PageViewRestriction, Site

from blog.models import BlogIndexPage, BlogPage
from content_lifecycle.permissions import ensure_author_role_infrastructure
from content_lifecycle.reconciliation import CrossStorageReconciler
from external_content.models import OperationResult
from guides.models import GuideIndexPage, GuidePage
from home.models import HomePage
from markdown_import.auth import issue_pair_code
from markdown_import.models import ImportAsset, ImportJob, ImportJobStatus, MarkdownImportToken
from media_library.models import CustomDocument, CustomImage, MediaReferenceRecord, VisibilityChoices
from people.models import Person
from portfolio.models import PortfolioIndexPage, ProjectPage
from tools.markdown_import import scan_markdown_source
from tools.markdown_import.batch import BatchItemResult, ImportState
from tools.markdown_import.cli import main as cli_main
from tools.markdown_import.client import MarkdownImportClient, load_session_checkpoint

User = get_user_model()


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (24, 24), color=(15, 118, 110)).save(buf, format="PNG")
    return buf.getvalue()


class MarkdownImportIntegrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ensure_author_role_infrastructure()
        cls.site = Site.objects.filter(is_default_site=True).first() or Site.objects.first()
        cls.home = cls.site.root_page.specific if cls.site else HomePage.objects.first()
        if not cls.home:
            root = Page.get_first_root_node()
            cls.home = HomePage(title="Home", slug="home-test")
            root.add_child(instance=cls.home)
            cls.site = Site.objects.create(hostname="localhost", root_page=cls.home, is_default_site=True)

        cls.author = User.objects.create_user(username="md_author", password="PassWord12345!")
        cls.author.groups.add(Group.objects.get(name="Authors"))
        cls.person = Person.objects.create(name="作者李四", linked_user=cls.author)

        cls.blog_idx = BlogIndexPage(title="技术专栏", slug="md-tech-blog")
        cls.home.add_child(instance=cls.blog_idx)

        cls.guide_idx = GuideIndexPage(title="实战指南", slug="md-guides")
        cls.home.add_child(instance=cls.guide_idx)

        cls.proj_idx = PortfolioIndexPage(title="开源项目", slug="md-projects")
        cls.home.add_child(instance=cls.proj_idx)

    def _exchange_author_token(self) -> str:
        _, raw_code = issue_pair_code(user=self.author, site=self.site)
        c = Client()
        r1 = c.post(
            "/api/markdown-import/pair/exchange/",
            data=json.dumps({"pair_code": raw_code}),
            content_type="application/json",
        )
        self.assertEqual(r1.status_code, 200, r1.content)
        token = r1.json()["token"]

        # 配对码一次性作废
        r2 = c.post(
            "/api/markdown-import/pair/exchange/",
            data=json.dumps({"pair_code": raw_code}),
            content_type="application/json",
        )
        self.assertEqual(r2.status_code, 403)
        return token

    def test_catalog_and_parent_permission_isolation_and_csrf(self):
        token = self._exchange_author_token()
        c = Client()
        resp = c.get("/api/markdown-import/catalog/?type_key=blog_page", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        type_keys = {t["type_key"] for t in payload["types"]}
        self.assertEqual(type_keys, {"blog_page", "guide_page", "project_page"})
        parent_ids = {p["id"] for p in payload["parents"]}
        self.assertIn(self.blog_idx.id, parent_ids)
        # 受限作者绝不可直接将文章挂到 HomePage 下
        self.assertNotIn(self.home.id, parent_ids)

        # Session 未带 CSRF 的写请求必须被拒绝 403
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.author)
        bad_csrf = csrf_client.post(
            "/api/markdown-import/preflight/",
            data=json.dumps({"type_key": "blog_page", "parent_id": self.blog_idx.id, "markdown": "# hi"}),
            content_type="application/json",
        )
        self.assertEqual(bad_csrf.status_code, 403)

        # 吊销 Token 后即刻拒绝
        MarkdownImportToken.objects.filter(user=self.author).update(is_active=False)
        revoked_resp = c.get("/api/markdown-import/catalog/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(revoked_resp.status_code, 403)

    def test_blog_guide_project_full_import_dehydration_idempotency_and_reconciliation(self):
        token = self._exchange_author_token()
        auth = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
        c = Client()

        png_bytes = _make_png_bytes()
        zip_bytes = b"PK\x03\x04COURSEWARE_DEMO_ZIP_CONTENT"
        png_sha = hashlib.sha256(png_bytes).hexdigest()
        zip_sha = hashlib.sha256(zip_bytes).hexdigest()

        blog_md = (
            "---\n"
            "intro: 核心架构导入简介\n"
            "---\n\n"
            "# 跨存储脱水实战\n\n"
            "![架构图](images/arch.png)\n\n"
            "[下载课件](files/lab.zip)\n"
        )
        blog_edits = {"tags": "PostgreSQL, Wagtail, 新建标签Demo", "allow_new_tags": True}
        assets_manifest = [
            {"asset_key": "images/arch.png", "media_type": "image", "filename": "arch.png", "size": len(png_bytes), "sha256": png_sha},
            {"asset_key": "files/lab.zip", "media_type": "document", "filename": "lab.zip", "size": len(zip_bytes), "sha256": zip_sha},
        ]

        # 1. 预检
        pre = c.post(
            "/api/markdown-import/preflight/",
            data=json.dumps(
                {
                    "type_key": "blog_page",
                    "parent_id": self.blog_idx.id,
                    "source_name": "post.md",
                    "markdown": blog_md,
                    "assets": assets_manifest,
                    "edits": blog_edits,
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(pre.status_code, 200, pre.content)
        pre_data = pre.json()
        self.assertEqual(pre_data["errors"], [])
        plan_token = pre_data["plan_token"]
        self.assertTrue(plan_token)

        # 2. 创建作业 + 校验 Idempotency-Key 冲突
        idem_key = f"idem-{uuid.uuid4().hex}"
        job_req = {
            "plan_token": plan_token,
            "type_key": "blog_page",
            "parent_id": self.blog_idx.id,
            "source_name": "post.md",
            "markdown": blog_md,
            "assets": assets_manifest,
            "edits": blog_edits,
        }
        j1 = c.post("/api/markdown-import/jobs/", data=json.dumps(job_req), content_type="application/json", HTTP_IDEMPOTENCY_KEY=idem_key, **auth)
        self.assertEqual(j1.status_code, 201, j1.content)
        job_id = j1.json()["job_id"]

        # 同键重放返回 200 原作业
        j_dup = c.post("/api/markdown-import/jobs/", data=json.dumps(job_req), content_type="application/json", HTTP_IDEMPOTENCY_KEY=idem_key, **auth)
        self.assertEqual(j_dup.status_code, 200)
        self.assertEqual(j_dup.json()["job_id"], job_id)

        # 3. 上传图片与课件
        u1 = c.post(
            f"/api/markdown-import/jobs/{job_id}/assets/",
            data={"asset_key": "images/arch.png", "file": SimpleUploadedFile("arch.png", png_bytes, content_type="image/png")},
            **auth,
        )
        self.assertEqual(u1.status_code, 200, u1.content)
        img_uuid = uuid.UUID(u1.json()["public_id"])

        u2 = c.post(
            f"/api/markdown-import/jobs/{job_id}/assets/",
            data={"asset_key": "files/lab.zip", "file": SimpleUploadedFile("lab.zip", zip_bytes, content_type="application/zip")},
            **auth,
        )
        self.assertEqual(u2.status_code, 200, u2.content)
        doc_uuid = uuid.UUID(u2.json()["public_id"])

        # 在未 commit 前跑 grace_period_days=0 的孤儿对账：活跃作业暂存资产必须被豁免！
        reconcile_dry = CrossStorageReconciler.reconcile_and_purge_orphan_media(dry_run=True, grace_period_days=0)
        candidate_ids = {item["asset_id"] for item in reconcile_dry["candidates"]}
        self.assertNotIn(str(img_uuid), candidate_ids)
        self.assertNotIn(str(doc_uuid), candidate_ids)

        # 4. 提交创建草稿（并验证重复提交整单幂等）
        cm1 = c.post(f"/api/markdown-import/jobs/{job_id}/commit/", **auth)
        self.assertEqual(cm1.status_code, 200, cm1.content)
        res1 = cm1.json()
        cm2 = c.post(f"/api/markdown-import/jobs/{job_id}/commit/", **auth)
        self.assertEqual(cm2.status_code, 200)
        self.assertEqual(cm1.json()["page_id"], cm2.json()["page_id"])

        page = BlogPage.objects.get(id=res1["page_id"])
        self.assertFalse(page.live)
        self.assertEqual(page.owner_id, self.author.id)
        self.assertEqual(page.authors.first().person_id, self.person.id)
        self.assertEqual(
            set(page.tags.values_list("name", flat=True)),
            {"PostgreSQL", "Wagtail", "新建标签Demo"},
        )
        # 主表与 Revision 内容均严格脱水为 []
        self.assertEqual(list(page.intro), [])
        self.assertEqual(list(page.body), [])
        rev = page.latest_revision
        self.assertEqual(rev.content["intro"], [])
        self.assertEqual(rev.content["body"], [])

        # 通过 with_content_json 从 Mongo 水合验证正文已剥离重复 H1 且重写为 asset://
        hydrated = rev.as_object()
        self.assertEqual(hydrated.intro[0].value, "核心架构导入简介")
        body_md = hydrated.body[0].value
        self.assertNotIn("# 跨存储脱水实战", body_md)
        self.assertIn(f"asset://image/{img_uuid}", body_md)
        self.assertIn(f"asset://document/{doc_uuid}", body_md)

        # 验证 MEDIA-REF-01 媒体引用登记完整且 OperationResult 落账
        ref_ids = set(
            str(aid)
            for aid in MediaReferenceRecord.objects.filter(page_id=page.id, revision_id=rev.id).values_list("asset_id", flat=True)
        )
        self.assertIn(str(img_uuid), ref_ids)
        self.assertIn(str(doc_uuid), ref_ids)
        self.assertTrue(OperationResult.objects.filter(operation_id=f"markdown_import:{job_id}").exists())

        # 验证“受限页面”发布时绝不自动把受限附件提升为 PUBLIC
        PageViewRestriction.objects.create(page=page, restriction_type=PageViewRestriction.LOGIN)
        page.save_revision(user=self.author).publish(user=self.author)
        self.assertEqual(CustomDocument.objects.get(public_id=doc_uuid).visibility, VisibilityChoices.RESTRICTED)

        # 5. 测试 GuidePage 缺 topic/step 可建草稿但不可绕过发布门禁
        g_pre = c.post(
            "/api/markdown-import/preflight/",
            data=json.dumps(
                {
                    "type_key": "guide_page",
                    "parent_id": self.guide_idx.id,
                    "source_name": "g.md",
                    "markdown": "# 无步骤指南草稿\n\n纯文字正文。",
                    "assets": [],
                }
            ),
            content_type="application/json",
            **auth,
        ).json()
        self.assertEqual(len(g_pre["publish_blockers"]), 2)
        g_job = c.post(
            "/api/markdown-import/jobs/",
            data=json.dumps(
                {
                    "plan_token": g_pre["plan_token"],
                    "type_key": "guide_page",
                    "parent_id": self.guide_idx.id,
                    "source_name": "g.md",
                    "markdown": "# 无步骤指南草稿\n\n纯文字正文。",
                    "assets": [],
                }
            ),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=f"g-{uuid.uuid4().hex}",
            **auth,
        ).json()
        g_cm = c.post(f"/api/markdown-import/jobs/{g_job['job_id']}/commit/", **auth)
        self.assertEqual(g_cm.status_code, 200)
        g_page = GuidePage.objects.get(id=g_cm.json()["page_id"])
        with self.assertRaises(ValidationError):
            g_page.validate_for_publish(user=self.author)

        # 6. 测试 ProjectPage 含仓库地址与脱水 body
        p_md = "---\nproject_status: in_development\nrepo_url: https://github.com/anc1996/myblog\n---\n\n# 开源作品集测试\n\n详细内容。\n"
        p_pre = c.post(
            "/api/markdown-import/preflight/",
            data=json.dumps(
                {
                    "type_key": "project_page",
                    "parent_id": self.proj_idx.id,
                    "source_name": "p.md",
                    "markdown": p_md,
                    "assets": [],
                }
            ),
            content_type="application/json",
            **auth,
        ).json()
        p_job = c.post(
            "/api/markdown-import/jobs/",
            data=json.dumps(
                {
                    "plan_token": p_pre["plan_token"],
                    "type_key": "project_page",
                    "parent_id": self.proj_idx.id,
                    "source_name": "p.md",
                    "markdown": p_md,
                    "assets": [],
                }
            ),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=f"p-{uuid.uuid4().hex}",
            **auth,
        ).json()
        p_cm = c.post(f"/api/markdown-import/jobs/{p_job['job_id']}/commit/", **auth)
        self.assertEqual(p_cm.status_code, 200)
        p_page = ProjectPage.objects.get(id=p_cm.json()["page_id"])
        self.assertEqual(p_page.project_status, "in_development")
        self.assertEqual(p_page.repo_url, "https://github.com/anc1996/myblog")
        self.assertEqual(list(p_page.body), [])
        self.assertEqual(p_page.authors.first().person_id, self.person.id)

    @staticmethod
    def _bridge_request(django_client, method, url, **kwargs):
        """替换网络传输；鉴权、作业服务、数据库和页面修订均使用 Django 实际实现。"""
        path = "/" + url.split("://", 1)[1].split("/", 1)[1]
        extra = {f"HTTP_{k.upper().replace('-', '_')}": v for k, v in kwargs.get("headers", {}).items()}
        if method == "GET":
            return django_client.get(path, data=kwargs.get("params", {}), **extra)
        if "json" in kwargs:
            return django_client.post(path, data=kwargs["json"], content_type="application/json", **extra)
        payload = dict(kwargs.get("data", {}))
        for key, (name, fh) in kwargs.get("files", {}).items():
            payload[key] = SimpleUploadedFile(name, fh.read())
        return django_client.post(path, data=payload, **extra)

    def test_cli_template_and_client_checkpoint_without_token_leak(self):
        self.assertEqual(cli_main(["template", "guide_page"]), 0)
        token = self._exchange_author_token()
        django_client = Client()
        with tempfile.TemporaryDirectory() as tmp:
            md_path = Path(tmp) / "note.md"
            md_path.write_text("# 客户端联调测试\n\n正文内容。", encoding="utf-8")
            scanned = scan_markdown_source(md_path)
            with self.assertRaises(ValueError):
                MarkdownImportClient("http://example.com", token=token)
            client = MarkdownImportClient("https://testserver", token=token)
            with mock.patch(
                "tools.markdown_import.client.requests.post",
                side_effect=lambda url, **kw: self._bridge_request(django_client, "POST", url, **kw),
            ):
                res = client.import_source(type_key="blog_page", parent_id=self.blog_idx.id, scanned=scanned)
            self.assertEqual(res["status"], "draft_created")
            cp = load_session_checkpoint(md_path)
            self.assertIsNotNone(cp)
            self.assertEqual(cp["page_id"], res["page_id"])
            raw_cp_text = md_path.with_name(".note.md.markdown-import-session.json").read_text(encoding="utf-8")
            self.assertNotIn(token, raw_cp_text)

    def test_job_query_same_key_replay_and_lost_commit_response_do_not_duplicate_draft(self):
        token = self._exchange_author_token()
        django_client = Client()
        transport = MarkdownImportClient("https://testserver", token=token)
        creates, commits = [], []
        target = {"type_key": "blog_page", "parent_id": self.blog_idx.id}
        baseline_pages = self.blog_idx.get_children().count()

        def post(url, **kwargs):
            reply = self._bridge_request(django_client, "POST", url, **kwargs)
            if url.endswith("/jobs/"):
                creates.append((kwargs["headers"]["Idempotency-Key"], reply.status_code, reply.json()))
                if len(creates) == 1:
                    self.assertEqual(reply.status_code, 201)
                    raise Timeout("模拟服务端已建单、客户端未收到响应")
            elif url.endswith("/commit/"):
                self.assertEqual(reply.status_code, 200, reply.content)
                commits.append(reply.json())
                if len(commits) == 1:
                    raise Timeout("模拟草稿已经创建、客户端未收到提交回执")
            return reply

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch("tools.markdown_import.client.requests.post", side_effect=post),
            mock.patch("tools.markdown_import.client.requests.get",
                       side_effect=lambda url, **kw: self._bridge_request(django_client, "GET", url, **kw)),
        ):
            path = Path(tmp) / "receipt.md"
            path.write_text("# 对账防重集成验证\n\n正文内容。", encoding="utf-8")
            row = transport.import_item(BatchItemResult(str(path), path.name), **target, edits={"title": "首次确认标题"})
            self.assertEqual((row.state, row.stage, row.job_id), (ImportState.UNKNOWN, "create_job", ""))
            self.assertEqual(load_session_checkpoint(path)["idempotency_key"], row.idempotency_key)
            row = transport.reconcile_item(row)
            self.assertEqual((row.state, row.retryable), (ImportState.FAILED, True))
            job_id = row.job_id
            self.assertEqual([(key, status, data["job_id"]) for key, status, data in creates],
                             [(row.idempotency_key, 201, job_id), (row.idempotency_key, 200, job_id)])
            self.assertFalse(creates[1][2]["created"])
            self.assertEqual(transport.get_job(job_id)["status"], ImportJobStatus.READY)
            self.assertEqual(self.blog_idx.get_children().count(), baseline_pages)
            self.assertEqual(commits, [])
            detail_url = f"/api/markdown-import/jobs/{job_id}/"
            self.assertEqual(django_client.get(detail_url).status_code, 403)

            row = transport.import_item(row, **target)
            self.assertEqual((row.state, row.stage, row.job_id), (ImportState.UNKNOWN, "commit", job_id))
            self.assertEqual(load_session_checkpoint(path)["stage"], "commit")
            detail = transport.get_job(job_id)
            self.assertEqual(detail["status"], ImportJobStatus.DRAFT_CREATED)
            row = transport.reconcile_item(row)
            self.assertEqual((row.state, row.page_id, row.revision_id),
                             (ImportState.SUCCEEDED, detail["page_id"], detail["revision_id"]))
            self.assertEqual(row.draft_url, f"https://testserver/admin/pages/{row.page_id}/edit/")
            self.assertEqual(commits, [commits[0], commits[0]])
            self.assertEqual(len(creates), 2)
            self.assertEqual(ImportJob.objects.filter(actor=self.author, site=self.site, idempotency_key=row.idempotency_key).count(), 1)
            self.blog_idx.refresh_from_db()  # Treebeard uses the parent's cached numchild in get_children().
            self.assertEqual(self.blog_idx.get_children().count(), baseline_pages + 1)
            page = BlogPage.objects.get(pk=row.page_id)
            self.assertFalse(page.live)
            self.assertEqual(list(page.revisions.values_list("id", flat=True)), [row.revision_id])

    def test_security_hardening_session_epoch_manifest_and_mongo_retry_stability(self):
        from identity.account_lifecycle import AccountLifecycleService

        # 1. session_epoch 递增后，旧导入令牌与未兑换配对码同时失效
        _, stale_code = issue_pair_code(user=self.author, site=self.site)
        token = self._exchange_author_token()
        AccountLifecycleService.bump_session_epoch([self.author.id])

        c = Client()
        self.assertEqual(
            c.get("/api/markdown-import/catalog/", HTTP_AUTHORIZATION=f"Bearer {token}").status_code,
            403,
        )
        self.assertEqual(
            c.post(
                "/api/markdown-import/pair/exchange/",
                data=json.dumps({"pair_code": stale_code}),
                content_type="application/json",
            ).status_code,
            403,
        )

        # 2. 0 字节、负大小或空哈希清单被拒绝 422
        fresh_token = self._exchange_author_token()
        auth = {"HTTP_AUTHORIZATION": f"Bearer {fresh_token}"}
        for bad_asset in (
            {"asset_key": "a.png", "media_type": "image", "size": 0, "sha256": "a" * 64},
            {"asset_key": "a.png", "media_type": "image", "size": -5, "sha256": "a" * 64},
            {"asset_key": "a.png", "media_type": "image", "size": 10, "sha256": ""},
        ):
            bad_pre = c.post(
                "/api/markdown-import/preflight/",
                data=json.dumps(
                    {
                        "type_key": "blog_page",
                        "parent_id": self.blog_idx.id,
                        "source_name": "bad.md",
                        "markdown": "# test",
                        "assets": [bad_asset],
                    }
                ),
                content_type="application/json",
                **auth,
            )
            self.assertEqual(bad_pre.status_code, 422)

        # 3. Mongo 写入后注入 SQL 事务回滚，再次提交同一作业必须成功且不触发 Mongo 哈希冲突
        ok_pre = c.post(
            "/api/markdown-import/preflight/",
            data=json.dumps(
                {
                    "type_key": "blog_page",
                    "parent_id": self.blog_idx.id,
                    "source_name": "retry.md",
                    "markdown": "# 重试一致性测试\n\n这是确定性积木 ID 测试正文。",
                    "assets": [],
                }
            ),
            content_type="application/json",
            **auth,
        ).json()
        job_resp = c.post(
            "/api/markdown-import/jobs/",
            data=json.dumps(
                {
                    "plan_token": ok_pre["plan_token"],
                    "type_key": "blog_page",
                    "parent_id": self.blog_idx.id,
                    "source_name": "retry.md",
                    "markdown": "# 重试一致性测试\n\n这是确定性积木 ID 测试正文。",
                    "assets": [],
                }
            ),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=f"retry-{uuid.uuid4().hex}",
            **auth,
        ).json()
        job_id = job_resp["job_id"]

        with mock.patch("markdown_import.services.OperationResult.objects.get_or_create", side_effect=RuntimeError("simulated sql failure")):
            with self.assertRaises(RuntimeError):
                c.post(f"/api/markdown-import/jobs/{job_id}/commit/", **auth)

        # 确认 SQL 回滚后没有创建出游离页面，然后第二次正常提交必须成功
        self.assertIsNone(ImportJob.objects.get(job_id=job_id).result_page_id)
        retry_commit = c.post(f"/api/markdown-import/jobs/{job_id}/commit/", **auth)
        self.assertEqual(retry_commit.status_code, 200, retry_commit.content)
        self.assertEqual(retry_commit.json()["status"], "draft_created")
    def test_catalog_parent_filtering_search_and_local_tag_suggestion(self):
        from taggit.models import Tag
        Tag.objects.get_or_create(name="PostgreSQL")
        Tag.objects.get_or_create(name="Wagtail")

        # 给超级管理员建一个 BlogPage（BlogPage.subpage_types 允许挂子 BlogPage）
        admin_user = User.objects.create_superuser(username="md_admin", password="PassWord12345!", email="a@b.c")
        sub_post = BlogPage(title="可以挂子文章的母文章", slug="parent-blog-post")
        self.blog_idx.add_child(instance=sub_post)

        _, raw_code = issue_pair_code(user=admin_user, site=self.site)
        c = Client()
        token = c.post(
            "/api/markdown-import/pair/exchange/",
            data=json.dumps({"pair_code": raw_code}),
            content_type="application/json",
        ).json()["token"]
        auth = {"HTTP_AUTHORIZATION": f"Bearer {token}"}

        # 1. 默认 containers_only=1 隐藏文章页，只显示栏目/首页，并携带 breadcrumb_path 与 allowed_child_types
        r_containers = c.get("/api/markdown-import/catalog/?type_key=blog_page&containers_only=1", **auth).json()
        ids_only = {p["id"] for p in r_containers["parents"]}
        self.assertIn(self.blog_idx.id, ids_only)
        self.assertNotIn(sub_post.id, ids_only)
        idx_entry = next(p for p in r_containers["parents"] if p["id"] == self.blog_idx.id)
        self.assertIn("技术专栏", idx_entry["breadcrumb_path"])
        self.assertEqual([t["type_key"] for t in idx_entry["allowed_child_types"]], ["blog_page"])

        # 2. 取消 containers_only 并用 q 搜索母文章时可精确命中且排在容器之后
        r_all = c.get("/api/markdown-import/catalog/?type_key=blog_page&containers_only=0&q=母文章", **auth).json()
        self.assertEqual([p["id"] for p in r_all["parents"]], [sub_post.id])
        self.assertFalse(r_all["parents"][0]["is_container"])

        # 3. 无外部 AI 时对含大量通用管理词的文章也能召回站内技术标签 + 新标签
        ai_res = c.post(
            "/api/markdown-import/ai/suggest/",
            data=json.dumps(
                {
                    "type_key": "blog_page",
                    "parent_id": self.blog_idx.id,
                    "source_name": "AGENTS.md",
                    "markdown": "项目规则必须检查测试与提交。\n使用 PostgreSQL 与 Wagtail 架构。\n",
                    "allow_external_processing": True,
                    "allow_new_tags": True,
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(ai_res.status_code, 200)
        sug_tags = ai_res.json()["suggestions"]["tags"]
        self.assertIn("PostgreSQL", sug_tags)
        self.assertIn("Wagtail", sug_tags)

    def test_gui_cover_override_typora_img_and_av_warning_end_to_end(self):
        """端到端验证 GUI 外部封面覆盖、Typora HTML <img> 转换与本地音视频非阻断提醒。"""
        from io import BytesIO
        from PIL import Image as PILImage
        import hashlib

        admin_user = User.objects.create_superuser(username="md_admin2", password="PassWord12345!", email="a2@b.c")
        _, raw_code = issue_pair_code(user=admin_user, site=self.site)
        c = Client()
        token = c.post(
            "/api/markdown-import/pair/exchange/",
            data=json.dumps({"pair_code": raw_code}),
            content_type="application/json",
        ).json()["token"]
        auth = {"HTTP_AUTHORIZATION": f"Bearer {token}"}

        def _make_png() -> bytes:
            buf = BytesIO()
            PILImage.new("RGB", (32, 24), color=(20, 90, 160)).save(buf, format="PNG")
            return buf.getvalue()

        cover_bytes = _make_png()
        body_img_bytes = _make_png()
        md_text = (
            "# Typora 与封面覆盖集成测试\n\n"
            '<img src="images/chart.png" alt="架构图" style="zoom:50%" title="示例" />\n\n'
            "[本地视频](demo.mp4)\n"
        )
        assets_manifest = [
            {
                "asset_key": "_cover/hero.png",
                "media_type": "image",
                "filename": "hero.png",
                "size": len(cover_bytes),
                "sha256": hashlib.sha256(cover_bytes).hexdigest(),
            },
            {
                "asset_key": "images/chart.png",
                "media_type": "image",
                "filename": "chart.png",
                "size": len(body_img_bytes),
                "sha256": hashlib.sha256(body_img_bytes).hexdigest(),
            },
        ]
        edits = {"cover": "_cover/hero.png", "authored_on": "2026-11-30"}

        pre_resp = c.post(
            "/api/markdown-import/preflight/",
            data=json.dumps(
                {
                    "type_key": "blog_page",
                    "parent_id": self.blog_idx.id,
                    "source_name": "typora_demo.md",
                    "markdown": md_text,
                    "assets": assets_manifest,
                    "edits": edits,
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(pre_resp.status_code, 200, pre_resp.content)
        pre = pre_resp.json()
        self.assertEqual(pre["errors"], [])
        self.assertTrue(any(w["code"] == "local_av_media_not_imported" for w in pre["warnings"]))
        self.assertTrue(pre["plan_token"])

        job_resp = c.post(
            "/api/markdown-import/jobs/",
            data=json.dumps(
                {
                    "plan_token": pre["plan_token"],
                    "type_key": "blog_page",
                    "parent_id": self.blog_idx.id,
                    "source_name": "typora_demo.md",
                    "markdown": md_text,
                    "assets": assets_manifest,
                    "edits": edits,
                }
            ),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="idem-typora-cover-001",
            **auth,
        )
        self.assertEqual(job_resp.status_code, 201, job_resp.content)
        job_id = job_resp.json()["job_id"]

        for key, fname, raw_b in (
            ("_cover/hero.png", "hero.png", cover_bytes),
            ("images/chart.png", "chart.png", body_img_bytes),
        ):
            up_resp = c.post(
                f"/api/markdown-import/jobs/{job_id}/assets/",
                data={"asset_key": key, "file": SimpleUploadedFile(fname, raw_b, content_type="image/png")},
                **auth,
            )
            self.assertEqual(up_resp.status_code, 200, up_resp.content)

        commit_resp = c.post(f"/api/markdown-import/jobs/{job_id}/commit/", **auth)
        self.assertEqual(commit_resp.status_code, 200, commit_resp.content)
        page_id = commit_resp.json()["page_id"]
        page = BlogPage.objects.get(id=page_id)
        self.assertIsNotNone(page.featured_image)
        hydrated = page.latest_revision.as_object()
        body_raw = hydrated.body[0].value
        self.assertIn("![架构图|50%](asset://image/", body_raw)
        self.assertIn('"示例"', body_raw)

        # 同时核验 AI 模板接口返回非空模板结构
        tpl_resp = c.get("/api/markdown-import/ai/templates/", **auth)
        self.assertEqual(tpl_resp.status_code, 200)
        self.assertIn("templates", tpl_resp.json())

    def test_explicit_author_ids_binding_and_permission_guard(self):
        """非受限超级用户可通过 edits.author_ids 绑定多个署名人物；受限作者与无效/匿名 ID 均被拒绝。"""
        target_p1 = Person.objects.create(name="作者甲")
        target_p2 = Person.objects.create(name="作者乙")
        anon, _ = Person.objects.get_or_create(
            slug="anonymous",
            defaults={"name": "佚名", "is_system_anonymous": True},
        )

        # 1. 受限作者禁止指定他人署名
        author_token = self._exchange_author_token()
        c = Client()
        auth_user = {"HTTP_AUTHORIZATION": f"Bearer {author_token}"}
        md_text = "---\ntitle: 作者越权测试\ndate: 2026-12-01\n---\n\n正文内容。\n"
        r_denied = c.post(
            "/api/markdown-import/preflight/",
            data=json.dumps(
                {
                    "type_key": "blog_page",
                    "parent_id": self.blog_idx.id,
                    "source_name": "a.md",
                    "markdown": md_text,
                    "edits": {"author_ids": [target_p1.id]},
                }
            ),
            content_type="application/json",
            **auth_user,
        )
        self.assertEqual(r_denied.status_code, 403, r_denied.content)
        self.assertEqual(r_denied.json()["code"], "author_binding_forbidden")

        # 2. 超级用户兑换令牌：匿名与不存在 ID 被 422 拦截
        admin = User.objects.create_superuser("md_super_authors", "super_authors@example.com", "PassWord12345!")
        _, raw_code = issue_pair_code(user=admin, site=self.site)
        r_ex = c.post(
            "/api/markdown-import/pair/exchange/",
            data=json.dumps({"pair_code": raw_code}),
            content_type="application/json",
        )
        self.assertEqual(r_ex.status_code, 200, r_ex.content)
        auth_admin = {"HTTP_AUTHORIZATION": f"Bearer {r_ex.json()['token']}"}

        for bad_ids in ([anon.id], [999999], [True], "not-a-list"):
            r_bad = c.post(
                "/api/markdown-import/preflight/",
                data=json.dumps(
                    {
                        "type_key": "blog_page",
                        "parent_id": self.blog_idx.id,
                        "source_name": "bad.md",
                        "markdown": md_text,
                        "edits": {"author_ids": bad_ids},
                    }
                ),
                content_type="application/json",
                **auth_admin,
            )
            self.assertEqual(r_bad.status_code, 422, f"bad_ids={bad_ids} resp={r_bad.content}")
            self.assertEqual(r_bad.json()["code"], "invalid_author_ids")

        # 3. 合法多作者去重按序绑定，同时校验 preflight 返回、数据库与最新 Revision 快照
        edits = {"author_ids": [target_p2.id, target_p1.id, target_p2.id]}
        r_pre = c.post(
            "/api/markdown-import/preflight/",
            data=json.dumps(
                {
                    "type_key": "blog_page",
                    "parent_id": self.blog_idx.id,
                    "source_name": "multi_author.md",
                    "markdown": md_text,
                    "edits": edits,
                }
            ),
            content_type="application/json",
            **auth_admin,
        )
        self.assertEqual(r_pre.status_code, 200, r_pre.content)
        pre = r_pre.json()
        self.assertEqual(pre["normalized_metadata"]["author_ids"], [target_p2.id, target_p1.id])
        self.assertEqual(pre["normalized_metadata"]["author_names"], ["作者乙", "作者甲"])

        r_job = c.post(
            "/api/markdown-import/jobs/",
            data=json.dumps(
                {
                    "plan_token": pre["plan_token"],
                    "type_key": "blog_page",
                    "parent_id": self.blog_idx.id,
                    "source_name": "multi_author.md",
                    "markdown": md_text,
                    "edits": edits,
                }
            ),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="idem-explicit-authors-001",
            **auth_admin,
        )
        self.assertEqual(r_job.status_code, 201, r_job.content)
        job_id = r_job.json()["job_id"]

        r_commit = c.post(f"/api/markdown-import/jobs/{job_id}/commit/", **auth_admin)
        self.assertEqual(r_commit.status_code, 200, r_commit.content)
        page = BlogPage.objects.get(id=r_commit.json()["page_id"])
        self.assertEqual(
            list(page.authors.order_by("sort_order").values_list("person_id", "role")),
            [(target_p2.id, "primary_author"), (target_p1.id, "primary_author")],
        )
        rev_obj = page.latest_revision.as_object()
        self.assertEqual(
            [a.person_id for a in rev_obj.authors.all()],
            [target_p2.id, target_p1.id],
        )
