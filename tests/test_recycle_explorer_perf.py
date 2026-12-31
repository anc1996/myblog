"""后台 Explorer 回收站请求级快照性能与一致性回归测试。"""

from datetime import date
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.http import HttpResponse, StreamingHttpResponse
from django.template.response import TemplateResponse
from django.test import Client, RequestFactory, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from wagtail.models import Page, Site

from blog.models import BlogIndexPage, BlogPage
from content_lifecycle.middleware import RecycledSnapshotMiddleware
from content_lifecycle.models import RecycleBatch, RecycleEntry
from content_lifecycle.permissions import (
    _get_recycled_page_ids,
    _get_recycled_path_prefixes,
    begin_recycled_snapshot,
    disable_recycled_snapshot_for_request,
    end_recycled_snapshot,
    is_page_or_ancestor_recycled,
)
from content_lifecycle.recycle import RecycleService
from home.models import HomePage


def _count_recycle_queries(queries) -> tuple[int, int]:
    recycle_cnt = 0
    path_scan_cnt = 0
    for q in queries:
        sql = q["sql"]
        if "content_lifecycle_recycleentry" in sql:
            recycle_cnt += 1
        elif 'SELECT "wagtailcore_page"."path" AS "path" FROM "' in sql:
            path_scan_cnt += 1
    return recycle_cnt, path_scan_cnt


