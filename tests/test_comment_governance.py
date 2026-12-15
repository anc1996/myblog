"""
tests.test_comment_governance
RFC-020 全站多页面评论管理与多维治理系统专项测试集。

验证内容：
1. D5-B & B-01: Page 永久清空 (Purge) 级联物理销毁关联评论及其版本、反应，DO_NOTHING 避免 CheckConstraint 报错；
2. C-06 防误删: 普通 comment.delete() 抛出 PermissionDenied；
3. D6-A: 作者自删根评论占位条机制（保留二级回复可读与分页），未公开根直接隐藏；
4. D7-A: 编辑评论生成待审 V2 期间前台稳固展示 V1，获批后无缝切换 V2；
5. CAS 防盲批: approve/reject 预期版本不匹配时抛出 ValidationError 冲突；
6. D2: PageCommentSettings 页面级评论开关与关评公告；
7. D4-A: CommentGovernanceSubject 24 小时主体禁言与解除、批量隐藏；
8. B-05 & SEC-01: 外链超限人工待审门禁、长度超限拒绝、URL 防绕过与 inspect 原文 XSS 修复。
"""

import json
from uuid import uuid4
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError, PermissionDenied
from django.test import Client, RequestFactory, TestCase
from django.utils import timezone
from wagtail.coreutils import get_supported_content_language_variant
from wagtail.models import Collection, Locale, Page, Site
from home.models import HomePage
from blog.models import BlogPage, BlogIndexPage
from identity.account_lifecycle import AccountLifecycleService
from identity.models import MemberProfile, User
from comments.models import (
    Comment,
    CommentDailyQuota,
    CommentVersion,
    CommentReaction,
    CommunitySettings,
    PageCommentSettings,
    CommentGovernanceSubject,
)
from comments.services import CommentService
from comments.sanitizer import (
    validate_comment_length,
    sanitize_comment_html,
    inspect_links_and_sanitize,
)
from comments.wagtail_hooks import comment_viewset
from content_lifecycle.recycle import RecycleService
from external_content.models import OutboxEvent
from external_content.outbox import OutboxProcessor, UnsupportedOutboxEvent


class CommentGovernanceTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        Locale.objects.get_or_create(
            language_code=get_supported_content_language_variant(settings.LANGUAGE_CODE)
        )
        if Collection.get_first_root_node() is None:
            Collection.add_root(name="Root")
        root = Page.get_first_root_node() or Page.add_root(title="Root")
        cls.factory = RequestFactory()
        cls.home = HomePage.objects.first()
        if cls.home is None:
            slug = "home" if not root.get_children().filter(slug="home").exists() else f"home-{uuid4().hex[:6]}"
            cls.home = HomePage(title="Home", slug=slug)
            root.add_child(instance=cls.home)
            cls.home.save_revision().publish()
        site = Site.objects.filter(is_default_site=True).first()
        if site is None:
            site = Site.objects.filter(hostname="localhost", port=80).first()
            if site is None:
                Site.objects.create(hostname="localhost", port=80, root_page=cls.home, is_default_site=True)
            else:
                site.root_page = cls.home
                site.is_default_site = True
                site.save(update_fields=["root_page", "is_default_site"])
        elif not Site.objects.filter(hostname="localhost", port=80).exists():
            Site.objects.create(hostname="localhost", port=80, root_page=cls.home, is_default_site=False)
        Site.clear_site_root_paths_cache()

        cls.admin_user = User.objects.filter(is_superuser=True, is_active=True).first()
        if not cls.admin_user:
            cls.admin_user = User.objects.create_superuser(
                username=f"admin_gov_{uuid4().hex[:6]}",
                email="admin_gov@test.com",
                password="password123",
            )

        cls.normal_user = User.objects.filter(username="gov_author").first()
        if not cls.normal_user:
            cls.normal_user = User.objects.create_user(
                username="gov_author",
                email="gov_author@test.com",
                password="password123",
            )
        # 保证 RFC-020 历史治理测试账号处于可信会员观察期外
        cls.normal_user.date_joined = timezone.now() - timedelta(days=30)
        cls.normal_user.save(update_fields=["date_joined"])

        cls.reader_user = User.objects.filter(username="gov_reader").first()
        if not cls.reader_user:
            cls.reader_user = User.objects.create_user(
                username="gov_reader",
                email="gov_reader@test.com",
                password="password123",
            )
        cls.reader_user.date_joined = timezone.now() - timedelta(days=30)
        cls.reader_user.save(update_fields=["date_joined"])

        cls.blog_index = BlogIndexPage.objects.first()
        if not cls.blog_index:
            cls.blog_index = BlogIndexPage(title="Gov Blog Index", slug=f"gov-index-{uuid4().hex[:6]}")
            cls.home.add_child(instance=cls.blog_index)
            cls.blog_index.save_revision().publish()

    def setUp(self):
        self.client = Client()
        self.blog_index.refresh_from_db()
        self._cleanup_quotas()
        # 为每组测试创建独立的 BlogPage
        self.test_page = BlogPage(
            title=f"Gov Test Article {uuid4().hex[:6]}",
            slug=f"gov-article-{uuid4().hex[:6]}",
            intro="Intro for governance tests",
        )
        self.blog_index.add_child(instance=self.test_page)
        self.test_page.save_revision().publish()

    def tearDown(self):
        # 清理测试页面
        try:
            if self.test_page.id and Page.objects.filter(id=self.test_page.id).exists():
                RecycleService.recycle_page_or_subtree(self.test_page, actor=self.admin_user)
                RecycleService.purge_page_or_subtree(self.test_page.id, actor=self.admin_user)
        except Exception:
            pass
        self._cleanup_quotas()

    def _cleanup_quotas(self):
        CommentDailyQuota.objects.filter(
            subject_key__in=[
                f"user:{self.normal_user.id}",
                f"user:{self.reader_user.id}",
                "ip:198.51.100.7",
                "ip:198.51.100.8",
                "ip:198.51.100.9",
            ]
        ).delete()

    def test_ordinary_comment_delete_blocked(self):
        """验证 C-06：直接调用 Comment.delete() 必须被拒绝"""
        comment = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="普通物理删除防御测试",
            auto_approve=True,
        )
        with self.assertRaises(PermissionDenied):
            comment.delete()

    def test_purge_cascades_to_comments_and_versions(self):
        """验证 D5-B & B-01：Page Purge 时关联评论及其版本、反应被级联物理清空"""
        c1 = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="将随页面彻底清空的根评论",
            auto_approve=True,
        )
        c2 = CommentService.post_comment(
            page=self.test_page,
            author=self.reader_user,
            raw_content="将随页面彻底清空的回复",
            parent_id=c1.id,
            auto_approve=True,
        )
        CommentService.react_comment(c1.id, self.reader_user, 1)

        pid = self.test_page.id
        self.assertTrue(Comment.objects.filter(page_id=pid).exists())
        self.assertTrue(CommentVersion.objects.filter(comment_id__in=[c1.id, c2.id]).exists())
        self.assertTrue(CommentReaction.objects.filter(comment_id=c1.id).exists())

        # 先移入回收站
        RecycleService.recycle_page_or_subtree(self.test_page, actor=self.admin_user)
        # 执行页面受控永久销毁 (Purge)
        res = RecycleService.purge_page_or_subtree(pid, actor=self.admin_user)
        self.assertEqual(res["status"], "success")

        # 断言：Page、Comment、CommentVersion、CommentReaction 全为 0，无孤儿数据
        self.assertFalse(Page.objects.filter(id=pid).exists())
        self.assertEqual(Comment.objects.filter(page_id=pid).count(), 0)
        self.assertEqual(CommentVersion.objects.filter(comment_id__in=[c1.id, c2.id]).count(), 0)
        self.assertEqual(CommentReaction.objects.filter(comment_id=c1.id).count(), 0)

    def test_author_self_delete_root_placeholder(self):
        """验证 D6-A：作者自删有子回复的根评论，原位转为占位条且合规回复完好"""
        root = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="原作者将要自删的精彩根讨论",
            auto_approve=True,
        )
        reply = CommentService.post_comment(
            page=self.test_page,
            author=self.reader_user,
            raw_content="读者的优质二级回复",
            parent_id=root.id,
            auto_approve=True,
        )
        root.refresh_from_db()
        self.assertEqual(root.reply_count, 1)

        # 作者自删根评论
        CommentService.soft_delete_comment(root.id, self.normal_user, reason="author")
        root.refresh_from_db()
        self.assertEqual(root.status, "deleted")
        self.assertEqual(root.deletion_reason, "author")
        self.assertFalse(root.is_publicly_visible)

        # 调用前台 API: list_comments_api
        resp = self.client.get(f"/api/v1/pages/{self.test_page.id}/comments/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data["items"]), 1)
        item = data["items"][0]
        self.assertEqual(item["kind"], "author_deleted")
        self.assertEqual(item["message"], "该评论已由作者自行删除")
        self.assertEqual(item["reply_count"], 1)

        # 调用前台 API: list_replies_api，二级回复必须完好存在
        reply_resp = self.client.get(f"/api/v1/comments/{root.id}/replies/")
        self.assertEqual(reply_resp.status_code, 200)
        reply_data = reply_resp.json()
        self.assertEqual(len(reply_data["items"]), 1)
        self.assertIn("读者的优质二级回复", reply_data["items"][0]["safe_html"])

    def test_public_view_keeps_v1_while_v2_pending(self):
        """验证 D7-A：编辑待审期间前台继续展示 V1，审核通过后平滑切换 V2"""
        c = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="第一版正文 V1 内容",
            auto_approve=True,
        )
        v1_id = c.approved_version_id

        # 前台访问：显示 V1
        resp1 = self.client.get(f"/api/v1/pages/{self.test_page.id}/comments/")
        self.assertIn("第一版正文 V1 内容", resp1.json()["items"][0]["safe_html"])

        # 作者提交修改为 V2
        v2 = CommentService.edit_comment(
            comment_id=c.id,
            author=self.normal_user,
            new_raw_content="第二版修改 V2 内容（尚未获批）",
            expected_version_id=v1_id,
        )
        c.refresh_from_db()
        self.assertEqual(c.pending_version_id, v2.id)
        self.assertEqual(c.approved_version_id, v1_id)

        # 前台访问：仍然稳固展示 V1，绝不泄漏未批的 V2！
        resp2 = self.client.get(f"/api/v1/pages/{self.test_page.id}/comments/")
        self.assertIn("第一版正文 V1 内容", resp2.json()["items"][0]["safe_html"])
        self.assertNotIn("第二版修改 V2 内容", resp2.json()["items"][0]["safe_html"])

        # 管理员批准 V2
        CommentService.moderate_comment(
            comment_id=c.id,
            action="approve",
            reviewer=self.admin_user,
            expected_version_id=v2.id,
        )
        c.refresh_from_db()
        self.assertEqual(c.approved_version_id, v2.id)
        self.assertIsNone(c.pending_version_id)

        # 前台访问：已正式平滑切换为 V2
        resp3 = self.client.get(f"/api/v1/pages/{self.test_page.id}/comments/")
        self.assertIn("第二版修改 V2 内容", resp3.json()["items"][0]["safe_html"])

    def test_cas_version_validation(self):
        """验证 CAS 防盲批：预期版本号不匹配时拒绝审批或编辑"""
        c = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="CAS 待审测试稿",
            auto_approve=False,
        )
        real_ver_id = c.pending_version_id
        wrong_ver_id = real_ver_id + 9999

        # 尝试使用错误的预期版本批准 -> 冲突拦截
        with self.assertRaises(ValidationError) as ctx:
            CommentService.moderate_comment(
                comment_id=c.id,
                action="approve",
                reviewer=self.admin_user,
                expected_version_id=wrong_ver_id,
            )
        self.assertIn("审核冲突", str(ctx.exception))

        # 尝试使用过期的 expected_generation 编辑 -> 冲突拦截
        with self.assertRaises(ValidationError) as ctx2:
            CommentService.edit_comment(
                comment_id=c.id,
                author=self.normal_user,
                new_raw_content="新内容",
                expected_generation=c.state_generation + 5,
            )
        self.assertIn("编辑版本冲突", str(ctx2.exception))

    def test_page_comment_settings_toggle(self):
        """验证 D2：单篇 PageCommentSettings 关评生效"""
        # 关闭评论互动
        PageCommentSettings.objects.create(
            page=self.test_page,
            allow_comments=False,
            close_reason="系统维护暂关评论",
        )

        # 读者发评被拒绝
        with self.assertRaises(ValidationError) as ctx:
            CommentService.post_comment(
                page=self.test_page,
                author=self.normal_user,
                raw_content="尝试在已关评文章发评",
            )
        self.assertIn("已关闭评论互动", str(ctx.exception))
        self.assertIn("系统维护暂关评论", str(ctx.exception))

    def test_community_governance_subject_restriction(self):
        """验证 D4-A：治理主体 24 小时限制与提前解除"""
        user_key = f"user:{self.normal_user.id}"

        # 1. 对该作者实施 24 小时治理限制
        sub = CommentService.restrict_subject(
            kind="user",
            subject_key=user_key,
            hours=24,
            reason="发布违规广告内容",
            actor=self.admin_user,
        )
        self.assertTrue(CommentService.is_subject_restricted(author=self.normal_user))

        # 2. 受限期间发评被拦截
        with self.assertRaises(ValidationError) as ctx:
            CommentService.post_comment(
                page=self.test_page,
                author=self.normal_user,
                raw_content="广告测试",
            )
        self.assertIn("限制发表评论", str(ctx.exception))

        # 3. 管理员提前解除限制
        unbanned = CommentService.lift_restriction(kind="user", subject_key=user_key, actor=self.admin_user)
        self.assertTrue(unbanned)
        self.assertFalse(CommentService.is_subject_restricted(author=self.normal_user))

        # 4. 解封后可正常发评
        c = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="解封后正常发表的内容",
            auto_approve=True,
        )
        self.assertEqual(c.status, "active")

    def test_link_and_length_sanitization(self):
        """验证 B-05：外链数 >= 2 自动强制待审；长度超限 2000 拒绝"""
        # 1. 2 个外链 -> auto_approve 被强制关闭进入待审
        raw_two_links = "推荐参考 [网站A](https://evil-a.com) 和 [网站B](https://evil-b.com) 获取详情"
        c = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content=raw_two_links,
            auto_approve=True,  # 即使声明自动审批也被门禁打断
        )
        self.assertEqual(c.status, "pending")
        self.assertFalse(c.is_publicly_visible)
        self.assertIn("external_links_threshold", c.latest_version.risk_reasons)

        # 2. 超出 2000 字符限制 -> 拒绝静默截断并报错
        oversized = "A" * 2001
        with self.assertRaises(ValidationError) as ctx:
            validate_comment_length(oversized, 2000)
        self.assertIn("超出限制", str(ctx.exception))

        # 3. 防御反斜杠与伪造主机绕过 (B-05)
        safe_html, ext_count = inspect_links_and_sanitize('访问 [危险链接](//\\evil.com/payload)')
        self.assertNotIn("//\\evil.com", safe_html)

    def test_xss_protection_in_pending_raw_content(self):
        """验证 SEC-01：待审原文中的 HTML/JavaScript 恶意标签必须转义"""
        c = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="<script>alert('xss_attack')</script>",
            auto_approve=False,
        )
        output_html = comment_viewset.pending_raw_content(c)
        self.assertNotIn("<script>", output_html)
        self.assertIn("&lt;script&gt;alert(&#x27;xss_attack&#x27;)&lt;/script&gt;", output_html)

    def test_toggle_pin_comment(self):
        """验证置顶切换"""
        c = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="置顶测试评论",
            auto_approve=True,
        )
        self.assertFalse(c.is_pinned)

        # 置顶
        CommentService.toggle_pin_comment(c.id, self.admin_user)
        c.refresh_from_db()
        self.assertTrue(c.is_pinned)

        # 取消置顶
        CommentService.toggle_pin_comment(c.id, self.admin_user)
        c.refresh_from_db()
        self.assertFalse(c.is_pinned)

    def test_batch_hide_comments(self):
        """验证批量隐藏违规评论"""
        c1 = CommentService.post_comment(page=self.test_page, author=self.normal_user, raw_content="违规水帖1", auto_approve=True)
        c2 = CommentService.post_comment(page=self.test_page, author=self.normal_user, raw_content="违规水帖2", auto_approve=True)

        res = CommentService.batch_hide_comments(actor=self.admin_user, comment_ids=[c1.id, c2.id], reason="广告治理")
        self.assertEqual(res["success"], 2)
        self.assertEqual(res["conflict"], 0)
        self.assertEqual(res["failed"], 0)

        c1.refresh_from_db()
        c2.refresh_from_db()
        self.assertEqual(c1.status, "rejected")
        self.assertFalse(c1.is_publicly_visible)
        self.assertEqual(c2.status, "rejected")
        self.assertFalse(c2.is_publicly_visible)

    def test_admin_comment_index_inspect_and_history_views(self):
        """验证 Wagtail 后台 /admin/comments/、inspect/<pk>/、history/<pk>/ 与审批重定向闭环"""
        from wagtail.admin.admin_url_finder import AdminURLFinder

        c = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="正常前缀 <script>alert('xss_inspect')</script> 正常后缀",
            auto_approve=False,
        )
        v1_id = c.pending_version_id

        self.client.force_login(self.admin_user)

        # 1. 列表页 + 待审队列 + 中文表头
        idx_resp = self.client.get("/admin/comments/")
        self.assertEqual(idx_resp.status_code, 200)
        idx_html = idx_resp.content.decode("utf-8")
        self.assertIn("所属页面", idx_html)
        self.assertIn("正文预览", idx_html)
        self.assertIn("审核操作", idx_html)

        pending_resp = self.client.get("/admin/comments/?pending_queue=1")
        self.assertEqual(pending_resp.status_code, 200)
        self.assertIn(f"/admin/comments/inspect/{c.id}/", pending_resp.content.decode("utf-8"))

        # 2. 检查页 (inspect) 正常渲染且转义待审 XSS 原文
        inspect_url = f"/admin/comments/inspect/{c.id}/"
        insp_resp = self.client.get(inspect_url)
        self.assertEqual(insp_resp.status_code, 200)
        insp_html = insp_resp.content.decode("utf-8")
        self.assertIn("当前公开生效正文", insp_html)
        self.assertIn("待审核新版本正文", insp_html)
        self.assertIn("全部内容版本记录", insp_html)
        self.assertIn("审核与治理审计记录", insp_html)
        self.assertIn("批准待审版本上线", insp_html)
        self.assertNotIn("<script>alert('xss_inspect')</script>", insp_html)
        self.assertIn("&lt;script&gt;alert(&#x27;xss_inspect&#x27;)&lt;/script&gt;", insp_html)

        # 3. 历史页 (history) 与 AdminURLFinder 不报错
        hist_resp = self.client.get(f"/admin/comments/history/{c.id}/")
        self.assertEqual(hist_resp.status_code, 200)
        self.assertEqual(AdminURLFinder(self.admin_user).get_edit_url(c), inspect_url)

        # 4. GET 审批必须返回 405
        get_approve = self.client.get(f"/admin/comments/{c.id}/approve/")
        self.assertEqual(get_approve.status_code, 405)

        # 5. POST 审批并跳回 inspect 页面
        post_approve = self.client.post(
            f"/admin/comments/{c.id}/approve/",
            data={"expected_version_id": v1_id, "next": inspect_url},
        )
        self.assertEqual(post_approve.status_code, 302)
        self.assertEqual(post_approve["Location"], inspect_url)
        c.refresh_from_db()
        self.assertEqual(c.status, "active")
        self.assertTrue(c.is_publicly_visible)
        self.assertEqual(c.approved_version_id, v1_id)

        # 6. 编辑生成待审 V2 后，pending_queue=1 仍能检索到该条评论，inspect 页同时展示 V1 与 V2
        v2 = CommentService.edit_comment(
            comment_id=c.id,
            author=self.normal_user,
            new_raw_content="第二版待审更新内容",
            expected_version_id=v1_id,
        )
        pending_v2_resp = self.client.get("/admin/comments/?pending_queue=1")
        self.assertIn(f"/admin/comments/inspect/{c.id}/", pending_v2_resp.content.decode("utf-8"))
        insp_v2_html = self.client.get(inspect_url).content.decode("utf-8")
        self.assertIn(f"待审版本 V{v2.version_number}", insp_v2_html)
        self.assertIn("第二版待审更新内容", insp_v2_html)
        self.assertIn("approve", insp_v2_html)

    def test_admin_comment_inspect_permissions(self):
        """验证评论后台列表/检查与全站治理权限隔离"""
        from django.contrib.auth.models import Permission

        c = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="权限隔离验证评论",
            auto_approve=False,
        )
        access_admin_perm = Permission.objects.get(
            content_type__app_label="wagtailadmin",
            codename="access_admin",
        )
        moderate_perm = Permission.objects.get(
            content_type__app_label="comments",
            codename="moderate_comment",
        )

        plain_staff = User.objects.create_user(
            username=f"plain_staff_{uuid4().hex[:6]}",
            email="plain@test.com",
            password="password123",
            is_staff=True,
        )
        plain_staff.user_permissions.add(access_admin_perm)

        mod_user = User.objects.create_user(
            username=f"mod_user_{uuid4().hex[:6]}",
            email="mod@test.com",
            password="password123",
            is_staff=True,
        )
        mod_user.user_permissions.add(access_admin_perm, moderate_perm)

        try:
            # 无评论权限的后台员工：普通访问重定向回 /admin/，AJAX 访问直接返回 403
            self.client.force_login(plain_staff)
            self.assertEqual(self.client.get("/admin/comments/").status_code, 302)
            self.assertEqual(
                self.client.get("/admin/comments/", HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code,
                403,
            )
            self.assertEqual(self.client.get(f"/admin/comments/inspect/{c.id}/").status_code, 302)
            self.assertEqual(
                self.client.get(
                    f"/admin/comments/inspect/{c.id}/",
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                ).status_code,
                403,
            )

            # 具备 moderate_comment 的审核员可以正常打开列表和检查页，但无权调用全站治理接口
            self.client.force_login(mod_user)
            self.assertEqual(self.client.get("/admin/comments/").status_code, 200)
            self.assertEqual(self.client.get(f"/admin/comments/inspect/{c.id}/").status_code, 200)
            self.assertEqual(self.client.get(f"/admin/comments/history/{c.id}/").status_code, 200)
            self.assertEqual(
                self.client.post("/admin/comments/batch-hide/", data={"comment_ids": [c.id]}).status_code,
                403,
            )
        finally:
            self.client.logout()
            AccountLifecycleService.hard_delete(
                actor=self.admin_user,
                target_user_id=plain_staff.id,
                confirmed=True,
            )
            AccountLifecycleService.hard_delete(
                actor=self.admin_user,
                target_user_id=mod_user.id,
                confirmed=True,
            )

    def test_0003_backfill_restores_nulled_version_pointers(self):
        import importlib
        from django.apps import apps
        from comments.models import Comment, CommentVersion

        migration_mod = importlib.import_module("comments.migrations.0003_backfill_version_pointers")
        c = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="回填测试第一版",
            auto_approve=True,
        )
        CommentService.edit_comment(comment_id=c.id, author=self.normal_user, new_raw_content="回填测试待审二版")

        Comment.objects.filter(id=c.id).update(
            latest_version=None,
            approved_version=None,
            pending_version=None,
            pending_submitted_at=None,
            author_subject_key="",
        )

        migration_mod.backfill_comment_version_pointers(apps, None)
        c.refresh_from_db()
        v1 = CommentVersion.objects.get(comment=c, version_number=1)
        v2 = CommentVersion.objects.get(comment=c, version_number=2)
        self.assertEqual(c.latest_version_id, v2.id)
        self.assertEqual(c.approved_version_id, v1.id)
        self.assertEqual(c.pending_version_id, v2.id)
        self.assertIsNotNone(c.pending_submitted_at)
        self.assertEqual(c.author_subject_key, f"user:{self.normal_user.id}")

    def test_comment_author_presentation_deleted_member_guest_and_unknown(self):
        """验证 Comment.get_author_presentation 区分已注销用户、访客与空主体未知用户"""
        temp_member = User.objects.create_user(
            username=f"gov_mem_{uuid4().hex[:6]}",
            password="password123",
        )
        community = CommunitySettings._get_or_create()
        prev_mode = community.comment_mode
        try:
            community.comment_mode = "controlled_guests"
            community.save(update_fields=["comment_mode"])
            PageCommentSettings.objects.update_or_create(
                page=self.test_page,
                defaults={"allow_comments": True, "allow_guest_comments": True},
            )
            profile = MemberProfile.get_or_create_for_user(temp_member)
            profile.nickname = "治理测试昵称"
            profile.save(update_fields=["nickname"])

            c_member = CommentService.post_comment(
                page=self.test_page,
                author=temp_member,
                raw_content="即将注销的会员评论",
                auto_approve=True,
            )
            c_loaded = Comment.objects.select_related("author", "author__member_profile").get(id=c_member.id)
            self.assertEqual(c_loaded.author_display, "治理测试昵称")
            self.assertEqual(c_loaded.get_author_presentation()["kind"], "member")

            AccountLifecycleService.hard_delete(
                actor=self.admin_user,
                target_user_id=temp_member.id,
                confirmed=True,
            )
            c_member.refresh_from_db()
            self.assertIsNone(c_member.author_id)
            self.assertTrue(c_member.author_subject_key.startswith("user:"))
            self.assertEqual(
                c_member.get_author_presentation(),
                {
                    "id": None,
                    "username": "已注销用户",
                    "display_name": "已注销用户",
                    "kind": "deleted_member",
                    "avatar_url": "",
                },
            )
            self.assertEqual(c_member.author_display, "已注销用户")
            self.assertIn("已注销用户", str(c_member))

            c_guest_ip = CommentService.post_comment(
                page=self.test_page,
                author=None,
                guest_name="",
                raw_content="IP访客评论",
                ip_address="198.51.100.7",
                auto_approve=False,
            )
            CommentService.moderate_comment(c_guest_ip.id, action="approve", reviewer=self.admin_user)
            self.assertEqual(
                c_guest_ip.get_author_presentation(),
                {
                    "id": None,
                    "username": "访客",
                    "display_name": "访客",
                    "kind": "guest",
                    "avatar_url": "",
                },
            )
            self.assertEqual(c_guest_ip.author_display, "访客")

            c_guest_named = CommentService.post_comment(
                page=self.test_page,
                author=None,
                guest_name="路人甲",
                raw_content="命名访客评论",
                ip_address="198.51.100.8",
                auto_approve=False,
            )
            CommentService.moderate_comment(c_guest_named.id, action="approve", reviewer=self.admin_user)
            Comment.objects.filter(id=c_guest_named.id).update(author_subject_key="guest:anon-1")
            c_guest_named.refresh_from_db()
            self.assertEqual(c_guest_named.get_author_presentation()["kind"], "guest")
            self.assertEqual(c_guest_named.author_display, "路人甲")

            c_unknown = CommentService.post_comment(
                page=self.test_page,
                author=None,
                guest_name="",
                raw_content="空主体未知用户测试",
                ip_address="198.51.100.9",
                auto_approve=False,
            )
            CommentService.moderate_comment(c_unknown.id, action="approve", reviewer=self.admin_user)
            Comment.objects.filter(id=c_unknown.id).update(
                author=None,
                author_subject_key="",
                guest_name="",
            )
            c_unknown.refresh_from_db()
            self.assertEqual(
                c_unknown.get_author_presentation(),
                {
                    "id": None,
                    "username": "未知用户",
                    "display_name": "未知用户",
                    "kind": "unknown",
                    "avatar_url": "",
                },
            )
            self.assertEqual(c_unknown.author_display, "未知用户")

            Comment.objects.filter(id=c_unknown.id).update(guest_name="匿名热心网友")
            c_unknown.refresh_from_db()
            self.assertEqual(c_unknown.get_author_presentation()["kind"], "guest")
            self.assertEqual(c_unknown.author_display, "匿名热心网友")
        finally:
            community.comment_mode = prev_mode
            community.save(update_fields=["comment_mode"])
            if User.objects.filter(id=temp_member.id).exists():
                AccountLifecycleService.hard_delete(
                    actor=self.admin_user,
                    target_user_id=temp_member.id,
                    confirmed=True,
                )

    def test_deactivated_user_blocked_on_comment_mutations(self):
        """验证已停用账号在发评、编辑与点赞前被锁序核验拒绝"""
        temp_user = User.objects.create_user(
            username=f"gov_deact_{uuid4().hex[:6]}",
            password="password123",
        )
        try:
            own_comment = CommentService.post_comment(
                page=self.test_page,
                author=temp_user,
                raw_content="停用前发表的评论",
                auto_approve=True,
            )
            other_comment = CommentService.post_comment(
                page=self.test_page,
                author=self.normal_user,
                raw_content="其他人的正常评论",
                auto_approve=True,
            )

            AccountLifecycleService.deactivate_user(
                actor=self.admin_user,
                target_user_id=temp_user.id,
                reason="测试停用拦截",
            )

            with self.assertRaises(PermissionDenied):
                CommentService.post_comment(
                    page=self.test_page,
                    author=temp_user,
                    raw_content="停用后发评",
                )
            with self.assertRaises(PermissionDenied):
                CommentService.edit_comment(
                    comment_id=own_comment.id,
                    author=temp_user,
                    new_raw_content="停用后编辑",
                )
            with self.assertRaises(PermissionDenied):
                CommentService.react_comment(
                    comment_id=other_comment.id,
                    user=temp_user,
                    target_reaction=1,
                )
        finally:
            if User.objects.filter(id=temp_user.id).exists():
                AccountLifecycleService.hard_delete(
                    actor=self.admin_user,
                    target_user_id=temp_user.id,
                    confirmed=True,
                )

    def test_outbox_rejects_unsupported_event_and_batch_continues(self):
        """验证 OutboxProcessor 拒绝未知事件类型，且批处理单条跳过并继续处理后续合法事件"""
        while OutboxProcessor.process_pending_events(batch_size=100) > 0:
            pass

        created_ids = []
        try:
            bad_direct = OutboxEvent.objects.create(
                event_type="unknown.direct.event",
                page_id=self.test_page.id,
                payload={"case": "direct"},
            )
            created_ids.append(bad_direct.id)

            with self.assertRaises(UnsupportedOutboxEvent):
                OutboxProcessor.dispatch_event(bad_direct)
            bad_direct.refresh_from_db()
            self.assertEqual(bad_direct.status, "failed")
            self.assertEqual(bad_direct.retry_count, 1)

            bad_batch = OutboxEvent.objects.create(
                event_type="unknown.batch.event",
                page_id=self.test_page.id,
                payload={"case": "batch"},
            )
            good_batch = OutboxEvent.objects.create(
                event_type="page.published",
                page_id=self.test_page.id,
                payload={"case": "valid"},
            )
            created_ids.extend([bad_batch.id, good_batch.id])

            OutboxEvent.objects.filter(id=bad_batch.id).update(
                created_at=timezone.now() - timedelta(seconds=10)
            )

            processed = OutboxProcessor.process_pending_events(batch_size=50)
            self.assertEqual(processed, 1)

            bad_batch.refresh_from_db()
            good_batch.refresh_from_db()
            self.assertEqual(bad_batch.status, "failed")
            self.assertEqual(bad_batch.retry_count, 1)
            self.assertEqual(good_batch.status, "processed")
            self.assertIsNotNone(good_batch.processed_at)
        finally:
            OutboxEvent.objects.filter(id__in=created_ids).delete()

    def test_ux10_comment_listing_hierarchy_keyboard_and_readonly_boundary(self):
        """UX-10：评论列表突出正文/审核状态/可见性/操作，次要字段折叠按需查看，支持键盘聚焦与只读权限边界。"""
        pending_c = CommentService.post_comment(
            page=self.test_page,
            author=self.normal_user,
            raw_content="UX-10 待审核测试评论正文内容",
            auto_approve=False,
        )
        active_c = CommentService.post_comment(
            page=self.test_page,
            author=self.reader_user,
            raw_content="UX-10 已公开测试评论正文内容",
            auto_approve=True,
        )

        # 1. 审核员视图：4 列核心结构 + 次要信息折叠 + 键盘可进入表格容器 + 无内联 style
        self.client.force_login(self.admin_user)
        resp = self.client.get(f"/admin/comments/?page_id={self.test_page.id}&next=/admin/pages/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn('class="comment-results-table" tabindex="0" role="region" aria-label="评论列表表格"', html)
        self.assertIn("正文预览与来源", html)
        self.assertIn("审核状态", html)
        self.assertIn("前台可见", html)
        self.assertIn("审核操作", html)
        self.assertIn('<details class="comment-row-meta">', html)
        self.assertIn("更多信息", html)
        self.assertIn("UX-10 待审核测试评论正文内容", html)
        self.assertIn("UX-10 已公开测试评论正文内容", html)
        self.assertIn("公开可见", html)
        self.assertIn("前台不可见", html)
        self.assertIn("comment-action-btn--approve", html)
        self.assertIn("返回页面列表", html)
        self.assertNotIn("background:#16a34a", html)
        self.assertNotIn("background:#ea580c", html)

        # 2. 仅具备 view_comment 的只读用户：可查看列表与详情，但操作列不展示审核表单且 POST 仍 403
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Permission

        User = get_user_model()
        viewer = User.objects.create_user(
            username="ux10_comment_viewer",
            email="ux10_viewer@example.com",
            password="Password123!",
            is_staff=True,
        )
        access_admin = Permission.objects.get(content_type__app_label="wagtailadmin", codename="access_admin")
        view_perm = Permission.objects.get(content_type__app_label="comments", codename="view_comment")
        viewer.user_permissions.add(access_admin, view_perm)

        self.client.force_login(viewer)
        viewer_resp = self.client.get("/admin/comments/")
        self.assertEqual(viewer_resp.status_code, 200)
        viewer_html = viewer_resp.content.decode("utf-8")
        self.assertIn("仅只读", viewer_html)
        self.assertNotIn(f"/admin/comments/{pending_c.id}/approve/", viewer_html)
        self.assertNotIn(f"/admin/comments/{active_c.id}/hide/", viewer_html)
        self.assertEqual(
            self.client.post(
                f"/admin/comments/{pending_c.id}/approve/",
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            ).status_code,
            403,
        )
        pending_c.refresh_from_db()
        self.assertEqual(pending_c.status, "pending")
