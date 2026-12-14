"""UX-03 首页展示契约回归测试。"""

import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from wagtail.models import Page, Site

from analytics.curation import approve_recommendation, nominate_recommendation
from blog.models import BlogPage
from home.models import HomePage, resolve_display_summary
from home.templatetags.home_tags import get_home_quick_links


class DisplaySummaryTests(SimpleTestCase):
    def test_only_matching_titles_are_hidden(self):
        cases = [
            ("工程 实践", "\t《  工程 \n\t实践！？ 》\t", ""),
            ('"Hello world"', " (Hello\tworld.)  ", ""),
            ("C++", " C ", "C"),
            ("C", " C++ ", "C++"),
            ("C#", " C ", "C"),
            ("工程实践", "工程，实践。", "工程，实践。"),
            ("工程实践", "  保留标点，  和原空白！\n  ", "保留标点，  和原空白！"),
            ("标题", "", ""),
            ("标题", None, ""),
            ("标题", " \t\n", ""),
            (None, " 有用的简介 ", "有用的简介"),
        ]
        for title, summary, expected in cases:
            with self.subTest(title=title, summary=summary):
                self.assertEqual(resolve_display_summary(title, summary), expected)


class HomeQuickLinksTests(TestCase):
    def test_configured_links_win_then_public_root_directory_fills_up_to_four(self):
        items = [
            {"label": "首页", "url": "/"},
            {"label": "未配置链接", "url": " "},
            {"label": "后台自定义文章入口", "url": "/articles"},
            {"label": "重复文章入口", "url": "/articles/"},
            {"label": "站外链接", "url": "https://example.org/learn/", "is_external": True},
        ]
        directory = [
            {"title": "文章栏目", "url": "/articles/", "children": [
                {"title": "子栏目不补入", "url": "/articles/child/"},
            ]},
            {"title": "指南栏目", "url": "/guides/"},
            {"title": "重复指南栏目", "url": "/guides"},
            {"title": "项目栏目", "url": "/projects/"},
            {"title": "超出上限", "url": "/other/"},
        ]
        expected = [
            {"label": "后台自定义文章入口", "url": "/articles", "is_external": False},
            {"label": "站外链接", "url": "https://example.org/learn/", "is_external": True},
            {"label": "指南栏目", "url": "/guides/", "is_external": False},
            {"label": "项目栏目", "url": "/projects/", "is_external": False},
        ]
        wrapped = {
            "nav_items": items + [{"label": "带前缀的站点首页", "url": "/site/"}],
            "home_url": "/site",
        }
        for navigation_data in (wrapped, items):
            with self.subTest(navigation_data=navigation_data), self.assertNumQueries(0):
                self.assertEqual(get_home_quick_links(navigation_data, directory), expected)
                self.assertEqual(get_home_quick_links(navigation_data, directory, limit=1), expected[:1])

        fixture = Template(
            "{% load home_tags %}{% get_home_quick_links nav directory as links %}"
            "{{ links|length }}:{{ links.0.label }}"
        )
        with self.assertNumQueries(0):
            self.assertEqual(
                fixture.render(Context({"nav": wrapped, "directory": directory})),
                "4:后台自定义文章入口",
            )
            self.assertEqual(get_home_quick_links(None, []), [])
            self.assertEqual(get_home_quick_links(wrapped, directory, limit=0), [])


