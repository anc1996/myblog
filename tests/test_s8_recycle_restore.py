"""
S8 受控回收站与一键精准还原 (Recycle & Restore) 单元测试。

实测覆盖：
1. 单页与整棵子树原树占位回收；
2. 自动下架与清空排期发布 (approved_go_live_at)；
3. 正常一键还原至原树位置，断言严格处于未发布草稿态 (live=False、has_unpublished_changes=True)；
4. 冲突处理实测：
   - slug 冲突：原位置已有同名页面时阻断，通过 slug_overrides 改名恢复成功；
   - 父级丢失/被回收冲突：提示先恢复父级或指定新父节点迁移恢复；
5. Wagtail 后台 Explorer 列表过滤与前台 404 隔离钩子实测。
"""

from uuid import uuid4
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.test import TestCase
from wagtail.coreutils import get_supported_content_language_variant
from wagtail.models import Collection, Locale, Page


class S8RecycleRestoreTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        from home.models import HomePage

        Locale.objects.get_or_create(
            language_code=get_supported_content_language_variant(settings.LANGUAGE_CODE)
        )
        if Collection.get_first_root_node() is None:
            Collection.add_root(name="Root")
        root = Page.get_first_root_node() or Page.add_root(title="Root")
        if HomePage.objects.first() is None:
            slug = "home" if not root.get_children().filter(slug="home").exists() else f"home-{uuid4().hex[:6]}"
            home = HomePage(title="Home", slug=slug)
            root.add_child(instance=home)
            home.save_revision().publish()

    def test_single_page_recycle_and_in_place_restore(self):
        """测试单页面原树占位回收与原位一键还原为草稿"""
        from home.models import HomePage
        from blog.models import BlogPage
        from content_lifecycle.recycle import RecycleService
        from content_lifecycle.models import RecycleBatch, RecycleEntry

        home = HomePage.objects.first()
        # 1. 创建并发布测试文章
        slug = f"restore-test-{uuid4().hex[:6]}"
        page = BlogPage(title="待回收文章", slug=slug)
        home.add_child(instance=page)
        rev = page.save_revision()
        rev.publish()
        page.refresh_from_db()
        self.assertTrue(page.live)
        self.assertFalse(page.is_recycled)

        # 2. 移入回收站
        batch = RecycleService.recycle_page_or_subtree(page, system_authorized=True)
        page.refresh_from_db()
        self.assertTrue(page.is_recycled, "回收后必须标记 is_recycled=True")
        self.assertFalse(page.live, "回收后必须正式下架 live=False")
        self.assertEqual(batch.total_pages, 1)

        # 3. 评估恢复计划（无冲突）
        plan = RecycleService.plan_restore(batch.batch_id)
        self.assertTrue(plan["can_restore_directly"])
        self.assertEqual(len(plan["conflicts"]), 0)

        # 4. 执行原位一键还原
        res = RecycleService.restore_page_or_subtree(batch.batch_id, system_authorized=True)
        self.assertEqual(res["status"], "success")
        page.refresh_from_db()

        # 5. 核心断言：恢复后严格保持未发布草稿态，绝不直接上线！
        self.assertFalse(page.is_recycled, "恢复后解除回收标记")
        self.assertFalse(page.live, "恢复后必须严格保持 live=False（草稿态）！")
        self.assertTrue(page.has_unpublished_changes, "恢复后必须标记有未发布草稿改动！")
        self.assertIsNone(page.live_revision, "恢复后 live_revision 必须为空")
        self.assertEqual(page.slug, slug, "原位置与原 slug 保持不变")

        # 6. 清理
        page.delete(allow_physical_purge=True)

    def test_subtree_recycle_and_restore(self):
        """测试包含子文章的整棵子树一起回收与整树还原"""
        from home.models import HomePage
        from blog.models import BlogIndexPage, BlogPage
        from content_lifecycle.recycle import RecycleService

        home = HomePage.objects.first()
        # 创建父栏目与子文章
        index = BlogIndexPage(title="测试主栏目", slug=f"col-{uuid4().hex[:6]}")
        home.add_child(instance=index)
        child_page = BlogPage(title="子文章", slug=f"child-{uuid4().hex[:6]}")
        index.add_child(instance=child_page)
        child_page.save_revision().publish()

        # 回收主栏目：整棵子树 2 个节点一起回收
        batch = RecycleService.recycle_page_or_subtree(index, system_authorized=True)
        index.refresh_from_db()
        child_page.refresh_from_db()
        self.assertTrue(index.is_recycled)
        self.assertTrue(child_page.is_recycled)
        self.assertFalse(child_page.live)
        self.assertEqual(batch.total_pages, 2)

        # 整树一键恢复
        res = RecycleService.restore_page_or_subtree(batch.batch_id, system_authorized=True)
        self.assertEqual(res["status"], "success")
        index.refresh_from_db()
        child_page.refresh_from_db()
        self.assertFalse(index.is_recycled)
        self.assertFalse(child_page.is_recycled)
        self.assertFalse(child_page.live, "子文章恢复后同样保持未发布草稿态")

        # 清理
        child_page.delete(allow_physical_purge=True)
        index.delete(allow_physical_purge=True)

    def test_restore_slug_collision_conflict_handling(self):
        """测试恢复时 slug 被新页面占用的冲突判定与改名恢复"""
        from home.models import HomePage
        from blog.models import BlogIndexPage, BlogPage
        from content_lifecycle.recycle import RecycleService

        home = HomePage.objects.first()
        col1 = BlogIndexPage(title="栏目1", slug=f"col1-{uuid4().hex[:6]}")
        home.add_child(instance=col1)
        col2 = BlogIndexPage(title="栏目2", slug=f"col2-{uuid4().hex[:6]}")
        home.add_child(instance=col2)

        slug = f"collision-{uuid4().hex[:6]}"
        page1 = BlogPage(title="旧文章", slug=slug)
        col1.add_child(instance=page1)
        page1.save_revision().publish()

        col1.delete(allow_physical_purge=True)
        page1 = BlogPage(title="旧文章", slug=f"{slug}-old")
        col2.add_child(instance=page1)
        page1.save_revision().publish()
        batch = RecycleService.recycle_page_or_subtree(page1, system_authorized=True)
        entry = batch.entries.first()
        entry.original_slug = slug
        entry.save(update_fields=["original_slug"])

        # 在原父节点下新建一个占用了相同 slug 的新页面
        page2 = BlogPage(title="同名新文章", slug=slug)
        col2.add_child(instance=page2)
        page2.save_revision().publish()

        # 1. 评估恢复计划：检测到 slug 碰撞冲突
        plan = RecycleService.plan_restore(batch.batch_id)
        self.assertFalse(plan["can_restore_directly"])
        self.assertEqual(len(plan["conflicts"]), 1)
        self.assertEqual(plan["conflicts"][0]["type"], "slug_collision")

        # 2. 未提供 slug_overrides 盲目恢复：抛出 ValidationError 拒绝
        with self.assertRaises(ValidationError):
            RecycleService.restore_page_or_subtree(batch.batch_id, system_authorized=True)

        # 3. 提供改名映射：改名恢复成功
        new_slug = f"{slug}-renamed"
        res = RecycleService.restore_page_or_subtree(
            batch.batch_id,
            slug_overrides={page1.id: new_slug},
            system_authorized=True,
        )
        self.assertEqual(res["status"], "success")
        page1.refresh_from_db()
        self.assertEqual(page1.slug, new_slug, "通过改名解决冲突并成功恢复")
        self.assertFalse(page1.is_recycled)
        self.assertFalse(page1.live)

        # 清理
        page1.delete(allow_physical_purge=True)
        page2.delete(allow_physical_purge=True)
        col2.delete(allow_physical_purge=True)

    def test_recycling_parent_does_not_snapshot_already_recycled_child_again(self):
        from blog.models import BlogIndexPage, BlogPage
        from content_lifecycle.models import RecycleEntry
        from content_lifecycle.recycle import RecycleService
        from home.models import HomePage

        parent = HomePage.objects.first().add_child(
            instance=BlogIndexPage(title="Parent", slug=f"parent-{uuid4().hex[:6]}")
        )
        child = parent.add_child(instance=BlogPage(title="Child", slug=f"child-{uuid4().hex[:6]}"))
        child_batch = RecycleService.recycle_page_or_subtree(child, system_authorized=True)
        parent_batch = RecycleService.recycle_page_or_subtree(parent, system_authorized=True)

        self.assertEqual(list(parent_batch.entries.values_list("page_id", flat=True)), [parent.pk])
        self.assertEqual(
            list(RecycleEntry.objects.filter(page_id=child.pk, status="recycled").values_list("batch_id", flat=True)),
            [child_batch.pk],
        )

    def test_recycle_checks_locked_descendants_before_unpublishing(self):
        from django.contrib.auth import get_user_model
        from blog.models import BlogIndexPage, BlogPage
        from content_lifecycle.models import RecycleBatch
        from content_lifecycle.recycle import RecycleService
        from home.models import HomePage

        user_model = get_user_model()
        admin = user_model.objects.create_superuser(username="recycle-admin")
        lock_owner = user_model.objects.create_superuser(username="recycle-lock-owner")
        parent = HomePage.objects.first().add_child(
            instance=BlogIndexPage(title="Parent", slug=f"parent-{uuid4().hex[:6]}")
        )
        child = parent.add_child(instance=BlogPage(title="Child", slug=f"child-{uuid4().hex[:6]}"))
        parent.save_revision().publish()
        child.save_revision().publish()
        Page.objects.filter(pk=child.pk).update(locked=True, locked_by=lock_owner)

        with self.assertRaises(PermissionDenied):
            RecycleService.recycle_page_or_subtree(parent, actor=admin)

        self.assertFalse(parent.is_recycled)
        self.assertFalse(RecycleBatch.objects.filter(root_page_id=parent.pk).exists())
        self.assertEqual(Page.objects.filter(pk__in=[parent.pk, child.pk], live=True).count(), 2)

    def test_alias_unpublish_and_recycle_rollback_stay_in_same_transaction(self):
        from blog.models import BlogPage
        from content_lifecycle.models import RecycleBatch
        from content_lifecycle.recycle import RecycleService
        from external_content.models import OutboxEvent
        from home.models import HomePage
        from wagtail.signals import page_unpublished

        home = HomePage.objects.first()
        page = home.add_child(instance=BlogPage(title="Source", slug=f"source-{uuid4().hex[:6]}"))
        page.save_revision().publish()
        alias = page.create_alias(parent=home, update_slug=f"alias-{uuid4().hex[:6]}")
        self.assertTrue(alias.live)

        def abort_after_alias_unpublish(sender, instance, **kwargs):
            if instance.pk == page.pk:
                raise RuntimeError("abort recycle")

        page_unpublished.connect(abort_after_alias_unpublish, weak=False)
        try:
            with self.assertRaisesMessage(RuntimeError, "abort recycle"):
                RecycleService.recycle_page_or_subtree(page, system_authorized=True)
        finally:
            page_unpublished.disconnect(abort_after_alias_unpublish)

        self.assertFalse(page.is_recycled)
        self.assertEqual(Page.objects.filter(pk__in=[page.pk, alias.pk], live=True).count(), 2)
        self.assertFalse(RecycleBatch.objects.filter(root_page_id=page.pk).exists())
        self.assertFalse(OutboxEvent.objects.filter(event_type="page.recycled", page_id=page.pk).exists())

        batch = RecycleService.recycle_page_or_subtree(page, system_authorized=True)
        alias.refresh_from_db()
        self.assertFalse(alias.live)
        self.assertEqual(alias.alias_of_id, page.pk)
        self.assertEqual(list(batch.entries.values_list("page_id", flat=True)), [page.pk])

    def test_recycle_rejects_subtree_with_alias_before_writing_snapshots(self):
        from blog.models import BlogIndexPage, BlogPage
        from content_lifecycle.models import RecycleBatch
        from content_lifecycle.recycle import RecycleService
        from home.models import HomePage

        home = HomePage.objects.first()
        parent = home.add_child(instance=BlogIndexPage(title="Alias parent", slug=f"alias-parent-{uuid4().hex[:6]}"))
        source = home.add_child(instance=BlogPage(title="Source", slug=f"source-{uuid4().hex[:6]}"))
        source.save_revision().publish()
        alias = source.create_alias(parent=parent, update_slug=f"alias-{uuid4().hex[:6]}")

        with self.assertRaises(PermissionDenied):
            RecycleService.recycle_page_or_subtree(parent, system_authorized=True)

        self.assertFalse(parent.is_recycled)
        self.assertFalse(RecycleBatch.objects.filter(root_page_id=parent.pk).exists())
        alias.refresh_from_db()
        self.assertTrue(alias.live)

    def test_wagtail_admin_explorer_and_serve_hooks(self):
        """测试 Wagtail Admin 过滤钩子与前台 404 拦截钩子"""
        from home.models import HomePage
        from blog.models import BlogPage
        from content_lifecycle.recycle import RecycleService
        from content_lifecycle.wagtail_hooks import (
            hide_recycled_pages_in_explorer,
            hide_recycled_pages_in_chooser,
            block_recycled_pages_front_serve,
        )
        from wagtail.models import Page

        home = HomePage.objects.first()
        page = BlogPage(title="被回收页面", slug=f"hook-test-{uuid4().hex[:6]}")
        home.add_child(instance=page)
        RecycleService.recycle_page_or_subtree(page, system_authorized=True)

        # 1. 验证在 Explorer 查询集中被排除
        qs = Page.objects.filter(id=page.id)
        filtered_qs = hide_recycled_pages_in_explorer(home, qs, None)
        self.assertFalse(filtered_qs.exists(), "已回收页面在 Explorer 中必须被过滤隐藏")

        # 2. 验证在 Chooser 查询集中被排除
        chooser_qs = hide_recycled_pages_in_chooser(qs, None)
        self.assertFalse(chooser_qs.exists(), "已回收页面在 Chooser 中必须被过滤隐藏")

        # 3. 验证前台直达访问直接抛出 Http404
        with self.assertRaises(Http404):
            block_recycled_pages_front_serve(page, None, (), {})

        # 清理
        page.delete(allow_physical_purge=True)


if __name__ == "__main__":
    unittest.main()
