"""
全站内容发现（ContentQuery）公共服务协议与数据合同。

所有内容发现入口（全站搜索、Tag 页、栏目后代、年月归档、类型列表）统一遵循本协议：
1. 输入通过 QuerySpec 统一表达过滤条件、搜索模式与排序规则；
2. 所有 Page 类型通过 TypeAdapter 注册协议接入，公共模块绝不反向依赖具体的 BlogPage / GuidePage 业务模型；
3. 输出通过 QueryResult 统一返回同快照下的列表、精确总数与分桶统计；
4. 支持 SEARCH-MODE-02 规则：模式 A 命中少于 5 条时提供 manual expansion 按钮；
5. 支持 RECYCLE-DISCOVERY-02 规则：游标失效重置标识。

本模块为纯接口契约与数据结构，导入时绝对无外部数据库或网络 IO。
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class PublicListingCapabilities:
    """页面类型接入全站公共列表（订阅 Feed 与时间线归档 Archive）的能力声明"""
    public_type_slug: str                          # 公开对外暴露的类型别名，如 "blog", "guide", "project"
    feed_enabled: bool = False                     # 是否允许进入全站及分类 RSS/Atom 订阅流
    archive_enabled: bool = False                  # 是否允许进入全站及分类时间线归档
    supported_dimensions: tuple[str, ...] = ("type", "tag", "author")  # 支持的订阅/归档维度


@dataclass(frozen=True)
class SuggestionCapabilities:
    """页面类型接入只读标签建议与自动相关文章候选的能力声明。"""

    tag_suggestions_enabled: bool = False
    auto_related_enabled: bool = False
    manual_related_supported: bool = False
    allowed_evidence_blocks: tuple[str, ...] = (
        "paragraph",
        "markdown",
        "rich_text",
        "heading",
        "list",
        "callout",
        "summary",
        "intro",
        "text",
    )


@dataclass(frozen=True)
class AnalyticsCapabilities:
    """页面类型或聚合入口接入全站数据分析、四档评价与精选排行体系的能力声明（纯数据结构，无 IO）"""
    kind: str  # "detail"（内容详情）或 "entry"（聚合入口）
    metric_keys: tuple[str, ...] = ()
    conversion_keys: tuple[str, ...] = ()
    rating_enabled: bool = False
    rank_eligible: bool = False
    curation_eligible: bool = False
    entry_kind: str = ""
    body_markers: tuple[str, ...] = ()
    review_cycle_days: int | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("detail", "entry"):
            raise ValueError(
                f"AnalyticsCapabilities.kind must be 'detail' or 'entry', got {self.kind!r}"
            )
        # 聚合入口不参与文章评价、榜单竞争与精选推荐
        if self.kind == "entry" and (
            self.rating_enabled or self.rank_eligible or self.curation_eligible
        ):
            raise ValueError(
                "AnalyticsCapabilities with kind='entry' cannot enable "
                "rating_enabled, rank_eligible, or curation_eligible"
            )


@dataclass(frozen=True)
class EntryAnalyticsSpec:
    """非 TypeAdapter 聚合入口（首页、作者专栏、站内搜索等）的独立分析能力注册声明"""
    entry_kind: str
    model_label: str = ""
    analytics_capabilities: AnalyticsCapabilities = field(
        default_factory=lambda: AnalyticsCapabilities(kind="entry")
    )

    def __post_init__(self) -> None:
        if not self.entry_kind:
            raise ValueError("EntryAnalyticsSpec.entry_kind must be non-empty")
        if self.analytics_capabilities.kind != "entry":
            raise ValueError(
                "EntryAnalyticsSpec.analytics_capabilities.kind must be 'entry', "
                f"got {self.analytics_capabilities.kind!r}"
            )


@dataclass(frozen=True)
class PublishedListingTerm:
    """发布列表中的分类项数据结构（用于维度检索与订阅）"""
    dimension: str       # "type" | "tag" | "author" | "topic"
    namespace: str       # "global" | "type" | "tag" | "author" | "guides"
    object_key: str      # 唯一标识，如 "blog", "python", "anc", "database"
    label: str           # 用户可见名称，如 "博客文章", "Python", "anc", "数据库架构"


@dataclass(frozen=True)
class TextSegment:
    """单个逻辑文本段数据结构（标题、简介或正文）"""
    field_name: str  # 'title' | 'intro' | 'body'
    text: str
    char_offset: int = 0


@dataclass(frozen=True)
class PublishedAuthorRef:
    """页面类型适配器提取的原始作者引用（尚未解析为公开展示名片）"""
    person_id: int
    role: str = ""
    sort_order: int = 0


@dataclass(frozen=True)
class PublishedPayload:
    """页面类型适配器从有效发布快照中提取的统一发布载荷"""
    page_id: int
    document_uuid: str
    type_key: str
    title: str
    url_path: str
    authored_on: date
    summary: str
    text_segments: list[TextSegment] = field(default_factory=list)
    tag_ids: list[int] = field(default_factory=list)
    tags_data: list[dict[str, Any]] = field(default_factory=list)
    author_refs: list[PublishedAuthorRef] = field(default_factory=list)
    extra_data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class QuerySpec:
    """公共内容查询参数规范"""
    q: str | None = None
    type_keys: list[str] = field(default_factory=list)
    site_id: int | None = None
    root_page_id: int | None = None
    root_tree_path: str | None = None
    root_tree_depth: int | None = None
    allow_root_auto_project: bool = True
    tree_scope: str = "descendants"  # 'descendants' | 'children'
    include_root: bool = False
    page_id: int | None = None
    tag_ids: list[int] = field(default_factory=list)
    tag_mode: str = "ANY"  # 'ANY' | 'ALL'
    author_slugs: list[str] = field(default_factory=list)
    author_role: str | None = None
    year: int | None = None
    month: int | None = None
    date_from: date | None = None
    date_to: date | None = None
    sort: str = "relevance"  # 'relevance' | 'tree_asc' | 'authored_desc' | 'authored_asc'
    expand: str = "auto"     # 'auto' | 'off' | 'on' (控制模式 C)
    secondary: str = "none"  # 'none' | 'words' (SEARCH-MODE-02: 手动展开模式 B)
    search_fields: str = "all"  # 'all' | 'title'
    include_listing_scope: bool = False  # 是否为栏目/大厅严格列表模式 (D4-A / B-03)
    navigation_type_keys: list[str] = field(default_factory=list)  # 子栏目导航允许的类型白名单
    navigation_cursor: str | None = None  # 子栏目导航翻页游标 (D4-A)
    facets: list[str] = field(default_factory=list)
    page_size: int = 20
    cursor: str | None = None
    page: int | None = None
    seek_date: date | None = None
    seek_direction: str = "date"  # 'date' | 'oldest'
    count_mode: str = "exact"  # 'exact' | 'bounded'
    use_keyset: bool = False
    compute_facets_flag: bool = True
    extra_filters: dict[str, Any] = field(default_factory=dict)
    authored_through: date | None = None  # 正式连读只包含截至该日成文的内容
    track_sequence: bool = False          # 仅携带展示序号，不用于定位边界


@dataclass(frozen=True)
class SearchResultItem:
    """单条内容展示结构"""
    page_id: int
    effective_revision_id: int
    type_key: str
    title: str
    url: str
    authored_on: date
    summary: str
    highlights: list[dict[str, Any]] = field(default_factory=list)
    match_mode: str = "FILTER"  # 'A' | 'B' | 'C' | 'FILTER'
    score_key: int = 0
    tags: list[dict[str, Any]] = field(default_factory=list)
    column_metadata: dict[str, Any] = field(default_factory=dict)
    cover_url: str = ""
    authors: list[dict[str, Any]] = field(default_factory=list)
    view_count: int | None = None
    direct_child_count: int = 0
    direct_child_count_label: str = ""
    type_label: str = ""
    title_html: str = ""
    summary_html: str = ""


@dataclass(frozen=True)
class QueryResult:
    """公共查询服务返回结果结构"""
    items: list[SearchResultItem]
    total_count: int
    facets: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    archive_groups: list[dict[str, Any]] = field(default_factory=list)
    next_cursor: str | None = None
    previous_cursor: str | None = None  # D1-A: 签名 keyset 游标上一页
    navigation_items: list[dict[str, Any]] = field(default_factory=list)  # D4-A: 直接子栏目导航项
    navigation_next_cursor: str | None = None
    navigation_previous_cursor: str | None = None
    navigation_total_count: int = 0
    match_policy: str = "default"
    expansion_used: bool = False
    secondary_used: bool = False
    corpus_epoch: int = 1
    cursor_reset: bool = False  # RECYCLE-DISCOVERY-02: 游标失效自动重置首页轻提示
    pagination: dict[str, Any] = field(default_factory=dict)
    count_meta: dict[str, Any] = field(default_factory=dict)
    sequence_start: int | None = None


@runtime_checkable
class TypeAdapterContract(Protocol):
    """业务 Page 类型接入公共内容发现的适配器协议"""
    type_key: str
    model_label: str
    schema_version: int
    extractor_version: int
    allowed_filters: list[str]
    weight_profile: dict[str, float]

    def extract(self, published_snapshot: Any) -> Any:
        """从已核验的有效发布版本快照中提取统一的发布载荷"""
        ...
