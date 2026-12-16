from concurrent.futures import ThreadPoolExecutor
from datetime import date
from queue import Queue
from time import monotonic, sleep

from django.db import connection, connections, transaction
from django.test import Client, TransactionTestCase

from identity.models import MemberProfile, MemberPublicProfile, User
from people.models import Person
from tests.test_member_public_profile import (
    HOST, PREVIEW_URL, SETTINGS_URL, create_member_site, enable_payload, publish_article,
)


class MemberPublicProfileConcurrencyTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.assertEqual(connection.vendor, "postgresql", "PG-11/12/13 必须实测 PostgreSQL 行锁")
        self.site = create_member_site()
        self.member = User.objects.create_user(username="Concurrent_Member")
        self.client.force_login(self.member)
        self.public_url = "/u/Concurrent_Member/"

    def _worker_post(self, client, payload, ready):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '12s'")
                cursor.execute("SELECT pg_backend_pid()")
                ready.put(cursor.fetchone()[0])
            response = client.post(SETTINGS_URL, payload, **HOST)
            return response.status_code
        finally:
            connections.close_all()

    def _assert_post_is_waiting(self, ready):
        worker_pid = ready.get(timeout=10)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            owner_pid = cursor.fetchone()[0]
            self.assertNotEqual(worker_pid, owner_pid)
            deadline = monotonic() + 8
            while monotonic() < deadline:
                cursor.execute("SELECT pg_blocking_pids(%s)", [worker_pid])
                if cursor.fetchone()[0]:
                    return worker_pid
                sleep(0.02)
        self.fail(f"PostgreSQL 后端 {worker_pid} 未观察到行锁等待")

    def test_pg11_concurrent_first_enable_creates_only_one_row(self):
        payload = enable_payload(self.client)
        second_client = Client()
        second_client.force_login(self.member)
        ready = Queue()
        with ThreadPoolExecutor(max_workers=2) as pool:
            with transaction.atomic():
                User.objects.select_for_update().get(pk=self.member.pk)
                first = pool.submit(self._worker_post, self.client, payload, ready)
                second = pool.submit(self._worker_post, second_client, payload, ready)
                self.assertNotEqual(self._assert_post_is_waiting(ready), self._assert_post_is_waiting(ready))
            self.assertCountEqual((first.result(timeout=15), second.result(timeout=15)), (302, 409))
        self.assertEqual(MemberPublicProfile.objects.filter(site=self.site, user=self.member).count(), 1)
        self.assertTrue(self.member.public_profiles.get().is_enabled)

    def test_pg12_stale_enable_waits_for_close_and_cannot_reopen(self):
        initial = enable_payload(self.client, show_bio="on")
        self.assertEqual(self.client.post(SETTINGS_URL, initial, **HOST).status_code, 302)
        stale = enable_payload(self.client, show_nickname="on")
        other_tab = Client()
        other_tab.force_login(self.member)
        ready = Queue()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                closed = self.client.post(SETTINGS_URL, {**stale, "action": "disable"}, **HOST)
                self.assertEqual(closed.status_code, 302)
                posted = pool.submit(self._worker_post, other_tab, stale, ready)
                self._assert_post_is_waiting(ready)
            self.assertEqual(posted.result(timeout=15), 409)
        row = self.member.public_profiles.get()
        self.assertFalse(row.is_enabled)
        self.assertFalse(row.show_nickname)
        self.assertEqual(row.consented_username, "")
        self.assertEqual(Client().get(self.public_url, **HOST).status_code, 404)

    def test_pg13_rebind_while_confirming_preview_never_authorizes_another_person(self):
        original = Person.objects.create(name="Old Writer", linked_user=self.member)
        replacement = Person.objects.create(name="New Writer")
        publish_article(self.site, original, title="Original article", day=date(2020, 1, 1))
        publish_article(self.site, replacement, title="Replacement article", day=date(2020, 1, 1))
        self.assertEqual(self.client.post(SETTINGS_URL, enable_payload(self.client, show_articles="on"), **HOST).status_code, 302)
        preview = self.client.post(PREVIEW_URL, enable_payload(self.client, show_articles="on"), **HOST)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual([a.title for a in preview.context["public_member"].articles], ["Original article"])
        ready = Queue()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Person.objects.filter(pk=original.pk).update(linked_user=None)
                Person.objects.filter(pk=replacement.pk).update(linked_user_id=self.member.pk)
                posted = pool.submit(self._worker_post, self.client, preview.context["confirm_payload"], ready)
                self._assert_post_is_waiting(ready)
            self.assertEqual(posted.result(timeout=15), 409)
        self.assertEqual(self.member.public_profiles.get().consented_person_id, original.pk)
        public = Client().get(self.public_url, **HOST)
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.context["public_member"].articles, ())
        self.assertEqual(public.context["public_member"].author_url, "")

    def test_session_epoch_rechecked_after_user_lock(self):
        payload = enable_payload(self.client)
        ready = Queue()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                User.objects.select_for_update().get(pk=self.member.pk)
                MemberProfile.objects.filter(user=self.member).update(session_epoch=2)
                posted = pool.submit(self._worker_post, self.client, payload, ready)
                self._assert_post_is_waiting(ready)
            self.assertEqual(posted.result(timeout=15), 403)
        self.assertFalse(self.member.public_profiles.exists())
