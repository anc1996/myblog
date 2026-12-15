"""
tests.test_site_settings
全局站点设置与导航 (site_settings App) 核心功能测试套件。

测试覆盖：
1. 单例模型约束：singleton_key=1 数据库唯一约束与 CHECK(singleton_key=1) (H-03)；
2. 只读安全防护：公开 API 严格调用 filter(singleton_key=1)，严禁调用 .load()；
3. 弱 ETag 与 HTTP 304 快速缓存协商；
4. 菜单下架优雅降级 (H-07)：下架或回收页面在导航接口中自动过滤；
5. 配置变动 Epoch 原子自增与缓存失效。
"""

import json
import uuid
from django.conf import settings
from django.db import transaction
from django.template import Context, Template
from django.test import RequestFactory, TestCase
from wagtail.coreutils import get_supported_content_language_variant
from wagtail.models import Collection, Locale, Page, Site

from home.models import HomePage
from blog.models import BlogPage, BlogIndexPage
from site_settings.models import NavigationSettings, SocialMediaSettings, FooterSettings
from discovery.models import ContentDiscoveryEpoch
from api.views import site_settings_api
from content_lifecycle.recycle import RecycleService


class SiteSettingsTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        Locale.objects.get_or_create(
            language_code=get_supported_content_language_variant(settings.LANGUAGE_CODE)
        )
        if Collection.get_first_root_node() is None:
            Collection.add_root(name="Root")
        if Page.get_first_root_node() is None:
            Page.add_root(title="Root")

    def setUp(self):
        self.factory = RequestFactory(HTTP_HOST="localhost")
        self.home = HomePage.objects.first()
        if not self.home:
            root = Page.get_first_root_node()
            if not root:
                root = Page.add_root(title="Root")
            self.home = HomePage(title="Home", slug="home")
            root.add_child(instance=self.home)
            self.home.save_revision().publish()

        self.site = Site.objects.filter(is_default_site=True).first()
        if not self.site:
            self.site = Site.objects.create(hostname="localhost", port=80, root_page=self.home, is_default_site=True)
        Site.clear_site_root_paths_cache()

        # 准备一个公开正常文章
        self.public_page = BlogPage(title=f"公开页面-{uuid.uuid4().hex[:6]}", slug=f"pub-{uuid.uuid4().hex[:6]}")
        self.home.add_child(instance=self.public_page)
        self.public_page.save_revision().publish()

        # 准备一个已回收文章 (用于验证 H-07 优雅降级)
        self.recycled_page = BlogPage(title=f"回收页面-{uuid.uuid4().hex[:6]}", slug=f"rec-{uuid.uuid4().hex[:6]}")
        self.home.add_child(instance=self.recycled_page)
        self.recycled_page.save_revision().publish()
        RecycleService.recycle_page_or_subtree(self.recycled_page, actor=None, system_authorized=True)

        # 配置 NavigationSettings
        self.nav_setting, _ = NavigationSettings.objects.get_or_create(singleton_key=1)
        self.nav_setting.nav_items = [
            (
                "menu_item",
                {
                    "label": "开源项目",
                    "badge": "NEW",
                    "target_page": self.public_page,
                    "external_url": "",
                    "is_external": False,
                },
            ),
            (
                "menu_item",
                {
                    "label": "回收文章",
                    "badge": "",
                    "target_page": self.recycled_page,  # 指向已回收页面
                    "external_url": "",
                    "is_external": False,
                },
            ),
            (
                "menu_item",
                {
                    "label": "GitHub 源码",
                    "badge": "HOT",
                    "target_page": None,
                    "external_url": "https://github.com/example/myblog",
                    "is_external": True,
                },
            ),
        ]
        self.nav_setting.save()

        # 配置 SocialMediaSettings
        self.social_setting, _ = SocialMediaSettings.objects.get_or_create(singleton_key=1)
        self.social_setting.social_links = [
            ("social_link", {"platform": "github", "label": "GitHub", "url": "https://github.com/anc1996"}),
            ("social_link", {"platform": "email", "label": "联系邮箱", "url": "mailto:dev@example.com"}),
        ]
        self.social_setting.save()

        # 配置 FooterSettings
        self.footer_setting, _ = FooterSettings.objects.get_or_create(singleton_key=1)
        self.footer_setting.copyright_text = "© 2026 myblog. 高性能分布式架构规范."
        self.footer_setting.icp_number = "京ICP备20261108号-1"
        self.footer_setting.police_record_number = "京公网安备11010802026110号"
        self.footer_setting.about_text = "基于 Django 6.1 与 Wagtail 8.1 打造的现代技术博客。"
        self.footer_setting.save()

    def tearDown(self):
        try:
            self.public_page.delete(allow_physical_purge=True)
            self.recycled_page.delete(allow_physical_purge=True)
        except Exception:
            pass

    def test_singleton_constraint_enforcement(self):
        """验证设置单例约束：singleton_key=1 严格受唯一索引与数据库 CHECK 保护 (H-03)"""
        from django.db import IntegrityError

        # 尝试插入第二行 singleton_key=2 必须抛出异常
        with self.assertRaises(IntegrityError), transaction.atomic():
            NavigationSettings.objects.create(singleton_key=2)

    def test_site_settings_api_and_graceful_degradation(self):
        """验证全站设置 API 与菜单下架优雅降级 (H-07)"""
        request = self.factory.get("/api/v1/site/settings/", HTTP_HOST="localhost")
        response = site_settings_api(request)
        self.assertEqual(response.status_code, 200)
        res = json.loads(response.content.decode("utf-8"))

        self.assertEqual(res["status"], "success")
        data = res["data"]

        # 1. 验证菜单项及下架过滤
        nav_list = data["navigation"]
        labels = [item["label"] for item in nav_list]
        self.assertIn("开源项目", labels)
        self.assertIn("GitHub 源码", labels)
        self.assertNotIn("回收文章", labels)  # H-07: 已回收页面被自动过滤

        # 2. 验证社交媒体链接
        social_list = data["social_links"]
        platforms = [item["platform"] for item in social_list]
        self.assertIn("github", platforms)
        self.assertIn("email", platforms)

        # 3. 验证页脚信息
        footer = data["footer"]
        self.assertEqual(footer["icp_number"], "京ICP备20261108号-1")
        self.assertEqual(footer["police_record_number"], "京公网安备11010802026110号")

    def test_etag_and_http_304_cache_negotiation(self):
        """验证设置弱 ETag 协商与 HTTP 304 快速响应"""
        request = self.factory.get("/api/v1/site/settings/", HTTP_HOST="localhost")
        response = site_settings_api(request)
        etag = response["ETag"]
        self.assertTrue(etag.startswith('W/"site_settings:'))

        # 携带 ETag 发起请求 -> 返回 304 Not Modified
        cond_req = self.factory.get("/api/v1/site/settings/", HTTP_HOST="localhost", HTTP_IF_NONE_MATCH=etag)
        cond_resp = site_settings_api(cond_req)
        self.assertEqual(cond_resp.status_code, 304)

        # 修改配置保存后 -> Epoch 自增，再次请求返回 200 并更新 ETag
        self.footer_setting.copyright_text = "© 2026 myblog. 新版权声明."
        self.footer_setting.save()

        cond_resp_2 = site_settings_api(cond_req)
        self.assertEqual(cond_resp_2.status_code, 200)
        self.assertNotEqual(cond_resp_2["ETag"], etag)


