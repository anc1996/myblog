"""
site_settings.models
全站通用导航菜单、社交链接与页脚设置模型 (Wagtail Generic Settings)。

落实架构契约与并发安全：
1. 单例约束：singleton_key=1 数据库唯一约束与 CHECK(singleton_key=1)，杜绝多行污染；
2. 只读安全：重写 _get_or_create 返回单例实例；公开 GET API 严禁调用 .load()；
3. 锁顺序无环死锁防护 (H-04)：保存时先获取 ContentMutationGuard("global") 锁，再保存并原子自增 ContentDiscoveryEpoch；
4. 菜单下架优雅降级 (H-07)：API 序列化时批量核验公开资格，自动过滤已回收或受密码保护的页面。
"""

import logging
from urllib.parse import urlparse
from django import forms
from django.conf import settings as django_settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import DatabaseError, models, transaction
from django.utils import timezone
from wagtail.admin.forms import WagtailAdminModelForm
from wagtail.contrib.settings.models import (
    BaseGenericSetting,
    BaseSiteSetting as WagtailBaseSiteSetting,
    register_setting,
)
from wagtail.fields import StreamField
from wagtail.admin.panels import FieldPanel, HelpPanel, MultiFieldPanel
from wagtail.models import Page

from site_settings.blocks import (
    ALLOWED_SOCIAL_PLATFORM_KEYS,
    ALL_SOCIAL_PLATFORM_LABELS,
    SOCIAL_PLATFORM_LABELS,
    MenuItemBlock,
    SocialLinkBlock,
    resolve_social_platform,
    sanitize_social_url,
)

logger = logging.getLogger(__name__)

THEME_SETTINGS_CACHE_KEY = "site_theme_settings:v2"
THEME_SETTINGS_CACHE_TTL = 300
THEME_PALETTE_CHOICES = [
    ("botanical-editorial", "深林书桌（默认）"),
    ("mist-blue", "雾蓝工程手册"),
    ("moss-lab", "苔青实验室"),
]
THEME_APPEARANCE_CHOICES = [
    ("system", "跟随系统"),
    ("light", "白天（浅色）"),
    ("dark", "黑夜（深色）"),
]
ALLOWED_PALETTES = {k for k, _ in THEME_PALETTE_CHOICES}
ALLOWED_APPEARANCE_MODES = {k for k, _ in THEME_APPEARANCE_CHOICES}


class BaseSiteSetting(BaseGenericSetting):
    """全站单例通用设置抽象基类"""
    singleton_key = models.PositiveSmallIntegerField(default=1, unique=True, editable=False)
    version = models.PositiveIntegerField(default=1, verbose_name="配置版本号")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="最后更新时间")

    class Meta:
        abstract = True
        constraints = [
            models.CheckConstraint(
                condition=models.Q(singleton_key=1),
                name="%(app_label)s_%(class)s_singleton_key_one",
            ),
        ]

    @classmethod
    def _get_or_create(cls):
        obj, _ = cls.objects.get_or_create(singleton_key=1)
        return obj

    def save(self, *args, **kwargs):
        from content_lifecycle.guard import content_mutation_guard
        from discovery.models import ContentDiscoveryEpoch

        with content_mutation_guard(timeout_seconds=3):
            if self.pk:
                self.version += 1
            res = super().save(*args, **kwargs)
            ContentDiscoveryEpoch.increment_epoch()
            return res


@register_setting(icon="list-ul")
class NavigationSettings(BaseSiteSetting):
    """顶部主导航菜单配置"""
    nav_items = StreamField(
        [("menu_item", MenuItemBlock())],
        blank=True,
        use_json_field=True,
        verbose_name="主导航项目",
    )

    panels = [
        FieldPanel("nav_items"),
    ]

    class Meta(BaseSiteSetting.Meta):
        verbose_name = "主导航设置"
        verbose_name_plural = "主导航设置"


