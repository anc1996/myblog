"""Phase 3B PostgreSQL pg_trgm/GIN 隔离验证。"""

from __future__ import annotations

from datetime import date
from unittest import skipUnless
from uuid import uuid4

from django.db import connection
from django.test import TestCase

from discovery.models import PublishedSearchChunk, PublishedSearchDocument


@skipUnless(connection.vendor == "postgresql", "Phase 3B requires PostgreSQL")
class Phase3TrigramSearchTests(TestCase):
    def test_concurrent_trigram_migration_and_index_are_present(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM django_migrations WHERE app = %s AND name = %s",
                ["discovery", "0004_publishedsearchchunk_trgm_gin"],
            )
            self.assertIsNotNone(cursor.fetchone())

            cursor.execute(
                "SELECT indexdef FROM pg_indexes WHERE indexname = %s",
                ["disc_chunk_norm_trgm_gin"],
            )
            row = cursor.fetchone()

        self.assertIsNotNone(row)
        self.assertIn("gin", row[0].lower())
        self.assertIn("gin_trgm_ops", row[0])

    def test_chinese_technical_short_and_zero_match_recall(self):
        document = PublishedSearchDocument.objects.create(
            page_id=uuid4().int % 2_000_000_000,
            document_uuid=uuid4(),
            effective_revision_id=1,
            publication_generation=1,
            type_key="blog_page",
            title="PostgreSQL 检索",
            url_path="/phase3/trgm/",
            authored_on=date(2026, 12, 26),
            summary="",
            root_path="0001",
            depth=1,
        )
        chunk = PublishedSearchChunk.objects.create(
            document=document,
            field_name="body",
            chunk_index=0,
            normalized_text="PostgreSQL GIN 索引支持中文检索和 Django 技术词。",
            char_start=0,
            char_end=32,
        )

        self.assertTrue(PublishedSearchChunk.objects.filter(normalized_text__contains="中文").filter(pk=chunk.pk).exists())
        self.assertTrue(PublishedSearchChunk.objects.filter(normalized_text__contains="Django").filter(pk=chunk.pk).exists())
        self.assertTrue(PublishedSearchChunk.objects.filter(normalized_text__contains="索引").filter(pk=chunk.pk).exists())
        self.assertFalse(PublishedSearchChunk.objects.filter(normalized_text__contains="不存在词").exists())
        # 1-2 字符查询保留原 contains 召回，不依赖 trigram 选择。
        self.assertTrue(PublishedSearchChunk.objects.filter(normalized_text__contains="中").filter(pk=chunk.pk).exists())

    def test_contains_lookup_is_like_and_explain_executes(self):
        query = PublishedSearchChunk.objects.filter(normalized_text__contains="Django")
        sql, params = query.query.sql_with_params()
        self.assertIn("LIKE", sql.upper())
        self.assertIn("%Django%", params)

        plan = query.explain()
        self.assertTrue(plan.strip())

