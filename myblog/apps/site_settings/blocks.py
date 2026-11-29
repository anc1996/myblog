"""
site_settings.blocks
全局导航菜单与社交链接 StreamField 积木定义。
"""

from urllib.parse import urlparse
from django.core.exceptions import ValidationError
from wagtail import blocks
from wagtail.blocks import PageChooserBlock
from wagtail.blocks.struct_block import StructBlockValidationError


class MenuItemBlock(blocks.StructBlock):
    """单个导航菜单项（支持页面链接与站外链接，支持徽标与子项）"""
    label = blocks.CharBlock(max_length=64, label="导航显示名称")
    badge = blocks.CharBlock(max_length=32, required=False, label="角标/提示 (如 NEW, HOT)")
    target_page = PageChooserBlock(required=False, label="选择站内页面")
    external_url = blocks.URLBlock(required=False, label="站外目标 URL (优先于站内页面)")
    is_external = blocks.BooleanBlock(required=False, default=False, label="在新窗口中打开")

    class Meta:
        icon = "link"
        label = "主导航项"


SOCIAL_PLATFORMS = [
    ("github", "GitHub"),
    ("twitter", "Twitter / X"),
    ("bilibili", "哔哩哔哩 (Bilibili)"),
    ("zhihu", "知乎 (Zhihu)"),
    ("wechat", "微信公众平台"),
    ("email", "电子邮箱 (Mailto)"),
    ("rss", "RSS / Atom 订阅"),
    ("custom", "自定义链接"),
]

ALLOWED_SOCIAL_PLATFORM_KEYS = {key for key, _ in SOCIAL_PLATFORMS}
SOCIAL_PLATFORM_LABELS = dict(SOCIAL_PLATFORMS)

# 除 StreamField 下拉选项外，前端额外内置单色 SVG 的常见平台（不改 ChoiceBlock 定义，避免产生无意义迁移）
EXTRA_SOCIAL_PLATFORM_ICONS = {
    "instagram": "Instagram",
    "weibo": "微博 (Weibo)",
    "youtube": "YouTube",
    "gitee": "Gitee",
    "telegram": "Telegram",
    "linkedin": "LinkedIn",
}
ALL_SOCIAL_ICON_KEYS = ALLOWED_SOCIAL_PLATFORM_KEYS | set(EXTRA_SOCIAL_PLATFORM_ICONS.keys())
ALL_SOCIAL_PLATFORM_LABELS = {**SOCIAL_PLATFORM_LABELS, **EXTRA_SOCIAL_PLATFORM_ICONS}

# 主流平台域名 -> 图标标识（使用严格域名后缀匹配，避免 evil-github.com 等子串伪造误匹配）
_SOCIAL_HOST_PLATFORM_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("github", ("github.com",)),
    ("gitee", ("gitee.com",)),
    ("twitter", ("x.com", "twitter.com")),
    ("bilibili", ("bilibili.com", "b23.tv")),
    ("zhihu", ("zhihu.com",)),
    ("wechat", ("mp.weixin.qq.com", "weixin.qq.com", "wechat.com")),
    ("instagram", ("instagram.com", "instagr.am")),
    ("weibo", ("weibo.com", "weibo.cn")),
    ("youtube", ("youtube.com", "youtu.be")),
    ("telegram", ("t.me", "telegram.me", "telegram.org")),
    ("linkedin", ("linkedin.com",)),
)


def _host_matches_domain(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def resolve_social_platform(raw_platform: str, safe_url: str) -> str:
    """
    解析社交链接最终展示图标标识：
    1. 已明确选择非 custom 的受支持平台时，直接尊重后台选择；
    2. 当存量数据或手工录入选择 custom（如旧站迁移的知乎、Instagram）时，
       按安全 URL 的协议/域名严格后缀自动识别真实平台，避免全部退化成通用地球图标。
    """
    raw = str(raw_platform or "custom").strip().lower()
    if raw in ALL_SOCIAL_ICON_KEYS and raw != "custom":
        return raw

    url = str(safe_url or "").strip()
    if not url:
        return "custom"

    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme == "mailto":
        return "email"

    path_lower = (parsed.path or "").lower()
    if url.startswith("/feeds") or path_lower.endswith((".xml", ".rss", ".atom")):
        return "rss"

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if host:
        for platform_key, domains in _SOCIAL_HOST_PLATFORM_RULES:
            if any(_host_matches_domain(host, domain) for domain in domains):
                return platform_key

    return "custom"


def sanitize_social_url(raw_url: str) -> tuple[str, bool]:
    """
    仅放行 https://、http://、mailto: 与站内单斜杠相对路径 /...；
    返回 (安全 URL 或空串, 是否站外新窗打开)。
    """
    url = str(raw_url or "").strip()
    if not url or any(ord(ch) < 32 for ch in url):
        return "", False
    if url.startswith("/"):
        if url.startswith("//"):
            return "", False
        return url, False

    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme in ("http", "https") and parsed.netloc:
        return url, True
    if scheme == "mailto":
        addr = (parsed.path or "").strip()
        if addr and "@" in addr and not any(ch.isspace() for ch in addr):
            return url, False
    return "", False


class SocialLinkBlock(blocks.StructBlock):
    """全站社交媒体链接"""
    platform = blocks.ChoiceBlock(choices=SOCIAL_PLATFORMS, default="github", label="社交平台类型")
    label = blocks.CharBlock(max_length=64, label="链接悬停标题")
    url = blocks.CharBlock(max_length=255, label="链接地址 (URL 或 mailto:...)")

    def clean(self, value):
        cleaned = super().clean(value)
        safe_url, _ = sanitize_social_url(cleaned.get("url", ""))
        if not safe_url:
            raise StructBlockValidationError(
                block_errors={
                    "url": ValidationError("请输入有效的 https://、http://、mailto: 邮箱或站内 / 开头链接。")
                }
            )
        cleaned["url"] = safe_url
        return cleaned

    class Meta:
        icon = "site"
        label = "社交媒体链接"
