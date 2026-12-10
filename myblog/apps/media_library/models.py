import hashlib
import uuid
from pathlib import PurePosixPath
from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.urls import reverse
from wagtail.images.models import AbstractImage, AbstractRendition, Image
from wagtail.documents.models import AbstractDocument, Document
from wagtail.search import index

from .storage import has_private_media_prefix, private_original_parts


class VisibilityChoices(models.TextChoices):
    PUBLIC = "public", "公开"
    RESTRICTED = "restricted", "受限"


class CustomImage(AbstractImage):
    """
    全站公共图片模型。
    继承 Wagtail 原生 AbstractImage，保留原生图片裁切、焦点、集合与选择器能力。
    增加全站稳定资源标识（public_id）与默认访问策略（visibility）。
    """
    public_id = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        unique=True,
        db_index=True,
        verbose_name="公开资源标识",
        help_text="跨页面、跨版本引用时使用的稳定不可变唯一标识",
    )
    visibility = models.CharField(
        max_length=16,
        choices=VisibilityChoices.choices,
        default=VisibilityChoices.RESTRICTED,
        db_index=True,
        verbose_name="访问控制策略",
        help_text="默认受限（restricted）；只有经授权批准后才可改为公开（public）",
    )
    storage_key = models.CharField(
        max_length=255,
        blank=True,
        db_index=True,
        verbose_name="存储对象Key",
        help_text="RustFS 对象存储中的不可变对象键",
    )
    caption = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name="图片图注",
        help_text="可选图注说明（媒体库元数据；文章图片块仍可独立设置图注）",
    )

    admin_form_fields = tuple(Image.admin_form_fields) + ("caption",)
    # AuthorIsolatedMediaPermissionPolicy filters by `visibility` and excludes `file__startswith="p/"`
    # for non-superusers; Wagtail's modelsearch validates queryset filters against search_fields.
    search_fields = list(AbstractImage.search_fields) + [
        index.FilterField("file"),
        index.FilterField("visibility"),
    ]

    @property
    def gateway_url(self):
        return reverse("media_gateway_asset", args=["image", self.public_id])

    def get_upload_to(self, filename):
        key = getattr(self, "_private_upload_key", None)
        if key is None:
            return super().get_upload_to(filename)
        parts = private_original_parts(key)
        if not self._state.adding or not parts or parts[1] != self.public_id.hex:
            raise SuspiciousFileOperation("Invalid private original upload key.")
        return key

    def create_renditions(self, *filters):
        renditions = super().create_renditions(*filters)
        if has_private_media_prefix(self.file.name):
            # Wagtail bulk_create(ignore_conflicts=True) does not populate PKs.
            # Always return the winning SQL row so .url uses the gateway.
            return {
                spec: result if result.pk else self.renditions.get(
                    filter_spec=result.filter_spec, focal_point_key=result.focal_point_key,
                )
                for spec, result in renditions.items()
            }
        return renditions

    class Meta(AbstractImage.Meta):
        verbose_name = "图片"
        verbose_name_plural = "图片"


class CustomRendition(AbstractRendition):
    """
    全站公共派生图片（缩略图）模型。
    按尺寸或滤镜规则从原图衍生生成，严格指向 CustomImage。
    """
    image = models.ForeignKey(
        CustomImage,
        on_delete=models.CASCADE,
        related_name="renditions",
        verbose_name="原图",
    )

    class Meta:
        unique_together = (("image", "filter_spec", "focal_point_key"),)
        verbose_name = "派生图片"
        verbose_name_plural = "派生图片"

    def get_upload_to(self, filename):
        image = self.image
        if not has_private_media_prefix(image.file.name):
            return super().get_upload_to(filename)
        parts = private_original_parts(image.file.name)
        if image._state.adding or not image.file._committed or not parts or parts[1] != image.public_id.hex:
            raise SuspiciousFileOperation("Invalid private rendition parent.")
        digest = hashlib.sha256(f"{image.file_hash}:{self.filter_spec}:{self.focal_point_key}".encode()).hexdigest()[:24]
        return f"p/r/{image.public_id.hex}/{digest}{PurePosixPath(filename).suffix.lower()}"

    @property
    def url(self):
        """统一通过受控媒体网关交付派生图与原图下载，避免直出内网 RustFS 地址。"""
        if self.pk:
            return reverse("media_gateway_rendition", args=[self.pk])
        return super().url


