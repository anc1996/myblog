from django.apps import AppConfig


class GuidesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "guides"
    verbose_name = "技术专栏与专题指南"

    def ready(self):
        # 注册指南与聚合页到 discovery 全站搜索适配器表
        from discovery.registry import register_type_adapter
        from discovery.signals import register_epoch_dimension_model
        from .adapters import GuidePageAdapter, GuideIndexPageAdapter
        from .listing import register_guide_listing_filters
        from markdown_import.registry import register_import_adapter
        from .import_adapter import GuidePageImportAdapter
        from content_ai.registry import register_ai_page_adapter
        from .ai_adapter import build_guide_ai_adapter
        from .models import GuideTopic
        register_type_adapter(GuidePageAdapter())
        register_type_adapter(GuideIndexPageAdapter())
        register_epoch_dimension_model(GuideTopic)
        register_guide_listing_filters()
        register_import_adapter(GuidePageImportAdapter())
        register_ai_page_adapter(build_guide_ai_adapter(), replace=True)
