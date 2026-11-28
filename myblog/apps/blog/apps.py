from django.apps import AppConfig


class BlogConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "blog"
    verbose_name = "博客文章与栏目系统"

    def ready(self):
        from discovery.registry import register_type_adapter
        from blog.adapters import BlogPageAdapter, BlogIndexPageAdapter
        from markdown_import.registry import register_import_adapter
        from blog.import_adapter import BlogPageImportAdapter
        from content_ai.registry import register_ai_page_adapter
        from blog.ai_adapter import build_blog_ai_adapter

        register_type_adapter(BlogPageAdapter())
        register_type_adapter(BlogIndexPageAdapter())
        register_import_adapter(BlogPageImportAdapter())
        register_ai_page_adapter(build_blog_ai_adapter(), replace=True)