class AccountHelpEmailTests(TestCase):
    def assert_account_help_email(self, expected):
        self.assertEqual(SocialMediaSettings.get_account_help_email_readonly(), expected)
        output = Template(
            "{% load site_settings_tags %}"
            "{% get_account_help_email as account_help_email %}"
            "{% if account_help_email is None %}no email{% else %}{{ account_help_email }}{% endif %}"
        ).render(Context())
        self.assertEqual(output, "no email" if expected is None else expected)

    def configure_social_links(self, *links):
        SocialMediaSettings.objects.create(
            social_links=[
                ("social_link", {"platform": platform, "label": "联系", "url": url})
                for platform, url in links
            ],
        )

    def test_missing_settings_does_not_create_record(self):
        self.assertFalse(SocialMediaSettings.objects.exists())
        self.assert_account_help_email(None)
        self.assertFalse(SocialMediaSettings.objects.exists())

    def test_empty_settings_has_no_help_email(self):
        self.configure_social_links()
        self.assert_account_help_email(None)

    def test_non_email_platform_has_no_help_email(self):
        self.configure_social_links(("github", "mailto:dev@example.com"))
        self.assert_account_help_email(None)

    def test_invalid_email_links_are_ignored(self):
        self.configure_social_links(
            ("email", "https://example.com/contact"),
            ("email", "mailto:first@example.com,second@example.com"),
            ("email", "mailto:first@example.com;second@example.com"),
            ("email", 'mailto:"contains,comma"@example.com'),
            ("email", 'mailto:"contains;semicolon"@example.com'),
            ("email", 'mailto:"contains whitespace"@example.com'),
            ("email", "mailto:invalid@"),
        )
        self.assert_account_help_email(None)

    def test_returns_first_valid_mailbox_without_scheme_or_query(self):
        self.configure_social_links(
            ("email", "mailto:invalid@"),
            ("email", "MaIlTo:  Help@example.com  ?subject=Account%20help"),
            ("email", "mailto:other@example.com"),
        )
        self.assert_account_help_email("Help@example.com")


