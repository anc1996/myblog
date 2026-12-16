"""作者申请 HTTP 契约、受控状态和实际 Wagtail 站点授权。"""

from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from wagtail.models import GroupPagePermission, Site

from blog.models import BlogIndexPage
from home.models import HomePage
from identity import author_application_service as service
from identity.account_lifecycle import AccountLifecycleService
from identity.models import AccountAuditLog, AuthorApplication, User
from identity.wagtail_hooks import register_author_application_menu
from people.models import Person
from tests.test_reading_bookmarks import ReadingFixtures


Status = AuthorApplication.Status
APPLICATION_DATA = {"proposed_name": "申请者署名", "statement": "这是仅本人及启用超管可见的申请说明。"}


class AuthorApplicationFixtures(ReadingFixtures):
    @staticmethod
    def grant_author_access(user, parent, *, wagtail_admin=True, codename="add_page"):
        group = Group.objects.create(name=f"application-permission-{user.pk}-{parent.pk}-{codename}")
        if wagtail_admin:
            group.permissions.add(Permission.objects.get(content_type__app_label="wagtailadmin", codename="access_admin"))
        GroupPagePermission.objects.create(
            group=group, page=parent,
            permission=Permission.objects.get(content_type__app_label="wagtailcore", codename=codename),
        )
        user.groups.add(group)
        return group

    def submit(self, *, applicant=None, site=None, **overrides):
        return service.submit_application(
            applicant=applicant or self.applicant, site=site or self.site, **(APPLICATION_DATA | overrides),
        )