@register_setting(icon="site")
class SocialMediaSettings(BaseSiteSetting):
    """全站社交媒体链接配置"""
    social_links = StreamField(
        [("social_link", SocialLinkBlock())],
        blank=True,
        use_json_field=True,
        verbose_name="社交媒体链接",
    )

    panels = [
        HelpPanel(
            content=(
                "支持内置常见平台（GitHub、Twitter/X、哔哩哔哩、知乎、微信、邮箱、RSS）。"
                "若选择「自定义链接」并填写 Instagram、知乎、微博、YouTube、Gitee、Telegram、LinkedIn 等主流站点网址，"
                "前台会自动识别域名并显示对应的单色品牌图标。"
            ),
            heading="图标匹配说明",
        ),
        FieldPanel("social_links"),
    ]

    class Meta(BaseSiteSetting.Meta):
        verbose_name = "社交媒体设置"
        verbose_name_plural = "社交媒体设置"

    @classmethod
    def default_public_links(cls) -> list[dict]:
        return [
            {
                "platform": "github",
                "label": "GitHub",
                "url": "https://github.com/anc1996/myblog",
                "is_external": True,
            },
            {
                "platform": "rss",
                "label": "RSS 订阅",
                "url": "/feeds/",
                "is_external": False,
            },
            {
                "platform": "rss",
                "label": "Atom 订阅",
                "url": "/feeds/atom/",
                "is_external": False,
            },
        ]

    @classmethod
    def get_public_links_readonly(
        cls,
        social_obj=None,
        *,
        fallback_to_defaults: bool = True,
    ) -> list[dict]:
        """只读解析并过滤社交链接协议，空表绝不隐式写库。"""
        obj = social_obj
        if obj is None:
            try:
                obj = cls.objects.filter(singleton_key=1).first()
            except DatabaseError:
                obj = None

        items: list[dict] = []
        if obj is not None and getattr(obj, "social_links", None):
            for block in obj.social_links:
                val = getattr(block, "value", None) or {}
                raw_platform = str(val.get("platform") or "custom").strip().lower()
                safe_url, is_external = sanitize_social_url(val.get("url", ""))
                if not safe_url:
                    continue
                platform = resolve_social_platform(raw_platform, safe_url)
                label = str(val.get("label") or "").strip() or ALL_SOCIAL_PLATFORM_LABELS.get(platform, "链接")
                items.append(
                    {
                        "platform": platform,
                        "label": label,
                        "url": safe_url,
                        "is_external": is_external,
                    }
                )

        if not items and fallback_to_defaults:
            return cls.default_public_links()
        return items

    @classmethod
    def get_account_help_email_readonly(cls) -> str | None:
        """只读返回已配置的首个有效联系邮箱，不回退到默认链接或个人邮箱。"""
        prefix = "mailto:"
        for link in cls.get_public_links_readonly(fallback_to_defaults=False):
            url = link["url"]
            if link["platform"] != "email" or not url.lower().startswith(prefix):
                continue
            address = url[len(prefix):].split("?", 1)[0].strip()
            # 账号帮助只使用单个收件地址，不带原链接的查询参数。
            if any(ch in ",;" or ch.isspace() for ch in address):
                continue
            try:
                validate_email(address)
            except ValidationError:
                continue
            return address
        return None


@register_setting(icon="doc-full")
class FooterSettings(BaseSiteSetting):
    """全站页脚版权与备案号配置"""
    copyright_text = models.CharField(
        max_length=255,
        default="© 2026 myblog. All Rights Reserved.",
        verbose_name="版权说明文本",
    )
    icp_number = models.CharField(max_length=64, blank=True, verbose_name="ICP 备案号")
    police_record_number = models.CharField(max_length=64, blank=True, verbose_name="公安联网备案号")
    about_text = models.TextField(blank=True, verbose_name="页脚关于导语")

    panels = [
        FieldPanel("copyright_text"),
        FieldPanel("icp_number"),
        FieldPanel("police_record_number"),
        FieldPanel("about_text"),
    ]

    class Meta(BaseSiteSetting.Meta):
        verbose_name = "页脚版权设置"
        verbose_name_plural = "页脚版权设置"


