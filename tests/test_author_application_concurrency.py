"""PG-06～PG-10：独立 PostgreSQL 连接，核实真实锁等待及提交后的状态。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep

from django.core.exceptions import ValidationError
from django.db import connection, connections, transaction
from django.test import TransactionTestCase

from identity import author_application_service as service
from identity.account_lifecycle import AccountLifecycleService
from identity.models import AccountAuditLog, AuthorApplication, User
from people.models import Person
from tests.test_author_applications import AuthorApplicationFixtures, Status


class AuthorApplicationConcurrencyTests(AuthorApplicationFixtures, TransactionTestCase):
    # 与同套 IdentityLifecycleTests 一致：恢复迁移初始数据，并在 flush 时不重复生成权限。
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.assertEqual(connection.vendor, "postgresql", "PG-06～PG-10 必须在真实 PostgreSQL 上执行")
        self.site, self.column, _ = self.add_site(self.host, "application-concurrency")
        self.admin = User.objects.create_superuser(username="pg-author-reviewer")
        self.applicant = User.objects.create_user(username="pg-author-reader")
        self.other_admin = User.objects.create_superuser(username="pg-author-other-reviewer")

    def race(self, first, second, *, second_error=None):
        """先手持有未提交事务；确认后手被该事务阻塞后才放行。"""
        holding, waiting, release = Event(), Event(), Event()
        pids = {}

        def worker(operation, *, leader):
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '10s'")
                        cursor.execute("SET LOCAL statement_timeout = '15s'")
                        cursor.execute("SELECT pg_backend_pid()")
                        pids[leader] = cursor.fetchone()[0]
                    if leader:
                        result = operation()
                        holding.set()
                        if not release.wait(timeout=12):
                            raise AssertionError("先手事务未收到释放信号")
                        return result
                    waiting.set()
                    return operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            leader = workers.submit(worker, first, leader=True)
            try:
                if not holding.wait(timeout=8):
                    if leader.done():
                        leader.result()  # 先手发生异常时报告真实错误。
                    self.fail("先手未持有未提交事务")
                follower = workers.submit(worker, second, leader=False)
                self.assertTrue(waiting.wait(timeout=4), "后手未连接数据库")
                self.assertNotEqual(pids[True], pids[False])
                deadline = monotonic() + 4
                with connection.cursor() as cursor:
                    while True:
                        cursor.execute("SELECT pg_blocking_pids(%s)", [pids[False]])
                        if pids[True] in cursor.fetchone()[0]:
                            break
                        if follower.done():
                            self.fail(f"后手未等待先手：{follower.exception()!r}")
                        self.assertLess(monotonic(), deadline, "未观测到 PostgreSQL 锁等待")
                        sleep(0.01)
            finally:
                release.set()
            first_result = leader.result(timeout=16)
            if second_error is not None:
                with self.assertRaises(second_error):
                    follower.result(timeout=16)
                return first_result, None
            return first_result, follower.result(timeout=16)

    def approve(self, application):
        return service.approve_application(actor=self.admin, application_id=application.pk)

    def reject(self, application):
        return service.reject_application(
            actor=self.other_admin, application_id=application.pk, result_message="请补充说明。",
        )

    def provision(self, application):
        return service.provision_application(actor=self.admin, application_id=application.pk)

    def deactivate(self):
        return AccountLifecycleService.deactivate_user(actor=self.other_admin, target_user_id=self.applicant.pk)

    def delete(self):
        return AccountLifecycleService.hard_delete(
            actor=self.other_admin, target_user_id=self.applicant.pk, confirmed=True,
        )

    def test_pg06_same_account_concurrent_submissions_create_one_active_row(self):
        created, _ = self.race(self.submit, self.submit, second_error=ValidationError)
        self.assertEqual(AuthorApplication.objects.get(), created)
        self.assertEqual(created.status, Status.PENDING)

    def test_pg07_concurrent_approval_and_rejection_in_both_orders(self):
        application = self.submit()
        self.race(lambda: self.reject(application), lambda: self.approve(application), second_error=ValidationError)
        application.refresh_from_db()
        self.assertEqual(application.status, Status.REJECTED)
        self.assertFalse(AccountAuditLog.objects.filter(action="author_app_approve").exists())

        application = self.submit()
        self.race(lambda: self.approve(application), lambda: self.reject(application))
        application.refresh_from_db()
        self.assertEqual(application.status, Status.REJECTED)
        self.assertEqual(application.reviewed_by, self.other_admin)
        self.assertEqual(application.result_message, "请补充说明。")
        self.assertEqual(
            list(AccountAuditLog.objects.filter(
                action__startswith="author_app_", details__application_id=application.pk,
            ).order_by("pk").values_list("action", "details__from_status", "details__to_status")),
            [("author_app_approve", Status.PENDING, Status.APPROVED),
             ("author_app_reject", Status.APPROVED, Status.REJECTED)],
        )

    def test_pg08_rejection_racing_resubmission_preserves_history(self):
        application = self.submit()
        self.approve(application)
        _, new = self.race(lambda: self.reject(application), self.submit)
        application.refresh_from_db()
        self.assertEqual((application.status, new.status), (Status.REJECTED, Status.PENDING))
        self.assertEqual(application.result_message, "请补充说明。")
        self.assertNotEqual(application.pk, new.pk)
        self.assertEqual(AuthorApplication.objects.filter(site=self.site, applicant=self.applicant).count(), 2)

    def test_pg09_provision_and_deactivation_in_both_orders(self):
        application = self.submit()
        self.approve(application)
        Person.objects.create(linked_user=self.applicant, name="已核验并绑定的作者")
        self.grant_author_access(self.applicant, self.column)
        self.race(self.deactivate, lambda: self.provision(application), second_error=ValidationError)
        application.refresh_from_db()
        self.assertEqual(application.status, Status.APPROVED)
        self.assertFalse(AccountAuditLog.objects.filter(action="author_app_provision").exists())

        AccountLifecycleService.reactivate_user(actor=self.other_admin, target_user_id=self.applicant.pk)
        self.race(lambda: self.provision(application), self.deactivate)
        application.refresh_from_db()
        self.applicant.refresh_from_db()
        self.assertEqual(application.status, Status.PROVISIONED)
        self.assertFalse(self.applicant.is_active)
        self.assertFalse(service.has_active_author_access(self.applicant, self.site))
        self.assertEqual(AccountAuditLog.objects.filter(action="author_app_provision").count(), 1)

    def test_pg10_review_and_hard_delete_in_both_orders(self):
        application = self.submit()
        person = Person.objects.create(linked_user=self.applicant, name="已绑定作者资料", show_public_comments=True)
        person.refresh_from_db()
        self.assertTrue(person.show_public_comments)
        self.race(lambda: self.approve(application), self.delete)
        self.assertFalse(AuthorApplication.objects.filter(pk=application.pk).exists())
        self.assertFalse(User.objects.filter(pk=self.applicant.pk).exists())
        self.assertTrue(AccountAuditLog.objects.filter(
            action="author_app_approve", details__application_id=application.pk,
        ).exists())
        person.refresh_from_db()
        self.assertIsNone(person.linked_user_id)
        self.assertFalse(person.show_public_comments)

        self.applicant = User.objects.create_user(username="pg-author-reader-recreated")
        application = self.submit()
        self.race(self.delete, lambda: self.approve(application), second_error=service.ApplicationNotFound)
        self.assertFalse(AuthorApplication.objects.filter(pk=application.pk).exists())
        self.assertFalse(User.objects.filter(pk=self.applicant.pk).exists())
        self.assertFalse(AccountAuditLog.objects.filter(
            action="author_app_approve", details__application_id=application.pk,
        ).exists())
