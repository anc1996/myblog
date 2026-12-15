from django.urls import path

from . import reading_views

app_name = "reading"

urlpatterns = [
    path("resolve/", reading_views.resolve_articles, name="resolve"),
    path("bookmarks/clear/", reading_views.bookmark_clear, name="bookmark_clear"),
    path("bookmarks/<int:page_id>/", reading_views.bookmark_set, name="bookmark_set"),
]
