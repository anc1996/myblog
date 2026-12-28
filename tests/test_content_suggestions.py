"""CONTENT-01/02 Stage A：只读标签建议、相关文章候选与解耦契约测试。"""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.db import DatabaseError, connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from taggit.models import Tag
from wagtail.models import Page, PageViewRestriction, Site

from blog.models import BlogIndexPage, BlogPage
from content_lifecycle.models import RecycleBatch, RecycleEntry
from content_lifecycle.recycle import RecycleService
from discovery.contracts import SuggestionCapabilities
from discovery import related_candidates as related_candidates_module
from discovery.models import (
    PublishedSearchChunk,
    PublishedSearchDocument,
    PublishedSearchTag,
)
from discovery.registry import (
    get_auto_related_enabled_type_keys,
    get_suggestion_capabilities,
    register_type_adapter,
)
from discovery.related_candidates import get_related_candidates
from discovery.suggestion_contracts import (
    MAX_SEGMENT_CHARS,
    SuggestionSourceSnapshot,
    SuggestionTextSegment,
    iter_bounded_snapshot_segments,
)
from discovery.tag_suggestions import suggest_tags_from_vocabulary
from guides.models import GuidePage, GuideTopic
from home.models import HomePage


class SuggestionContractTests(SimpleTestCase):
    def test_snapshot_fingerprint_is_stable_and_sensitive(self):
        snapshot = SuggestionSourceSnapshot(
            type_key="blog_page",
            title="PostgreSQL18",
            text_segments=(SuggestionTextSegment("body", "事务隔离", "paragraph"),),
            selected_tag_ids=(1, 2),
        )
        same = SuggestionSourceSnapshot(
            type_key="blog_page",
            title="PostgreSQL18",
            text_segments=(SuggestionTextSegment("body", "事务隔离", "paragraph"),),
            selected_tag_ids=(1, 2),
        )
        changed = SuggestionSourceSnapshot(
            type_key="blog_page",
            title="PostgreSQL18 changed",
            text_segments=(SuggestionTextSegment("body", "事务隔离", "paragraph"),),
            selected_tag_ids=(1, 2),
        )
        self.assertEqual(snapshot.snapshot_fingerprint, same.snapshot_fingerprint)
        self.assertNotEqual(snapshot.snapshot_fingerprint, changed.snapshot_fingerprint)
        self.assertTrue(snapshot.snapshot_fingerprint.startswith("sha256:"))

    def test_iter_bounded_segments_matches_fingerprint_segment_truncation(self):
        prefix = "前" * MAX_SEGMENT_CHARS
        snap_a = SuggestionSourceSnapshot(
            type_key="blog_page",
            title="截断测试",
            text_segments=(SuggestionTextSegment("body", prefix + "TailAlpha", "paragraph"),),
        )
        snap_b = SuggestionSourceSnapshot(
            type_key="blog_page",
            title="截断测试",
            text_segments=(SuggestionTextSegment("body", prefix + "TailBeta", "paragraph"),),
        )
        self.assertEqual(snap_a.snapshot_fingerprint, snap_b.snapshot_fingerprint)
        segs_a = list(iter_bounded_snapshot_segments(snap_a))
        segs_b = list(iter_bounded_snapshot_segments(snap_b))
        self.assertEqual(len(segs_a[0].text), MAX_SEGMENT_CHARS)
        self.assertEqual(segs_a[0].text, segs_b[0].text)
        self.assertNotIn("TailAlpha", segs_a[0].text)

    def test_dynamic_fourth_adapter_gets_registered_capabilities(self):
        adapter = SimpleNamespace(
            type_key="virtual_stage_a",
            model_label="tests.VirtualPage",
            suggestion_capabilities=SuggestionCapabilities(
                tag_suggestions_enabled=True,
                auto_related_enabled=True,
            ),
        )
        register_type_adapter(adapter)
        self.assertTrue(get_suggestion_capabilities("virtual_stage_a").tag_suggestions_enabled)
        self.assertIn("virtual_stage_a", get_auto_related_enabled_type_keys())
        project_caps = get_suggestion_capabilities("project")
        self.assertIsNotNone(project_caps)
        self.assertTrue(project_caps.tag_suggestions_enabled)
        self.assertTrue(project_caps.auto_related_enabled)
        guide_caps = get_suggestion_capabilities("guide")
        self.assertIsNotNone(guide_caps)
        self.assertTrue(guide_caps.tag_suggestions_enabled)
        self.assertFalse(guide_caps.auto_related_enabled)
        self.assertTrue(guide_caps.manual_related_supported)


