from hashlib import sha256
from html import unescape
import json
import re
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from wagtail import blocks
from wagtail.actions.copy_page import CopyPageAction
from wagtail.actions.create_alias import CreatePageAliasAction
from wagtail.actions.publish_page_revision import PublishPageRevisionAction
from wagtail.models import Page, Revision

from blog.blocks import BlogBodyBlocks
from blog.models import BlogIndexPage, BlogPage
from content_blocks.blocks import interactive_html


SOURCE = '<!doctype html><html><head></head><body>演示</body></html>'
DEMO = {
    'type': 'interactive_html',
    'id': 'ec723eca-691e-401a-a927-983ccdf158da',
    'value': {'html_source': SOURCE},
}


def preview_html_form_data():
    return {
        'title': 'Preview', 'slug': 'preview', 'authored_on': '2026-12-06', 'intro-count': '0', 'body-count': '1',
        'body-0-type': 'interactive_html', 'body-0-id': DEMO['id'], 'body-0-order': '0', 'body-0-deleted': '',
        'body-0-value-html_source': SOURCE,
        **{f'{prefix}-{key}': '0' for prefix in ('authors', 'gallery_images', 'comments')
           for key in ('TOTAL_FORMS', 'INITIAL_FORMS', 'MIN_NUM_FORMS', 'MAX_NUM_FORMS')},
    }


@override_settings(DEBUG=False, MYBLOG_HTML_EMBED_IMPORT_ENABLED=True,
                   MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED=False)
class DisabledBlogInteractiveHTMLGuardTests(SimpleTestCase):
    def test_disabled_declarations_preserve_existing_html(self):
        body_block = BlogBodyBlocks()
        self.assertIn('interactive_html', body_block.child_blocks)
        for payload in ([DEMO], json.dumps([DEMO]), [('interactive_html', DEMO['value'])]):
            with self.subTest(payload=payload):
                self.assertEqual(body_block.to_python(payload)[0].value['html_source'], SOURCE)
        self.assertEqual(body_block.bulk_to_python([[DEMO]])[0][0].value['html_source'], SOURCE)

    def test_both_model_saves_reject_injected_stream_value_before_db(self):
        foreign = blocks.StreamBlock([('interactive_html', interactive_html.CustomInteractiveHTMLBlock())])
        page = BlogPage(content_type_id=1, title='演示草稿', live=False)
        page.body.append(foreign.to_python([DEMO])[0])
        with self.assertRaises(PermissionDenied):
            page.save(clean=False)
        with self.assertRaises(PermissionDenied):
            page.save_revision(clean=False)

    def test_normal_markdown_is_not_rewritten_during_conversion(self):
        body_block = BlogBodyBlocks()
        raw = [{'type': 'markdown', 'value': '普通内容'}]
        native = body_block.to_python(raw)
        page = BlogPage(content_type_id=1, title='普通草稿', live=False, body=native)
        self.assertIs(page.body, native)
        self.assertEqual(raw, [{'type': 'markdown', 'value': '普通内容'}])
        self.assertIsNone(page.body[0].id)


class InteractiveHTMLFixture:
    def setUp(self):
        self.enterContext(patch.object(interactive_html, 'APPROVED_HTML_SHA256', {sha256(SOURCE.encode()).hexdigest()}))
        self.store = self.enterContext(patch('external_content.store.MongoContentStore')).return_value
        self.store.save_field_version.side_effect = self._save_version
        self.store.get_field_version.side_effect = self._read_version
        self.store.get_field_versions_batch.side_effect = self._read_versions_batch
        self.versions = {}
        users = get_user_model().objects
        self.admin = users.create_superuser(username='trial-admin', password='unused')
        self.editor = users.create_user(username='trial-editor', is_staff=True)
        root = Page.get_first_root_node()
        self.section = root.add_child(instance=BlogIndexPage(title='试导栏目', slug='html-trial'))

    def _save_version(self, *, document_uuid, field_name, payload, **kwargs):
        from external_content.contracts import FieldVersionPointer

        version_id = str(len(self.versions) + 1)
        self.versions[version_id] = payload
        return FieldVersionPointer(document_uuid, field_name, version_id, 1, 'test-hash')

    def _read_version(self, *, version_id, **kwargs):
        return SimpleNamespace(payload=self.versions[version_id])

    def _read_versions_batch(self, pointers):
        return {
            pointer.field_name: self._read_version(version_id=pointer.version_id)
            for pointer in pointers
        }

    def _new_page(self, **kwargs):
        return BlogPage(title='演示草稿', owner=self.admin, live=False, **{'slug': 'draft', **kwargs})

    def _draft(self, *, prepared=False):
        page = self._new_page(body=[DEMO])
        with page.interactive_html_write_as(self.admin):
            self.section.add_child(instance=page)
        if prepared:
            page._prepared_external_pointers = [self._save_version(
                document_uuid=page.document_uuid, field_name='body', payload=page.body.get_prep_value(),
            )]
        try:
            return page, page.save_revision(user=self.admin)
        finally:
            page._prepared_external_pointers = None


