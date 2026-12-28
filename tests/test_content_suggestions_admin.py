from __future__ import annotations

import json
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Permission
from django.db import DatabaseError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from taggit.models import Tag
from wagtail.models import Page, Site

from blog.models import BlogIndexPage, BlogPage
from content_ai.wagtail_hooks import insert_content_ai_editor_js
from content_lifecycle.recycle import RecycleService
from discovery.models import PublishedSearchChunk, PublishedSearchDocument, PublishedSearchTag
from guides.models import GuidePage, GuideTopic
from home.models import HomePage
from identity.models import User
from portfolio.models import PortfolioIndexPage, ProjectPage
from wagtail.models import Revision


class ContentSuggestionsAdminTests(TestCase):
    def setUp(self):
        root = Page.get_first_root_node() or Page.add_root(title="Root")
        self.home = HomePage(title=f"Suggestions Home {uuid4().hex[:8]}", slug=f"s-home-{uuid4().hex[:8]}")
        root.add_child(instance=self.home)
        self.home.save_revision().publish()
        self.site = Site.objects.create(
            hostname="testserver",
            port=80,
            root_page=self.home,
            is_default_site=True,
        )
        self.blog_index = BlogIndexPage(title="Suggestions Blog", slug=f"s-blog-{uuid4().hex[:8]}")
        self.home.add_child(instance=self.blog_index)
        self.blog_index.save_revision().publish()
        self.guide_topic = GuideTopic.objects.create(
            name=f"Suggestions Topic {uuid4().hex[:6]}",
            slug=f"s-topic-{uuid4().hex[:8]}",
        )
        self.superuser = User.objects.create_superuser(
            username=f"suggest-su-{uuid4().hex[:8]}",
            email=f"suggest-su-{uuid4().hex[:8]}@example.com",
            password="Password123!",
        )
        self.client = Client(HTTP_HOST="testserver")
        self.url = reverse("content_suggestions_editor_preview")

    def _post(self, payload, *, client=None, host="testserver"):
        target = client or self.client
        if host != "testserver":
            target = Client(HTTP_HOST=host)
            target.force_login(self.superuser)
        return target.post(
            self.url,
            data=json.dumps(payload),
            content_type="application/json",
        )

    def _published_blog(self, title: str, *, tags=(), summary="", body_chunks=()):
        page = BlogPage(
            title=title,
            slug=f"s-page-{uuid4().hex[:10]}",
            authored_on=timezone.localdate(),
            intro=[("markdown", summary)] if summary else [],
        )
        self.blog_index.add_child(instance=page)
        for tag in tags:
            page.tags.add(tag)
        page.save_revision().publish()
        page.refresh_from_db()
        self._index(page, summary=summary, tags=tags, body_chunks=body_chunks)
        return page

    def _index(self, page, *, summary="", tags=(), body_chunks=()):
        document, _ = PublishedSearchDocument.objects.update_or_create(
            page_id=page.id,
            index_generation=1,
            defaults={
                "document_uuid": uuid4(),
                "effective_revision_id": page.live_revision_id,
                "publication_generation": 1,
                "type_key": "blog_page",
                "title": page.title,
                "url_path": page.url_path,
                "authored_on": getattr(page, "authored_on", timezone.localdate()),
                "summary": summary,
                "is_live": True,
                "is_recycled": False,
                "site_id": self.site.pk,
                "root_path": page.path,
                "depth": page.depth,
                "extra_data": {},
            },
        )
        PublishedSearchTag.objects.filter(document=document).delete()
        PublishedSearchChunk.objects.filter(document=document).delete()
        for tag in tags:
            PublishedSearchTag.objects.create(
                document=document,
                tag_id=tag.id,
                tag_name=tag.name,
                tag_slug=tag.slug,
            )
        for index, text in enumerate(body_chunks):
            PublishedSearchChunk.objects.create(
                document=document,
                field_name="body",
                chunk_index=index,
                normalized_text=text.lower(),
            )

    def _valid_payload(self, page, *, snapshot=None, **extra):
        payload = {
            "page_id": page.pk,
            "type_key": "blog_page",
            "snapshot": snapshot or {
                "title": "PostgreSQL Wagtail",
                "summary": "PostgreSQL 与 Wagtail 的编辑器实时快照。",
                "text_segments": [
                    {
                        "field_name": "body",
                        "block_type": "paragraph",
                        "text": "PostgreSQL Wagtail Django",
                        "char_offset": 0,
                    }
                ],
                "selected_tags": [],
            },
            "session_nonce": "nonce-1",
        }
        payload.update(extra)
        return payload

    def test_auth_method_csrf_and_input_validation(self):
        page = self._published_blog("Auth source")

        self.assertIn(self._post(self._valid_payload(page), client=Client(HTTP_HOST="testserver")).status_code, {302, 403})
        no_ai = User.objects.create_user(username=f"no-ai-{uuid4().hex[:8]}", password="Password123!")
        no_ai.user_permissions.add(Permission.objects.get(content_type__app_label="wagtailadmin", codename="access_admin"))
        no_ai_client = Client(HTTP_HOST="testserver")
        no_ai_client.force_login(no_ai)
        self.assertEqual(self._post(self._valid_payload(page), client=no_ai_client).status_code, 403)
        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        csrf_client = Client(HTTP_HOST="testserver", enforce_csrf_checks=True)
        csrf_client.force_login(self.superuser)
        self.assertEqual(self._post(self._valid_payload(page), client=csrf_client).status_code, 403)

        self.assertEqual(self._post({"page_id": page.pk, "type_key": "blog_page", "snapshot": []}).status_code, 400)
        self.assertEqual(
            self.client.post(self.url, data="{not-json", content_type="application/json").status_code,
            400,
        )
        self.assertEqual(
            self._post({"page_id": page.pk, "type_key": "blog_page", "site_id": True, "snapshot": {}}).status_code,
            400,
        )
        self.assertEqual(
            self._post({"page_id": page.pk, "type_key": "blog_page", "site_id": "not-an-int", "snapshot": {}}).status_code,
            400,
        )
        self.assertEqual(
            self._post({"page_id": page.pk, "type_key": "blog_page", "snapshot": {}, "include": ["unknown"]}).status_code,
            400,
        )
        oversized = json.dumps({"page_id": page.pk, "type_key": "blog_page", "snapshot": {}, "padding": "x" * (512 * 1024)} )
        self.assertEqual(
            self.client.post(self.url, data=oversized, content_type="application/json").status_code,
            413,
        )

    def test_strict_host_and_site_id_checks(self):
        self.client.force_login(self.superuser)
        other_home = HomePage(title="Other Host Home", slug=f"other-{uuid4().hex[:8]}")
        Page.get_first_root_node().add_child(instance=other_home)
        other_home.save_revision().publish()
        other_site = Site.objects.create(hostname="other.test", port=80, root_page=other_home)
        page = self._published_blog("Host source")

        self.assertEqual(
            self._post(self._valid_payload(page, site_id=other_site.pk), host="testserver").status_code,
            403,
        )
        self.assertEqual(
            self._post(self._valid_payload(page), host="unknown.test").status_code,
            403,
        )
        with override_settings(ALLOWED_HOSTS=["testserver"]):
            bad_host = Client(HTTP_HOST="bad-host.test")
            bad_host.force_login(self.superuser)
            response = bad_host.post(
                self.url,
                data=json.dumps(self._valid_payload(page)),
                content_type="application/json",
            )
            self.assertIn(response.status_code, {400, 403})

    def test_object_guards_reject_edit_lock_recycle_alias_and_create(self):
        self.client.force_login(self.superuser)
        page = self._published_blog("Guard source")
        other = User.objects.create_superuser(
            username=f"locker-{uuid4().hex[:8]}",
            email=f"locker-{uuid4().hex[:8]}@example.com",
            password="Password123!",
        )
        page.locked = True
        page.locked_by = other
        page.save(update_fields=["locked", "locked_by"])
        self.assertEqual(self._post(self._valid_payload(page)).status_code, 403)
        page.locked = False
        page.locked_by = None
        page.save(update_fields=["locked", "locked_by"])

        RecycleService.recycle_page_or_subtree(page, system_authorized=True)
        self.assertEqual(self._post(self._valid_payload(page)).status_code, 403)

        source = self._published_blog("Alias source")
        alias_page = source.create_alias(parent=self.blog_index, update_slug=f"alias-{uuid4().hex[:8]}")
        self.assertEqual(self._post(self._valid_payload(alias_page)).status_code, 403)

        no_add = User.objects.create_user(username=f"no-add-{uuid4().hex[:8]}", password="Password123!")
        no_add.user_permissions.add(
            Permission.objects.get(content_type__app_label="wagtailadmin", codename="access_admin"),
            Permission.objects.get(content_type__app_label="content_ai", codename="use_ai_assistant"),
        )
        no_add_client = Client(HTTP_HOST="testserver")
        no_add_client.force_login(no_add)
        self.assertEqual(
            self._post(
                {
                    "parent_id": self.blog_index.pk,
                    "app_label": "blog",
                    "model": "BlogPage",
                    "snapshot": {"title": "New", "text_segments": []},
                },
                client=no_add_client,
            ).status_code,
            403,
        )

        nested_home = HomePage(title=f"Nested Home {uuid4().hex[:6]}", slug=f"nested-home-{uuid4().hex[:6]}")
        self.home.add_child(instance=nested_home)
        nested_home.save_revision().publish()
        Site.objects.create(hostname=f"nested-{uuid4().hex[:6]}.test", port=80, root_page=nested_home)
        nested_index = BlogIndexPage(title="Nested Blog", slug=f"nested-blog-{uuid4().hex[:6]}")
        nested_home.add_child(instance=nested_index)
        nested_index.save_revision().publish()
        nested_post = BlogPage(title="Nested Post", slug=f"nested-post-{uuid4().hex[:6]}")
        nested_index.add_child(instance=nested_post)
        nested_post.save_revision().publish()
        self.assertEqual(self._post(self._valid_payload(nested_post)).status_code, 403)
        self.assertEqual(
            self._post(
                {
                    "parent_id": nested_index.pk,
                    "app_label": "blog",
                    "model": "BlogPage",
                    "snapshot": {"title": "Nested New", "text_segments": []},
                }
            ).status_code,
            403,
        )

    def test_blog_preview_is_realtime_bounded_and_read_only(self):
        self.client.force_login(self.superuser)
        django_tag = Tag.objects.create(name="Django")
        wagtail_tag = Tag.objects.create(name="Wagtail")
        source = self._published_blog("Original source", tags=(django_tag,))
        self._published_blog("Draft PostgreSQL match", tags=(wagtail_tag,), body_chunks=("PostgreSQL Wagtail",))
        self._published_blog("Draft Django match", tags=(django_tag,), body_chunks=("Django",))

        revision_count = Revision.objects.count()
        tag_count = Tag.objects.count()
        live_revision_id = source.live_revision_id
        with patch.object(BlogPage, "hydrate_from_mongo", side_effect=AssertionError("must not hydrate Mongo")):
            response = self._post(
                self._valid_payload(
                    source,
                    parent_path="99999999",
                    snapshot={
                        "title": "Draft PostgreSQL",
                        "summary": "Draft Wagtail summary",
                        "text_segments": [
                            {"field_name": "body", "block_type": "paragraph", "text": "PostgreSQL Wagtail"}
                        ],
                        "selected_tags": [{"name": "Django"}],
                    },
                    session_nonce="n" * 200,
                )
            )
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertLessEqual(len(data["tags"]), 5)
        self.assertNotIn(django_tag.id, [item["id"] for item in data["tags"]])
        self.assertLessEqual(len(data["related"]), 6)
        self.assertTrue(all("score" not in item for item in data["related"]))
        self.assertEqual(data["session_nonce"], "n" * 128)
        self.assertTrue(data["snapshot_fingerprint"].startswith("sha256:"))
        self.assertEqual(Revision.objects.count(), revision_count)
        self.assertEqual(Tag.objects.count(), tag_count)
        source.refresh_from_db()
        self.assertEqual(source.live_revision_id, live_revision_id)
        related_by_title = {item["title"]: item for item in data["related"]}
        self.assertIn("Draft Django match", related_by_title)
        self.assertEqual(related_by_title["Draft Django match"]["source"], "tag")

        related_only_response = self._post(
            self._valid_payload(
                source,
                include=["related"],
                snapshot={
                    "title": "Unrelated heading",
                    "summary": "",
                    "text_segments": [],
                    "selected_tags": [{"name": "Django"}],
                },
            )
        )
        self.assertEqual(related_only_response.status_code, 200, related_only_response.content)
        related_only_by_title = {item["title"]: item for item in related_only_response.json()["related"]}
        self.assertIn("Draft Django match", related_only_by_title)
        self.assertEqual(related_only_by_title["Draft Django match"]["source"], "tag")

        legacy_payload = self._valid_payload(
            source,
            snapshot={
                "title": "Legacy nonce",
                "text_segments": [],
                "selected_tags": [],
                "session_nonce": "legacy-nonce",
            },
        )
        legacy_payload.pop("session_nonce")
        legacy_response = self._post(legacy_payload)
        self.assertEqual(legacy_response.status_code, 200, legacy_response.content)
        self.assertEqual(legacy_response.json()["session_nonce"], "legacy-nonce")

    def test_guide_and_project_capabilities_and_new_page_resolution(self):
        self.client.force_login(self.superuser)
        tag = Tag.objects.create(name="PostgreSQL")
        guide = GuidePage(
            title="Guide source",
            slug=f"guide-{uuid4().hex[:8]}",
            topic=self.guide_topic,
            body=[("step", {"step_number": "1", "title": "Step", "content": "<p>Content</p>"})],
        )
        self.home.add_child(instance=guide)
        guide.save_revision().publish()
        guide.refresh_from_db()
        guide_response = self._post(
            {
                "page_id": guide.pk,
                "type_key": "guide_page",
                "snapshot": {
                    "title": "PostgreSQL Guide",
                    "text_segments": [{"field_name": "body", "block_type": "paragraph", "text": "PostgreSQL"}],
                    "selected_tags": [],
                },
            }
        )
        self.assertEqual(guide_response.status_code, 200, guide_response.content)
        guide_data = guide_response.json()
        self.assertTrue(guide_data["capabilities"]["tag_suggestions_enabled"])
        self.assertFalse(guide_data["capabilities"]["auto_related_enabled"])
        self.assertTrue(guide_data["capabilities"]["manual_related_supported"])
        self.assertEqual(guide_data["related"], [])
        self.assertIn(tag.id, [item["id"] for item in guide_data["tags"]])

        new_response = self._post(
            {
                "parent_id": self.blog_index.pk,
                "app_label": "blog",
                "model": "BlogPage",
                "snapshot": {
                    "title": "New PostgreSQL",
                    "text_segments": [{"field_name": "body", "block_type": "paragraph", "text": "PostgreSQL"}],
                },
            }
        )
        self.assertEqual(new_response.status_code, 200, new_response.content)
        self.assertEqual(new_response.json()["type_key"], "blog_page")

        portfolio = PortfolioIndexPage(title="Portfolio", slug=f"portfolio-{uuid4().hex[:8]}")
        self.home.add_child(instance=portfolio)
        portfolio.save_revision().publish()
        project = ProjectPage(title="Project source", slug=f"project-{uuid4().hex[:8]}")
        portfolio.add_child(instance=project)
        project.save_revision().publish()
        project_response = self._post(
            {
                "page_id": project.pk,
                "type_key": "project_page",
                "snapshot": {
                    "title": "PostgreSQL Project",
                    "text_segments": [{"field_name": "body", "block_type": "paragraph", "text": "PostgreSQL"}],
                },
            }
        )
        self.assertEqual(project_response.status_code, 200, project_response.content)
        self.assertEqual(project_response.json()["type_key"], "project_page")

    def test_database_errors_degrade_without_creating_tags(self):
        self.client.force_login(self.superuser)
        page = self._published_blog("Database failure source")
        before = Tag.objects.count()
        with patch("discovery.tag_suggestions.Tag.objects.values", side_effect=DatabaseError("tag failure")):
            response = self._post(self._valid_payload(page, include=["tags"]))
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["degraded"])
        self.assertEqual(data["tags"], [])
        self.assertIn("vocabulary_query_failed", data["warnings"])
        self.assertEqual(Tag.objects.count(), before)

    def test_admin_hook_route_and_editor_config(self):
        self.assertEqual(reverse("content_suggestions_editor_preview"), "/admin/content-suggestions/editor/preview/")
        rendered = str(insert_content_ai_editor_js())
        self.assertIn("CONTENT_SUGGESTIONS_CONFIG", rendered)
        self.assertIn("admin-content-suggestions.js", rendered)
