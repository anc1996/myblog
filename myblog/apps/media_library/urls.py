"""
媒体网关路由定义。
"""

from django.urls import path
from identity.avatars import serve_avatar_gateway
from media_library.delivery import serve_media_asset, serve_rendition_asset, serve_subtitle_asset

urlpatterns = [
    # 必须显式注册在 <str:asset_type>/<uuid:asset_id> 之前，避免 subtitle 被通配路由截胡
    path("media-gateway/subtitle/<uuid:public_id>/", serve_subtitle_asset, name="media_gateway_subtitle"),
    path("media-gateway/<str:asset_type>/<uuid:asset_id>/", serve_media_asset, name="media_gateway_asset"),
    path("media-gateway/rendition/<int:rendition_id>/", serve_rendition_asset, name="media_gateway_rendition"),
    path("avatar-gateway/<uuid:avatar_token>/", serve_avatar_gateway, name="avatar_gateway"),
]