class CustomDocument(AbstractDocument):
    """
    全站公共文档模型。
    继承 Wagtail 原生 AbstractDocument，保留原生文件上传、文档选择器与集合能力。
    增加全站稳定资源标识（public_id）与访问控制策略（visibility）。
    """
    public_id = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        unique=True,
        db_index=True,
        verbose_name="公开资源标识",
        help_text="跨页面、跨版本引用时使用的稳定不可变唯一标识",
    )
    visibility = models.CharField(
        max_length=16,
        choices=VisibilityChoices.choices,
        default=VisibilityChoices.RESTRICTED,
        db_index=True,
        verbose_name="访问控制策略",
        help_text="默认受限（restricted）；由统一网关鉴权后交付",
    )
    storage_key = models.CharField(
        max_length=255,
        blank=True,
        db_index=True,
        verbose_name="存储对象Key",
    )
    description = models.TextField(
        blank=True,
        default="",
        verbose_name="文档说明",
        help_text="可选文档描述（媒体库元数据）",
    )

    admin_form_fields = tuple(Document.admin_form_fields) + ("description",)
    search_fields = list(AbstractDocument.search_fields) + [
        index.FilterField("file"),
        index.FilterField("visibility"),
    ]

    class Meta(AbstractDocument.Meta):
        verbose_name = "文档"
        verbose_name_plural = "文档"

    @property
    def url(self):
        """统一通过受控媒体网关交付文档，避免暴露内网存储或绕过可见性策略。"""
        if self.public_id:
            return reverse("media_gateway_asset", args=["document", self.public_id])
        return super().url


class Audio(models.Model):
    """
    全站公共音频模型。
    供全站所有业务 Page 统一引用，提供基本的受控播放与分段交付能力。
    """
    public_id = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        unique=True,
        db_index=True,
        verbose_name="公开资源标识",
    )
    title = models.CharField(max_length=255, verbose_name="音频标题")
    file = models.FileField(upload_to="audio/", verbose_name="音频文件")
    uploaded_by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        editable=False,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name="上传人",
    )
    visibility = models.CharField(
        max_length=16,
        choices=VisibilityChoices.choices,
        default=VisibilityChoices.RESTRICTED,
        db_index=True,
        verbose_name="访问控制策略",
    )
    storage_key = models.CharField(
        max_length=255,
        blank=True,
        db_index=True,
        verbose_name="存储对象Key",
    )
    file_size = models.PositiveBigIntegerField(
        default=0,
        verbose_name="文件大小(字节)",
    )
    duration = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name="时长(秒)",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")

    class Meta:
        verbose_name = "音频"
        verbose_name_plural = "音频"
        ordering = ["-created_at"]

    def __str__(self):
        return self.title


class Video(models.Model):
    """
    全站公共视频模型。
    供全站所有业务 Page 统一引用，支持封面海报图、受控播放与 Range 分段续传。
    """
    public_id = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        unique=True,
        db_index=True,
        verbose_name="公开资源标识",
    )
    title = models.CharField(max_length=255, verbose_name="视频标题")
    file = models.FileField(upload_to="video/", verbose_name="视频文件")
    poster = models.ForeignKey(
        CustomImage,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name="封面海报",
    )
    uploaded_by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        editable=False,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name="上传人",
    )
    visibility = models.CharField(
        max_length=16,
        choices=VisibilityChoices.choices,
        default=VisibilityChoices.RESTRICTED,
        db_index=True,
        verbose_name="访问控制策略",
    )
    storage_key = models.CharField(
        max_length=255,
        blank=True,
        db_index=True,
        verbose_name="存储对象Key",
    )
    file_size = models.PositiveBigIntegerField(
        default=0,
        verbose_name="文件大小(字节)",
    )
    duration = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name="时长(秒)",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")

    class Meta:
        verbose_name = "视频"
        verbose_name_plural = "视频"
        ordering = ["-created_at"]

    def __str__(self):
        return self.title