class SocialFooterIconsAndSecurityTests(TestCase):
    def setUp(self):
        self.home = HomePage.objects.first()
        if not self.home:
            root = Page.get_first_root_node() or Page.add_root(title="Root")
            self.home = HomePage(title="Home", slug=f"home-{uuid.uuid4().hex[:6]}")
            root.add_child(instance=self.home)
            self.home.save_revision().publish()
        if not Site.objects.filter(is_default_site=True).exists():
            Site.objects.create(hostname="localhost", port=80, root_page=self.home, is_default_site=True)

    def test_social_link_block_rejects_unsafe_protocols_and_allows_safe_urls(self):
        """SocialLinkBlock.clean 必须拦截 javascript:/data:/双斜杠协议，放行 https/http/mailto/相对路径"""
        from wagtail.blocks.struct_block import StructBlockValidationError
        from site_settings.blocks import SocialLinkBlock

        blk = SocialLinkBlock()
        for bad in ("javascript:alert(1)", "data:text/html,<script>", "//evil.example/x", "   "):
            with self.assertRaises(StructBlockValidationError):
                blk.clean({"platform": "custom", "label": "Bad", "url": bad})

        for good in ("https://github.com/anc1996", "mailto:dev@example.com", "/feeds/"):
            cleaned = blk.clean({"platform": "github", "label": "OK", "url": good})
            self.assertEqual(cleaned["url"], good)

    def test_empty_social_settings_renders_default_icons_without_db_write(self):
        """空表读取 get_public_social_links 与渲染首页页脚时绝不隐式写库，且默认项均带 SVG 图标"""
        SocialMediaSettings.objects.all().delete()
        self.assertEqual(SocialMediaSettings.objects.count(), 0)

        links = SocialMediaSettings.get_public_links_readonly(fallback_to_defaults=True)
        self.assertEqual(SocialMediaSettings.objects.count(), 0)
        self.assertEqual([x["platform"] for x in links], ["github", "rss", "rss"])

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("social-link-item--github", html)
        self.assertIn("social-link-item--rss", html)
        self.assertNotIn("social-link-item--email", html)
        self.assertNotIn("contact@example.com", html)
        self.assertIn('class="social-link-icon"', html)
        self.assertEqual(SocialMediaSettings.objects.count(), 0)

    def test_all_eight_platforms_render_icons_and_filter_unsafe_db_values(self):
        """全部 8 种社交平台在页脚均输出对应徽章类名与 SVG 图标，且脏数据中的危险协议在读侧被过滤"""
        setting, _ = SocialMediaSettings.objects.get_or_create(singleton_key=1)
        setting.social_links = [
            ("social_link", {"platform": "github", "label": "GitHub", "url": "https://github.com/anc1996"}),
            ("social_link", {"platform": "twitter", "label": "X", "url": "https://x.com/anc1996"}),
            ("social_link", {"platform": "bilibili", "label": "B站", "url": "https://space.bilibili.com/1"}),
            ("social_link", {"platform": "zhihu", "label": "知乎", "url": "https://www.zhihu.com/people/demo"}),
            ("social_link", {"platform": "wechat", "label": "微信", "url": "https://mp.weixin.qq.com/s/demo"}),
            ("social_link", {"platform": "email", "label": "邮箱", "url": "mailto:dev@example.com"}),
            ("social_link", {"platform": "rss", "label": "RSS", "url": "/feeds/"}),
            ("social_link", {"platform": "custom", "label": "主页", "url": "https://example.com"}),
            ("social_link", {"platform": "custom", "label": "XSS", "url": "javascript:alert(1)"}),
        ]
        setting.save()

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        for plat in ("github", "twitter", "bilibili", "zhihu", "wechat", "email", "rss", "custom"):
            self.assertIn(f"social-link-item--{plat}", html)
        self.assertNotIn("javascript:alert(1)", html)
        self.assertNotIn('href="mailto:dev@example.com"\n                               class="social-link-item social-link-item--email"\n                               target="_blank"', html)
        # mailto 与站内 /feeds/ 不得带 target="_blank"
        self.assertIn('<a href="/feeds/"', html)
        self.assertIn('<a href="mailto:dev@example.com"', html)

    def test_custom_platform_auto_infers_known_social_icons_and_blocks_host_spoofing(self):
        """当旧站迁移或手动选择 custom 时，按严格域名后缀自动匹配知乎/Instagram等品牌图标，且防子串伪造"""
        setting, _ = SocialMediaSettings.objects.get_or_create(singleton_key=1)
        setting.social_links = [
            ("social_link", {"platform": "custom", "label": "知乎", "url": "https://www.zhihu.com/people/wenming-5"}),
            ("social_link", {"platform": "custom", "label": "instagram", "url": "https://www.instagram.com/machico_3s25/"}),
            ("social_link", {"platform": "custom", "label": "微博", "url": "https://weibo.com/u/123456"}),
            ("social_link", {"platform": "custom", "label": "YouTube", "url": "https://youtu.be/demo"}),
            ("social_link", {"platform": "custom", "label": "Gitee", "url": "https://gitee.com/anc1996"}),
            ("social_link", {"platform": "custom", "label": "Telegram", "url": "https://t.me/myblog_channel"}),
            ("social_link", {"platform": "custom", "label": "LinkedIn", "url": "https://www.linkedin.com/in/demo"}),
            ("social_link", {"platform": "custom", "label": "仿冒域名", "url": "https://evil-github.com/u"}),
        ]
        setting.save()

        links = SocialMediaSettings.get_public_links_readonly(fallback_to_defaults=False)
        self.assertEqual(
            [item["platform"] for item in links],
            ["zhihu", "instagram", "weibo", "youtube", "gitee", "telegram", "linkedin", "custom"],
        )

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        for plat in ("zhihu", "instagram", "weibo", "youtube", "gitee", "telegram", "linkedin", "custom"):
            self.assertIn(f"social-link-item--{plat}", html)
        # Instagram 应渲染相机方框 SVG，而非退化为地球
        self.assertIn('<rect x="2" y="2" width="20" height="20" rx="5" ry="5"/>', html)

        api_resp = self.client.get("/api/v1/site/settings/", HTTP_HOST="localhost")
        self.assertEqual(api_resp.status_code, 200)
        api_platforms = [item["platform"] for item in api_resp.json()["data"]["social_links"]]
        self.assertEqual(
            api_platforms,
            ["zhihu", "instagram", "weibo", "youtube", "gitee", "telegram", "linkedin", "custom"],
        )
