"""Shared semantic-mark contracts for RichText and Draftail.

The class names are part of the stored RichText HTML contract. Keep the
feature names separate from the CSS classes so editor registration and public
HTML sanitisation use the same single source of truth.
"""

SEMANTIC_MARK_COLORS = ("red", "orange", "yellow", "green", "blue")

# Stored HTML classes. These values must remain stable for existing content.
SEMANTIC_RED = "cb-semantic-red"
SEMANTIC_ORANGE = "cb-semantic-orange"
SEMANTIC_YELLOW = "cb-semantic-yellow"
SEMANTIC_GREEN = "cb-semantic-green"
SEMANTIC_BLUE = "cb-semantic-blue"

SEMANTIC_MARK_CLASS_MAP = {
    "red": SEMANTIC_RED,
    "orange": SEMANTIC_ORANGE,
    "yellow": SEMANTIC_YELLOW,
    "green": SEMANTIC_GREEN,
    "blue": SEMANTIC_BLUE,
}
SEMANTIC_MARK_CLASSES = frozenset(SEMANTIC_MARK_CLASS_MAP.values())

# Draftail feature names intentionally do not double as stored CSS classes.
SEMANTIC_MARK_FEATURES = tuple(f"semantic-{color}" for color in SEMANTIC_MARK_COLORS)
SEMANTIC_MARK_FEATURE_TO_CLASS = {
    feature: SEMANTIC_MARK_CLASS_MAP[color]
    for feature, color in zip(SEMANTIC_MARK_FEATURES, SEMANTIC_MARK_COLORS)
}
SEMANTIC_MARK_CLASS_TO_FEATURE = {
    class_name: feature
    for feature, class_name in SEMANTIC_MARK_FEATURE_TO_CLASS.items()
}
SEMANTIC_MARK_STYLE_TYPES = {
    feature: f"CB_SEMANTIC_{color.upper()}"
    for feature, color in zip(SEMANTIC_MARK_FEATURES, SEMANTIC_MARK_COLORS)
}
SEMANTIC_MARK_LABELS = {
    "semantic-red": ("红", "重点/危险"),
    "semantic-orange": ("橙", "提醒"),
    "semantic-yellow": ("黄", "荧光底重点"),
    "semantic-green": ("绿", "主题强调"),
    "semantic-blue": ("蓝", "参考"),
}

__all__ = [
    "SEMANTIC_MARK_COLORS",
    "SEMANTIC_RED",
    "SEMANTIC_ORANGE",
    "SEMANTIC_YELLOW",
    "SEMANTIC_GREEN",
    "SEMANTIC_BLUE",
    "SEMANTIC_MARK_CLASS_MAP",
    "SEMANTIC_MARK_CLASSES",
    "SEMANTIC_MARK_FEATURES",
    "SEMANTIC_MARK_FEATURE_TO_CLASS",
    "SEMANTIC_MARK_CLASS_TO_FEATURE",
    "SEMANTIC_MARK_STYLE_TYPES",
    "SEMANTIC_MARK_LABELS",
]