@override_settings(DEBUG=True, MYBLOG_HTML_EMBED_IMPORT_ENABLED=True)
class EnabledBlogInteractiveHTMLGuardTests(InteractiveHTMLFixture, TestCase):
    @override_settings(
        MYBLOG_HTML_EMBED_PUBLIC_ENABLED=False,
        MYBLOG_HTML_EMBED_RUNTIME_URL="/embed-runtime/",
    )
    def test_split_preview_matches_iframe_document_without_persisting_anything(self):
        from wagtail.admin.models import FormState

        page, revision = self._draft()
        self.client.force_login(self.admin)
        before = (Page.objects.count(), Revision.objects.count(), FormState.objects.count())
        self.store.reset_mock()
        url = reverse("content_blocks_interactive_html_preview")
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(
                url,
                # The endpoint is independent of the page; even a non-PK value must be ignored.
                {"html_source": SOURCE, "page_id": {"ignored": page.pk}},
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        for query in queries:
            self.assertRegex(query["sql"], r"\ASELECT\b")
        self.assertEqual((Page.objects.count(), Revision.objects.count(), FormState.objects.count()), before)
        self.assertEqual(BlogPage.objects.get(pk=page.pk).latest_revision_id, revision.pk)
        self.assertEqual(self.store.mock_calls, [])

        request = RequestFactory().get("/")
        request.is_preview = True
        request.user = self.admin
        rendered = revision.as_object().body[0].render(context={"request": request})
        iframe_document = re.search(r'\bdata-cb-ih-srcdoc="([^"]*)"', rendered)
        self.assertIsNotNone(iframe_document)
        document = response.json()["frame_document"]
        self.assertEqual(document, unescape(iframe_document.group(1)))
        self.assertIn("script-src 'unsafe-inline' http://testserver/embed-runtime/;", document)

    def test_superuser_draft_is_dehydrated_and_preview_only(self):
        page, revision = self._draft(prepared=True)
        page.refresh_from_db()
        self.assertFalse(page.live)
        self.assertFalse(page.body)
        self.assertEqual(revision.content['body'], [])
        restored = revision.as_object()
        self.assertEqual(restored.body[0].value['html_source'], SOURCE)
        request = RequestFactory().get('/')
        request.is_preview = True
        request.user = self.admin
        html = restored.body[0].render(context={'request': request})
        self.assertIn('sandbox="allow-scripts"', html)
        self.assertIn('srcdoc=', html)
        request.user = self.editor
        self.assertNotIn('srcdoc=', restored.body[0].render(context={'request': request}))
        with self.assertRaises(PermissionDenied):
            restored.serve_preview(request, '')
        request.user = self.admin
        request.is_preview = False
        self.assertNotIn('srcdoc=', restored.body[0].render(context={'request': request}))
        self.assertNotIn('srcdoc=', restored.body[0].render())

    def _grant_trial_page_editor(self):
        from django.contrib.auth.models import Group, Permission
        from wagtail.models import GroupPagePermission

        group = Group.objects.create(name='Trial test editors')
        group.permissions.add(Permission.objects.get(codename='access_admin'))
        for codename in ('add_page', 'change_page'):
            GroupPagePermission.objects.create(
                group=group, page=self.section, permission=Permission.objects.get(
                    content_type__app_label='wagtailcore', content_type__model='page', codename=codename,
                ),
            )
        self.editor.groups.add(group)

    def test_staff_preview_post_cannot_persist_approved_source_to_form_state(self):
        from wagtail.admin.models import FormState

        self._grant_trial_page_editor()
        self.client.force_login(self.editor)
        url = reverse('wagtailadmin_pages:preview_on_add', args=['blog', 'blogpage', self.section.pk])
        data = preview_html_form_data()
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['is_valid'])
        self.assertFalse(FormState.objects.exists())
        self.client.force_login(self.admin)
        response = self.client.post(url, data)
        self.assertTrue(response.json()['is_valid'], response.content)
        self.assertTrue(FormState.objects.filter(user=self.admin).exists())

    def test_real_view_draft_renders_iframe_but_public_api_cannot_read_it(self):
        page, _ = self._draft()
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse('wagtailadmin_pages:view_draft', args=[page.pk]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertContains(response, 'sandbox="allow-scripts"')
        self.assertContains(response, 'srcdoc=')
        self.assertContains(response, 'Content-Security-Policy')
        self.assertNotContains(response, 'allow-same-origin')
        response = self.client.get(reverse('api_v1:post_detail', args=[page.slug]))
        self.assertEqual(response.status_code, 404)
        self.assertNotIn(b'srcdoc=', response.content)
        self._grant_trial_page_editor()
        self.client.force_login(self.editor)
        response = self.client.get(
            reverse('wagtailadmin_pages:view_draft', args=[page.pk]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(b'srcdoc=', response.content)

    def test_owner_is_not_the_actor_and_cannot_authorize_model_save(self):
        page = self._new_page(body=[DEMO])
        with self.assertRaises(PermissionDenied):
            self.section.add_child(instance=page)

    def test_non_superuser_cannot_replace_dehydrated_demo_with_empty_body(self):
        page, revision = self._draft()
        reloaded = BlogPage.objects.get(pk=page.pk)
        self.assertFalse(reloaded.body)
        with self.assertRaises(PermissionDenied):
            reloaded.save_revision(user=self.editor, clean=False)
        self.assertEqual(BlogPage.objects.get(pk=page.pk).latest_revision_id, revision.pk)

    def test_unapproved_body_and_scheduling_cannot_bypass_model_clean(self):
        from django.utils import timezone

        with self.assertRaises(PermissionDenied):
            page = self._new_page(body=[{**DEMO, 'value': {'html_source': SOURCE + 'changed'}}])
            with page.interactive_html_write_as(self.admin):
                page.save(clean=False)
        page, revision = self._draft()
        with self.assertRaises(PermissionDenied):
            page.save_revision(user=self.admin, approved_go_live_at=timezone.now(), clean=False)
        with self.assertRaises(PermissionDenied):
            revision.publish(user=self.admin, skip_permission_checks=True)
        with self.assertRaises(PermissionDenied):
            PublishPageRevisionAction(revision, user=self.admin).execute(skip_permission_checks=True)
        revision.refresh_from_db()
        self.assertIsNone(revision.approved_go_live_at)
        self.assertFalse(BlogPage.objects.get(pk=page.pk).live)

    def test_native_model_and_action_copy_alias_fail_before_writing_any_page(self):
        page, _ = self._draft()
        base = Page.objects.get(pk=page.pk)
        count = Page.objects.count()
        for action in (
            lambda: base.copy(keep_live=False, copy_revisions=True),
            lambda: base.create_alias(),
            lambda: CopyPageAction(base, keep_live=False).execute(skip_permission_checks=True),
            lambda: CreatePageAliasAction(base).execute(skip_permission_checks=True),
            lambda: CopyPageAction(self.section, recursive=True, keep_live=False).execute(skip_permission_checks=True),
            lambda: CreatePageAliasAction(self.section, recursive=True).execute(skip_permission_checks=True),
        ):
            with self.assertRaises(PermissionDenied):
                action()
            self.assertEqual(Page.objects.count(), count)


@override_settings(DEBUG=True, MYBLOG_HTML_EMBED_IMPORT_ENABLED=True)
class TrialRegistrationTests(SimpleTestCase):
    def test_explicit_trial_flag_registers_blog_body_block(self):
        self.assertIn('interactive_html', BlogBodyBlocks().child_blocks)

@override_settings(DEBUG=False, MYBLOG_HTML_EMBED_IMPORT_ENABLED=False,
                   MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED=True)
class ProductionGateTests(SimpleTestCase):
    def test_production_draft_gate_does_not_require_debug(self):
        self.assertTrue(interactive_html.interactive_html_trial_enabled())

    def test_production_gate_requires_explicit_flag(self):
        with self.settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED='false', MYBLOG_HTML_EMBED_IMPORT_ENABLED=True):
            self.assertFalse(interactive_html.interactive_html_trial_enabled())
        with self.settings(DEBUG=True):
            self.assertFalse(interactive_html.interactive_html_trial_enabled())
    def test_import_scope_resets_on_exception(self):
        self.assertFalse(interactive_html.in_production_interactive_html_import_scope())
        with self.assertRaises(RuntimeError), interactive_html.production_interactive_html_import_scope():
            self.assertTrue(interactive_html.in_production_interactive_html_import_scope())
            raise RuntimeError('test rollback')
        self.assertFalse(interactive_html.in_production_interactive_html_import_scope())