@override_settings(ALLOWED_HOSTS=["ux03.example.test"])
class HomeExperienceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        root = Page.get_first_root_node() or Page.add_root(title="Root")
        cls.home = HomePage(title="UX-03 首页", slug="ux03-home")
        root.add_child(instance=cls.home)
        cls.home.save_revision().publish()
        cls.site = Site.objects.create(hostname="ux03.example.test", port=80, root_page=cls.home)
        Site.clear_site_root_paths_cache()
        cls.addClassCleanup(Site.clear_site_root_paths_cache)

    def _publish_post(self, slug, title, **kwargs):
        post = BlogPage(title=title, slug=slug, **kwargs)
        self.home.add_child(instance=post)
        post.save_revision().publish()
        post.refresh_from_db()
        return post

    def _get_home(self):
        response = self.client.get("/", HTTP_HOST=self.site.hostname)
        self.assertEqual(response.status_code, 200)
        return response

    def _assert_analytics_link(self, html, post):
        self.assertRegex(
            html,
            rf'<a\b(?=[^>]*\bdata-analytics-card="{post.pk}")'
            r'(?=[^>]*\bdata-analytics-type="blog_page")[^>]*>',
        )

    def test_featured_zero_to_four_uses_only_approved_items(self):
        editor = get_user_model().objects.create_superuser(
            username="ux03-editor", email="ux03@example.test", password="test-password"
        )
        duplicate_summary = "《 学习  计划！ 》"
        posts = [
            self._publish_post("ux03-plan", "学习 计划", search_description=duplicate_summary),
            self._publish_post("ux03-language", "C", search_description="C++"),
            self._publish_post("ux03-empty", "留空的精选简介"),
            self._publish_post("ux03-note", "第四条精选文章"),
        ]
        pending = [nominate_recommendation(self.site, post, "home_carousel", editor) for post in posts]

        for count in range(5):
            with self.subTest(approved=count):
                if count:
                    rec = pending[count - 1]
                    approve_recommendation(rec.pk, editor, expected_version=rec.version)
                response = self._get_home()
                html = response.content.decode()
                items = response.context["featured_carousel_items"]
                self.assertCountEqual([item.page_id for item in items], [post.pk for post in posts[:count]])
                self.assertEqual("data-ui-carousel" in html, count == 4)
                self.assertEqual(len(re.findall(r'class="[^"]*\bsplide__slide\b[^"]*"', html)), 4 if count == 4 else 0)

                featured = re.search(r"<section\b[^>]*\bhome-featured-section\b[^>]*>.*?</section>", html, re.S)
                if not count:
                    self.assertIsNone(featured)
                    self.assertContains(response, posts[0].title)  # 仍在普通文章流，不冒充精选。
                    continue

                self.assertIsNotNone(featured)
                featured_html = featured.group(0)
                self.assertEqual(len(re.findall(r"<article\b", featured_html)), count)
                if count < 4:
                    grid = ("single", "two", "three")[count - 1]
                    self.assertIn(f"home-featured-grid--{grid}", featured_html)
                self.assertEqual(featured_html.count("home-featured-card-summary"), 1 if count >= 2 else 0)
                for post in posts[:count]:
                    self.assertIn(post.title, featured_html)
                    self._assert_analytics_link(featured_html, post)
                for post in posts[count:]:
                    self.assertNotIn(f'data-analytics-card="{post.pk}"', featured_html)
                plan_item = next(item for item in items if item.page_id == posts[0].pk)
                self.assertEqual(plan_item.summary, duplicate_summary)
                self.assertEqual(plan_item.display_summary, "")
                self.assertNotIn(duplicate_summary, featured_html)
                if count >= 2:
                    self.assertIn("C++", featured_html)

    def test_latest_articles_order_by_authored_date_then_id_and_keep_future_date(self):
        today = timezone.localdate()
        future = self._publish_post("ux03-future", "未来成文记录", authored_on=today + timedelta(days=30))
        older = self._publish_post("ux03-older", "较早成文记录", authored_on=today)
        tied = self._publish_post("ux03-tie", "同日成文顺序", authored_on=today)

        # 直接构造旧版 raw_text 和普通 StreamField 值；发布流程现在把正文与简介移到 MongoDB。
        BlogPage.objects.filter(pk=future.pk).update(intro="《 未来成文记录！ 》")
        BlogPage.objects.filter(pk=older.pk).update(intro=[
            {"type": "markdown", "value": " 独立的摘要，保留标点。 "},
        ])

        response = self._get_home()
        articles = response.context["latest_articles"]
        self.assertEqual(articles, [future, tied, older])
        self.assertTrue(all(isinstance(article, BlogPage) for article in articles))
        self.assertEqual([article.display_summary for article in articles], ["", "", "独立的摘要，保留标点。"])
        self.assertContains(response, "按成文日期从新到旧")
        self.assertContains(response, 'class="home-article-intro"', count=1)
        self.assertContains(response, "独立的摘要，保留标点。")
        self.assertNotContains(response, "《 未来成文记录！ 》")
        html = response.content.decode()
        self.assertLess(html.index(future.title), html.index(tied.title))
        self.assertLess(html.index(tied.title), html.index(older.title))
        for post in (future, tied, older):
            self._assert_analytics_link(html, post)

    def test_home_hides_quick_link_region_without_any_usable_link(self):
        quick_links_region = '<nav class="home-quick-links"'
        self.assertContains(self._get_home(), quick_links_region)
        # 模拟上游没有配置、也没有附加固定入口，仅剩首页链接；实际渲染首页和快捷入口标签。
        with (
            patch("site_settings.templatetags.site_settings_tags.get_public_nav_items", return_value=[]),
            patch("site_settings.templatetags.site_settings_tags.nav_has_url", return_value=True),
        ):
            self.assertNotContains(self._get_home(), quick_links_region)
