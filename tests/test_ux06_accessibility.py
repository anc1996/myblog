from django.test import TestCase
from django.urls import reverse

from site_settings.models import SocialMediaSettings


class UX06AccessibilitySSRTests(TestCase):
    """UX-06 无障碍基础结构、表单标签、状态播报与账号帮助联系方式回归测试。"""

    def test_base_shell_has_single_skip_link_and_focusable_main(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertEqual(html.count('class="skip-link"'), 1)
        self.assertIn('href="#main-content"', html)
        self.assertIn('id="main-content"', html)
        self.assertIn('tabindex="-1"', html)
        self.assertIn('role="combobox"', html)
        self.assertIn('aria-controls="quick-search-results"', html)
        self.assertIn("data-quick-search-status", html)
        self.assertIn("data-quick-search-message", html)

    def test_search_page_has_field_labels_and_external_status_region(self):
        resp = self.client.get(reverse("search"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("成文开始日期", html)
        self.assertIn("成文结束日期", html)
        self.assertIn("data-search-status", html)
        self.assertIn("data-search-error", html)
        # 状态播报节点必须位于动态替换容器外部
        status_pos = html.find("data-search-status")
        container_pos = html.find('id="search-dynamic-container"')
        self.assertGreater(status_pos, -1)
        self.assertGreater(container_pos, -1)
        self.assertLess(status_pos, container_pos)

    def test_identity_login_account_help_without_and_with_configured_email(self):
        SocialMediaSettings.objects.all().delete()
        resp = self.client.get(reverse("identity:login"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertNotIn("contact@example.com", html)
        self.assertNotIn("mailto:", html)
        self.assertEqual(SocialMediaSettings.objects.count(), 0)

        settings_obj = SocialMediaSettings.objects.create(
            social_links=[
                (
                    "social_link",
                    {
                        "platform": "email",
                        "label": "联系站长",
                        "url": "mailto:support@myblog.test?subject=help",
                    },
                )
            ]
        )
        self.addCleanup(settings_obj.delete)

        resp2 = self.client.get(reverse("identity:login"))
        self.assertEqual(resp2.status_code, 200)
        html2 = resp2.content.decode("utf-8")
        self.assertIn("mailto:support@myblog.test", html2)
        self.assertIn("support@myblog.test", html2)

    def test_identity_register_has_helptext_ids_matching_django_aria(self):
        resp = self.client.get(reverse("identity:register"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("_helptext", html)
        self.assertNotIn("contact@example.com", html)