class MediaReferenceRecord(models.Model):
    """
    全站媒体引用记录表 (MEDIA-REF-01)。

    记录具体哪个页面 (Page)、哪个版本 (Revision)、哪个字段/Block 引用了某项媒体文件。
    为物理删除提供严格的一票否决拦截依据：
    只要仍有草稿、正式发布、历史版本或回收站引用，严禁物理删除文件！
    """
    asset_id = models.UUIDField(db_index=True, verbose_name="媒体资源ID")
    asset_type = models.CharField(max_length=16, db_index=True, verbose_name="媒体类型")
    page_id = models.IntegerField(db_index=True, verbose_name="页面ID")
    revision_id = models.IntegerField(db_index=True, verbose_name="版本ID")
    field_name = models.CharField(max_length=64, default="body", verbose_name="引用字段")
    block_path = models.CharField(max_length=255, blank=True, verbose_name="块路径")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="登记时间")

    class Meta:
        verbose_name = "媒体引用记录"
        verbose_name_plural = "媒体引用记录"
        indexes = [
            models.Index(fields=["asset_id", "page_id"]),
            models.Index(fields=["page_id", "revision_id"]),
        ]

    def __str__(self):
        return f"Ref: asset={self.asset_id} on page={self.page_id} rev={self.revision_id}"


class SubtitleFormatChoices(models.TextChoices):
    VTT = "vtt", "WebVTT (.vtt)"
    SRT = "srt", "SubRip (.srt)"
    TXT = "txt", "会议录音文字记录 (.txt)"
    LRC = "lrc", "同步歌词 (.lrc)"


class SubtitleKindChoices(models.TextChoices):
    SUBTITLES = "subtitles", "字幕 (subtitles)"
    CAPTIONS = "captions", "隐藏式字幕 (captions)"
    METADATA = "metadata", "音频同步文稿/歌词 (metadata)"


class MediaSubtitleTrack(models.Model):
    """
    音视频外挂字幕 / 同步歌词 / 会议文字记录轨。

    设计契约：
    1. 严格二选一挂载到 Video 或 Audio（数据库 CheckConstraint 兜底）；
    2. 不单独设置 visibility 或 uploaded_by_user，完全继承父资产的访问控制与作者隔离；
    3. 无论上传源是 .vtt / .srt / .txt / .lrc，服务端统一清洗转换为标准 UTF-8 WebVTT 存于受控私有前缀。
    """
    public_id = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        unique=True,
        db_index=True,
        verbose_name="公开字幕标识",
    )
    video = models.ForeignKey(
        Video,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="subtitle_tracks",
        verbose_name="所属视频",
    )
    audio = models.ForeignKey(
        Audio,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="subtitle_tracks",
        verbose_name="所属音频",
    )
    storage_key = models.CharField(
        max_length=255,
        unique=True,
        verbose_name="规范VTT存储Key",
    )
    byte_size = models.PositiveIntegerField(
        default=0,
        verbose_name="VTT文件字节数",
    )
    source_format = models.CharField(
        max_length=8,
        choices=SubtitleFormatChoices.choices,
        default=SubtitleFormatChoices.VTT,
        verbose_name="原始上传格式",
    )
    language = models.CharField(
        max_length=32,
        default="zh-CN",
        verbose_name="语言代码(BCP 47)",
    )
    label = models.CharField(
        max_length=120,
        verbose_name="字幕轨显示名称",
    )
    kind = models.CharField(
        max_length=16,
        choices=SubtitleKindChoices.choices,
        default=SubtitleKindChoices.SUBTITLES,
        verbose_name="轨道类型",
    )
    is_default = models.BooleanField(
        default=False,
        verbose_name="是否默认轨",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")

    class Meta:
        verbose_name = "音视频字幕轨"
        verbose_name_plural = "音视频字幕轨"
        ordering = ["-is_default", "created_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    (Q(video__isnull=False) & Q(audio__isnull=True))
                    | (Q(video__isnull=True) & Q(audio__isnull=False))
                ),
                name="media_subtitle_exactly_one_parent",
            ),
            models.UniqueConstraint(
                fields=["video", "language", "kind", "label"],
                condition=Q(video__isnull=False),
                name="media_subtitle_unique_video_track_meta",
            ),
            models.UniqueConstraint(
                fields=["audio", "language", "kind", "label"],
                condition=Q(audio__isnull=False),
                name="media_subtitle_unique_audio_track_meta",
            ),
            models.UniqueConstraint(
                fields=["video"],
                condition=Q(video__isnull=False, is_default=True),
                name="media_subtitle_one_default_per_video",
            ),
            models.UniqueConstraint(
                fields=["audio"],
                condition=Q(audio__isnull=False, is_default=True),
                name="media_subtitle_one_default_per_audio",
            ),
        ]

    @property
    def parent_asset(self):
        return self.video if self.video_id else self.audio

    @property
    def parent_type(self) -> str:
        return "video" if self.video_id else "audio"

    @property
    def gateway_url(self) -> str:
        return reverse("media_gateway_subtitle", kwargs={"public_id": self.public_id})

    def __str__(self):
        parent_title = getattr(self.parent_asset, "title", "未知媒体")
        return f"{parent_title} - {self.label} ({self.language})"