@register_setting(icon="view")
class SiteThemeSettings(BaseGenericSetting):
    """
    全站前台外观与主题默认配置（独立单例，不继承 BaseSiteSetting）：
    1. 绝不递增 ContentDiscoveryEpoch，避免改一次配色使全站列表游标与归档缓存失效；
    2. 使用独立缓存 site_theme_settings:v2 (TTL 300s) 并在 transaction.on_commit 刷新；
    3. 公开 GET 仅通过 get_readonly_dict() / {% get_theme_settings %} 只读访问，空表绝不隐式写库。
    """

    class StudyMode(models.TextChoices):
        MANUAL = "manual", "手动开启"
        AUTO = "auto", "识别到规范习题后自动进入"

    singleton_key = models.PositiveSmallIntegerField(default=1, unique=True, editable=False)
    default_palette = models.CharField(
        max_length=32,
        choices=THEME_PALETTE_CHOICES,
        default="botanical-editorial",
        verbose_name="默认主题色板",
        help_text="控制全站前台的主题色板风格；每套色板均内置白天与黑夜两套高对比度配色。",
    )
    default_appearance_mode = models.CharField(
        max_length=16,
        choices=THEME_APPEARANCE_CHOICES,
        default="system",
        verbose_name="默认昼夜模式",
        help_text="首次访问或访客未手动覆盖时的默认明暗策略（推荐跟随系统）。",
    )
    default_study_mode = models.CharField(
        max_length=16,
        choices=StudyMode.choices,
        default=StudyMode.MANUAL,
        verbose_name="学习模式默认策略",
        help_text="读者仍可随时手动进入或退出学习模式。",
    )
    version = models.PositiveIntegerField(default=1, verbose_name="外观配置版本号")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="最后更新时间")

    panels = [
        FieldPanel("default_palette"),
        FieldPanel("default_appearance_mode"),
        FieldPanel("default_study_mode"),
    ]

    class Meta:
        verbose_name = "外观与主题设置"
        verbose_name_plural = "外观与主题设置"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(singleton_key=1),
                name="site_settings_sitethemesettings_singleton_key_one",
            ),
            models.CheckConstraint(
                condition=models.Q(default_study_mode__in=("manual", "auto")),
                name="theme_study_mode_valid",
            ),
        ]

    @classmethod
    def _normalize_study_mode(cls, value) -> str:
        return value if value in cls.StudyMode.values else cls.StudyMode.MANUAL.value

    @classmethod
    def default_dict(cls) -> dict:
        return {
            "default_palette": "botanical-editorial",
            "default_appearance_mode": "system",
            "default_study_mode": cls.StudyMode.MANUAL.value,
            "version": 1,
        }

    def to_cache_dict(self) -> dict:
        palette = self.default_palette if self.default_palette in ALLOWED_PALETTES else "botanical-editorial"
        mode = self.default_appearance_mode if self.default_appearance_mode in ALLOWED_APPEARANCE_MODES else "system"
        return {
            "default_palette": palette,
            "default_appearance_mode": mode,
            "default_study_mode": self._normalize_study_mode(self.default_study_mode),
            "version": int(self.version or 1),
        }

    @classmethod
    def get_readonly_dict(cls) -> dict:
        """公开模板与 API 唯一允许的读取入口：纯只读，绝不因表空触发 INSERT 写库。"""
        try:
            cached = cache.get(THEME_SETTINGS_CACHE_KEY)
            if isinstance(cached, dict) and cached.get("default_palette") in ALLOWED_PALETTES:
                return {
                    **cached,
                    "default_study_mode": cls._normalize_study_mode(cached.get("default_study_mode")),
                }
        except Exception:
            pass

        payload = cls.default_dict()
        try:
            obj = cls.objects.filter(singleton_key=1).first()
            if obj is not None:
                payload = obj.to_cache_dict()
        except DatabaseError:
            return payload

        try:
            cache.set(THEME_SETTINGS_CACHE_KEY, payload, THEME_SETTINGS_CACHE_TTL)
        except Exception:
            pass
        return payload

    def save(self, *args, **kwargs):
        self.singleton_key = 1
        if self.default_palette not in ALLOWED_PALETTES:
            self.default_palette = "botanical-editorial"
        if self.default_appearance_mode not in ALLOWED_APPEARANCE_MODES:
            self.default_appearance_mode = "system"
        self.default_study_mode = self._normalize_study_mode(self.default_study_mode)
        if self.pk:
            self.version = int(self.version or 1) + 1
        res = super().save(*args, **kwargs)
        payload = self.to_cache_dict()

        def _refresh_cache():
            try:
                cache.set(THEME_SETTINGS_CACHE_KEY, payload, THEME_SETTINGS_CACHE_TTL)
            except Exception:
                pass

        transaction.on_commit(_refresh_cache)
        return res

    def delete(self, *args, **kwargs):
        res = super().delete(*args, **kwargs)

        def _clear_cache():
            try:
                cache.delete(THEME_SETTINGS_CACHE_KEY)
            except Exception:
                pass

        transaction.on_commit(_clear_cache)
        return res


