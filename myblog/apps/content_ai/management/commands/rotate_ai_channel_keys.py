"""
使用 CONTENT_AI_ENCRYPTION_KEYS 首把最新主密钥批量重加密所有 AIChannel 密文。

用法：
  python manage.py rotate_ai_channel_keys --dry-run
  python manage.py rotate_ai_channel_keys
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from content_ai.crypto import AIEncryptionConfigError, get_multi_fernet, rotate_encrypted_api_key
from content_ai.models import AIChannel


class Command(BaseCommand):
    help = "使用 MultiFernet 首把主密钥重加密全部已存 AI 渠道 API 密钥，实现零停机主密钥轮换。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="仅校验全部现有密文是否可正常解密与轮换，不写回数据库。",
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run"))
        try:
            get_multi_fernet()
        except AIEncryptionConfigError as exc:
            raise CommandError(str(exc)) from exc

        rotated_count = 0
        try:
            with transaction.atomic():
                # 在行级排他锁内读取最新密文，避免覆盖并发换密钥操作
                channels = list(
                    AIChannel.objects.select_for_update()
                    .exclude(encrypted_api_key="")
                    .order_by("id")
                )
                if not channels:
                    self.stdout.write("当前没有已保存加密密钥的 AI 渠道，无需轮换。")
                    return
                for ch in channels:
                    new_ciphertext = rotate_encrypted_api_key(ch.encrypted_api_key)
                    rotated_count += 1
                    if not dry_run:
                        AIChannel.objects.filter(pk=ch.pk).update(encrypted_api_key=new_ciphertext)
        except AIEncryptionConfigError as exc:
            raise CommandError(f"密钥轮换中止（事务已回滚）：{exc}") from exc

        mode_tag = "[DRY-RUN] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(f"{mode_tag}已成功校验/轮换 {rotated_count} 个 AI 渠道的加密密钥。")
        )
