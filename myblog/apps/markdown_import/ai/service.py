"""兼容转发层：指向全站共享 content_ai.engine.service。"""

from content_ai.engine.service import (
    align_tags_to_vocabulary,
    generate_metadata_with_fallback,
    normalize_tags_list,
)

__all__ = [
    "align_tags_to_vocabulary",
    "generate_metadata_with_fallback",
    "normalize_tags_list",
]