@register_setting(icon="warning")
class SiteAnnouncementSettings(WagtailBaseSiteSetting):
    """
    逐站点详情页公告配置（直接继承 Wagtail 原生 BaseSiteSetting，按 Site 隔离）：
    1. 绝不继承会递增 ContentDiscoveryEpoch 的自定义基类；
    2. 严禁模板通过 {% get_settings %} 读取（空表会隐式 write），必须经 get_active_for_site_readonly() 只读访问；
    3. 仅支持纯文本标题/正文与校验通过的站内 Page 或 https:// 外链，不接受 HTML。
    """

    is_enabled = models.BooleanField(default=False, verbose_name="开启站点公告")
    title = models.CharField(max_length=80, blank=True, verbose_name="公告标题")
    body = models.TextField(max_length=500, blank=True, verbose_name="公告正文（纯文本）")
    link_label = models.CharField(max_length=40, blank=True, verbose_name="链接按钮文案")
    target_page = models.ForeignKey(
        "wagtailcore.Page",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name="站内目标页面",
    )
    external_url = models.URLField(blank=True, verbose_name="站外 HTTPS 链接")
    starts_at = models.DateTimeField(null=True, blank=True, verbose_name="生效开始时间")
    ends_at = models.DateTimeField(null=True, blank=True, verbose_name="生效结束时间")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="最后更新时间")

    panels = [
        FieldPanel("is_enabled"),
        FieldPanel("title"),
        FieldPanel("body"),
        MultiFieldPanel(
            [
                FieldPanel("link_label"),
                FieldPanel("target_page"),
                FieldPanel("external_url"),
            ],
            heading="可选跳转链接（站内页面与站外 HTTPS 链接二选一）",
        ),
        MultiFieldPanel(
            [
                FieldPanel("starts_at"),
                FieldPanel("ends_at"),
            ],
            heading="展示时间窗口（左闭右开 [starts_at, ends_at)）",
        ),
    ]

    class Meta:
        verbose_name = "站点公告设置"
        verbose_name_plural = "站点公告设置"

    def clean(self):
        super().clean()
        errors = {}
        ext = (self.external_url or "").strip()
        self.external_url = ext

        if self.starts_at and self.ends_at and self.starts_at >= self.ends_at:
            errors["ends_at"] = "结束时间必须晚于开始时间。"

        if ext:
            parsed = urlparse(ext)
            if parsed.scheme.lower() != "https" or not parsed.netloc:
                errors["external_url"] = "站外链接仅支持有效的 https:// 地址。"

        if self.target_page_id and ext:
            errors["external_url"] = "站内目标页面与站外链接请二选一，不要同时填写。"

        if self.is_enabled and not (self.title or "").strip() and not (self.body or "").strip():
            errors["title"] = "开启站点公告时，标题或正文至少填写一项。"

        if errors:
            raise ValidationError(errors)

    @classmethod
    def get_active_for_site_readonly(
        cls,
        site,
        *,
        request=None,
        now=None,
    ) -> dict | None:
        """
        只读获取当前站点在当前时刻有效且安全的公告字典；
        空表、未开启、不在展示时间窗或数据库异常时返回 None，绝不写库。
        """
        if site is None:
            return None
        site_id = getattr(site, "id", None) or (site if isinstance(site, int) else None)
        if not site_id:
            return None

        try:
            obj = cls.objects.select_related("target_page").filter(site_id=site_id).first()
        except DatabaseError:
            return None

        if obj is None or not obj.is_enabled:
            return None

        check_now = now or timezone.now()
        if obj.starts_at and check_now < obj.starts_at:
            return None
        if obj.ends_at and check_now >= obj.ends_at:
            return None

        title = (obj.title or "").strip()
        body = (obj.body or "").strip()
        if not title and not body:
            return None

        link_url = ""
        is_external = False
        if obj.target_page_id:
            try:
                from content_lifecycle.public_access import get_public_blocked_page_ids

                tp = (
                    Page.objects.filter(
                        id=obj.target_page_id,
                        live=True,
                        live_revision_id__isnull=False,
                        alias_of_id__isnull=True,
                    )
                    .first()
                )
                root_page = getattr(site, "root_page", None)
                root_path = getattr(root_page, "path", "") if root_page else ""
                if tp is not None and (not root_path or tp.path.startswith(root_path)):
                    tp_site = tp.get_site() if hasattr(tp, "get_site") else None
                    same_site = (tp_site is None and not root_path) or (tp_site is not None and tp_site.id == site_id)
                    if same_site and tp.id not in get_public_blocked_page_ids([(tp.id, tp.path)]):
                        resolved = (tp.get_url(request) if request is not None else tp.url) or ""
                        if resolved:
                            link_url = resolved
            except DatabaseError:
                link_url = ""
        elif (obj.external_url or "").strip():
            ext = (obj.external_url or "").strip()
            parsed = urlparse(ext)
            if parsed.scheme.lower() == "https" and parsed.netloc:
                link_url = ext
                is_external = True

        link_label = ((obj.link_label or "").strip() or "查看详情") if link_url else ""
        return {
            "title": title,
            "body": body,
            "link_label": link_label,
            "link_url": link_url,
            "is_external": is_external,
        }


