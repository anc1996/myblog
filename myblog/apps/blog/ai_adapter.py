"""
BlogPage 的全站 AI 创作助手适配器。

只以正文积木 `body` 作为 AI 提取输入，严禁把旧的 `intro` 喂回模型循环生成新简介；
`intro` 对应 BlogIntroBlocks（StreamField 单块 Markdown），配置为
`insert_when_empty_else_preview`：仅当简介为空时直接插入，已有内容时仅在抽屉对比预览与复制。
"""

from content_ai.registry import AIFieldSpec, AIPageAdapter


def build_blog_ai_adapter() -> AIPageAdapter:
    """构造 BlogPage 的 AI 创作助手字段契约与能力声明。"""
    return AIPageAdapter(
        type_key="blog_page",
        model_label="blog.BlogPage",
        label="博客文章",
        source_fields=("body",),
        target_fields=(
            AIFieldSpec(
                field_name="title",
                label="文章标题",
                kind="text",
                max_length=255,
                prompt_key="title",
                dom_selector="#id_title",
                overwrite_policy="replace",
            ),
            AIFieldSpec(
                field_name="intro",
                label="文章简介",
                kind="streamfield_single_markdown",
                max_length=500,
                prompt_key="summary",
                dom_selector="[data-contentpath='intro']",
                overwrite_policy="insert_when_empty_else_preview",
            ),
            AIFieldSpec(
                field_name="tags",
                label="全站标签",
                kind="tags",
                prompt_key="tags",
                dom_selector="#id_tags",
                overwrite_policy="replace",
            ),
            AIFieldSpec(
                field_name="search_description",
                label="SEO 检索描述",
                kind="textarea",
                max_length=255,
                prompt_key="search_description",
                schema_description="80-120字纯文本搜索引擎与站内检索描述，提炼文章核心主题与关键技术词，不超过255字。",
                dom_selector="#id_search_description",
                overwrite_policy="replace",
            ),
        ),
        supported_abilities=("metadata",),
        # BlogPage 承载多种文体栏目，留空以优先由栏目绑定或站点默认模板决定
        default_template_key="",
    )


BLOG_PAGE_AI_ADAPTER = build_blog_ai_adapter()
