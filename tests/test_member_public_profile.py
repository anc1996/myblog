from datetime import date, timedelta
from uuid import uuid4

from django.conf import settings
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from wagtail.coreutils import get_supported_content_language_variant
from wagtail.models import Locale, Page, PageViewRestriction, Site

from discovery.models import PublishedSearchAuthor, PublishedSearchDocument
from identity.models import MemberProfile, MemberPublicProfile, User
from people.models import Person


SETTINGS_URL = "/account/public-profile/"
PREVIEW_URL = "/account/public-profile/preview/"
HOST = {"HTTP_HOST": "members.example.test"}


def create_member_site():
    Locale.objects.get_or_create(language_code=get_supported_content_language_variant(settings.LANGUAGE_CODE))
    root = Page.get_first_root_node() or Page.add_root(title="Root")
    home = root.add_child(instance=Page(title="Members home", slug="members-home"))
    return Site.objects.create(hostname=HOST["HTTP_HOST"], port=80, root_page=home)


def enable_payload(client, **options):
    state = client.get(SETTINGS_URL, **HOST).context["state"]
    return {"expected_updated_at": state["expected_updated_at"], "confirm_username_public": "on", **options}


def publish_article(site, person, *, title, day):
    page = site.root_page.add_child(instance=Page(title=title, slug=title.lower().replace(" ", "-")))
    revision = page.save_revision()
    revision.publish()
    page.refresh_from_db()
    # Seed the published SQL projection; no external-body rendering or indexing.
    doc, _ = PublishedSearchDocument.objects.update_or_create(page_id=page.pk, index_generation=1, defaults={
        "document_uuid": uuid4(), "effective_revision_id": revision.pk, "site_id": site.pk,
        "type_key": "blog_page", "title": "Not the live title", "url_path": "/not-the-live-url/",
        "authored_on": day, "root_path": page.path, "depth": page.depth,
    })
    PublishedSearchAuthor.objects.create(
        document=doc, person_id=person.pk, author_name=person.name,
        author_slug=person.slug, role="primary_author",
    )
    return page


class MemberPublicProfileTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.site = create_member_site()
        cls.member = User.objects.create_user(username="Open_Member")
        cls.person = Person.objects.create(name="Public Writer", linked_user=cls.member)
        MemberProfile.objects.create(user=cls.member, nickname="Chosen nickname", bio="A public bio.")

    def setUp(self):
        self.client.force_login(self.member)
        self.public_url = "/u/Open_Member/"

    def test_default_is_closed_even_for_a_linked_author_and_superuser(self):
        admin = User.objects.create_superuser(username="staff_admin")
        self.assertEqual(Client().get("/u/staff_admin/", **HOST).status_code, 404)
        self.assertEqual(Client().get(self.public_url, **HOST).status_code, 404)
        settings_page = self.client.get(SETTINGS_URL, **HOST)
        self.assertEqual(settings_page.status_code, 200)
        state = settings_page.context["state"]
        self.assertFalse(state["is_enabled"])
        self.assertFalse(self.member.public_profiles.exists())
        self.assertFalse(admin.public_profiles.exists())

    def test_enable_requires_confirmation_and_server_owned_identifiers(self):
        payload = enable_payload(self.client, show_articles="on")
        del payload["confirm_username_public"]
        self.assertEqual(self.client.post(SETTINGS_URL, payload, **HOST).status_code, 400)
        self.assertEqual(
            self.client.post(SETTINGS_URL, {**payload, "confirm_username_public": "off"}, **HOST).status_code, 400,
        )
        self.assertFalse(self.member.public_profiles.exists())
        payload.update(confirm_username_public="on", consented_username="SomeoneElse", consented_person_id=9999)
        self.assertRedirects(self.client.post(SETTINGS_URL, payload, **HOST), SETTINGS_URL, fetch_redirect_response=False)
        row = self.member.public_profiles.get()
        self.assertEqual(row.consented_username, "Open_Member")
        self.assertEqual(row.consented_person_id, self.person.pk)
        self.assertIsNotNone(row.enabled_at)

    def test_no_javascript_preview_confirm_and_disable(self):
        payload = enable_payload(self.client, show_nickname="on", show_bio="on")
        response = self.client.post(PREVIEW_URL, payload, **HOST)
        self.assertTemplateUsed(response, "identity/public_profile_preview.html")
        self.assertTrue(response.context["can_enable"])
        self.assertEqual(response.context["public_member"].display_name, "Chosen nickname")
        self.assertFalse(self.member.public_profiles.exists())
        self.assertEqual(Client().get(self.public_url, **HOST).status_code, 404)

        response = self.client.post(SETTINGS_URL, response.context["confirm_payload"], **HOST)
        self.assertEqual(response.status_code, 302)
        public = Client().get(self.public_url, **HOST)
        self.assertEqual(public.context["public_member"].bio, "A public bio.")
        self.assertEqual(Client().get("/u/open_member/", **HOST).status_code, 404)

        close = enable_payload(self.client, action="disable", show_articles="on")
        self.assertEqual(self.client.post(SETTINGS_URL, close, **HOST).status_code, 302)
        row = self.member.public_profiles.get()
        self.assertFalse(any((row.is_enabled, row.show_nickname, row.show_avatar, row.show_bio, row.show_articles)))
        self.assertEqual(row.consented_username, "")
        self.assertIsNone(row.consented_person_id)
        self.assertIsNone(row.enabled_at)
        self.assertEqual(Client().get(self.public_url, **HOST).status_code, 404)
        stale_response = self.client.post(SETTINGS_URL, payload, **HOST)
        self.assertEqual(stale_response.status_code, 409)
        self.assertTrue(stale_response.context["conflict_error"])

    def test_close_an_unconfigured_profile_invalidates_other_open_tabs(self):
        stale = enable_payload(self.client)
        self.assertEqual(self.client.post(SETTINGS_URL, {**stale, "action": "disable"}, **HOST).status_code, 302)
        self.assertEqual(self.client.post(SETTINGS_URL, stale, **HOST).status_code, 409)
        self.assertFalse(self.member.public_profiles.get().is_enabled)

    def test_database_rejects_incomplete_or_duplicate_consent(self):
        for options in ({"is_enabled": True}, {"show_articles": True}):
            with self.subTest(options=options):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    MemberPublicProfile.objects.create(site=self.site, user=self.member, **options)
        MemberPublicProfile.objects.create(site=self.site, user=self.member)
        with self.assertRaises(IntegrityError), transaction.atomic():
            MemberPublicProfile.objects.create(site=self.site, user=self.member)

    def test_rename_and_deactivation_close_public_access(self):
        self.client.post(SETTINGS_URL, enable_payload(self.client), **HOST)
        User.objects.filter(pk=self.member.pk).update(username="Renamed_Member")
        self.assertEqual(Client().get(self.public_url, **HOST).status_code, 404)
        self.assertEqual(Client().get("/u/Renamed_Member/", **HOST).status_code, 404)
        state = self.client.get(SETTINGS_URL, **HOST).context["state"]
        self.assertTrue(state["consent_stale_username"])
        self.client.post(SETTINGS_URL, enable_payload(self.client), **HOST)
        self.assertEqual(Client().get("/u/Renamed_Member/", **HOST).status_code, 200)
        User.objects.filter(pk=self.member.pk).update(is_active=False)
        self.assertEqual(Client().get("/u/Renamed_Member/", **HOST).status_code, 404)

    def test_invalid_username_cannot_be_enabled(self):
        User.objects.filter(pk=self.member.pk).update(username="name-with-dash")
        self.assertFalse(self.client.get(SETTINGS_URL, **HOST).context["state"]["username_eligible"])
        self.assertEqual(self.client.post(SETTINGS_URL, enable_payload(self.client), **HOST).status_code, 400)
        self.assertFalse(self.member.public_profiles.exists())

    def test_other_site_and_unconfigured_host_cannot_inherit_consent(self):
        self.client.post(SETTINGS_URL, enable_payload(self.client), **HOST)
        Site.objects.create(hostname="another.example.test", port=80, root_page=self.site.root_page)
        for host in ("another.example.test", "unknown.example.test", HOST["HTTP_HOST"] + ":81"):
            with self.subTest(host=host):
                self.assertEqual(Client().get(self.public_url, HTTP_HOST=host).status_code, 404)

    def test_recent_articles_refill_past_restricted_candidates_and_stop_at_five(self):
        day = date(2020, 1, 1)
        for number in range(1, 7):
            publish_article(self.site, self.person, title=f"Eligible {number}", day=day)
        for number in range(13):
            article = publish_article(self.site, self.person, title=f"Restricted {number}", day=day + timedelta(days=1))
            PageViewRestriction.objects.create(page=article, restriction_type=PageViewRestriction.LOGIN)
        self.client.post(SETTINGS_URL, enable_payload(self.client, show_articles="on"), **HOST)
        public = Client().get(self.public_url, **HOST).context["public_member"]
        self.assertEqual([a.title for a in public.articles], [f"Eligible {n}" for n in (6, 5, 4, 3, 2)])
        self.assertEqual(public.articles[0].url, "/eligible-6/")
        self.assertEqual(public.articles[0].authored_on, day)
        self.assertEqual(public.author_url, reverse("people:author_detail", kwargs={"slug": self.person.slug}))
        with override_settings(AUTHOR_DISCOVERY_ENABLED=False):
            self.assertFalse(Client().get(self.public_url, **HOST).context["public_member"].author_url)

        Person.objects.filter(pk=self.person.pk).update(linked_user=None)
        for new_binding in (None, Person.objects.create(name="Different Writer")):
            if new_binding:
                Person.objects.filter(pk=new_binding.pk).update(linked_user=self.member)
                publish_article(self.site, new_binding, title="Unconsented article", day=day)
            public = Client().get(self.public_url, **HOST).context["public_member"]
            self.assertEqual(public.articles, ())
            self.assertFalse(public.author_url)

    def test_named_route_exists(self):
        self.assertEqual(reverse("identity:public_profile", kwargs={"username": "Open_Member"}), self.public_url)
