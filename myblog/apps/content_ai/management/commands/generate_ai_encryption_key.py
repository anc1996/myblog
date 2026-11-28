"""
生成符合 cryptography.fernet 规范的渠道密钥主加密 Key。

用法：
  python manage.py generate_ai_encryption_key
"""

from django.core.management.base import BaseCommand

from content_ai.crypto import generate_fernet_key


class Command(BaseCommand):
    help = "生成一把新的 Fernet 主加密密钥，用于环境变量 CONTENT_AI_ENCRYPTION_KEYS。"

    def handle(self, *args, **options):
        key = generate_fernet_key()
        self.stdout.write(self.style.SUCCESS("已生成新的 CONTENT_AI_ENCRYPTION_KEYS 主密钥（请妥善保管并独立于数据库备份保存）："))
        self.stdout.write("")
        self.stdout.write(f"CONTENT_AI_ENCRYPTION_KEYS={key}")
        self.stdout.write("")
        self.stdout.write("零停机轮换提示：可将新密钥放在逗号列表首位，例如 CONTENT_AI_ENCRYPTION_KEYS=<新密钥>,<旧密钥>，随后运行 rotate_ai_channel_keys。")
