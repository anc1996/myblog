"""
content_ai 应用配置。
"""

from django.apps import AppConfig


class ContentAiConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "content_ai"
    verbose_name = "全站 AI 创作助手"
