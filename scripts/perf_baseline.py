#!/usr/bin/env python3
"""隔离的 myblog 性能基线采集器。

本脚本只允许在全新的隔离测试库、Mongo 测试库和 Redis DB 14 中运行。
它不会启动 Web 服务，也不会读取或打印凭据。运行结束时会删除本次创建的
PostgreSQL 测试库和 Mongo 测试库，并只清理本次 Redis 前缀的键。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import resource
import statistics
import sys
import time
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from time import perf_counter
from types import MethodType
from uuid import uuid4


PROJECT_DIR = Path(__file__).resolve().parents[1]
OUTPUT_DIR = PROJECT_DIR / "output" / "perf"
SAFE_DB_PREFIX = "test_myblog_perf_"
SAFE_REDIS_DB = 14
FORBIDDEN_DATABASES = {
    "myblog_dev",
    "myblog_prod",
    "myblog-dev",
    "myblog-prod",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale", choices=("small", "medium", "large"), default="medium")
    parser.add_argument("--tag", default="before")
    parser.add_argument(
        "--iterations",
        type=int,
        default=10,
        help="每个普通场景的测量次数，范围 10..30，默认 10",
    )
    return parser.parse_args()


def build_scale(scale: str) -> dict[str, int]:
    values = {
        "small": {"blogs": 24, "guides": 6, "projects": 4, "extras": 6, "iterations": 10},
        "medium": {"blogs": 120, "guides": 25, "projects": 15, "extras": 15, "iterations": 10},
        "large": {"blogs": 240, "guides": 50, "projects": 30, "extras": 20, "iterations": 15},
    }
    return values[scale].copy()


def set_isolated_environment() -> str:
    stamp = time.strftime("%Y%m%d%H%M%S", time.localtime())
    pid = os.getpid()
    iso_name = f"{SAFE_DB_PREFIX}{stamp}_{pid}"
    if not iso_name.startswith(SAFE_DB_PREFIX):
        raise RuntimeError("isolated database name guard failed")

    # POSTGRES_DB=postgres ensures the initial administrative connection cannot
    # use any application database. create_test_db() creates only iso_name.
    os.environ.update(
        {
            "MYBLOG_ENV_FILE": ".env.test",
            "DJANGO_SETTINGS_MODULE": "myblog.settings.dev",
            "POSTGRES_DB": "postgres",
            "POSTGRES_TEST_DB": iso_name,
            "MONGO_NAME": iso_name,
            "REDIS_DB": str(SAFE_REDIS_DB),
            "REDIS_CACHE_DB": str(SAFE_REDIS_DB),
            "REDIS_KEY_PREFIX": iso_name,
        }
    )
    return iso_name


def require_safe_name(value: object, label: str, iso_name: str) -> None:
    actual = str(value or "").strip()
    if actual != iso_name or not actual.startswith(SAFE_DB_PREFIX):
        raise RuntimeError(f"{label} is not isolated")


def require_safe_redis(settings_obj) -> None:
    raw_db = str(os.environ.get("REDIS_DB", "")).strip()
    if raw_db != str(SAFE_REDIS_DB):
        raise RuntimeError("REDIS_DB is not 14")
    cache = settings_obj.CACHES.get("default", {})
    location = str(cache.get("LOCATION", ""))
    match = re.search(r"/(\d+)(?:$|[?])", location)
    if not match or int(match.group(1)) != SAFE_REDIS_DB:
        raise RuntimeError("Django cache is not connected to Redis DB 14")
    if str(getattr(settings_obj, "REDIS_KEY_PREFIX", "")) != os.environ["REDIS_KEY_PREFIX"]:
        raise RuntimeError("Redis key prefix was not forced")


def safe_database_name(connection) -> str:
    name = str(connection.settings_dict.get("NAME", "") or "")
    if name.lower() in FORBIDDEN_DATABASES or "6060" in name:
        raise RuntimeError("refusing a forbidden PostgreSQL database")
    return name


@contextmanager
def timed_sql(connection):
    """Collect Django SQL query count and query timing for one operation."""
    from django.test.utils import CaptureQueriesContext

    # The Django connection keeps a bounded ring buffer. The dataset build can
    # fill it before measurements start; clearing only this in-process log
    # prevents CaptureQueriesContext from slicing against stale entries.
    connection.queries_log.clear()
    with CaptureQueriesContext(connection) as captured:
        yield captured


class MongoCallCounter:
    def __init__(self) -> None:
        self.find_calls = 0
        self.find_one_calls = 0

    @contextmanager
    def patch(self):
        from pymongo.collection import Collection

        old_find = Collection.find
        old_find_one = Collection.find_one

        def counted_find(collection, *args, **kwargs):
            self.find_calls += 1
            return old_find(collection, *args, **kwargs)

        def counted_find_one(collection, *args, **kwargs):
            self.find_one_calls += 1
            return old_find_one(collection, *args, **kwargs)

        Collection.find = counted_find
        Collection.find_one = counted_find_one
        try:
            yield self
        finally:
            Collection.find = old_find
            Collection.find_one = old_find_one


@contextmanager
def cache_hit_counter():
    from django.core.cache import cache

    backend = getattr(cache, "_cache", None)
    if backend is None or not hasattr(backend, "get"):
        yield {"hits": 0, "gets": 0}
        return

    counts = {"hits": 0, "gets": 0}
    original = backend.get

    def counted_get(self, key, default=None, version=None):
        counts["gets"] += 1
        value = original(key, default)
        if value is not None:
            counts["hits"] += 1
        return value

    backend.get = MethodType(counted_get, backend)
    try:
        yield counts
    finally:
        backend.get = original


def current_rss_kb() -> int:
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def sql_time_ms(captured) -> float:
    total = 0.0
    for item in captured.captured_queries:
        try:
            total += float(item.get("time", 0) or 0) * 1000
        except (TypeError, ValueError):
            pass
    return round(total, 3)


def sql_fingerprint(sql: str) -> str:
    clean = re.sub(r"\s+", " ", str(sql or "")).strip()
    clean = re.sub(r"'[^']*'", "'?'", clean)
    return clean[:2000]


def record_sql_top(sql_rows: list[dict], captured) -> None:
    for item in captured.captured_queries:
        try:
            duration = float(item.get("time", 0) or 0) * 1000
        except (TypeError, ValueError):
            duration = 0.0
        sql_rows.append(
            {
                "time_ms": round(duration, 3),
                "sql": sql_fingerprint(item.get("sql", "")),
            }
        )


def response_bytes(response) -> int:
    try:
        return len(response.content)
    except Exception:
        return 0


def response_status(response) -> int:
    return int(getattr(response, "status_code", 0) or 0)


def request_once(client, path: str, *, sql_rows: list[dict]) -> dict:
    from django.db import connection

    rss_before = current_rss_kb()
    mongo = MongoCallCounter()
    with cache_hit_counter() as redis_counts, mongo.patch(), timed_sql(connection) as captured:
        started = perf_counter()
        response = client.get(path, HTTP_HOST="testserver")
        elapsed_ms = (perf_counter() - started) * 1000
    rss_after = current_rss_kb()
    record_sql_top(sql_rows, captured)
    header_cache = str(response.headers.get("X-Cache", "")).upper()
    return {
        "elapsed_ms": round(elapsed_ms, 3),
        "sql_count": len(captured.captured_queries),
        "sql_time_ms": sql_time_ms(captured),
        "mongo_find_calls": mongo.find_calls + mongo.find_one_calls,
        "redis_hits": int(redis_counts["hits"]),
        "resp_bytes": response_bytes(response),
        "rss_delta_kb": max(0, rss_after - rss_before),
        "status_code": response_status(response),
        "x_cache": header_cache or None,
    }


def summarize_samples(name: str, path: str, samples: list[dict]) -> dict:
    elapsed = [float(item["elapsed_ms"]) for item in samples]
    sql_counts = [int(item["sql_count"]) for item in samples]
    sql_times = [float(item["sql_time_ms"]) for item in samples]
    mongo_counts = [int(item["mongo_find_calls"]) for item in samples]
    redis_hits = [int(item["redis_hits"]) for item in samples]
    resp_bytes = [int(item["resp_bytes"]) for item in samples]
    rss_delta = [int(item["rss_delta_kb"]) for item in samples]
    statuses = sorted({int(item["status_code"]) for item in samples})
    return {
        "name": name,
        "path": path,
        "samples": len(samples),
        "p50_ms": round(statistics.median(elapsed), 3),
        "p95_ms": round(sorted(elapsed)[max(0, min(len(elapsed) - 1, int(len(elapsed) * 0.95) - 1))], 3),
        "max_ms": round(max(elapsed), 3),
        "mean_ms": round(statistics.mean(elapsed), 3),
        "sql_count": round(statistics.mean(sql_counts), 2),
        "sql_time_ms": round(statistics.mean(sql_times), 3),
        "mongo_find_calls": round(statistics.mean(mongo_counts), 2),
        "redis_hits": sum(redis_hits),
        "resp_bytes": round(statistics.mean(resp_bytes), 2),
        "rss_delta_kb": max(rss_delta) if rss_delta else 0,
        "status_code": statuses[0] if len(statuses) == 1 else statuses,
        "sample_details": samples,
    }


def measure_http_scenario(client, name: str, path: str, iterations: int, sql_rows: list[dict]) -> dict:
    for _ in range(1):
        request_once(client, path, sql_rows=[])
    samples = [request_once(client, path, sql_rows=sql_rows) for _ in range(iterations)]
    return summarize_samples(name, path, samples)


def measure_cold_warm(
    client,
    name: str,
    path: str,
    iterations: int,
    sql_rows: list[dict],
    *,
    cache_clear,
) -> dict:
    cache_clear()
    cold = request_once(client, path, sql_rows=sql_rows)
    warm_samples = [request_once(client, path, sql_rows=sql_rows) for _ in range(iterations)]
    return {
        "name": name,
        "path": path,
        "cold": cold,
        "warm": summarize_samples(f"{name}.warm", path, warm_samples),
    }


def publish(page, *, user=None):
    revision = page.save_revision(user=user)
    revision.publish(user=user)
    page.refresh_from_db()
    return page


def build_blog_body(long: bool) -> list:
    if not long:
        return [("markdown", "PostgreSQL 性能基线短文：查询、缓存与页面渲染。")]
    rows = [
        [{"value": "指标", "header": True}, {"value": "基线", "header": True}, {"value": "目标", "header": True}],
        [{"value": "p95", "header": False}, {"value": "250ms", "header": False}, {"value": "150ms", "header": False}],
        [{"value": "SQL", "header": False}, {"value": "42", "header": False}, {"value": "25", "header": False}],
    ]
    table_data = json.dumps({"rows": rows}, ensure_ascii=False)
    long_markdown = (
        "## PostgreSQL Wagtail 性能基线\n\n"
        + ("这是用于性能基线的中文长段落，覆盖正文抽取、搜索分块、详情呈现与缓存路径。 " * 45)
        + "\n\n> **答案与解析**\n> 这里保留引用折叠块，便于模拟真实学习文章。\n\n"
        + "$$ latency = p95(request) - p50(request) $$\n\n"
        + "```sql\nSELECT page_id, authored_on FROM discovery_publishedsearchdocument;\n```\n"
    )
    return [
        ("markdown", long_markdown),
        ("code", {"title": "baseline.sql", "language": "sql", "code": "SELECT COUNT(*) FROM wagtailcore_page;", "mode": "display"}),
        ("table", {"caption": "性能指标表", "has_header_row": True, "has_header_col": False, "alignment": "center", "table_data": table_data}),
        ("mermaid", {"title": "请求路径", "diagram_code": "flowchart LR\nA[Request] --> B[PostgreSQL]\nB --> C[HTML]", "theme": "follow-site"}),
        ("rich_text", "<p><strong>复杂正文</strong>同时包含引用、公式和多个结构段落。</p>"),
    ]


def create_dataset(scale: dict[str, int]) -> dict:
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from django.db import transaction
    from django.utils import timezone
    from wagtail.coreutils import get_supported_content_language_variant
    from wagtail.models import Collection, Page, PageViewRestriction, Site
    from blog.models import BlogIndexPage, BlogPage
    from comments.models import Comment, CommentVersion
    from content_lifecycle.recycle import RecycleService
    from discovery.models import ContentDiscoveryEpoch
    from guides.models import GuideIndexPage, GuidePage, GuideTopic
    from home.models import HomePage
    from people.models import Person
    from portfolio.models import PortfolioIndexPage, ProjectPage
    from analytics.models import PageAnalyticsDaily, PageAnalyticsTotal, ScopeAnalyticsDaily

    User = get_user_model()
    today = timezone.localdate()
    Locale = __import__("wagtail.models", fromlist=["Locale"]).Locale
    Locale.objects.get_or_create(language_code=get_supported_content_language_variant(settings.LANGUAGE_CODE))
    if Collection.get_first_root_node() is None:
        Collection.add_root(name="Root")
    root = Page.get_first_root_node() or Page.add_root(title="Root")
    home = HomePage.objects.first()
    if home is None:
        home = HomePage(title="性能基线首页", slug=f"perf-home-{uuid4().hex[:8]}")
        root.add_child(instance=home)
        publish(home)
    else:
        home = home.specific
    site = Site.objects.filter(is_default_site=True).first()
    if site is None:
        site = Site.objects.create(hostname="testserver", port=80, root_page=home, is_default_site=True, site_name="perf")
    else:
        site.hostname = "testserver"
        site.port = 80
        site.root_page = home
        site.save(update_fields=["hostname", "port", "root_page"])
    Site.clear_site_root_paths_cache()

    authors = [Person.objects.create(name=f"性能作者 {idx + 1}", bio="性能基线作者简介。") for idx in range(6)]
    tag_names = [f"性能标签{idx + 1}" for idx in range(20)]
    topics = [
        GuideTopic.objects.create(name="数据库与检索", slug=f"perf-db-{uuid4().hex[:8]}"),
        GuideTopic.objects.create(name="Wagtail 页面", slug=f"perf-wagtail-{uuid4().hex[:8]}"),
    ]

    def new_index(model, parent, title, slug, **attrs):
        obj = model(title=title, slug=slug, **attrs)
        parent.add_child(instance=obj)
        return publish(obj)

    blog_indexes = [
        new_index(BlogIndexPage, home, "性能博客标准栏目", f"perf-blog-standard-{uuid4().hex[:8]}"),
        new_index(BlogIndexPage, home, "性能博客学习目录", f"perf-blog-study-{uuid4().hex[:8]}", listing_mode="study_toc", default_sort_mode="tree_asc"),
        new_index(BlogIndexPage, home, "性能博客资料索引", f"perf-blog-reference-{uuid4().hex[:8]}", listing_mode="reference_index"),
    ]
    secondary_indexes = [
        new_index(BlogIndexPage, blog_indexes[0], "性能博客子专栏一", f"perf-blog-sub-1-{uuid4().hex[:8]}"),
        new_index(BlogIndexPage, blog_indexes[1], "性能博客子专栏二", f"perf-blog-sub-2-{uuid4().hex[:8]}"),
    ]
    guide_indexes = [
        new_index(GuideIndexPage, home, "性能指南一", f"perf-guide-1-{uuid4().hex[:8]}", intro="数据库与 Wagtail 性能指南。"),
        new_index(GuideIndexPage, home, "性能指南二", f"perf-guide-2-{uuid4().hex[:8]}", intro="隔离环境性能指南。"),
    ]
    portfolio_index = new_index(PortfolioIndexPage, home, "性能项目大厅", f"perf-portfolio-{uuid4().hex[:8]}", intro="性能项目基线。")

    rich_page = None
    plain_page = None
    blog_parents = blog_indexes + secondary_indexes
    blog_pages = []
    for idx in range(scale["blogs"]):
        parent = blog_parents[idx % len(blog_parents)]
        page = BlogPage(
            title=f"PostgreSQL 性能文章 {idx + 1}",
            slug=f"perf-blog-{idx + 1}-{uuid4().hex[:8]}",
            authored_on=today - timedelta(days=idx),
            search_description="PostgreSQL Wagtail 性能 基线 中文检索关键词",
        )
        parent.add_child(instance=page)
        page.intro = [("markdown", "性能基线文章简介。")]
        page.body = build_blog_body(idx == 0)
        page.authors.create(person=authors[idx % len(authors)], role="primary_author", sort_order=0)
        page.authors.create(person=authors[(idx + 1) % len(authors)], role="reviewer", sort_order=1)
        page.tags.add(tag_names[idx % len(tag_names)], tag_names[(idx + 3) % len(tag_names)])
        publish(page)
        blog_pages.append(page)
        if rich_page is None:
            rich_page = page
        elif plain_page is None:
            plain_page = page

    guide_pages = []
    for idx in range(scale["guides"]):
        parent = guide_indexes[idx % len(guide_indexes)]
        page = GuidePage(
            title=f"PostgreSQL 实操指南 {idx + 1}",
            slug=f"perf-guide-page-{idx + 1}-{uuid4().hex[:8]}",
            authored_on=today - timedelta(days=idx),
            topic=topics[idx % len(topics)],
            difficulty="intermediate",
            estimated_minutes=15 + idx,
            summary="性能、检索与页面缓存指南摘要。",
            body=[("step", {"step_number": "1", "title": "准备隔离环境", "content": "使用 PostgreSQL、MongoDB 与 Redis 隔离资源。"})],
        )
        parent.add_child(instance=page)
        page.authors.create(person=authors[idx % len(authors)], role="primary_author", sort_order=0)
        page.tags.add(tag_names[(idx + 5) % len(tag_names)])
        publish(page)
        guide_pages.append(page)

    project_pages = []
    for idx in range(scale["projects"]):
        page = ProjectPage(
            title=f"myblog 性能项目 {idx + 1}",
            slug=f"perf-project-{idx + 1}-{uuid4().hex[:8]}",
            authored_on=today - timedelta(days=idx),
            summary="隔离性能基线项目摘要。",
            project_status="maintained",
            primary_language="Python",
            star_count=idx * 10,
            repo_url="https://github.com/anc1996/myblog",
        )
        portfolio_index.add_child(instance=page)
        page.body = [("markdown", "项目性能说明 PostgreSQL Wagtail Redis MongoDB。")]
        page.authors.create(person=authors[idx % len(authors)], role="架构设计与主研发", sort_order=0)
        page.tags.add(tag_names[(idx + 9) % len(tag_names)])
        publish(page)
        project_pages.append(page)

    draft_pages = []
    restricted_pages = []
    recycled_pages = []
    alias_pages = []
    extra_total = scale["extras"]
    draft_count = max(1, extra_total // 4)
    restricted_count = max(1, extra_total // 4)
    recycled_count = max(1, extra_total // 4)
    alias_count = max(1, extra_total - draft_count - restricted_count - recycled_count)
    for idx in range(draft_count):
        page = BlogPage(title=f"性能草稿 {idx + 1}", slug=f"perf-draft-{idx + 1}-{uuid4().hex[:8]}", body=build_blog_body(False))
        blog_indexes[0].add_child(instance=page)
        page.save_revision()
        draft_pages.append(page)
    for idx in range(restricted_count):
        page = BlogPage(title=f"性能受限页 {idx + 1}", slug=f"perf-restricted-{idx + 1}-{uuid4().hex[:8]}", body=build_blog_body(False))
        blog_indexes[0].add_child(instance=page)
        publish(page)
        PageViewRestriction.objects.create(page=page, restriction_type=PageViewRestriction.LOGIN)
        restricted_pages.append(page)
    for idx in range(recycled_count):
        page = BlogPage(title=f"性能回收页 {idx + 1}", slug=f"perf-recycled-{idx + 1}-{uuid4().hex[:8]}", body=build_blog_body(False))
        blog_indexes[0].add_child(instance=page)
        publish(page)
        RecycleService.recycle_page_or_subtree(page, system_authorized=True)
        recycled_pages.append(page)
    for idx in range(alias_count):
        source = blog_pages[(idx + 7) % len(blog_pages)]
        alias = source.create_alias(parent=blog_indexes[2], update_slug=f"perf-alias-{idx + 1}-{uuid4().hex[:8]}")
        alias_pages.append(alias)

    # Comments, analytics rows and scope buckets are intentionally small. They
    # exercise the detail badges and settlement/display reads without creating a
    # second application-specific fixture framework.
    commenter = User.objects.create_user(username=f"perf-user-{uuid4().hex[:8]}", password="not-used")
    for page in (rich_page, plain_page, guide_pages[0], project_pages[0]):
        comment = Comment.objects.create(
            page=page,
            page_document_uuid=page.document_uuid,
            page_title_snapshot=page.title,
            author=commenter,
            author_subject_key=f"user:{commenter.pk}",
            guest_name="",
            status="active",
            is_publicly_visible=True,
        )
        version = CommentVersion.objects.create(
            comment=comment,
            version_number=1,
            raw_content="这是一条性能基线评论。",
            safe_html="<p>这是一条性能基线评论。</p>",
            status="approved",
        )
        comment.latest_version = version
        comment.approved_version = version
        comment.save(update_fields=["latest_version", "approved_version"])

    for page in (rich_page, plain_page, guide_pages[0], project_pages[0]):
        revision_id = int(page.live_revision_id or 0)
        PageAnalyticsDaily.objects.create(
            site=site,
            page=page,
            stat_date=today,
            live_revision_id=revision_id,
            type_key="blog_page" if isinstance(page, BlogPage) else "guide" if isinstance(page, GuidePage) else "project",
            column_page_id=page.get_parent().id if page.get_parent() else None,
            pv=20,
            daily_uv=8,
            measurable_views=12,
            valid_views=10,
            completed_views=6,
            total_active_seconds=420,
            organic_pv=8,
        )
        PageAnalyticsTotal.objects.create(site=site, page=page, total_pv=20, total_visitor_days=8, total_valid_views=10, total_completed_views=6)
    ScopeAnalyticsDaily.objects.create(site=site, stat_date=today, scope_kind="site", scope_key="all", pv=100, daily_uv=40)
    ContentDiscoveryEpoch.get_current_epoch()
    Site.clear_site_root_paths_cache()

    return {
        "site_id": site.id,
        "home_url": "/",
        "blog_index_urls": [str(item.url) for item in blog_indexes],
        "study_toc_url": str(blog_indexes[1].url),
        "rich_url": str(rich_page.url),
        "plain_url": str(plain_page.url),
        "author_slug": authors[0].slug,
        "common_query": "PostgreSQL",
        "multi_query": "PostgreSQL 性能",
        "counts": {
            "blog_indexes": len(blog_indexes),
            "guide_indexes": len(guide_indexes),
            "portfolio_indexes": 1,
            "secondary_indexes": len(secondary_indexes),
            "published_blogs": len(blog_pages),
            "published_guides": len(guide_pages),
            "published_projects": len(project_pages),
            "drafts": len(draft_pages),
            "restricted": len(restricted_pages),
            "recycled": len(recycled_pages),
            "aliases": len(alias_pages),
            "people": len(authors),
            "tags": 20,
        },
    }


def cache_clear_isolated():
    from django.core.cache import cache

    backend = getattr(cache, "_cache", None)
    raw_client = backend.get_client(write=True) if backend is not None and hasattr(backend, "get_client") else None
    if raw_client is None:
        return
    db = int(raw_client.connection_pool.connection_kwargs.get("db", -1))
    if db != SAFE_REDIS_DB:
        raise RuntimeError("refusing isolated cache clear outside Redis DB 14")
    prefix = str(os.environ.get("REDIS_KEY_PREFIX", "")).strip()
    if not prefix.startswith(SAFE_DB_PREFIX):
        raise RuntimeError("refusing isolated cache clear with unsafe prefix")
    cursor = 0
    while True:
        cursor, keys = raw_client.scan(cursor=cursor, match=f"{prefix}:*", count=200)
        if keys:
            raw_client.delete(*keys)
        if cursor == 0:
            break


def run_explain(search_path: str) -> dict | None:
    from django.db import connection

    client = __import__("django.test", fromlist=["Client"]).Client(HTTP_HOST="testserver")
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as captured:
        response = client.get(search_path, HTTP_HOST="testserver")
        _ = response.content
    candidate = None
    for item in captured.captured_queries:
        sql = str(item.get("sql", "")).strip()
        if not re.match(r"^(SELECT|WITH)\b", sql, re.IGNORECASE):
            continue
        if "discovery_publishedsearchdocument" in sql.lower():
            candidate = sql
            break
    if not candidate:
        return {"status": "not_captured", "status_code": response.status_code}
    if ";" in candidate.rstrip(";") or " 6060" in candidate:
        return {"status": "refused_sql_guard"}
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {candidate}")
            row = cursor.fetchone()
        return {"status": "ok", "plan": row[0] if row else None}
    except Exception as exc:
        return {"status": "error", "error_type": type(exc).__name__}


def run_measurements(dataset: dict, iterations: int) -> tuple[list[dict], list[dict], dict | None]:
    from django.test import Client, RequestFactory
    from django.db import connection
    from content_blocks.rendering import detail as detail_rendering
    from content_lifecycle.public_access import get_public_blocked_page_ids
    from wagtail.models import Page

    client = Client(HTTP_HOST="testserver")
    sql_rows: list[dict] = []
    scenarios: list[dict] = []
    scenarios.append(measure_http_scenario(client, "home_page", "/", iterations, sql_rows))
    scenarios.append(measure_http_scenario(client, "blog_index_standard", dataset["blog_index_urls"][0], iterations, sql_rows))
    scenarios.append(measure_http_scenario(client, "blog_index_study_toc", dataset["study_toc_url"], iterations, sql_rows))
    search_a = f"/search/?query={dataset['common_query']}"
    search_bc = f"/search/?query={dataset['multi_query']}&secondary=words&expand=auto"
    scenarios.append(measure_http_scenario(client, "search_mode_a_single", search_a, iterations, sql_rows))
    scenarios.append(measure_http_scenario(client, "search_mode_bc_multi", search_bc, iterations, sql_rows))
    scenarios.append(
        measure_cold_warm(
            client,
            "api_search_cold_and_warm",
            f"/api/v1/search/?query={dataset['common_query']}",
            iterations,
            sql_rows,
            cache_clear=cache_clear_isolated,
        )
    )
    scenarios.append(
        measure_cold_warm(
            client,
            "api_posts_cold_and_warm",
            "/api/v1/posts/?page=1",
            iterations,
            sql_rows,
            cache_clear=cache_clear_isolated,
        )
    )
    scenarios.append(
        measure_http_scenario(
            client,
            "author_detail_with_keyword",
            f"/authors/{dataset['author_slug']}/?q={dataset['common_query']}",
            iterations,
            sql_rows,
        )
    )

    detail_samples = []
    detail_cpu = []
    for label, path in (("rich", dataset["rich_url"]), ("plain", dataset["plain_url"])):
        cache_clear_isolated()
        for phase, sample_count in (("cold", 1), ("warm", iterations)):
            if phase == "warm":
                for _ in range(1):
                    client.get(path, HTTP_HOST="testserver")
            for _ in range(sample_count):
                mongo = MongoCallCounter()
                rss_before = current_rss_kb()
                with cache_hit_counter() as redis_counts, mongo.patch(), timed_sql(connection) as captured:
                    original_detail = detail_rendering.build_detail_presentation

                    def timed_detail(*args, **kwargs):
                        started = perf_counter()
                        result = original_detail(*args, **kwargs)
                        detail_cpu.append(
                            {
                                "kind": label,
                                "phase": phase,
                                "cpu_ms": round((perf_counter() - started) * 1000, 3),
                            }
                        )
                        return result

                    detail_rendering.build_detail_presentation = timed_detail
                    try:
                        started = perf_counter()
                        response = client.get(path, HTTP_HOST="testserver")
                        _ = response.content
                        elapsed_ms = (perf_counter() - started) * 1000
                    finally:
                        detail_rendering.build_detail_presentation = original_detail
                rss_after = current_rss_kb()
                record_sql_top(sql_rows, captured)
                html = response.content.decode("utf-8", errors="replace")
                detail_samples.append(
                    {
                        "kind": label,
                        "phase": phase,
                        "elapsed_ms": round(elapsed_ms, 3),
                        "sql_count": len(captured.captured_queries),
                        "sql_time_ms": sql_time_ms(captured),
                        "mongo_find_calls": mongo.find_calls + mongo.find_one_calls,
                        "redis_hits": int(redis_counts["hits"]),
                        "resp_bytes": len(response.content),
                        "rss_delta_kb": max(0, rss_after - rss_before),
                        "status_code": response.status_code,
                        "stylesheet_links": len(re.findall(r"<link\b[^>]+rel=[\"']stylesheet[\"']", html, re.IGNORECASE)),
                        "script_tags": len(re.findall(r"<script\b", html, re.IGNORECASE)),
                    }
                )
    for kind in ("rich", "plain"):
        samples = [item for item in detail_samples if item["kind"] == kind]
        summary = summarize_samples(f"blog_detail_{kind}", dataset[f"{kind}_url"], samples)
        summary["render_cpu_ms_mean"] = round(statistics.mean(item["cpu_ms"] for item in detail_cpu if item["kind"] == kind), 3)
        summary["cold"] = summarize_samples(
            f"blog_detail_{kind}.cold",
            dataset[f"{kind}_url"],
            [item for item in samples if item["phase"] == "cold"],
        )
        summary["warm"] = summarize_samples(
            f"blog_detail_{kind}.warm",
            dataset[f"{kind}_url"],
            [item for item in samples if item["phase"] == "warm"],
        )
        summary["render_cpu_ms_cold"] = round(
            statistics.mean(item["cpu_ms"] for item in detail_cpu if item["kind"] == kind and item["phase"] == "cold"),
            3,
        )
        summary["render_cpu_ms_warm"] = round(
            statistics.mean(item["cpu_ms"] for item in detail_cpu if item["kind"] == kind and item["phase"] == "warm"),
            3,
        )
        summary["stylesheet_links"] = sorted({item["stylesheet_links"] for item in samples})
        summary["script_tags"] = sorted({item["script_tags"] for item in samples})
        scenarios.append(summary)

    page_rows = list(Page.objects.filter(live=True).values_list("id", "path")[:120])
    micro_samples = []
    for _ in range(max(iterations, 10)):
        rss_before = current_rss_kb()
        with timed_sql(connection) as captured:
            started = perf_counter()
            blocked = get_public_blocked_page_ids(page_rows)
            elapsed_ms = (perf_counter() - started) * 1000
        rss_after = current_rss_kb()
        record_sql_top(sql_rows, captured)
        micro_samples.append(
            {
                "elapsed_ms": round(elapsed_ms, 3),
                "sql_count": len(captured.captured_queries),
                "sql_time_ms": sql_time_ms(captured),
                "mongo_find_calls": 0,
                "redis_hits": 0,
                "resp_bytes": 0,
                "rss_delta_kb": max(0, rss_after - rss_before),
                "status_code": 200,
                "blocked_count": len(blocked),
            }
        )
    scenarios.append(summarize_samples("public_access_filter_micro", "internal://public_access", micro_samples))
    explain = run_explain(search_a)
    return scenarios, sql_rows, explain


def cleanup(iso_name: str, *, test_db_created: bool, old_database_name: str | None) -> dict:
    result = {"postgres_test_db_dropped": False, "mongo_test_db_dropped": False, "redis_keys_deleted": 0, "errors": []}
    try:
        from django.core.cache import cache

        backend = getattr(cache, "_cache", None)
        raw_client = backend.get_client(write=True) if backend is not None and hasattr(backend, "get_client") else None
        if raw_client is not None:
            db = int(raw_client.connection_pool.connection_kwargs.get("db", -1))
            if db != SAFE_REDIS_DB:
                raise RuntimeError("refusing Redis cleanup outside DB 14")
            cursor = 0
            pattern = f"{iso_name}:*"
            while True:
                cursor, keys = raw_client.scan(cursor=cursor, match=pattern, count=200)
                if keys:
                    result["redis_keys_deleted"] += int(raw_client.delete(*keys))
                if cursor == 0:
                    break
    except Exception as exc:
        result["errors"].append(f"redis:{type(exc).__name__}")

    try:
        from external_content.store import MongoContentStore

        client = MongoContentStore._shared_client
        if client is not None:
            if not iso_name.startswith(SAFE_DB_PREFIX):
                raise RuntimeError("refusing Mongo cleanup for an unsafe database")
            client.drop_database(iso_name)
            result["mongo_test_db_dropped"] = True
    except Exception as exc:
        result["errors"].append(f"mongo:{type(exc).__name__}")

    if test_db_created:
        try:
            from django.db import connection

            connection.close()
            connection.creation.destroy_test_db(old_database_name, verbosity=0)
            result["postgres_test_db_dropped"] = True
        except Exception as exc:
            result["errors"].append(f"postgres:{type(exc).__name__}")
    return result


def main() -> int:
    args = parse_args()
    if not 10 <= args.iterations <= 30:
        raise SystemExit("--iterations 必须在 10..30 之间")
    scale = build_scale(args.scale)
    iterations = args.iterations if args.iterations else scale["iterations"]
    iso_name = set_isolated_environment()
    test_db_created = False
    old_database_name: str | None = None
    output_path = OUTPUT_DIR / f"baseline_{args.tag}.json"
    started_at = time.time()
    payload: dict = {
        "schema_version": 1,
        "tag": args.tag,
        "scale": args.scale,
        "iso_name": iso_name,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "status": "running",
    }
    try:
        sys.path.insert(0, str(PROJECT_DIR))
        import django

        django.setup()
        from django.conf import settings
        from django.db import connection

        require_safe_name(os.environ.get("POSTGRES_TEST_DB"), "POSTGRES_TEST_DB", iso_name)
        require_safe_name(settings.DATABASES["default"]["TEST"]["NAME"], "Django TEST NAME", iso_name)
        require_safe_name(settings.MONGO_SETTINGS["DATABASE"], "Mongo database", iso_name)
        if safe_database_name(connection) != "postgres":
            raise RuntimeError("initial PostgreSQL connection is not the safe postgres maintenance database")
        require_safe_redis(settings)

        old_database_name = connection.creation.create_test_db(verbosity=0, autoclobber=True)
        test_db_created = True
        require_safe_name(connection.settings_dict["NAME"], "active PostgreSQL database", iso_name)
        require_safe_redis(settings)

        dataset_started = perf_counter()
        dataset = create_dataset(scale)
        dataset_elapsed = round((perf_counter() - dataset_started) * 1000, 3)
        scenarios, sql_rows, explain = run_measurements(dataset, iterations)
        payload.update(
            {
                "status": "complete",
                "dataset_seconds": round(dataset_elapsed / 1000, 3),
                "dataset": dataset,
                "scenarios": scenarios,
                "sql_top5": sorted(sql_rows, key=lambda item: item["time_ms"], reverse=True)[:5],
                "mongo_top5": sorted(
                    [
                        {
                            "scenario": scenario["name"],
                            "mongo_find_calls": scenario.get("mongo_find_calls", 0),
                        }
                        for scenario in scenarios
                    ],
                    key=lambda item: item["mongo_find_calls"],
                    reverse=True,
                )[:5],
                "explain_search_mode_a": explain,
            }
        )
    except Exception as exc:
        payload.update({"status": "failed", "error_type": type(exc).__name__})
        raise
    finally:
        cleanup_result = cleanup(
            iso_name,
            test_db_created=test_db_created,
            old_database_name=old_database_name,
        )
        payload["cleanup"] = cleanup_result
        payload["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        payload["elapsed_seconds"] = round(time.time() - started_at, 3)
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        print(f"baseline_json={output_path}")
        print(f"status={payload.get('status')}")
        print(f"cleanup_postgres={cleanup_result.get('postgres_test_db_dropped')}")
        print(f"cleanup_mongo={cleanup_result.get('mongo_test_db_dropped')}")
        print(f"cleanup_redis_keys={cleanup_result.get('redis_keys_deleted')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
