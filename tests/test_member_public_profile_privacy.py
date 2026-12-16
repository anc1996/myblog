import re
from dataclasses import fields
from uuid import uuid4

from django.conf import settings
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext

from comments.models import Comment, CommentVersion
from identity.models import AuthorApplication, MemberProfile, User
from identity.public_profile_service import PublicMemberDTO
from people.models import Person
from tests.test_member_public_profile import HOST, PREVIEW_URL, SETTINGS_URL, create_member_site, enable_payload


class MemberPublicProfilePrivacyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.site = create_member_site()
        cls.member = User.objects.create_superuser(username="Privacy_Owner", email="owner-secret@example.test")
        cls.person = Person.objects.create(
            name="Public Person", linked_user=cls.member, email="person-secret@example.test",
            bio="<p>Not the member bio</p>",
        )
        cls.profile = MemberProfile.objects.create(
            user=cls.member, nickname="VisibleAlias", bio="<script>Plain Bio</script>",
            recovery_hint="RecoveryHintSecretMarker", session_epoch=51927392475619,
            avatar_key="private/avatar-object-key.png", avatar_storage_namespace="test", avatar_token=uuid4(),
            avatar_version=1,
        )
        comment = Comment.objects.create(
            page=cls.site.root_page, page_document_uuid=uuid4(), page_title_snapshot="Members home", author=cls.member,
        )
        version = CommentVersion.objects.create(
            comment=comment, raw_content="PrivateCommentContentMarker", safe_html="<p>PrivateCommentContentMarker</p>",
        )
        comment.latest_version = version
        comment.pending_version = version
        comment.save(update_fields=["latest_version", "pending_version"])
        AuthorApplication.objects.create(
            site=cls.site, applicant=cls.member, proposed_name="PrivateApplicationName", statement="PrivateApplicationText",
        )

    def setUp(self):
        self.client.force_login(self.member)
        self.public_url = "/u/Privacy_Owner/"

    def _assert_safe_response(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
        context = response.context[0].flatten() if isinstance(response.context, list) else response.context.flatten()
        for value in context.values():
            self.assertNotIsInstance(value, (User, MemberProfile, Person))
        self.assertNotIsInstance(getattr(context["request"], "user", None), User)
        self.assertFalse(hasattr(context["request"], "session"))
        dto = context["public_member"]
        self.assertIsInstance(dto, PublicMemberDTO)
        self.assertEqual({f.name for f in fields(dto)}, {"display_name", "avatar_url", "bio", "profile_url", "author_url", "articles"})
        self.assertContains(response, "VisibleAlias")
        self.assertContains(response, self.profile.avatar_url)
        self.assertContains(response, "&lt;script&gt;Plain Bio&lt;/script&gt;")
        for forbidden in (
            self.member.email, self.person.email, self.profile.recovery_hint, self.profile.avatar_key,
            str(self.profile.session_epoch), "Not the member bio", "PrivateCommentContentMarker",
            "PrivateApplicationName", "PrivateApplicationText", "<script>Plain Bio</script>",
        ):
            self.assertNotContains(response, forbidden)

    def test_preview_and_public_templates_only_get_whitelisted_target_data(self):
        payload = enable_payload(self.client, show_nickname="on", show_bio="on", show_avatar="on")
        with CaptureQueriesContext(connection) as queries:
            preview = self.client.post(PREVIEW_URL, payload, **HOST)
        writes = [entry["sql"] for entry in queries if re.match(r"\s*(INSERT|UPDATE|DELETE)\b", entry["sql"], re.I)]
        self.assertEqual(writes, [])
        self.assertFalse(self.member.public_profiles.exists())
        self._assert_safe_response(preview)
        self.assertEqual(self.client.post(SETTINGS_URL, preview.context["confirm_payload"], **HOST).status_code, 302)
        self._assert_safe_response(Client().get(self.public_url, **HOST))
        # 即使本人浏览公开页，基础模板也不得从真实 request.user 泄漏私有字段。
        self._assert_safe_response(self.client.get(self.public_url, **HOST))
        self.assertEqual(
            set(self.client.get(self.public_url, **HOST).context_data),
            {"public_member"},
        )

    def test_unselected_profile_fields_are_not_rendered_even_for_owner(self):
        self.client.post(SETTINGS_URL, enable_payload(self.client), **HOST)
        public = self.client.get(self.public_url, **HOST)
        self.assertContains(public, "Privacy_Owner")
        self.assertNotContains(public, "VisibleAlias")
        self.assertNotContains(public, str(self.profile.avatar_token))
        self.assertNotContains(public, "Plain Bio")

    def test_email_in_bio_blocks_opt_in_and_is_hidden_after_later_profile_edit(self):
        clean = enable_payload(self.client, show_bio="on")
        MemberProfile.objects.filter(user=self.member).update(bio="请写信给 hidden-mail@example.test。")
        for endpoint in (PREVIEW_URL, SETTINGS_URL):
            response = self.client.post(endpoint, clean, **HOST)
            self.assertContains(response, "简介中包含邮箱地址", status_code=400)
        self.assertFalse(self.member.public_profiles.exists())

        MemberProfile.objects.filter(user=self.member).update(bio="Clean public bio.")
        self.assertEqual(self.client.post(SETTINGS_URL, clean, **HOST).status_code, 302)
        self.assertContains(self.client.get(self.public_url, **HOST), "Clean public bio.")
        MemberProfile.objects.filter(user=self.member).update(bio="Contact later-secret@example.test")
        response = self.client.get(self.public_url, **HOST)
        self.assertEqual(response.context["public_member"].bio, "")
        self.assertNotContains(response, "later-secret@example.test")

    def test_preview_is_private_post_with_csrf_and_real_form_submission(self):
        owner = Client(enforce_csrf_checks=True)
        owner.force_login(self.member)
        payload = enable_payload(owner, show_bio="on")
        self.assertEqual(owner.get(PREVIEW_URL, **HOST).status_code, 405)
        self.assertEqual(Client().post(PREVIEW_URL, payload, **HOST).status_code, 302)
        forbidden = owner.post(PREVIEW_URL, payload, **HOST)
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(forbidden.headers["Cache-Control"], "private, no-store")

        payload["csrfmiddlewaretoken"] = owner.cookies[settings.CSRF_COOKIE_NAME].value
        preview = owner.post(PREVIEW_URL, payload, **HOST)
        self.assertEqual(preview.status_code, 200)
        html = preview.content.decode()
        hidden = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', html))
        self.assertEqual(hidden["expected_updated_at"], payload["expected_updated_at"])
        self.assertIn("csrfmiddlewaretoken", hidden)
        self.assertEqual(owner.post(SETTINGS_URL, hidden, **HOST).status_code, 302)

    def test_unavailable_public_profiles_have_identical_404_and_privacy_headers(self):
        closed = Client().get(self.public_url, **HOST)
        missing = Client().get("/u/Missing_Name/", **HOST)
        self.assertEqual(closed.content, missing.content)
        for response in (closed, missing):
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
