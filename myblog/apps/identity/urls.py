"""
前台会员中心与账号凭证路由定义 (identity.urls)。
"""

from django.urls import path

from identity import author_application_views, public_profile_views, reading_views, views

app_name = "identity"

urlpatterns = [
    path("account/register/", views.register_view, name="register"),
    path("account/login/", views.login_view, name="login"),
    path("account/logout/", views.logout_view, name="logout"),
    path("account/profile/", views.profile_view, name="profile"),
    path("account/public-profile/", public_profile_views.public_profile_settings, name="public_profile_settings"),
    path("account/public-profile/preview/", public_profile_views.public_profile_preview, name="public_profile_preview"),
    path("u/<str:username>/", public_profile_views.public_profile, name="public_profile"),
    path("account/author-application/", author_application_views.author_application, name="author_application"),
    path("account/password-change/", views.force_password_change_view, name="force_password_change"),
    path("reading/", reading_views.reading, name="reading"),
    path("reading/bookmarks/clear/", reading_views.bookmark_clear, name="reading_bookmark_clear"),
    path("reading/bookmarks/<int:page_id>/", reading_views.bookmark_set, name="reading_bookmark_set"),
]
