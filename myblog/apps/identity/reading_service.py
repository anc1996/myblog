"""账号收藏的写入和有界读取；公开资格始终由文章查询服务裁决。"""

from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from wagtail.models import Page

from content_lifecycle.public_access import resolve_public_site_for_request
from discovery.public_articles import MAX_PUBLIC_ARTICLE_IDS, resolve_public_articles
from identity.models import ReadingBookmark, User

_CURSOR_SALT = "identity.reading.bookmarks.v1"
_MAX_BATCHES = 3


class InvalidBookmarkCursor(ValueError):
    pass


def resolve_reading_site(request):
    request.get_host()  # 先执行 Django 的 ALLOWED_HOSTS 校验，再精确匹配站点端口。
    return resolve_public_site_for_request(request, exact_port=True)


def _lock_active_user(user):
    # 收藏、取消、清空与受控删号共用用户行锁；必须先锁 User，再处理 Page 或收藏。
    locked_user = User.objects.select_for_update().filter(pk=user.pk).first()
    if locked_user is None or not locked_user.is_active:
        raise PermissionDenied
    return locked_user


@transaction.atomic
def set_bookmark(*, request, user, page_id, bookmarked: bool):
    user = _lock_active_user(user)
    site = resolve_reading_site(request)
    if site is None:
        raise Http404
    if not bookmarked:
        ReadingBookmark.objects.filter(user_id=user.pk, site_id=site.pk, page_id=page_id).delete()
        return

    page = Page.objects.select_for_update().filter(pk=page_id).only("id").first()
    if page is None or page.pk not in resolve_public_articles(request=request, page_ids=(page_id,)):
        raise Http404
    ReadingBookmark.objects.get_or_create(user=user, site=site, page=page)


@transaction.atomic
def clear_bookmarks(*, user, site) -> int:
    user = _lock_active_user(user)
    deleted, _ = ReadingBookmark.objects.filter(user_id=user.pk, site_id=site.pk).delete()
    return deleted


def is_page_bookmarked(*, user, site_id, page_id) -> bool:
    return ReadingBookmark.objects.filter(user_id=user.pk, site_id=site_id, page_id=page_id).exists()


def _decode_cursor(cursor, *, user, site):
    if len(cursor) > 256:
        raise InvalidBookmarkCursor
    try:
        user_id, site_id, timestamp, row_id = signing.loads(cursor, salt=_CURSOR_SALT)
        created_at = parse_datetime(timestamp)
        if (user_id, site_id) != (user.pk, site.pk) or created_at is None or timezone.is_naive(created_at):
            raise ValueError
        return created_at, row_id
    except (signing.BadSignature, ValueError, TypeError) as exc:
        raise InvalidBookmarkCursor from exc


def list_bookmarks(*, request, user, site, cursor=None, limit=20) -> dict:
    limit = max(1, min(limit, MAX_PUBLIC_ARTICLE_IDS))
    rows = ReadingBookmark.objects.filter(user_id=user.pk, site_id=site.pk).order_by("-created_at", "-id")
    position = _decode_cursor(cursor, user=user, site=site) if cursor else None
    items = []
    has_more = False
    for _ in range(_MAX_BATCHES):
        batch_query = rows
        if position is not None:
            created_at, row_id = position
            batch_query = rows.filter(Q(created_at__lt=created_at) | Q(created_at=created_at, id__lt=row_id))

        batch = list(batch_query.values_list("created_at", "id", "page_id")[:MAX_PUBLIC_ARTICLE_IDS + 1])
        articles = resolve_public_articles(request=request, page_ids=[row[2] for row in batch[:MAX_PUBLIC_ARTICLE_IDS]])
        for created_at, row_id, page_id in batch[:MAX_PUBLIC_ARTICLE_IDS]:
            article = articles.get(page_id)
            if article is not None:
                if len(items) == limit:
                    break  # 下一页必须从这条未返回的公开记录之前继续。
                items.append({
                    "page_id": page_id,
                    "title": article.title,
                    "url": article.url,
                    "authored_on": article.authored_on,
                    "created_at": created_at,
                })
            position = (created_at, row_id)
        else:
            if len(batch) > MAX_PUBLIC_ARTICLE_IDS:
                continue
            break
        has_more = True
        break
    else:
        # 达到扫描上限仍有候选：即使本页为空，也给出游标以越过已检查的下架记录。
        has_more = True

    next_cursor = None
    if has_more:
        created_at, row_id = position
        next_cursor = signing.dumps((user.pk, site.pk, created_at.isoformat(), row_id), salt=_CURSOR_SALT)
    return {"items": items, "next_cursor": next_cursor, "has_more": has_more}
