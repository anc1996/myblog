from urllib.parse import unquote, urlsplit

from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

from content_lifecycle.permissions import is_page_or_ancestor_recycled


def safe_admin_next_url(url):
    if not url or not url.startswith("/admin/") or any(ord(char) < 32 for char in url):
        return None
    if not url_has_allowed_host_and_scheme(url, allowed_hosts=set()):
        return None
    # Browsers and proxies can normalize dot segments and backslashes.
    path = unquote(urlsplit(url).path)
    if "\\" in path or {".", ".."}.intersection(path.split("/")):
        return None
    return url


def page_listing_return_url(page, next_url):
    """Call only after authorizing access to the target page."""
    if next_url:
        return next_url
    parent = page.get_parent()
    if parent is not None:
        return reverse("wagtailadmin_explore", args=[parent.pk])
    return reverse("wagtailadmin_explore_root")


def page_content_links(page, user):
    if is_page_or_ancestor_recycled(page):
        return {}
    return {
        "edit_page_url": (
            reverse("wagtailadmin_pages:edit", args=[page.pk])
            if page.permissions_for_user(user).can_edit()
            else None
        ),
        "public_page_url": page.url if page.live else None,
    }
