"""Shared column ordering and strict ORM boundaries for public projections."""

from datetime import date

from django.db.models import Q


ORDER_FIELDS = {
    "tree_asc": ("root_path", "page_id"),
    "authored_asc": ("authored_on", "page_id"),
    "authored_desc": ("-authored_on", "-page_id"),
}
_AUTO_ORDER = {
    "standard": ("authored_desc", "authored_asc"),
    "study_toc": ("tree_asc", "tree_asc"),
    "reference_index": ("authored_desc", "authored_desc"),
}


def resolve_column_order(page, *, children: bool = False) -> tuple[str, str, str, bool]:
    """Return display mode, list order, reading order, and legacy compatibility."""
    mode = "standard" if children else getattr(page, "listing_mode", "standard")
    configured = "auto" if children else getattr(page, "default_sort_mode", "auto")
    if mode not in _AUTO_ORDER:
        mode = "standard"
    if configured in ORDER_FIELDS:
        return mode, configured, configured, False
    listing, reading = _AUTO_ORDER[mode]
    return mode, listing, reading, mode == "standard"


def reading_type_keys(type_keys) -> tuple[str, ...]:
    """Intersect the column's policy with the existing detail-reading capability."""
    from discovery.registry import get_archive_enabled_type_keys

    eligible = set(get_archive_enabled_type_keys())
    return tuple(key for key in type_keys if key in eligible)


def order_fields(sort: str, *, reverse: bool = False) -> tuple[str, str]:
    primary, tie = ORDER_FIELDS.get(sort, ORDER_FIELDS["authored_desc"])
    if reverse:
        return (
            primary[1:] if primary.startswith("-") else f"-{primary}",
            tie[1:] if tie.startswith("-") else f"-{tie}",
        )
    return primary, tie


def order_boundary(sort: str, value: date | str, page_id: int, *, reverse: bool = False) -> Q:
    """Select rows strictly after a boundary (strictly before when reversed)."""
    primary, tie = order_fields(sort, reverse=reverse)
    lookup = "lt" if primary.startswith("-") else "gt"
    primary, tie = primary.lstrip("-"), tie.lstrip("-")
    return Q(**{f"{primary}__{lookup}": value}) | Q(**{primary: value, f"{tie}__{lookup}": page_id})
