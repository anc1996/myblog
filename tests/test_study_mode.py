"""学习模式全站默认值、缓存隔离及 PostgreSQL 回退边界。"""

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import TestCase

from site_settings.models import SiteThemeSettings, THEME_SETTINGS_CACHE_KEY
from site_settings.templatetags.site_settings_tags import get_theme_settings


class StudyModeSettingsTests(TestCase):
    def setUp(self):
        self.legacy_key = "site_theme_settings:v1"
        for key in (THEME_SETTINGS_CACHE_KEY, self.legacy_key):
            cache.delete(key)
            self.addCleanup(cache.delete, key)

    def test_default_and_choices_match_the_public_template_contract(self):
        self.assertEqual(SiteThemeSettings().default_study_mode, "manual")
        self.assertEqual(SiteThemeSettings.default_dict()["default_study_mode"], "manual")
        self.assertEqual(SiteThemeSettings.StudyMode.values, ["manual", "auto"])
        self.assertEqual(THEME_SETTINGS_CACHE_KEY, "site_theme_settings:v2")
        cache.set(self.legacy_key, SiteThemeSettings.default_dict())
        setting = SiteThemeSettings.objects.create(default_study_mode="auto")
        self.assertEqual(get_theme_settings()["default_study_mode"], "auto")
        self.assertEqual(setting.to_cache_dict()["default_study_mode"], "auto")

    def test_corrupt_cache_and_unsaved_values_fall_back_to_manual(self):
        for corrupt in (None, "automatic", ["auto"]):
            with self.subTest(corrupt=corrupt):
                payload = {**SiteThemeSettings.default_dict(), "default_study_mode": corrupt}
                cache.set(THEME_SETTINGS_CACHE_KEY, payload)
                with self.assertNumQueries(0):
                    self.assertEqual(get_theme_settings()["default_study_mode"], "manual")
                self.assertEqual(SiteThemeSettings(default_study_mode=corrupt).to_cache_dict()[
                    "default_study_mode"
                ], "manual")

    def test_database_constraint_rejects_values_that_bypass_model_save(self):
        setting = SiteThemeSettings.objects.create(default_study_mode="auto")
        with self.assertRaisesMessage(IntegrityError, "theme_study_mode_valid"), transaction.atomic():
            SiteThemeSettings.objects.filter(pk=setting.pk).update(default_study_mode="invalid")
        setting.refresh_from_db()
        self.assertEqual(setting.default_study_mode, "auto")
