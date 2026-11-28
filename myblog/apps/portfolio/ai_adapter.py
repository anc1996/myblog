"""
ProjectPage 的全站 AI 创作助手适配器。

以项目详情正文 `body` 为唯一输入源，生成项目标题、项目摘要、技术标签与 SEO 检索描述，
默认绑定 `project_showcase` 提示词模板。
"""

from content_ai.registry import AIFieldSpec, AIPageAdapter


def build_project_ai_adapter() -> AIPageAdapter:
    """构造 ProjectPage 的 AI 创作助手字段契约与能力声明。"""
    return AIPageAdapter(
        type_key="project_page",
        model_label="portfolio.ProjectPage",
        label="项目作品",
        source_fields=("body",),
        target_fields=(
            AIFieldSpec(
                field_name="title",
                label="项目名称",
                kind="text",
                max_length=255,
                prompt_key="title",
                dom_selector="#id_title",
                overwrite_policy="replace",
            ),
            AIFieldSpec(
                field_name="summary",
                label="项目摘要",
                kind="textarea",
                max_length=500,
                prompt_key="summary",
                dom_selector="#id_summary",
                overwrite_policy="replace",
            ),
            AIFieldSpec(
                field_name="tags",
                label="技术标签",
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
                schema_description="80-120字纯文本搜索引擎与站内检索描述，突出项目名称、解决的问题与核心技术栈，不超过255字。",
                dom_selector="#id_search_description",
                overwrite_policy="replace",
            ),
        ),
        supported_abilities=("metadata",),
        default_template_key="project_showcase",
    )


PROJECT_PAGE_AI_ADAPTER = build_project_ai_adapter()
