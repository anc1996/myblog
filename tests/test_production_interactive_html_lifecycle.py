from copy import deepcopy
from unittest import skipUnless
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from wagtail import VERSION as WAGTAIL_VERSION
from wagtail.actions.copy_page import CopyPageAction
from wagtail.actions.create_alias import CreatePageAliasAction
from wagtail.models import GroupApprovalTask, Page, Revision, Workflow, WorkflowTask
from wagtail.signals import page_published

from blog.models import BlogPage
from content_blocks.blocks import interactive_html
from content_lifecycle.models import RecycleBatch
from content_lifecycle.recycle import RecycleService
from tests import test_blog_interactive_html_guard as fixtures


@override_settings(DEBUG=False, MYBLOG_HTML_EMBED_IMPORT_ENABLED=False,
                   MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED=True)
class ProductionDraftLifecycleTests(fixtures.InteractiveHTMLFixture, TestCase):
    def test_production_requires_import_scope_in_add_and_revision(self):
        page = self._new_page(body=[fixtures.DEMO])
        with page.interactive_html_write_as(self.admin), self.assertRaises(PermissionDenied):
            self.section.add_child(instance=page)
        page = self._new_page(body=[fixtures.DEMO])
        with interactive_html.production_interactive_html_import_scope():
            with page.interactive_html_write_as(self.admin):
                self.section.add_child(instance=page)
            revision = page.save_revision(user=self.admin)
        self.assertTrue(revision.content.get('_contains_interactive_html'))
        self.assertEqual(revision.content['body'], [])
        self.assertFalse(interactive_html.in_production_interactive_html_import_scope())
        with self.assertRaises(PermissionDenied):
            page.save_revision(user=self.admin)

    def _production_draft(self):
        with interactive_html.production_interactive_html_import_scope():
            return self._draft()

    def test_flag_off_preserves_revision_but_stops_preview_and_mutation(self):
        page, revision = self._production_draft()
        url = reverse('wagtailadmin_pages:view_draft', args=[page.pk])
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(url), 'srcdoc=')
        with self.settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED=False):
            with self.assertRaises(PermissionDenied):
                revision.publish(user=self.admin)
            with self.assertRaises(PermissionDenied):
                Page.objects.get(pk=page.pk).copy(keep_live=False, update_attrs={'slug': 'blocked-copy'})
            with self.assertRaises(PermissionDenied):
                BlogPage.objects.get(pk=page.pk).save_revision(user=self.admin, clean=False)
            self.assertEqual(self.client.get(url, HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code, 403)
            self.assertEqual(revision.as_object().body[0].value['html_source'], fixtures.SOURCE)
        self.assertContains(self.client.get(url), 'srcdoc=')
        self.assertEqual(BlogPage.objects.get(pk=page.pk).latest_revision_id, revision.pk)

    def test_plain_blog_can_edit_schedule_publish_copy_and_alias(self):
        page = self._new_page(body=[('markdown', '普通文章')])
        self.section.add_child(instance=page)
        page.save_revision(user=self.admin)
        page.title = '普通文章（编辑后）'
        page.go_live_at = timezone.now() + timezone.timedelta(days=1)
        scheduled = page.save_revision(user=self.admin)
        scheduled.publish(user=self.admin)
        scheduled.refresh_from_db()
        self.assertIsNotNone(scheduled.approved_go_live_at)
        page.refresh_from_db()
        page.body = [('markdown', '普通文章（编辑后）')]
        page.go_live_at = None
        page.save_revision(user=self.admin).publish(user=self.admin)
        page.refresh_from_db()
        self.assertTrue(page.live)
        self.assertEqual(page.title, '普通文章（编辑后）')
        self.assertIsNotNone(page.copy(to=self.section, update_attrs={'slug': 'normal-copy'}, keep_live=False).pk)
        alias = page.create_alias(parent=self.section, update_slug='normal-alias')
        self.assertEqual(alias.alias_of_id, page.pk)

    def _record_publications(self, page):
        published_revisions = []

        def record(sender, instance, revision, **kwargs):
            if instance.pk == page.pk:
                published_revisions.append(revision.pk)

        page_published.connect(record, sender=BlogPage, weak=False)
        self.addCleanup(page_published.disconnect, record, sender=BlogPage)
        return published_revisions

    @skipUnless(WAGTAIL_VERSION[:3] >= (8, 1, 1), '首次排期不发发布信号是 Wagtail 8.1.1 修复')
    def test_first_schedule_does_not_publish_or_sync_alias_until_due(self):
        page = self._new_page(body=[('markdown', '草稿正文')])
        self.section.add_child(instance=page)
        page.save_revision(user=self.admin)
        alias = page.create_alias(parent=self.section, update_slug='scheduled-alias', user=self.admin)
        old_title = alias.title
        published = self._record_publications(page)
        due = timezone.now() + timezone.timedelta(days=1)
        page.title = '首次排期'
        page.go_live_at = due
        scheduled = page.save_revision(user=self.admin)

        scheduled.publish(user=self.admin)
        call_command('publish_scheduled')
        page.refresh_from_db()
        alias.refresh_from_db()
        scheduled.refresh_from_db()
        self.assertEqual(scheduled.approved_go_live_at, due)
        self.assertFalse(page.live)
        self.assertIsNone(page.live_revision_id)
        self.assertFalse(alias.live)
        self.assertEqual(alias.title, old_title)
        self.assertIsNone(alias.go_live_at)
        self.assertEqual(published, [])

        with patch.object(timezone, 'now', return_value=due + timezone.timedelta(seconds=1)):
            call_command('publish_scheduled')
        page.refresh_from_db()
        alias.refresh_from_db()
        scheduled.refresh_from_db()
        self.assertIsNone(scheduled.approved_go_live_at)
        self.assertTrue(page.live)
        self.assertEqual(page.live_revision_id, scheduled.pk)
        self.assertTrue(alias.live)
        self.assertEqual(alias.title, '首次排期')
        self.assertEqual(published, [scheduled.pk])

    def test_rescheduling_and_unscheduling_keep_the_live_revision_and_alias(self):
        page = self._new_page(body=[('markdown', '已发布正文')])
        self.section.add_child(instance=page)
        live = page.save_revision(user=self.admin)
        live.publish(user=self.admin)
        page.refresh_from_db()
        alias = page.create_alias(parent=self.section, update_slug='live-alias', user=self.admin)
        old_title = alias.title
        published = self._record_publications(page)
        due = timezone.now() + timezone.timedelta(days=1)
        page.title = '排期新版'
        page.go_live_at = due
        scheduled = page.save_revision(user=self.admin)
        scheduled.publish(user=self.admin)
        scheduled.refresh_from_db()
        self.assertEqual(scheduled.approved_go_live_at, due)
        page.refresh_from_db()
        alias.refresh_from_db()
        self.assertEqual(page.live_revision_id, live.pk)
        self.assertEqual(alias.title, old_title)
        self.assertEqual(published, [])

        url = reverse('wagtailadmin_pages:revisions_unschedule', args=[page.pk, scheduled.pk])
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(url).status_code, 302)
        with patch.object(timezone, 'now', return_value=due + timezone.timedelta(seconds=1)):
            call_command('publish_scheduled')
        page.refresh_from_db()
        alias.refresh_from_db()
        scheduled.refresh_from_db()
        self.assertIsNone(scheduled.approved_go_live_at)
        self.assertTrue(page.live)
        self.assertEqual(page.live_revision_id, live.pk)
        self.assertTrue(alias.live)
        self.assertEqual(alias.title, old_title)
        self.assertEqual(published, [])

    def test_ordinary_article_still_saves_through_the_production_editor(self):
        page = self._new_page(body=[('markdown', '原正文')])
        self.section.add_child(instance=page)
        page.save_revision(user=self.admin)
        self.client.force_login(self.admin)
        url = reverse('wagtailadmin_pages:edit', args=[page.pk])
        self.assertNotContains(self.client.get(url), '经审核的 HTML 源码')
        data = fixtures.preview_html_form_data()
        data.pop('body-0-value-html_source')
        data.update({'slug': page.slug, 'body-0-type': 'markdown', 'body-0-value': '普通编辑后的正文', 'action-save': '1'})
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        latest = BlogPage.objects.get(pk=page.pk).latest_revision
        self.assertEqual(latest.as_object().body[0].value, '普通编辑后的正文')
        self.assertFalse(latest.content['_contains_interactive_html'])

    def test_unmarked_legacy_history_cannot_publish_or_propagate(self):
        page, revision = self._production_draft()
        # Simulate a pre-marker imported revision behind a different latest draft.
        content = dict(revision.content)
        content.pop('_contains_interactive_html')
        Revision.objects.filter(pk=revision.pk).update(content=content)
        normal = page
        with self.settings(DEBUG=True, MYBLOG_HTML_EMBED_IMPORT_ENABLED=True):
            normal.body = [('markdown', '普通内容')]
            current = normal.save_revision(user=self.admin)
        revision.refresh_from_db()
        with self.assertRaises(PermissionDenied):
            revision.publish(user=self.admin, skip_permission_checks=True)
        count = Page.objects.count()
        with self.assertRaises(PermissionDenied):
            CopyPageAction(normal, copy_revisions=True, keep_live=False, update_attrs={'slug': 'blocked-copy'}).execute(skip_permission_checks=True)
        with self.assertRaises(PermissionDenied):
            CopyPageAction(self.section, recursive=True, keep_live=False, update_attrs={'slug': 'blocked-root'}).execute(skip_permission_checks=True)
        self.assertEqual(Page.objects.count(), count)
        normal.refresh_from_db()
        self.assertEqual(normal.latest_revision_id, current.pk)

    def test_protected_draft_cannot_enter_workflow_or_recycle(self):
        page, revision = self._production_draft()
        count = Page.objects.count()
        with self.assertRaises(PermissionDenied):
            CreatePageAliasAction(self.section, recursive=True, update_slug='blocked-alias').execute(
                skip_permission_checks=True,
            )
        self.assertEqual(Page.objects.count(), count)
        workflow = Workflow.objects.create(name='Draft protection')
        task = GroupApprovalTask.objects.create(name='Test approval')
        WorkflowTask.objects.create(workflow=workflow, task=task, sort_order=0)
        with self.assertRaises(PermissionDenied):
            workflow.start(Page.objects.get(pk=page.pk), self.admin)
        with self.assertRaises(PermissionDenied):
            RecycleService.recycle_page_or_subtree(self.section, actor=self.admin)
        self.assertFalse(RecycleBatch.objects.exists())
        self.assertEqual(BlogPage.objects.get(pk=page.pk).latest_revision_id, revision.pk)

    def test_production_form_cannot_stage_html_even_as_superuser(self):
        from wagtail.admin.models import FormState

        self.client.force_login(self.admin)
        url = reverse('wagtailadmin_pages:preview_on_add', args=['blog', 'blogpage', self.section.pk])
        response = self.client.post(url, fixtures.preview_html_form_data())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['is_valid'])
        self.assertFalse(FormState.objects.exists())

    def test_protected_revision_is_previewable_but_not_editable_or_revertible(self):
        page, revision = self._production_draft()
        self.client.force_login(self.admin)
        for route, args in (
            ('edit', [page.pk]),
            ('revisions_revert', [page.pk, revision.pk]),
        ):
            with self.subTest(route=route):
                url = reverse(f'wagtailadmin_pages:{route}', args=args)
                self.assertEqual(self.client.get(url, HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code, 403)
                self.assertEqual(self.client.post(url, fixtures.preview_html_form_data(), HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code, 403)
        self.assertContains(self.client.get(reverse('wagtailadmin_pages:revisions_view',
                                                   args=[page.pk, revision.pk])), 'srcdoc=')
    @override_settings(MYBLOG_HTML_EMBED_PRODUCTION_DRAFT_ENABLED=False)
    def test_plain_prepared_etl_body_accepts_legacy_blocks_without_ids(self):
        legacy_body = [{'type': 'markdown', 'value': '旧站正文'}]
        page = self._new_page(body=legacy_body)
        self.section.add_child(instance=page)
        pointer = self._save_version(
            document_uuid=page.document_uuid, field_name='body', payload=deepcopy(legacy_body),
        )
        page._prepared_external_pointers = [pointer]
        revision = page.save_revision(user=self.admin)
        self.assertFalse(revision.content['_contains_interactive_html'])
        self.assertEqual(revision.content['_external_field_pointers'][0]['version_id'], pointer.version_id)
        self.assertEqual(revision.as_object().body[0].value, '旧站正文')

    def test_empty_prepared_pointer_list_does_not_drop_plain_body(self):
        page = self._new_page(body=[('markdown', '普通正文')])
        self.section.add_child(instance=page)
        page._prepared_external_pointers = []

        revision = page.save_revision(user=self.admin)

        self.assertFalse(revision.content['_contains_interactive_html'])
        self.assertEqual([block.value for block in revision.as_object().body], ['普通正文'])

    def test_protected_draft_rejects_missing_or_mismatched_prepared_body(self):
        page, current = self._production_draft()
        different_body = self._save_version(
            document_uuid=page.document_uuid, field_name='body',
            payload=[{'type': 'markdown', 'value': '不是已经审核的草稿'}],
        )
        with interactive_html.production_interactive_html_import_scope():
            for prepared in ([], [different_body]):
                with self.subTest(prepared=prepared):
                    page._prepared_external_pointers = prepared
                    with self.assertRaises(PermissionDenied):
                        page.save_revision(user=self.admin)

        page.refresh_from_db()
        self.assertEqual(page.latest_revision_id, current.pk)
        self.assertEqual(page.revisions.count(), 1)

    def test_prepared_pointer_cannot_store_html_as_an_unprotected_revision(self):
        page = self._new_page(body=[('markdown', '普通内容')])
        self.section.add_child(instance=page)
        current = page.save_revision(user=self.admin)
        page._prepared_external_pointers = [self._save_version(
            document_uuid=page.document_uuid, field_name='body', payload=[fixtures.DEMO],
        )]
        with self.assertRaises(PermissionDenied):
            page.save_revision(user=self.admin, clean=False)
        page.refresh_from_db()
        self.assertEqual(page.latest_revision_id, current.pk)
        self.assertEqual(page.revisions.count(), 1)

    def test_scope_does_not_accept_a_demoted_superuser(self):
        type(self.admin).objects.filter(pk=self.admin.pk).update(is_superuser=False)
        page = self._new_page(body=[fixtures.DEMO])
        with interactive_html.production_interactive_html_import_scope(), page.interactive_html_write_as(self.admin):
            with self.assertRaises(PermissionDenied):
                self.section.add_child(instance=page)
        self.assertFalse(self.section.get_children().exists())

    @override_settings(MYBLOG_HTML_EMBED_PUBLIC_ENABLED=True)
    def test_public_enabled_allows_superuser_publish_and_public_render_but_blocks_non_superuser(self):
        page, revision = self._draft()
        # Non-superuser still cannot publish an interactive HTML revision.
        with self.assertRaises(PermissionDenied):
            revision.publish(user=self.editor)
        page.refresh_from_db()
        self.assertFalse(page.live)

        # Active superuser can publish approved interactive HTML when public flag is enabled.
        revision.publish(user=self.admin)
        page.refresh_from_db()
        self.assertTrue(page.live)
        self.assertEqual(page.live_revision_id, revision.pk)

        # Anonymous public visitor receives the sandboxed iframe with CSP meta.
        from django.contrib.auth.models import AnonymousUser
        from django.test import RequestFactory

        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        resp = page.serve(request)
        self.assertEqual(resp.status_code, 200)
        resp.render()
        html = resp.content.decode("utf-8")
        self.assertIn("srcdoc=", html)
        self.assertIn('sandbox="allow-scripts"', html)
        self.assertIn("interactive-html.css", html)
        self.assertIn("interactive-html.js", html)

        # Admin edit form keeps interactive_html in body widget for superuser (no block truncation),
        # while still excluding it for non-superusers.
        form_cls = type(page).get_edit_handler().get_form_class()
        admin_form = form_cls(instance=page, for_user=self.admin)
        self.assertTrue(admin_form.allow_trial_body)
        self.assertIn("interactive_html", admin_form.fields["body"].widget.block_def.child_blocks)
        editor_form = form_cls(instance=page, for_user=self.editor)
        self.assertFalse(editor_form.allow_trial_body)
        self.assertNotIn("interactive_html", editor_form.fields["body"].widget.block_def.child_blocks)

    @override_settings(MYBLOG_HTML_EMBED_PUBLIC_ENABLED=True)
    def test_public_enabled_still_rejects_unapproved_html_source(self):
        bad_block = {
            "type": "interactive_html",
            "value": {
                "title": "Unapproved",
                "caption": "",
                "html_source": "<!doctype html><html><head></head><body><script>alert(1)</script></body></html>",
                "show_source": False,
            },
        }
        page = self._new_page(body=[bad_block])
        with page.interactive_html_write_as(self.admin):
            with self.assertRaises(PermissionDenied):
                self.section.add_child(instance=page)

class BlogBodyMigrationTests(SimpleTestCase):
    def test_wagtail_registration_is_state_only_in_both_directions(self):
        from django.db.migrations.loader import MigrationLoader
        from django.db.migrations.operations.special import SeparateDatabaseAndState

        node = ('blog', '0008_register_interactive_html_block')
        loader = MigrationLoader(None)
        migration = loader.get_migration(*node)
        operation, = migration.operations
        self.assertIsInstance(operation, SeparateDatabaseAndState)
        self.assertEqual(operation.database_operations, [])
        before = loader.project_state(node, at_end=False)
        after = migration.mutate_state(before)
        self.assertNotIn('interactive_html', before.apps.get_model('blog', 'BlogPage')._meta.get_field('body').stream_block.child_blocks)
        self.assertIn('interactive_html', after.apps.get_model('blog', 'BlogPage')._meta.get_field('body').stream_block.child_blocks)
        with connection.schema_editor(collect_sql=True, atomic=False) as editor:
            operation.database_forwards('blog', editor, before, after)
            operation.database_backwards('blog', editor, after, before)
        self.assertEqual(editor.collected_sql, [])