class TagSuggestionTests(TestCase):
    def _snapshot(self, **kwargs):
        values = {
            "type_key": "blog_page",
            "title": "PostgreSQL18 SHA256 HTML5 OAuth2",
            "summary": "这里介绍 PostgreSQL18 和 SHA256 的使用。",
            "text_segments": (
                SuggestionTextSegment(
                    "body",
                    "正文证据：HTML5 与 OAuth2 可以在同一段连续原文中出现。" * 8,
                    "paragraph",
                ),
                SuggestionTextSegment("body", "codeShouldNotAppear", "code"),
                SuggestionTextSegment("body", "tableShouldNotAppear", "table"),
                SuggestionTextSegment("body", "imageShouldNotAppear", "image"),
                SuggestionTextSegment("body", "interactiveShouldNotAppear", "interactive_html"),
                SuggestionTextSegment("answer", "answerShouldNotAppear", "answer"),
                SuggestionTextSegment("html_source", "raw_html_should_not_appear", "text"),
            ),
            "selected_tag_ids": (),
            "selected_tag_names": (),
        }
        values.update(kwargs)
        return SuggestionSourceSnapshot(**values)

    def test_only_vocabulary_is_used_and_noise_is_filtered(self):
        result = suggest_tags_from_vocabulary(
            self._snapshot(),
            vocabulary=[
                {"id": 1, "name": "PostgreSQL18", "slug": "postgresql18"},
                {"id": 2, "name": "SHA256", "slug": "sha256"},
                {"id": 3, "name": "HTML5", "slug": "html5"},
                {"id": 4, "name": "OAuth2", "slug": "oauth2"},
                {"id": 5, "name": "tag-008f3d", "slug": "tag-008f3d"},
                {"id": 6, "name": "PG-02ecd1", "slug": "pg-02ecd1"},
                {"id": 7, "name": "自由造词不在词库", "slug": "free"},
            ],
            limit=5,
        )
        names = [item.name for item in result.suggestions]
        self.assertEqual(len(names), 4)
        self.assertNotIn("tag-008f3d", names)
        self.assertNotIn("PG-02ecd1", names)
        self.assertIn("PostgreSQL18", names)
        self.assertIn("SHA256", names)
        self.assertIn("HTML5", names)
        self.assertIn("OAuth2", names)
        self.assertTrue(all(len(item.evidence) <= 160 for item in result.suggestions))
        self.assertTrue(all(item.source == "vocabulary" for item in result.suggestions))

    def test_excludes_selected_tags_without_truncating_formal_tag_list(self):
        selected = tuple(range(1, 8))
        result = suggest_tags_from_vocabulary(
            self._snapshot(selected_tag_ids=selected),
            vocabulary=[
                {"id": 1, "name": "PostgreSQL18", "slug": "postgresql18"},
                {"id": 8, "name": "SHA256", "slug": "sha256"},
            ],
        )
        self.assertEqual([item.name for item in result.suggestions], ["SHA256"])
        self.assertEqual(selected, tuple(range(1, 8)))

    def test_title_only_hit_has_no_fake_evidence_and_block_types_are_ignored(self):
        result = suggest_tags_from_vocabulary(
            SuggestionSourceSnapshot(
                type_key="blog_page",
                title="OnlyTitleTag",
                text_segments=(
                    SuggestionTextSegment("body", "OnlyCodeTag", "code"),
                    SuggestionTextSegment("body", "OnlyTableTag", "table"),
                ),
            ),
            vocabulary=[
                {"id": 1, "name": "OnlyTitleTag", "slug": "title"},
                {"id": 2, "name": "OnlyCodeTag", "slug": "code"},
                {"id": 3, "name": "OnlyTableTag", "slug": "table"},
            ],
        )
        self.assertEqual([item.name for item in result.suggestions], ["OnlyTitleTag"])
        self.assertEqual(result.suggestions[0].evidence, "")

    def test_empty_vocabulary_and_database_error_never_freeform_generate(self):
        empty = suggest_tags_from_vocabulary(self._snapshot(), vocabulary=[])
        self.assertEqual(empty.suggestions, ())
        self.assertFalse(empty.degraded)
        self.assertEqual(empty.warnings, ("empty_vocabulary",))

        with patch(
            "discovery.tag_suggestions.Tag.objects.values",
            side_effect=DatabaseError("test vocabulary failure"),
        ):
            failed = suggest_tags_from_vocabulary(self._snapshot())
        self.assertEqual(failed.suggestions, ())
        self.assertTrue(failed.degraded)
        self.assertEqual(failed.warnings, ("vocabulary_query_failed",))

    def test_limit_hard_cap_at_five_with_six_or_more_hits(self):
        terms = ["AlphaCore", "BetaCore", "GammaCore", "DeltaCore", "EpsilonCore", "ZetaCore", "EtaCore"]
        snap = SuggestionSourceSnapshot(
            type_key="blog_page",
            title=" ".join(terms),
            summary=" ".join(terms),
            text_segments=(SuggestionTextSegment("body", " ".join(terms), "paragraph"),),
        )
        vocab = [{"id": i + 1, "name": t, "slug": t.lower()} for i, t in enumerate(terms)]
        result = suggest_tags_from_vocabulary(snap, vocabulary=vocab, limit=10)
        self.assertEqual(len(result.suggestions), 5)

    def test_selected_tag_ids_only_excludes_case_insensitive_duplicate(self):
        snap = SuggestionSourceSnapshot(
            type_key="blog_page",
            title="Django Framework",
            text_segments=(SuggestionTextSegment("body", "我们深入讲解 Django 与 PostgreSQL18。", "paragraph"),),
            selected_tag_ids=(1,),
        )
        result = suggest_tags_from_vocabulary(
            snap,
            vocabulary=[
                {"id": 1, "name": "Django", "slug": "django-upper"},
                {"id": 2, "name": "django", "slug": "django-lower"},
                {"id": 3, "name": "PostgreSQL18", "slug": "postgresql18"},
            ],
        )
        self.assertEqual([item.name for item in result.suggestions], ["PostgreSQL18"])

    def test_evidence_stays_aligned_with_whitespace_and_newlines(self):
        body_text = (
            "背景介绍   \n\n  " + ("前置上下文 " * 25)
            + "深度学习框架   \n  PyTorch2\t\t实战说明 "
            + ("后续补充 " * 25)
        )
        snap = SuggestionSourceSnapshot(
            type_key="blog_page",
            text_segments=(SuggestionTextSegment("body", body_text, "paragraph"),),
        )
        result = suggest_tags_from_vocabulary(
            snap,
            vocabulary=[
                {"id": 1, "name": "深度学习框架", "slug": "dl-fw"},
                {"id": 2, "name": "PyTorch2", "slug": "pytorch2"},
            ],
        )
        by_name = {item.name: item for item in result.suggestions}
        self.assertIn("深度学习框架", by_name)
        self.assertIn("PyTorch2", by_name)
        for name, item in by_name.items():
            self.assertLessEqual(len(item.evidence), 160)
            self.assertIn(name, item.evidence)

    def test_answer_field_and_unknown_body_block_are_excluded(self):
        snap = SuggestionSourceSnapshot(
            type_key="blog_page",
            text_segments=(
                SuggestionTextSegment("answer", "AnswerOnlySecret", "paragraph"),
                SuggestionTextSegment("body", "UnknownBlockSecret", "unknown_custom_block"),
                SuggestionTextSegment("body", "EmptyBlockSecret", ""),
                SuggestionTextSegment("body", "ValidParagraphTag", "paragraph"),
                SuggestionTextSegment("summary", "TopLevelSummaryTag", ""),
            ),
        )
        result = suggest_tags_from_vocabulary(
            snap,
            vocabulary=[
                {"id": 1, "name": "AnswerOnlySecret", "slug": "ans"},
                {"id": 2, "name": "UnknownBlockSecret", "slug": "unk"},
                {"id": 3, "name": "EmptyBlockSecret", "slug": "emp"},
                {"id": 4, "name": "ValidParagraphTag", "slug": "ok"},
                {"id": 5, "name": "TopLevelSummaryTag", "slug": "sum"},
            ],
        )
        names = {item.name for item in result.suggestions}
        self.assertEqual(names, {"ValidParagraphTag", "TopLevelSummaryTag"})

    def test_truncated_segment_tail_beyond_limit_is_not_matched(self):
        padding = "稳" * MAX_SEGMENT_CHARS
        snap = SuggestionSourceSnapshot(
            type_key="blog_page",
            text_segments=(SuggestionTextSegment("body", padding + "TailOnlyTag", "paragraph"),),
        )
        result = suggest_tags_from_vocabulary(
            snap,
            vocabulary=[{"id": 1, "name": "TailOnlyTag", "slug": "tail-only"}],
        )
        self.assertEqual(result.suggestions, ())

    def test_summary_and_identical_intro_segment_are_not_double_counted(self):
        snap = SuggestionSourceSnapshot(
            type_key="blog_page",
            summary="唯一摘要关键词 Redis7",
            text_segments=(SuggestionTextSegment("intro", "唯一摘要关键词   Redis7", "text"),),
        )
        result = suggest_tags_from_vocabulary(
            snap,
            vocabulary=[{"id": 1, "name": "Redis7", "slug": "redis7"}],
        )
        self.assertEqual(len(result.suggestions), 1)
        self.assertEqual(result.suggestions[0].exact_count, 1)

    def test_literal_prefilter_runs_on_safe_corpus_and_matches_unfiltered(self):
        from discovery.tag_suggestions import _is_safe_literal_prefilter

        snap = SuggestionSourceSnapshot(
            type_key="blog_page",
            title="C++ C# PostgreSQL 18 中文 ASCIIWord",
            summary="C++ C# PostgreSQL 18 中文 ASCIIWord",
            text_segments=(
                SuggestionTextSegment(
                    "body",
                    "正文包含 C++ C# PostgreSQL 18 中文 ASCIIWord。",
                    "paragraph",
                ),
            ),
        )
        self.assertTrue(_is_safe_literal_prefilter(snap.title))
        vocabulary = [
            {"id": 1, "name": "C++", "slug": "cpp"},
            {"id": 2, "name": "C#", "slug": "csharp"},
            {"id": 3, "name": "PostgreSQL 18", "slug": "postgresql-18"},
            {"id": 4, "name": "中文", "slug": "zh"},
            {"id": 5, "name": "ASCIIWord", "slug": "asciiword"},
            {"id": 6, "name": "not-present", "slug": "not-present"},
        ]
        # 验证安全语料下确实跳过未命中标签（不编译 not-present 正则）
        compiled_patterns: list[str] = []
        orig_compile = __import__("discovery.tag_suggestions", fromlist=["_compile_term_pattern"])._compile_term_pattern

        def spy_compile(term: str):
            compiled_patterns.append(term)
            return orig_compile(term)

        with patch("discovery.tag_suggestions._compile_term_pattern", side_effect=spy_compile):
            optimized = suggest_tags_from_vocabulary(snap, vocabulary=vocabulary, limit=10)
        self.assertNotIn("not-present", compiled_patterns)
        self.assertIn("C++", compiled_patterns)

        with patch(
            "discovery.tag_suggestions._is_safe_literal_prefilter",
            return_value=False,
        ):
            reference = suggest_tags_from_vocabulary(snap, vocabulary=vocabulary, limit=10)
        self.assertEqual(optimized.suggestions, reference.suggestions)

    def test_literal_prefilter_falls_back_for_special_unicode_case_folding(self):
        from discovery.tag_suggestions import _is_safe_literal_prefilter

        # NFKC 后仍保留的特殊大小写折叠字符：İ (U+0130), ı (U+0131), ß
        for ch in ("İ", "ı", "ß"):
            self.assertFalse(_is_safe_literal_prefilter(ch))
        snap_special = SuggestionSourceSnapshot(
            type_key="blog_page",
            title="Straße \u0130ndex \u0131nfo \u212a",
            summary="Straße \u0130ndex \u0131nfo",
            text_segments=(
                SuggestionTextSegment("body", "正文含 Straße \u0130ndex \u0131nfo。", "paragraph"),
            ),
        )
        vocab_special = [
            {"id": 1, "name": "Straße", "slug": "strasse"},
            {"id": 2, "name": "index", "slug": "index"},
            {"id": 3, "name": "info", "slug": "info"},
            {"id": 4, "name": "k", "slug": "k"},
            {"id": 5, "name": "not-present", "slug": "not-present"},
        ]
        with patch("discovery.tag_suggestions._is_safe_literal_prefilter", return_value=False):
            reference = suggest_tags_from_vocabulary(snap_special, vocabulary=vocab_special, limit=10)
        optimized = suggest_tags_from_vocabulary(snap_special, vocabulary=vocab_special, limit=10)
        self.assertEqual(optimized.suggestions, reference.suggestions)

        # 对称用例：语料纯 ASCII，标签含 İ / ı
        snap_ascii = SuggestionSourceSnapshot(
            type_key="blog_page",
            title="ASCII index info",
            summary="ASCII index info",
            text_segments=(SuggestionTextSegment("body", "ASCII index info", "paragraph"),),
        )
        vocab_turkish = [
            {"id": 10, "name": "\u0130ndex", "slug": "t-index"},
            {"id": 11, "name": "\u0131nfo", "slug": "t-info"},
        ]
        with patch("discovery.tag_suggestions._is_safe_literal_prefilter", return_value=False):
            ref_t = suggest_tags_from_vocabulary(snap_ascii, vocabulary=vocab_turkish, limit=10)
        opt_t = suggest_tags_from_vocabulary(snap_ascii, vocabulary=vocab_turkish, limit=10)
        self.assertEqual(opt_t.suggestions, ref_t.suggestions)


