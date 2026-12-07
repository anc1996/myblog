"""
博客专属 StreamField 组合积木。

1. BlogIntroBlocks: 简介区块，仅允许 RichText 与 Markdown 组合；
2. BlogBodyBlocks: 正文区块，装配全套 10 个公共积木。
"""

import json

from django.core.exceptions import PermissionDenied
from wagtail import blocks
from wagtail.blocks.stream_block import StreamValue
from content_blocks.blocks import (
    CustomRichTextBlock,
    CustomMarkdownBlock,
    get_common_stream_blocks,
)
from content_blocks.blocks.interactive_html import CustomInteractiveHTMLBlock


class InteractiveHTMLUnavailable(PermissionDenied):
    """Do not silently discard a demo when loading or saving a Blog body."""


def interactive_html_values(stream):
    """Inspect only this block, without resolving unrelated lazy chooser values."""
    if isinstance(stream, StreamValue):
        for bound, raw in zip(stream._bound_blocks, stream._raw_data):
            if bound is not None and bound.block_type == "interactive_html":
                yield bound.value
            elif bound is None and raw and raw.get("type") == "interactive_html":
                yield raw.get("value")
        return
    if isinstance(stream, str):
        stream = json.loads(stream) if stream else []
    for item in stream or ():
        if isinstance(item, dict) and item.get("type") == "interactive_html":
            yield item.get("value")
        elif isinstance(item, (list, tuple)) and item and item[0] == "interactive_html":
            yield item[1] if len(item) > 1 else None


def has_interactive_html(stream):
    return any(True for _ in interactive_html_values(stream))


def reject_interactive_html(stream):
    if has_interactive_html(stream):
        raise InteractiveHTMLUnavailable("博客交互式 HTML 暂未开放，不能加载或保存此内容。")


class BlogIntroBlocks(blocks.StreamBlock):
    """文章简介专属积木流：允许富文本或 Markdown"""
    rich_text = CustomRichTextBlock(label="富文本简介")
    markdown = CustomMarkdownBlock(label="Markdown 简介")

    class Meta:
        label = "文章简介区块"


class BlogBodyBlocks(blocks.StreamBlock):
    """正文专属积木流：装配全部 15 个全站公共积木（含基础积木与结构化教程卡片）"""
    def __init__(self, **kwargs):
        children = get_common_stream_blocks(include_structured=True)
        super().__init__([*children, ("interactive_html", CustomInteractiveHTMLBlock())], **kwargs)

    class Meta:
        label = "文章正文区块"
