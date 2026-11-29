"""
清理超期未完成的大文件分片上传会话并中止 RustFS 残留分片，释放全站音视频预占配额。

用法：
  python manage.py cleanup_abandoned_media_uploads --dry-run
  python manage.py cleanup_abandoned_media_uploads --hours 24
"""

from django.conf import settings
from django.core.management.base import BaseCommand

from media_library.multipart import cleanup_abandoned_upload_sessions, format_human_bytes


class Command(BaseCommand):
    help = "清理超期未完成的大文件分片上传会话并释放全站音视频配额预留"

    def add_arguments(self, parser):
        default_hours = int(getattr(settings, "MEDIA_UPLOAD_STALE_HOURS", 24))
        parser.add_argument(
            "--hours",
            type=int,
            default=default_hours,
            help=f"判定超期的无活动小时数（默认 {default_hours} 小时）",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="仅扫描统计待清理会话数量，不中止分片也不修改数据库",
        )

    def handle(self, *args, **options):
        hours = options["hours"]
        dry_run = options["dry_run"]
        res = cleanup_abandoned_upload_sessions(stale_hours=hours, dry_run=dry_run)
        mode = "[DRY-RUN] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{mode}扫描 {res['scanned']} 个超期会话，已清理 {res['aborted']} 个，"
                f"跳过 {res['skipped']} 个，失败 {res['errors']} 个，释放预占 {format_human_bytes(res['freed_bytes'])}。"
            )
        )