@override_settings(ALLOWED_HOSTS=[ReadingFixtures.host, ReadingFixtures.other_host, "unknown.example.test", "testserver"])
class AuthorApplicationTests(AuthorApplicationFixtures, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.site, cls.column, _ = cls.add_site(cls.host, "author-application-test")
        cls.other_site, cls.other_column, _ = cls.add_site(cls.other_host, "other-author-application-test")
        cls.applicant = User.objects.create_user(username="application-reader")
        cls.admin = User.objects.create_superuser(username="application-reviewer")

    def action_url(self, action="detail"):
        return reverse(f"identity_author_application_{action}", args=[self.application.pk])

    def assert_private(self, response):
        self.assertIn("private", response.headers["Cache-Control"])
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_reader_scope_and_post_derive_applicant_and_site_from_request(self):
        other_user = User.objects.create_user(username="other-reader")
        self.submit(site=self.other_site, proposed_name="另一站点申请")
        self.submit(applicant=other_user, proposed_name="另一人的申请")
        url = reverse("identity:author_application")
        response = self.client.get(url, HTTP_HOST=self.host)
        self.assertRedirects(response, reverse("identity:login", query={"next": url}), fetch_redirect_response=False)
        self.assert_private(response)

        self.client.force_login(self.applicant)
        for host in ("unknown.example.test", f"{self.host}:8000"):
            self.assert_private(self.client.post(url, APPLICATION_DATA, HTTP_HOST=host))
            self.assertEqual(self.client.get(url, HTTP_HOST=host).status_code, 404)
        response = self.client.get(url, HTTP_HOST=self.host)
        self.assert_private(response)
        self.assertTrue(response.context["can_submit"])
        self.assertEqual(response.context["site"], self.site)
        self.assertFalse(response.context["has_active_author_access"])
        self.assertEqual(response.context["history_applications"], [])
        self.assertContains(response, 'name="proposed_name"')
        self.assertContains(response, 'name="statement"')

        response = self.client.post(url, APPLICATION_DATA | {
            "site": self.other_site.pk, "applicant": other_user.pk, "status": Status.PROVISIONED,
        }, HTTP_HOST=self.host)
        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.assert_private(response)
        application = AuthorApplication.objects.get(site=self.site, applicant=self.applicant)
        self.assertEqual(application.status, Status.PENDING)
        response = self.client.get(url, HTTP_HOST=self.host)
        self.assertFalse(response.context["can_submit"])
        self.assertEqual(response.context["active_application"], application)
        self.assertEqual(response.context["latest_application"], application)
        self.assertEqual(response.context["history_applications"], [application])
        self.assertContains(response, APPLICATION_DATA["statement"])
        self.assertNotContains(response, "另一站点申请")
        self.assertNotContains(response, "另一人的申请")

    def test_admin_menu_list_detail_and_every_action_require_active_superuser(self):
        self.application = self.submit()
        staff = User.objects.create_user(username="wagtail-staff-only", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(content_type__app_label="wagtailadmin", codename="access_admin"))
        inactive_admin = User.objects.create_superuser(username="inactive-reviewer", is_active=False)
        menu = register_author_application_menu()
        for user, allowed in ((staff, False), (inactive_admin, False), (self.admin, True)):
            request = RequestFactory().get("/")
            request.user = user
            self.assertIs(menu.is_shown(request), allowed)

        list_url = reverse("identity_author_application_list")
        for user in (self.applicant, staff, inactive_admin):
            self.client.force_login(user)
            for url, method in [(list_url, self.client.get), (self.action_url(), self.client.get)] + [
                (self.action_url(action), self.client.post) for action in ("approve", "reject", "provision")
            ]:
                response = method(url)
                self.assertIn(response.status_code, (302, 403))
                self.assert_private(response)
        self.application.refresh_from_db()
        self.assertEqual(self.application.status, Status.PENDING)
        for actor in (staff, inactive_admin):
            with self.assertRaises(PermissionDenied):
                service.provision_check(actor=actor, application=self.application)
            for action, data in (
                (service.approve_application, {}),
                (service.reject_application, {"result_message": "说明"}),
                (service.provision_application, {}),
            ):
                with self.assertRaises(PermissionDenied):
                    action(actor=actor, application_id=self.application.pk, **data)

        self.client.force_login(self.admin)
        self.submit(site=self.other_site)
        response = self.client.get(list_url)
        self.assertEqual(response.status_code, 200)
        self.assert_private(response)
        self.assertEqual(response.context["status_counts"]["all"], 2)
        response = self.client.get(list_url, {"status": "pending", "site_id": self.site.pk})
        self.assert_private(response)
        self.assertEqual(list(response.context["applications"]), [self.application])
        self.assertEqual(response.context["status_counts"], {
            "all": 1, "pending": 1, "approved": 0, "rejected": 0, "provisioned": 0,
        })
        self.assertContains(response, self.applicant.username)
        response = self.client.get(self.action_url())
        self.assert_private(response)
        self.assertContains(response, APPLICATION_DATA["statement"])
        self.assertEqual(response.context["application"], self.application)
        self.assertFalse(response.context["provision_check"]["ready"])
        self.assertTrue(response.context["people_admin_url"])
        self.assertTrue(response.context["users_admin_url"])

    def test_review_rechecks_superuser_from_locked_account(self):
        application = self.submit()
        User.objects.filter(pk=self.admin.pk).update(is_superuser=False)
        self.assertTrue(self.admin.is_superuser)
        with self.assertRaises(PermissionDenied):
            service.approve_application(actor=self.admin, application_id=application.pk)
        application.refresh_from_db()
        self.assertEqual(application.status, Status.PENDING)
        self.assertFalse(AccountAuditLog.objects.filter(action="author_app_approve").exists())

    def test_writes_http_methods_csrf_and_no_store(self):
        self.application = self.submit()
        for actor, url, payload in [
            (self.applicant, reverse("identity:author_application"), APPLICATION_DATA),
            *[
                (self.admin, self.action_url(action), {"result_message": "审核说明"})
                for action in ("approve", "reject", "provision")
            ],
        ]:
            client = Client(enforce_csrf_checks=True)
            client.force_login(actor)
            response = client.post(url, payload, HTTP_HOST=self.host)
            self.assertEqual(response.status_code, 403)
            self.assert_private(response)
            if actor == self.admin:
                response = client.get(url)
                self.assertEqual(response.status_code, 405)
                self.assert_private(response)
        self.application.refresh_from_db()
        self.assertEqual(self.application.status, Status.PENDING)
        self.assertFalse(AccountAuditLog.objects.filter(action__startswith="author_app_").exists())
        self.assertEqual(client.get(self.action_url()).status_code, 200)
        response = client.post(
            self.action_url("approve"), {}, HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value,
        )
        self.assertRedirects(response, self.action_url(), fetch_redirect_response=False)
        self.assert_private(response)
        self.application.refresh_from_db()
        self.assertEqual(self.application.status, Status.APPROVED)

    def test_approval_has_no_side_effects_and_logs_only_identifiers_and_status(self):
        self.application = self.submit()
        self.client.force_login(self.admin)
        same_name = Person.objects.create(name=APPLICATION_DATA["proposed_name"])
        before_ids = list(Person.objects.order_by("pk").values_list("pk", flat=True))
        response = self.client.post(self.action_url("approve"), {"result_message": "等候核验"})
        self.assertRedirects(response, self.action_url(), fetch_redirect_response=False)
        self.assert_private(response)
        self.application.refresh_from_db()
        same_name.refresh_from_db()
        self.applicant.refresh_from_db()
        self.assertEqual(self.application.status, Status.APPROVED)
        self.assertIsNotNone(self.application.reviewed_at)
        self.assertIsNone(self.application.provisioned_at)
        self.assertEqual(self.application.reviewed_by, self.admin)
        self.assertFalse(self.applicant.is_staff or self.applicant.is_superuser or self.applicant.groups.exists())
        self.assertFalse(self.applicant.has_perm("wagtailadmin.access_admin"))
        self.assertIsNone(same_name.linked_user_id)
        self.assertEqual(list(Person.objects.order_by("pk").values_list("pk", flat=True)), before_ids)
        log = AccountAuditLog.objects.get(action="author_app_approve")
        self.assertEqual(log.details, {
            "application_id": self.application.pk, "site_id": self.site.pk,
            "from_status": Status.PENDING, "to_status": Status.APPROVED,
        })
        self.assertEqual(log.target_user_id_snapshot, self.applicant.pk)
        with self.assertRaises(ValidationError):
            self.submit()

    def test_both_rejection_paths_require_visible_message_and_allow_immediate_resubmission(self):
        for approve_first in (False, True):
            self.application = self.submit()
            if approve_first:
                service.approve_application(actor=self.admin, application_id=self.application.pk)
            self.client.force_login(self.admin)
            self.client.post(self.action_url("reject"), {"result_message": " \n "})
            self.application.refresh_from_db()
            self.assertEqual(self.application.status, Status.APPROVED if approve_first else Status.PENDING)

            self.client.post(self.action_url("reject"), {"result_message": "请补充创作计划。"})
            self.application.refresh_from_db()
            self.assertEqual(self.application.status, Status.REJECTED)
            self.assertIsNone(self.application.provisioned_at)
            self.client.force_login(self.applicant)
            response = self.client.get(reverse("identity:author_application"), HTTP_HOST=self.host)
            self.assertTrue(response.context["can_submit"])
            self.assertIsNone(response.context["active_application"])
            self.assertEqual(response.context["latest_application"], self.application)
            self.assertContains(response, "请补充创作计划。")
        self.assertEqual(AuthorApplication.objects.filter(status=Status.REJECTED).count(), 2)
        self.assertNotIn("请补充创作计划。", repr(
            list(AccountAuditLog.objects.filter(action="author_app_reject").values_list("details", flat=True))
        ))

    def test_provision_checks_live_access_person_and_site_scope_not_group_name(self):
        self.application = self.submit()
        self.client.force_login(self.admin)
        service.approve_application(actor=self.admin, application_id=self.application.pk)
        person = Person.objects.create(name="已核验的署名")
        named_group, _ = Group.objects.get_or_create(name="Authors")
        GroupPagePermission.objects.filter(group=named_group).delete()
        named_group.permissions.clear()
        self.applicant.groups.add(named_group)
        self.grant_author_access(self.applicant, self.other_column)
        self.grant_author_access(self.applicant, self.column, codename="change_page")
        response = self.client.get(self.action_url())
        self.assertIsNone(response.context["provision_check"]["linked_person"])
        self.assertFalse(response.context["provision_check"]["ready"])
        person.linked_user = self.applicant
        person.save()
        response = self.client.get(self.action_url())
        self.assertEqual(response.context["provision_check"]["linked_person"], person)
        self.assertFalse(response.context["provision_check"]["ready"])
        self.client.post(self.action_url("provision"))
        self.application.refresh_from_db()
        self.assertEqual(self.application.status, Status.APPROVED)

        add_group = self.grant_author_access(self.applicant, self.column)
        self.assertTrue(self.client.get(self.action_url()).context["provision_check"]["ready"])
        grant = GroupPagePermission.objects.get(group=add_group)
        grant.delete()
        self.client.post(self.action_url("provision"))
        self.application.refresh_from_db()
        self.assertEqual(self.application.status, Status.APPROVED)
        grant.save()
        response = self.client.post(self.action_url("provision"), {"result_message": "人工开通已完成。"})
        self.assert_private(response)
        self.application.refresh_from_db()
        self.assertEqual(self.application.status, Status.PROVISIONED)
        self.assertEqual(self.application.provisioned_by, self.admin)
        self.assertGreaterEqual(self.application.provisioned_at, self.application.reviewed_at)
        self.assertEqual(self.application.result_message, "人工开通已完成。")
        self.client.force_login(self.applicant)
        response = self.client.get(reverse("identity:author_application"), HTTP_HOST=self.host)
        self.assertTrue(response.context["has_active_author_access"])
        self.assertFalse(response.context["can_submit"])

    def test_admin_access_and_operable_parent_are_both_required(self):
        self.application = self.submit()
        Person.objects.create(name="已核验署名", linked_user=self.applicant)
        service.approve_application(actor=self.admin, application_id=self.application.pk)
        group = self.grant_author_access(self.applicant, self.column, wagtail_admin=False)
        with self.assertRaisesMessage(ValidationError, "Wagtail 后台访问权限"):
            service.provision_application(actor=self.admin, application_id=self.application.pk)
        group.permissions.add(Permission.objects.get(content_type__app_label="wagtailadmin", codename="access_admin"))
        BlogIndexPage.objects.filter(pk=self.column.pk).update(is_recycled=True)
        with self.assertRaisesMessage(ValidationError, "没有可用的创作权限"):
            service.provision_application(actor=self.admin, application_id=self.application.pk)

    def test_nested_site_cannot_supply_creation_access_to_parent_site(self):
        nested_home = self.add_page(self.site.root_page, HomePage, "nested-application-site")
        nested_site = Site.objects.create(hostname="nested-author.example.test", root_page=nested_home)
        nested_column = self.add_page(nested_home, BlogIndexPage, "nested-column")
        self.grant_author_access(self.applicant, nested_column)
        user = User.objects.get(pk=self.applicant.pk)
        self.assertTrue(service.has_active_author_access(user, nested_site))
        self.assertFalse(service.has_active_author_access(user, self.site))

    def test_constraints_and_reviewer_deletion_follow_the_contract(self):
        self.application = self.submit()
        values = {"site": self.site, "applicant": self.applicant, **APPLICATION_DATA}
        with self.assertRaises(IntegrityError), transaction.atomic():
            AuthorApplication.objects.create(**values)
        now = timezone.now()
        for fields in (
            {"status": "unknown"},
            {"status": Status.PENDING, "reviewed_at": now},
            {"status": Status.APPROVED},
            {"status": Status.REJECTED},
            {"status": Status.PROVISIONED, "provisioned_at": now},
            {"status": Status.PROVISIONED, "reviewed_at": now},
            {"status": Status.PROVISIONED, "reviewed_at": now, "provisioned_at": self.application.created_at},
        ):
            with self.subTest(fields=fields), self.assertRaises(IntegrityError), transaction.atomic():
                AuthorApplication.objects.create(**values, **fields)

        other_admin = User.objects.create_superuser(username="delete-reviewer-admin")
        service.approve_application(actor=self.admin, application_id=self.application.pk)
        self.grant_author_access(self.applicant, self.column)
        Person.objects.create(name="已绑定作者", linked_user=self.applicant)
        service.provision_application(actor=self.admin, application_id=self.application.pk)
        AccountLifecycleService.hard_delete(actor=other_admin, target_user_id=self.admin.pk, confirmed=True)
        self.application.refresh_from_db()
        self.assertIsNone(self.application.reviewed_by)
        self.assertIsNone(self.application.provisioned_by)
        self.assertEqual(self.application.status, Status.PROVISIONED)
