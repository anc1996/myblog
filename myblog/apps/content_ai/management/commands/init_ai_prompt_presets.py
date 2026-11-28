"""
幂等初始化 10 套全站 AI 提示词模板预置。

用法：
  python manage.py init_ai_prompt_presets
  python manage.py init_ai_prompt_presets --with-bindings
"""

from django.core.management.base import BaseCommand

from content_ai.presets import ensure_preset_templates


class Command(BaseCommand):
    help = "幂等初始化 10 套全站 AI 提示词预置模板（绝不覆盖管理员已修改的模板）。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--with-bindings",
            action="store_true",
            help="同时为已声明 default_template_key 的页面类型创建缺失的默认绑定。",
        )

    def handle(self, *args, **options):
        result = ensure_preset_templates(create_default_bindings=bool(options.get("with_bindings")))
        created = result["created_keys"]
        skipped = result["skipped_keys"]
        bindings = result["bindings_created"]
        self.stdout.write(
            self.style.SUCCESS(
                f"AI 提示词模板初始化完成：新建 {len(created)} 套，跳过已存在 {len(skipped)} 套，"
                f"新建默认绑定 {len(bindings)} 条。"
            )
        )
        if created:
            self.stdout.write("  新建模板: " + ", ".join(created))
        if bindings:
            self.stdout.write("  新建绑定: " + ", ".join(bindings))