class RecycledSnapshotExplorerPerfTests(TransactionTestCase):
    """使用 TransactionTestCase 确保连接不在外层事务中，真实模拟生产 GET 请求。"""
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.superuser = User.objects.create_superuser(
            username=f"rc-admin-{uuid4().hex[:6]}",
            email=f"rc-{uuid4().hex[:6]}@example.test",
            password="TestPassword!123",
        )
        root = Page.get_first_root_node()
        self.home = HomePage(title="RC Home", slug=f"rc-home-{uuid4().hex[:6]}")
        root.add_child(instance=self.home)
        self.home.save_revision().publish()
        Site.clear_site_root_paths_cache()
        self.site = Site.objects.create(
            hostname=f"rc-{uuid4().hex[:6]}.test.local",
            port=80,
            root_page=self.home,
            is_default_site=not Site.objects.filter(is_default_site=True).exists(),
        )
        self.column = BlogIndexPage(title="RC Col", slug=f"rc-col-{uuid4().hex[:6]}")
        self.home.add_child(instance=self.column)
        self.column.save_revision().publish()
        Site.clear_site_root_paths_cache()
        self.client = Client()
        self.client.force_login(self.superuser)

    def _add_blog(self, idx: int, *, is_recycled: bool = False) -> BlogPage:
        p = BlogPage(
            title=f"RC 文章 {idx}",
            slug=f"rc-post-{idx}-{uuid4().hex[:5]}",
            authored_on=date(2026, 12, 1),
            is_recycled=is_recycled,
        )
        self.column.add_child(instance=p)
        if not is_recycled:
            p.save_revision().publish()
        p.refresh_from_db()
        return p

    def test_explorer_recycle_queries_do_not_scale_with_row_count(self):
        self._add_blog(1)
        with CaptureQueriesContext(connection) as q_one:
            r1 = self.client.get(f"/admin/pages/{self.column.id}/")
        self.assertEqual(r1.status_code, 200)
        r1_recycle, r1_path = _count_recycle_queries(q_one.captured_queries)

        for i in range(2, 22):
            self._add_blog(i)
        with CaptureQueriesContext(connection) as q_many:
            r_many = self.client.get(f"/admin/pages/{self.column.id}/")
        self.assertEqual(r_many.status_code, 200)
        r_many_recycle, r_many_path = _count_recycle_queries(q_many.captured_queries)

        # 回收相关查询在 21 行与 1 行时应保持完全常数级（各 1 轮，不再随行数放大）。
        self.assertLessEqual(r1_recycle, 2)
        self.assertLessEqual(r_many_recycle, 2)
        self.assertEqual(r_many_recycle, r1_recycle)
        self.assertEqual(r_many_path, r1_path)

        # HEAD 请求同样受快照保护。
        with CaptureQueriesContext(connection) as q_head:
            r_head = self.client.head(f"/admin/pages/{self.column.id}/")
        self.assertEqual(r_head.status_code, 200)
        head_recycle, _ = _count_recycle_queries(q_head.captured_queries)
        self.assertLessEqual(head_recycle, 2)

    def test_snapshot_preserves_recycled_restoring_flag_and_strict_ancestor_semantics(self):
        recycled_parent = BlogIndexPage(title="Rec Parent", slug=f"rec-p-{uuid4().hex[:6]}")
        self.home.add_child(instance=recycled_parent)
        child_of_recycled = BlogPage(
            title="Child Of Recycled",
            slug=f"rec-c-{uuid4().hex[:6]}",
            authored_on=date(2026, 12, 1),
        )
        recycled_parent.add_child(instance=child_of_recycled)
        restoring_page = self._add_blog(90)
        flag_only_page = self._add_blog(91, is_recycled=True)
        normal_page = self._add_blog(92)

        batch = RecycleBatch.objects.create(
            actor_id=self.superuser.id,
            actor_username=self.superuser.username,
            root_page_id=recycled_parent.id,
            root_page_title=recycled_parent.title,
            total_pages=1,
            status="recycled",
        )
        RecycleEntry.objects.create(
            batch=batch,
            page_id=recycled_parent.id,
            parent_id=self.home.id,
            original_slug=recycled_parent.slug,
            original_path=recycled_parent.path,
            original_depth=recycled_parent.depth,
            original_url_path=recycled_parent.url_path,
            is_batch_root=True,
            status="recycled",
        )
        batch_restoring = RecycleBatch.objects.create(
            actor_id=self.superuser.id,
            actor_username=self.superuser.username,
            root_page_id=restoring_page.id,
            root_page_title=restoring_page.title,
            total_pages=1,
            status="recycled",
        )
        RecycleEntry.objects.create(
            batch=batch_restoring,
            page_id=restoring_page.id,
            parent_id=self.column.id,
            original_slug=restoring_page.slug,
            original_path=restoring_page.path,
            original_depth=restoring_page.depth,
            original_url_path=restoring_page.url_path,
            is_batch_root=True,
            status="restoring",
        )

        # 无快照直查基线
        pages = [recycled_parent, child_of_recycled, restoring_page, flag_only_page, normal_page]
        baseline = {
            p.id: (
                p.permissions_for_user(self.superuser)._is_recycled(),
                p.permissions_for_user(self.superuser)._has_recycled_ancestor(),
                is_page_or_ancestor_recycled(p),
            )
            for p in pages
        }
        self.assertEqual(baseline[recycled_parent.id], (True, False, True))
        self.assertEqual(baseline[child_of_recycled.id], (False, True, True))
        self.assertEqual(baseline[restoring_page.id], (True, False, True))
        self.assertEqual(baseline[flag_only_page.id], (True, False, True))
        self.assertEqual(baseline[normal_page.id], (False, False, False))

        token = begin_recycled_snapshot()
        try:
            snap_results = {
                p.id: (
                    p.permissions_for_user(self.superuser)._is_recycled(),
                    p.permissions_for_user(self.superuser)._has_recycled_ancestor(),
                    is_page_or_ancestor_recycled(p),
                )
                for p in pages
            }
            self.assertEqual(snap_results, baseline)
        finally:
            end_recycled_snapshot(token)

    def test_atomic_block_and_recycle_service_bypass_snapshot(self):
        p = self._add_blog(1)
        token = begin_recycled_snapshot()
        try:
            # 预热快照为空回收站
            self.assertEqual(_get_recycled_page_ids(), frozenset())
            self.assertEqual(_get_recycled_path_prefixes(), ())

            # 事务内必须旁路快照并直查 DB
            with transaction.atomic():
                with CaptureQueriesContext(connection) as q_tx:
                    _get_recycled_page_ids()
                tx_recycle, _ = _count_recycle_queries(q_tx.captured_queries)
                self.assertEqual(tx_recycle, 1)

            # 回收服务入口必须永久关闭当前请求快照，写后重查立即看到最新状态
            RecycleService.recycle_page_or_subtree(p, actor=self.superuser)
            self.assertIn(p.id, _get_recycled_page_ids())
            self.assertTrue(p.permissions_for_user(self.superuser)._is_recycled())
        finally:
            end_recycled_snapshot(token)

    def test_middleware_renders_template_response_and_disables_for_streaming(self):
        rf = RequestFactory()
        req = rf.get("/dummy/")

        class _ProbeResponse(TemplateResponse):
            def render(self):
                # 模拟模板渲染阶段触发回收查询，快照仍应处于激活态。
                with CaptureQueriesContext(connection) as q1:
                    _get_recycled_page_ids()
                with CaptureQueriesContext(connection) as q2:
                    _get_recycled_page_ids()
                self.q1_count = len(q1)
                self.q2_count = len(q2)
                self._is_rendered = True
                return self

        def view_tpl(request):
            return _ProbeResponse(request, template="dummy.html")

        resp = RecycledSnapshotMiddleware(view_tpl)(req)
        self.assertEqual(resp.q1_count, 1)
        self.assertEqual(resp.q2_count, 0)
        # 中间件退出后快照已重置，下一次调用恢复直查。
        with CaptureQueriesContext(connection) as q_after:
            _get_recycled_page_ids()
        self.assertEqual(len(q_after), 1)

        def view_stream(request):
            _get_recycled_page_ids()
            return StreamingHttpResponse(iter([b"ok"]))

        s_resp = RecycledSnapshotMiddleware(view_stream)(req)
        self.assertEqual(b"".join(s_resp.streaming_content), b"ok")

        # 写请求（POST）不开启快照。
        post_req = rf.post("/dummy/")
        def view_post(request):
            with CaptureQueriesContext(connection) as qp1:
                _get_recycled_page_ids()
            with CaptureQueriesContext(connection) as qp2:
                _get_recycled_page_ids()
            return HttpResponse(f"{len(qp1)},{len(qp2)}")
        self.assertEqual(RecycledSnapshotMiddleware(view_post)(post_req).content, b"1,1")

        # 显式关闭后即使再调用也不能恢复。
        tok = begin_recycled_snapshot()
        try:
            disable_recycled_snapshot_for_request()
            with CaptureQueriesContext(connection) as qd:
                _get_recycled_page_ids()
            self.assertEqual(len(qd), 1)
        finally:
            end_recycled_snapshot(tok)
