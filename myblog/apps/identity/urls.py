"""
前台会员中心与账号凭证路由定义 (identity.urls)。
"""

from django.urls import path

from identity import author_application_views, reading_views, views

app_name = "identity"

urlpatterns = [
    path("account/register/", views.register_view, name="register"),
    path("account/login/", views.login_view, name="login"),
    path("account/logout/", views.logout_view, name="logout"),
    path("account/profile/", views.profile_view, name="profile"),
    path("account/author-application/", author_application_views.author_application, name="author_application"),
    path("account/password-change/", views.force_password_change_view, name="force_password_change"),
    path("reading/", reading_views.reading, name="reading"),
    path("reading/bookmarks/clear/", reading_views.bookmark_clear, name="reading_bookmark_clear"),
    path("reading/bookmarks/<int:page_id>/", reading_views.bookmark_set, name="reading_bookmark_set"),
]