class UploadSessionStateChoices(models.TextChoices):
    INITIATED = "initiated", "已预留配额"
    UPLOADING = "uploading", "分片上传中"
    COMPLETING = "completing", "服务端合并校验中"
    COMPLETED = "completed", "已完成入库"
    ABORTING = "aborting", "取消清理中"
    ABORTED = "aborted", "已取消并释放配额"
    FAILED_PENDING_CLEANUP = "failed_pending_cleanup", "校验失败待清理"


class UploadMediaTypeChoices(models.TextChoices):
    AUDIO = "audio", "音频"
    VIDEO = "video", "视频"


class MediaUploadSession(models.Model):
    """
    大文件分片断点续传会话表（仅在启用 RustFS S3 对象存储时使用）。

    核心保障：
    1. 建会话时按 expected_size 一次性预占全站配额，避免并发上传写爆存储；
    2. 仅在确认取消/清理分片完成后才置 ABORTED 释放预占；
    3. 合并入库时转为 Audio/Video.file_size 实占，不维护易漂移的双重永久账本。
    """
    public_id = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        unique=True,
        db_index=True,
        verbose_name="会话标识",
    )
    uploaded_by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="media_upload_sessions",
        verbose_name="上传人",
    )
    media_type = models.CharField(
        max_length=16,
        choices=UploadMediaTypeChoices.choices,
        db_index=True,
        verbose_name="媒体类型",
    )
    original_name = models.CharField(max_length=255, verbose_name="原始文件名")
    title = models.CharField(max_length=255, verbose_name="媒体标题")
    expected_size = models.PositiveBigIntegerField(verbose_name="声明文件总字节数")
    part_size = models.PositiveIntegerField(default=8 * 1024 * 1024, verbose_name="分片大小(字节)")
    total_parts = models.PositiveIntegerField(default=1, verbose_name="总分片数")
    fingerprint = models.CharField(max_length=128, db_index=True, verbose_name="快速采样指纹")
    idempotency_key = models.CharField(max_length=128, verbose_name="幂等键")
    storage_namespace = models.CharField(max_length=128, verbose_name="存储命名空间(桶)")
    object_key = models.CharField(max_length=255, unique=True, verbose_name="目标对象Key")
    multipart_upload_id = models.CharField(max_length=255, blank=True, verbose_name="S3 Multipart UploadId")
    parts = models.JSONField(default=dict, blank=True, verbose_name="已确认分片映射")
    state = models.CharField(
        max_length=32,
        choices=UploadSessionStateChoices.choices,
        default=UploadSessionStateChoices.INITIATED,
        db_index=True,
        verbose_name="会话状态",
    )
    result_asset_public_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name="入库媒体UUID",
    )
    last_activity_at = models.DateTimeField(
        default=timezone.now,
        db_index=True,
        verbose_name="最近活动时间",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")

    class Meta:
        verbose_name = "大文件分片上传会话"
        verbose_name_plural = "大文件分片上传会话"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["uploaded_by_user", "idempotency_key"],
                name="media_upload_unique_user_idempotency",
            ),
        ]
        indexes = [
            models.Index(fields=["state", "last_activity_at"]),
            models.Index(fields=["uploaded_by_user", "media_type", "fingerprint", "state"]),
        ]

    def __str__(self):
        return f"[{self.media_type}] {self.title} ({self.state})"
