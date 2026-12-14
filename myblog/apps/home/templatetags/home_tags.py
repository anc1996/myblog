from itertools import chain

from django import template

register = template.Library()


@register.simple_tag
def get_home_quick_links(site_nav_data, directory_tree, limit=4) -> list[dict]:
    """仅复用上游已过滤的公开导航和一级栏目，不查询页面模型。"""
    if limit <= 0:
        return []

    seen_urls = {""}
    if isinstance(site_nav_data, dict):
        seen_urls.add((site_nav_data.get("home_url") or "").strip().rstrip("/"))
        nav_items = site_nav_data.get("nav_items")
    else:
        nav_items = site_nav_data

    configured = (
        (item.get("label"), item.get("url"), bool(item.get("is_external")))
        for item in nav_items or ()
    )
    directory = (
        (node.get("title"), node.get("url"), False)
        for node in directory_tree or ()
    )
    links = []
    for label, url, is_external in chain(configured, directory):
        url = (url or "").strip()
        url_key = url.rstrip("/")
        if not label or url_key in seen_urls:
            continue
        seen_urls.add(url_key)
        links.append({"label": label, "url": url, "is_external": is_external})
        if len(links) == limit:
            break
    return links