class RelatedCandidateTests(TestCase):
    def setUp(self):
        self.root = Page.get_first_root_node() or Page.add_root(title="Root")
        self.home = HomePage(title=f"Suggestions Home {uuid4().hex[:6]}", slug=f"s-home-{uuid4().hex[:6]}")
        self.root.add_child(instance=self.home)
        self.home.save_revision().publish()
        self.site = Site.objects.create(
            hostname=f"suggestions-{uuid4().hex[:6]}.test",
            port=80,
            root_page=self.home,
        )
        self.column = BlogIndexPage(title="Suggestions Column", slug=f"s-col-{uuid4().hex[:6]}")
        self.home.add_child(instance=self.column)
        self.column.save_revision().publish()
        self.other_column = BlogIndexPage(title="Other Column", slug=f"s-oth-{uuid4().hex[:6]}")
        self.home.add_child(instance=self.other_column)
        self.other_column.save_revision().publish()
        self.shared_tag = Tag.objects.create(name=f"shared-{uuid4().hex[:6]}")

    def _published_blog(self, parent, title, *, authored_on=None, tags=()):
        page = BlogPage(
            title=title,
            slug=f"s-{uuid4().hex[:10]}",
            authored_on=authored_on or timezone.localdate(),
        )
        parent.add_child(instance=page)
        for tag in tags:
            page.tags.add(tag)
        revision = page.save_revision()
        revision.publish()
        page.refresh_from_db()
        return page

    def _ensure_document(
        self,
        page,
        *,
        type_key="blog_page",
        summary="",
        effective_revision_id=None,
        tags=(),
        body_chunks=(),
        site=None,
        index_generation=1,
        is_live=True,
        is_recycled=False,
        authored_on=None,
    ):
        target_site = site or self.site
        document, _ = PublishedSearchDocument.objects.update_or_create(
            page_id=page.id,
            index_generation=index_generation,
            defaults={
                "document_uuid": uuid4(),
                "effective_revision_id": effective_revision_id or page.live_revision_id,
                "publication_generation": 1,
                "type_key": type_key,
                "title": page.title,
                "url_path": page.url_path,
                "authored_on": authored_on or page.authored_on,
                "summary": summary,
                "is_live": is_live,
                "is_recycled": is_recycled,
                "site_id": target_site.pk,
                "root_path": page.path,
                "depth": page.depth,
                "extra_data": {},
            },
        )
        PublishedSearchTag.objects.filter(document=document).delete()
        for tag in tags:
            PublishedSearchTag.objects.create(
                document=document,
                tag_id=tag.id,
                tag_name=tag.name,
                tag_slug=tag.slug,
            )
        PublishedSearchChunk.objects.filter(document=document).delete()
        for idx, text in enumerate(body_chunks):
            PublishedSearchChunk.objects.create(
                document=document,
                field_name="body",
                chunk_index=idx,
                normalized_text=text.lower(),
            )
        return document

    def test_editor_draft_uses_snapshot_caps_at_six_and_ranks_four_branches(self):
        today = date(2026, 12, 20)
        source = self._published_blog(self.column, "Source")
        self._ensure_document(source, authored_on=today)

        tag_page = self._published_blog(self.other_column, "Tagged match", authored_on=today, tags=(self.shared_tag,))
        self._ensure_document(tag_page, tags=(self.shared_tag,), authored_on=today)

        col_page = self._published_blog(self.column, "Same column match", authored_on=today)
        self._ensure_document(col_page, authored_on=today)

        # 同一关键词出现在 5 个 body chunk 中，body_term_hit 仍只计 1 次命中词（+1），不能压过同父（+4）或共享标签（+8）。
        text_page = self._published_blog(self.other_column, "Multi chunk body", authored_on=today)
        self._ensure_document(
            text_page,
            body_chunks=("quantumsync architecture notes",) * 5,
            authored_on=today,
        )

        site_page = self._published_blog(self.other_column, "Unrelated fallback", authored_on=today)
        self._ensure_document(site_page, authored_on=today)

        for index in range(4):
            page = self._published_blog(
                self.other_column,
                f"Extra fallback {index}",
                authored_on=today - timedelta(days=index + 1),
            )
            self._ensure_document(page, authored_on=today - timedelta(days=index + 1))

        snapshot = SuggestionSourceSnapshot(
            type_key="blog_page",
            page_id=source.id,
            site_id=self.site.id,
            title="QuantumSync draft title",
            summary="QuantumSync draft summary",
            selected_tag_ids=(self.shared_tag.id,),
        )
        with patch.object(BlogPage, "hydrate_from_mongo", side_effect=AssertionError("must not call Mongo")):
            result = get_related_candidates(
                snapshot,
                mode="editor_draft",
                site=self.site,
                parent_path=self.column.path,
            )
        self.assertEqual(len(result.candidates), 6)
        ordered_ids = [item.page_id for item in result.candidates]
        self.assertEqual(ordered_ids[:4], [tag_page.id, col_page.id, text_page.id, site_page.id])
        self.assertEqual(
            [item.source for item in result.candidates[:4]],
            ["tag", "column", "text", "site"],
        )
        self.assertEqual(
            [item.reason_label for item in result.candidates[:4]],
            ["标签相关", "同栏内容", "主题相近", "站内最新"],
        )
        self.assertGreater(result.candidates[0].score, result.candidates[1].score)
        self.assertGreater(result.candidates[1].score, result.candidates[2].score)
        self.assertGreater(result.candidates[2].score, result.candidates[3].score)
        self.assertNotIn(source.id, ordered_ids)

    def test_query_count_is_bounded_and_independent_of_candidate_count(self):
        def build_and_measure(count):
            col = BlogIndexPage(title=f"QCount {count}", slug=f"qc-{count}-{uuid4().hex[:6]}")
            self.home.add_child(instance=col)
            col.save_revision().publish()
            source = self._published_blog(col, f"Source {count}")
            self._ensure_document(source)
            for index in range(count):
                page = self._published_blog(
                    col,
                    f"PostgreSQL18 qc {index}",
                    authored_on=date(2026, 12, 1) + timedelta(days=index),
                    tags=(self.shared_tag,) if index % 2 == 0 else (),
                )
                self._ensure_document(
                    page,
                    summary="PostgreSQL18 summary",
                    tags=(self.shared_tag,) if index % 2 == 0 else (),
                    body_chunks=("postgresql18 body chunk",),
                )
            snap = SuggestionSourceSnapshot(
                type_key="blog_page",
                page_id=source.id,
                site_id=self.site.id,
                title="PostgreSQL18 draft",
                selected_tag_ids=(self.shared_tag.id,),
            )
            with CaptureQueriesContext(connection) as captured:
                res = get_related_candidates(
                    snap,
                    mode="editor_draft",
                    site=self.site,
                    parent_path=col.path,
                )
            return len(captured.captured_queries), len(res.candidates)

        q_small, c_small = build_and_measure(2)
        q_large, c_large = build_and_measure(8)
        self.assertEqual(c_small, 2)
        self.assertEqual(c_large, 6)
        self.assertEqual(
            q_small,
            q_large,
            f"SQL 查询数不应随候选数增长: small={q_small} (c={c_small}), large={q_large} (c={c_large})",
        )

    def test_text_recall_handles_literal_special_terms_and_null_search_vector(self):
        from discovery.related_candidates import _merge_rows

        source = self._published_blog(self.column, "Literal source")
        candidate = self._published_blog(self.other_column, "Literal candidate")
        distractor = self._published_blog(self.other_column, "Distractor plain")
        self._ensure_document(source)
        self._ensure_document(
            candidate,
            body_chunks=(
                r"c++ c# postgresql 18 $graphlookup & | ! ( ) ' : % _ ` \ ^ * ? [ ] { } .",
            ),
        )
        self._ensure_document(
            distractor,
            body_chunks=("cxxxx graphlookup plainword abcd",),
        )
        terms = [
            "C++",
            "C#",
            "PostgreSQL 18",
            "$graphLookup",
            "&",
            "|",
            "!",
            "(",
            ")",
            "'",
            ":",
            "%",
            "_",
            "`",
            "\\",
            "^",
            "*",
            "?",
            "[",
            "]",
            "{",
            "}",
            ".",
        ]
        snapshot = SuggestionSourceSnapshot(
            type_key="blog_page",
            page_id=source.id,
            site_id=self.site.id,
            title="Literal source",
        )
        for term in terms:
            captured_text_ids: list[int] = []

            def spy_merge(branch_rows):
                for name, rows in branch_rows:
                    if name == "text":
                        captured_text_ids.extend(int(r["page_id"]) for r in rows)
                return _merge_rows(branch_rows)

            with (
                patch("discovery.related_candidates._snapshot_terms", return_value=[term]),
                patch("discovery.related_candidates._merge_rows", side_effect=spy_merge),
            ):
                result = get_related_candidates(snapshot, site=self.site)
            self.assertFalse(result.degraded, f"term={term!r} 不应降级")
            self.assertEqual(
                captured_text_ids,
                [candidate.id],
                f"term={term!r} 应精确字面命中 candidate 且排除 distractor，实际={captured_text_ids}",
            )

    def test_body_mask_counts_terms_once_across_chunks_and_not_across_boundaries(self):
        source = self._published_blog(self.column, "Mask source")
        repeated = self._published_blog(self.other_column, "Repeated body")
        separate = self._published_blog(self.other_column, "Separate body")
        split = self._published_blog(self.other_column, "Split body")
        self._ensure_document(source)
        self._ensure_document(repeated, body_chunks=("索引", "索引"))
        self._ensure_document(separate, body_chunks=("索引", "聚合"))
        self._ensure_document(split, body_chunks=("索", "引"))
        snapshot = SuggestionSourceSnapshot(
            type_key="blog_page",
            page_id=source.id,
            site_id=self.site.id,
            title="Mask source",
        )
        with patch(
            "discovery.related_candidates._snapshot_terms",
            return_value=["索引", "聚合"],
        ):
            result = get_related_candidates(snapshot, site=self.site)
        scores = {item.page_id: item.score for item in result.candidates}
        self.assertGreater(scores[separate.id], scores[repeated.id])
        self.assertGreater(scores[repeated.id], scores[split.id])
        self.assertAlmostEqual(scores[separate.id] - scores[repeated.id], 1.0)

    def test_sql_uses_regex_early_stop_and_single_materialized_bit_or(self):
        source = self._published_blog(self.column, "SQL source")
        candidate = self._published_blog(self.other_column, "SQL candidate")
        self._ensure_document(source)
        self._ensure_document(candidate, body_chunks=("索引 聚合",))
        snapshot = SuggestionSourceSnapshot(
            type_key="blog_page",
            page_id=source.id,
            site_id=self.site.id,
            title="SQL source",
        )
        with patch(
            "discovery.related_candidates._snapshot_terms",
            return_value=["索引", "聚合"],
        ):
            with CaptureQueriesContext(connection) as captured:
                get_related_candidates(snapshot, site=self.site)
        sql_text = "\n".join(query["sql"] for query in captured.captured_queries)
        body_sql = next(
            query["sql"]
            for query in captured.captured_queries
            if "candidate_chunks" in query["sql"]
        )
        text_sql = next(query["sql"] for query in captured.captured_queries if "~*" in query["sql"])
        self.assertIn("MATERIALIZED", body_sql.upper())
        self.assertEqual(body_sql.upper().count("BIT_OR"), 1)
        self.assertNotIn("EXISTS", body_sql.upper())
        self.assertIn("LIMIT 1", text_sql.upper())
        self.assertIn("~*", text_sql)
        self.assertNotIn("search_vector", sql_text)

    def test_text_branch_keeps_the_first_fifty_documents_in_order(self):
        source = self._published_blog(self.column, "Fifty source")
        self._ensure_document(source)
        candidates = []
        for index in range(51):
            page = self._published_blog(
                self.other_column,
                f"Fifty candidate {index}",
                authored_on=date(2026, 12, 28) - timedelta(days=index),
            )
            self._ensure_document(page, body_chunks=("有序召回",), authored_on=page.authored_on)
            candidates.append(page)

        captured_branches = {}
        original_merge_rows = related_candidates_module._merge_rows

        def capture_and_merge(branch_rows):
            captured_branches.update({source_name: rows for source_name, rows in branch_rows})
            return original_merge_rows(branch_rows)

        snapshot = SuggestionSourceSnapshot(
            type_key="blog_page",
            page_id=source.id,
            site_id=self.site.id,
            title="Fifty source",
        )
        with patch(
            "discovery.related_candidates._snapshot_terms",
            return_value=["有序召回"],
        ), patch(
            "discovery.related_candidates._merge_rows",
            side_effect=capture_and_merge,
        ):
            get_related_candidates(snapshot, site=self.site)
        self.assertEqual(len(captured_branches["text"]), 50)
        self.assertEqual(
            [row["page_id"] for row in captured_branches["text"]],
            [page.id for page in candidates[:50]],
        )

    def test_empty_terms_does_not_crash(self):
        source = self._published_blog(self.column, "NoTermsSource")
        candidate = self._published_blog(self.column, "NoTermsCandidate")
        self._ensure_document(source)
        self._ensure_document(candidate)
        snapshot = SuggestionSourceSnapshot(
            type_key="blog_page",
            page_id=source.id,
            site_id=self.site.id,
            title="的 a 1 我",
            summary="",
        )
        result = get_related_candidates(
            snapshot,
            mode="editor_draft",
            site=self.site,
            parent_path=self.column.path,
        )
        self.assertEqual([c.page_id for c in result.candidates], [candidate.id])
        self.assertFalse(result.degraded)

    def test_non_live_index_generation_does_not_overwrite_live_score(self):
        today = date(2026, 12, 20)
        source = self._published_blog(self.column, "GenSource")
        self._ensure_document(source, authored_on=today)
        target_a = self._published_blog(self.other_column, "Clean Target", authored_on=today)
        self._ensure_document(target_a, authored_on=today, index_generation=1)
        # 插入一条 index_generation=2 的脏行，不得覆盖 generation=1 的正式评分。
        self._ensure_document(
            target_a,
            summary="uniquegenkeyword",
            body_chunks=("uniquegenkeyword",),
            authored_on=today,
            index_generation=2,
        )
        target_b = self._published_blog(self.other_column, "Real Match uniquegenkeyword", authored_on=today)
        self._ensure_document(
            target_b,
            summary="uniquegenkeyword",
            body_chunks=("uniquegenkeyword",),
            authored_on=today,
            index_generation=1,
        )
        snapshot = SuggestionSourceSnapshot(
            type_key="blog_page",
            page_id=source.id,
            site_id=self.site.id,
            title="uniquegenkeyword",
        )
        result = get_related_candidates(snapshot, mode="editor_draft", site=self.site)
        self.assertEqual(result.candidates[0].page_id, target_b.id)
        self.assertEqual(result.candidates[1].page_id, target_a.id)
        self.assertLess(result.candidates[1].score, result.candidates[0].score)

    def test_public_live_returns_up_to_three_and_ignores_draft_snapshot(self):
        today = date(2026, 12, 20)
        draft_tag = Tag.objects.create(name=f"draftonly-{uuid4().hex[:6]}")
        source = self._published_blog(self.column, "LiveSourceTopic")
        self._ensure_document(source, summary="publishedkeyword", tags=(), authored_on=today)

        live_match = self._published_blog(
            self.other_column,
            "PublishedMatch publishedkeyword",
            authored_on=today - timedelta(days=5),
        )
        self._ensure_document(
            live_match,
            summary="publishedkeyword",
            body_chunks=("publishedkeyword",),
            authored_on=today - timedelta(days=5),
        )

        draft_match = self._published_blog(
            self.other_column,
            "DraftKeywordMatch",
            authored_on=today - timedelta(days=10),
            tags=(draft_tag,),
        )
        self._ensure_document(
            draft_match,
            summary="draftonlykeyword",
            tags=(draft_tag,),
            body_chunks=("draftonlykeyword",),
            authored_on=today - timedelta(days=10),
        )

        for index in range(3):
            page = self._published_blog(
                self.other_column,
                f"Other live {index}",
                authored_on=today - timedelta(days=index + 1),
            )
            self._ensure_document(page, authored_on=today - timedelta(days=index + 1))

        # 传入包含草稿关键词与草稿标签的 snapshot，public_live 必须忽略它们。
        snapshot = SuggestionSourceSnapshot(
            type_key="blog_page",
            page_id=source.id,
            site_id=self.site.id,
            title="draftonlykeyword",
            summary="draftonlykeyword",
            selected_tag_ids=(draft_tag.id,),
        )
        with patch.object(BlogPage, "hydrate_from_mongo", side_effect=AssertionError("must not call Mongo")):
            result = get_related_candidates(
                snapshot,
                mode="public_live",
                site=self.site,
                limit=6,
            )
        self.assertEqual(len(result.candidates), 3)
        self.assertEqual(result.candidates[0].page_id, live_match.id)
        self.assertNotIn(draft_match.id, [c.page_id for c in result.candidates])
        self.assertEqual(result.candidates[0].source, "text")

    def test_public_eligibility_filters_and_invalid_parent_path(self):
        today = timezone.localdate()
        source = self._published_blog(self.column, "FilterSource", authored_on=today)
        self._ensure_document(source, authored_on=today)

        allowed = self._published_blog(self.column, "AllowedCandidate", authored_on=today)
        self._ensure_document(allowed, authored_on=today)

        # 1. 跨站页面
        home_b = HomePage(title="SiteB Home", slug=f"sb-home-{uuid4().hex[:6]}")
        self.root.add_child(instance=home_b)
        home_b.save_revision().publish()
        site_b = Site.objects.create(hostname=f"siteb-{uuid4().hex[:6]}.test", port=80, root_page=home_b)
        cross_site_page = self._published_blog(home_b, "CrossSitePage", authored_on=today)
        self._ensure_document(cross_site_page, site=site_b, authored_on=today)

        # 2. 嵌套子站页面（挂在 self.home 之下）
        nested_home = HomePage(title="Nested Subsite", slug=f"nested-{uuid4().hex[:6]}")
        self.home.add_child(instance=nested_home)
        nested_home.save_revision().publish()
        nested_site = Site.objects.create(hostname=f"nested-{uuid4().hex[:6]}.test", port=80, root_page=nested_home)
        nested_page = self._published_blog(nested_home, "NestedSitePage", authored_on=today)
        self._ensure_document(nested_page, site=nested_site, authored_on=today)
        nested_wrong_site_doc = self._published_blog(nested_home, "NestedWrongSiteDoc", authored_on=today)
        self._ensure_document(nested_wrong_site_doc, site=self.site, authored_on=today)

        # 3. 回收站页面 & 4. restoring 状态 RecycleEntry
        recycled_page = self._published_blog(self.column, "RecycledPage", authored_on=today)
        self._ensure_document(recycled_page, authored_on=today)
        RecycleService.recycle_page_or_subtree(recycled_page, system_authorized=True)

        restoring_page = self._published_blog(self.column, "RestoringPage", authored_on=today)
        self._ensure_document(restoring_page, authored_on=today)
        batch = RecycleBatch.objects.create(
            root_page_id=restoring_page.id,
            root_page_title=restoring_page.title,
            status="recycled",
        )
        RecycleEntry.objects.create(
            batch=batch,
            page_id=restoring_page.id,
            parent_id=self.column.id,
            original_slug=restoring_page.slug,
            original_path=restoring_page.path,
            original_depth=restoring_page.depth,
            original_url_path=restoring_page.url_path,
            status="restoring",
        )

        # 5. 祖先回收
        rec_col = BlogIndexPage(title="RecycledAncestor", slug=f"reccol-{uuid4().hex[:6]}")
        self.home.add_child(instance=rec_col)
        rec_col.save_revision().publish()
        child_of_rec = self._published_blog(rec_col, "ChildOfRecycledAncestor", authored_on=today)
        self._ensure_document(child_of_rec, authored_on=today)
        RecycleService.recycle_page_or_subtree(rec_col, system_authorized=True)

        # 6. 受限页面 & 7. 受限祖先
        restricted_page = self._published_blog(self.column, "RestrictedPage", authored_on=today)
        self._ensure_document(restricted_page, authored_on=today)
        PageViewRestriction.objects.create(page=restricted_page, restriction_type=PageViewRestriction.LOGIN)

        res_col = BlogIndexPage(title="RestrictedAncestor", slug=f"rescol-{uuid4().hex[:6]}")
        self.home.add_child(instance=res_col)
        res_col.save_revision().publish()
        PageViewRestriction.objects.create(page=res_col, restriction_type=PageViewRestriction.LOGIN)
        child_of_res = self._published_blog(res_col, "ChildOfRestrictedAncestor", authored_on=today)
        self._ensure_document(child_of_res, authored_on=today)

        # 8. 别名页
        alias_page = allowed.create_alias(parent=self.column, update_slug=f"alias-{uuid4().hex[:6]}")
        self._ensure_document(alias_page, authored_on=today)

        # 9. 未来 authored_on
        future_page = self._published_blog(self.column, "FuturePage", authored_on=today + timedelta(days=5))
        self._ensure_document(future_page, authored_on=today + timedelta(days=5))

        snapshot = SuggestionSourceSnapshot(type_key="blog_page", page_id=source.id, site_id=self.site.id)
        result = get_related_candidates(snapshot, mode="editor_draft", site=self.site)
        self.assertEqual([item.page_id for item in result.candidates], [allowed.id])

        # parent_path 落在嵌套子站内、站外或未对齐 steplen 都必须被拒绝
        for bad_path in (nested_home.path, home_b.path, f"{self.home.path}12"):
            bad_res = get_related_candidates(
                snapshot,
                mode="editor_draft",
                site=self.site,
                parent_path=bad_path,
            )
            self.assertEqual(bad_res.candidates, ())
            self.assertEqual(bad_res.warnings, ("invalid_parent_path",))

    def test_guide_can_be_candidate_for_blog_and_database_error_degrades(self):
        today = timezone.localdate()
        source = self._published_blog(self.column, "BlogSourceForGuide", authored_on=today, tags=(self.shared_tag,))
        self._ensure_document(source, tags=(self.shared_tag,), authored_on=today)
        topic = GuideTopic.objects.create(name=f"Topic-{uuid4().hex[:6]}", slug=f"topic-{uuid4().hex[:6]}")
        guide = GuidePage(
            title="Public Guide Candidate",
            slug=f"guide-{uuid4().hex[:8]}",
            topic=topic,
            authored_on=today,
            body=[("step", {"step_number": "1", "title": "Step 1", "content": "<p>ok</p>"})],
        )
        self.home.add_child(instance=guide)
        guide.tags.add(self.shared_tag)
        guide.save_revision().publish()
        guide.refresh_from_db()
        self._ensure_document(guide, type_key="guide", tags=(self.shared_tag,), authored_on=today)

        snap = SuggestionSourceSnapshot(
            type_key="blog_page",
            page_id=source.id,
            site_id=self.site.id,
            selected_tag_ids=(self.shared_tag.id,),
        )
        result = get_related_candidates(snap, mode="editor_draft", site=self.site)
        self.assertEqual([item.page_id for item in result.candidates], [guide.id])
        self.assertEqual(result.candidates[0].type_key, "guide")

        with patch(
            "discovery.related_candidates.PublishedSearchDocument.objects.filter",
            side_effect=DatabaseError("test related db failure"),
        ):
            degraded = get_related_candidates(snap, mode="editor_draft", site=self.site)
        self.assertEqual(degraded.candidates, ())
        self.assertTrue(degraded.degraded)
        self.assertEqual(degraded.warnings, ("related_query_failed",))

    def test_public_live_rejects_old_revision_and_guide_source_is_disabled(self):
        source = self._published_blog(self.column, "Public source", tags=(self.shared_tag,))
        self._ensure_document(source, tags=(self.shared_tag,))
        stale = SuggestionSourceSnapshot(
            type_key="blog_page",
            page_id=source.id,
            site_id=self.site.id,
        )
        PublishedSearchDocument.objects.filter(page_id=source.id).update(effective_revision_id=99999999)
        result = get_related_candidates(stale, mode="public_live", site=self.site)
        self.assertEqual(result.candidates, ())

        guide_snapshot = SuggestionSourceSnapshot(
            type_key="guide",
            page_id=source.id,
            site_id=self.site.id,
        )
        guide_result = get_related_candidates(guide_snapshot, mode="public_live", site=self.site)
        self.assertEqual(guide_result.candidates, ())

    def test_unknown_mode_and_zero_limit_are_rejected_or_empty(self):
        snapshot = SuggestionSourceSnapshot(type_key="blog_page", site_id=self.site.id)
        with self.assertRaises(ValueError):
            get_related_candidates(snapshot, mode="unknown", site=self.site)
        self.assertEqual(
            get_related_candidates(snapshot, limit=0, site=self.site).candidates,
            (),
        )