_MIB = 1024 * 1024
_GIB = 1024 * 1024 * 1024


def _format_bytes_short(num_bytes: int) -> str:
    if num_bytes >= _GIB:
        return f"{num_bytes / _GIB:.2f} GiB"
    if num_bytes >= _MIB:
        return f"{num_bytes / _MIB:.1f} MiB"
    return f"{num_bytes} B"


class MediaUploadSettingsForm(WagtailAdminModelForm):
    """
    让管理员以直观的 GiB / MiB 输入配额，内部自动换算并存为整数字节；
    同时针对服务端 `.env` 硬上限做严格双层护栏校验，并提示 5–10 GiB 大文件磁盘与 FastStart 风险。
    """

    video_max_gib = forms.DecimalField(
        label="单视频大文件上限（GiB）",
        min_value=1,
        decimal_places=2,
        max_digits=6,
        help_text="默认 5 GiB。调大至 5~10 GiB 前请确认 RustFS 数据盘与备份空间充足，超长录屏建议提前做 MP4 FastStart。",
    )
    audio_max_mib = forms.IntegerField(
        label="单音频大文件上限（MiB）",
        min_value=10,
        help_text="默认 500 MiB，不可超过服务端硬上限。",
    )
    subtitle_max_mib = forms.IntegerField(
        label="单字幕 / 歌词文件上限（MiB）",
        min_value=1,
        help_text="默认 10 MiB，不可超过服务端硬上限。",
    )
    av_warn_gib = forms.DecimalField(
        label="全站音视频容量警戒线（GiB）",
        min_value=1,
        decimal_places=2,
        max_digits=8,
        help_text="默认 40 GiB。超过该值仅在后台显示黄色提醒，不阻断上传；必须严格小于总容量封顶。",
    )
    av_quota_gib = forms.DecimalField(
        label="全站音视频累计总容量封顶（GiB）",
        min_value=1,
        decimal_places=2,
        max_digits=8,
        help_text="默认 50 GiB。达到上限后将拒绝新建音视频上传（含在途未完成分片预留），保护存储磁盘不被写满。",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        inst = self.instance
        self.fields["video_max_gib"].initial = round((inst.video_max_bytes or 5 * _GIB) / _GIB, 2)
        self.fields["audio_max_mib"].initial = max(10, round((inst.audio_max_bytes or 500 * _MIB) / _MIB))
        self.fields["subtitle_max_mib"].initial = max(1, round((inst.subtitle_max_bytes or 10 * _MIB) / _MIB))
        self.fields["av_warn_gib"].initial = round((inst.av_warn_bytes or 40 * _GIB) / _GIB, 2)
        self.fields["av_quota_gib"].initial = round((inst.av_quota_bytes or 50 * _GIB) / _GIB, 2)

        hard_v = int(getattr(django_settings, "MEDIA_VIDEO_HARD_MAX_BYTES", 10 * _GIB))
        hard_a = int(getattr(django_settings, "MEDIA_AUDIO_HARD_MAX_BYTES", 1 * _GIB))
        hard_s = int(getattr(django_settings, "MEDIA_SUBTITLE_HARD_MAX_BYTES", 20 * _MIB))
        hard_site = int(getattr(django_settings, "MEDIA_SITE_HARD_MAX_BYTES", 100 * _GIB))
        self.fields["video_max_gib"].help_text = (
            f"当前服务端硬上限：{_format_bytes_short(hard_v)}。"
            "调高至 5~10 GiB 前请确认 RustFS 数据卷剩余磁盘与备份空间充足，4K/超长视频建议先执行 ffmpeg -movflags +faststart。"
        )
        self.fields["audio_max_mib"].help_text = f"当前服务端硬上限：{_format_bytes_short(hard_a)}。"
        self.fields["subtitle_max_mib"].help_text = f"当前服务端硬上限：{_format_bytes_short(hard_s)}。"
        self.fields["av_quota_gib"].help_text = (
            f"当前服务端硬上限：{_format_bytes_short(hard_site)}。"
            "按「已入库音视频总大小 + 上传中在途预留」实时校验，达到封顶后阻断新上传以防撑爆磁盘。"
        )

    def clean(self):
        cleaned = super().clean()
        v_gib = cleaned.get("video_max_gib")
        a_mib = cleaned.get("audio_max_mib")
        s_mib = cleaned.get("subtitle_max_mib")
        w_gib = cleaned.get("av_warn_gib")
        q_gib = cleaned.get("av_quota_gib")
        if None in (v_gib, a_mib, s_mib, w_gib, q_gib):
            return cleaned

        v_bytes = int(float(v_gib) * _GIB)
        a_bytes = int(a_mib * _MIB)
        s_bytes = int(s_mib * _MIB)
        w_bytes = int(float(w_gib) * _GIB)
        q_bytes = int(float(q_gib) * _GIB)

        hard_v = int(getattr(django_settings, "MEDIA_VIDEO_HARD_MAX_BYTES", 10 * _GIB))
        hard_a = int(getattr(django_settings, "MEDIA_AUDIO_HARD_MAX_BYTES", 1 * _GIB))
        hard_s = int(getattr(django_settings, "MEDIA_SUBTITLE_HARD_MAX_BYTES", 20 * _MIB))
        hard_site = int(getattr(django_settings, "MEDIA_SITE_HARD_MAX_BYTES", 100 * _GIB))

        if v_bytes > hard_v:
            self.add_error("video_max_gib", f"不可超过服务端硬上限（{_format_bytes_short(hard_v)}）。如需扩大请先调整 .env 配置。")
        if a_bytes > hard_a:
            self.add_error("audio_max_mib", f"不可超过服务端硬上限（{_format_bytes_short(hard_a)}）。")
        if s_bytes > hard_s:
            self.add_error("subtitle_max_mib", f"不可超过服务端硬上限（{_format_bytes_short(hard_s)}）。")
        if q_bytes > hard_site:
            self.add_error("av_quota_gib", f"不可超过服务端总容量硬上限（{_format_bytes_short(hard_site)}）。")
        if w_bytes >= q_bytes:
            self.add_error("av_warn_gib", "容量警戒线必须严格小于全站总容量封顶。")
        if v_bytes > q_bytes:
            self.add_error("video_max_gib", "单视频上限不能大于全站音视频累计总容量封顶。")

        cleaned["_computed_bytes"] = {
            "video_max_bytes": v_bytes,
            "audio_max_bytes": a_bytes,
            "subtitle_max_bytes": s_bytes,
            "av_warn_bytes": w_bytes,
            "av_quota_bytes": q_bytes,
        }
        return cleaned

    def save(self, commit=True):
        inst = super().save(commit=False)
        computed = self.cleaned_data.get("_computed_bytes") or {}
        for field_name, val in computed.items():
            setattr(inst, field_name, val)
        if commit:
            inst.save()
        return inst


@register_setting(icon="upload")
class MediaUploadSettings(BaseGenericSetting):
    """
    全站音视频大文件上传上限与容量配额设置（全局单例，避免多站借配额越权）。
    数据库存精确整数字节；后台表单以 GiB / MiB 展示并受服务端 .env 硬上限双层保护。
    """

    base_form_class = MediaUploadSettingsForm

    video_max_bytes = models.PositiveBigIntegerField(
        default=5 * _GIB,
        verbose_name="单视频上传上限(字节)",
    )
    audio_max_bytes = models.PositiveBigIntegerField(
        default=500 * _MIB,
        verbose_name="单音频上传上限(字节)",
    )
    subtitle_max_bytes = models.PositiveBigIntegerField(
        default=10 * _MIB,
        verbose_name="单字幕上传上限(字节)",
    )
    av_warn_bytes = models.PositiveBigIntegerField(
        default=40 * _GIB,
        verbose_name="音视频总容量警戒线(字节)",
    )
    av_quota_bytes = models.PositiveBigIntegerField(
        default=50 * _GIB,
        verbose_name="音视频总容量封顶(字节)",
    )

    panels = [
        HelpPanel(
            content=(
                "<p><strong>安全提示：</strong>本页控制大文件分片断点续传（需启用 RustFS）与全站音视频累计总配额。"
                "单文件采用 8 MiB 分片流式直传 RustFS，调至 10 GiB 不会撑爆程序内存，但请务必确认 RustFS 宿主机数据盘与备份空间充足并配置宿主机磁盘监控告警。</p>"
            )
        ),
        MultiFieldPanel(
            [
                FieldPanel("video_max_gib"),
                FieldPanel("audio_max_mib"),
                FieldPanel("subtitle_max_mib"),
            ],
            heading="单文件大小软上限（不可超过服务端 .env 硬天花板）",
        ),
        MultiFieldPanel(
            [
                FieldPanel("av_warn_gib"),
                FieldPanel("av_quota_gib"),
            ],
            heading="全站音视频累计容量护栏",
        ),
    ]

    class Meta:
        verbose_name = "音视频上传与配额设置"

    def clean(self):
        super().clean()
        if self.av_warn_bytes >= self.av_quota_bytes:
            raise ValidationError("容量警戒线必须小于全站总容量封顶。")

    @classmethod
    def get_effective_limits(cls) -> dict[str, int]:
        """返回受服务端硬上限裁剪后的全站有效配额字典（表未迁移时安全回退默认值）。"""
        hard_v = int(getattr(django_settings, "MEDIA_VIDEO_HARD_MAX_BYTES", 10 * _GIB))
        hard_a = int(getattr(django_settings, "MEDIA_AUDIO_HARD_MAX_BYTES", 1 * _GIB))
        hard_s = int(getattr(django_settings, "MEDIA_SUBTITLE_HARD_MAX_BYTES", 20 * _MIB))
        hard_site = int(getattr(django_settings, "MEDIA_SITE_HARD_MAX_BYTES", 100 * _GIB))

        v_soft, a_soft, s_soft = 5 * _GIB, 500 * _MIB, 10 * _MIB
        w_soft, q_soft = 40 * _GIB, 50 * _GIB
        try:
            obj = cls.objects.first()
            if obj is not None:
                v_soft = int(obj.video_max_bytes or v_soft)
                a_soft = int(obj.audio_max_bytes or a_soft)
                s_soft = int(obj.subtitle_max_bytes or s_soft)
                w_soft = int(obj.av_warn_bytes or w_soft)
                q_soft = int(obj.av_quota_bytes or q_soft)
        except DatabaseError:
            pass

        eff_quota = max(_MIB, min(q_soft, hard_site))
        eff_warn = min(w_soft, max(0, eff_quota - 1))
        return {
            "video_max_bytes": max(_MIB, min(v_soft, hard_v, eff_quota)),
            "audio_max_bytes": max(_MIB, min(a_soft, hard_a, eff_quota)),
            "subtitle_max_bytes": max(1024, min(s_soft, hard_s)),
            "av_warn_bytes": eff_warn,
            "av_quota_bytes": eff_quota,
            "video_hard_max_bytes": hard_v,
            "audio_hard_max_bytes": hard_a,
            "subtitle_hard_max_bytes": hard_s,
            "site_hard_max_bytes": hard_site,
        }
