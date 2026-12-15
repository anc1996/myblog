"""真实 PostgreSQL：在独立连接上验证收藏与受控删号的串行结果。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from time import monotonic, sleep
from unittest import skipUnless

from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection, connections, transaction
from django.test import TransactionTestCase, override_settings

from identity import reading_service
from identity.account_lifecycle import AccountLifecycleService
from identity.models import ReadingBookmark, User
from people.models import Person
from tests.test_reading_bookmarks import ReadingFixtures


@skipUnless(connection.vendor == "postgresql", "收藏行锁测试要求真实 PostgreSQL")
@override_settings(ALLOWED_HOSTS=[ReadingFixtures.host])
class ReadingConcurrencyTests(ReadingFixtures, TransactionTestCase):
    def setUp(self):
        super().setUp()
        # TransactionTestCase 的 flush 不会重跑初始化佚名作者的数据迁移。
        Person.objects.get_or_create(slug="anonymous", defaults={"name": "佚名", "is_system_anonymous": True})
        self.site, _, self.article = self.add_site(self.host, "concurrency-reading")
        self.admin = User.objects.create_superuser(username="concurrency-bookmark-admin")
        self.user = self.new_user()

    @staticmethod
    def new_user():
        return User.objects.create_user(username="concurrency-bookmark-reader")

    def set_bookmark(self, *, bookmarked=True):
        reading_service.set_bookmark(
            request=self.request(), user=self.user, page_id=self.article.pk, bookmarked=bookmarked,
        )

    def remove(self):
        self.set_bookmark(bookmarked=False)

    def clear(self):
        return reading_service.clear_bookmarks(user=self.user, site=self.site)

    def delete_user(self):
        return AccountLifecycleService.hard_delete(actor=self.admin, target_user_id=self.user.pk, confirmed=True)

    def race(self, first, second, *, second_error=None):
        """用屏障同步两连接，并确认后手真的被先手阻塞才释放，不用调度概率代替并发证据。"""
        start, holding, release = Barrier(2), Event(), Event()
        pids = [None, None]

        def worker(index, operation):
            close_old_connections()
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '8s'")
                        cursor.execute("SET LOCAL statement_timeout = '12s'")
                        cursor.execute("SELECT pg_backend_pid()")
                        pids[index] = cursor.fetchone()[0]
                    start.wait(timeout=8)
                    if index == 0:
                        result = operation()
                        holding.set()
                        if not release.wait(timeout=8):
                            raise AssertionError("先手未收到释放信号")
                        return result
                    if not holding.wait(timeout=8):
                        raise AssertionError("先手未完成事务内操作")
                    return operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            leader = workers.submit(worker, 0, first)
            follower = workers.submit(worker, 1, second)
            try:
                self.assertTrue(holding.wait(timeout=6), "先手未进入持锁阶段")
                self.assertNotEqual(*pids)
                deadline = monotonic() + 4
                with connection.cursor() as cursor:
                    while True:
                        cursor.execute("SELECT pg_blocking_pids(%s)", [pids[1]])
                        if pids[0] in cursor.fetchone()[0]:
                            break
                        self.assertFalse(follower.done(), "后手未等待先手事务持有的锁")
                        self.assertLess(monotonic(), deadline, "PostgreSQL 未观察到预期的锁等待")
                        sleep(0.01)
            finally:
                release.set()
            first_result = leader.result(timeout=15)
            if second_error is not None:
                with self.assertRaises(second_error):
                    follower.result(timeout=15)
                return first_result, None
            return first_result, follower.result(timeout=15)

    def test_pg01_concurrent_bookmark_same_article_creates_only_one_row(self):
        self.race(self.set_bookmark, self.set_bookmark)
        self.assertEqual(ReadingBookmark.objects.get().page_id, self.article.pk)

    def test_pg02_set_and_cancel_in_both_lock_orders(self):
        self.race(self.set_bookmark, self.remove)
        self.assertFalse(ReadingBookmark.objects.exists())
        self.race(self.remove, self.set_bookmark)
        self.assertEqual(ReadingBookmark.objects.get().page_id, self.article.pk)

    def test_pg03_clear_and_add_in_both_lock_orders(self):
        deleted, _ = self.race(self.clear, self.set_bookmark)
        self.assertEqual(deleted, 0)
        self.assertEqual(ReadingBookmark.objects.get().page_id, self.article.pk)
        self.clear()
        _, deleted = self.race(self.set_bookmark, self.clear)
        self.assertEqual(deleted, 1)
        self.assertFalse(ReadingBookmark.objects.exists())

    def test_pg05_bookmark_and_controlled_delete_without_deadlock_or_orphans(self):
        self.race(self.set_bookmark, self.delete_user)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
        self.assertFalse(ReadingBookmark.objects.exists())

        self.user = self.new_user()
        self.set_bookmark()
        self.race(self.delete_user, self.set_bookmark, second_error=PermissionDenied)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
        self.assertFalse(ReadingBookmark.objects.exists())
