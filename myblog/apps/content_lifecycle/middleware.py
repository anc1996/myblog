"""
只读 HTTP 请求级回收站快照中间件。

目的：消除 Wagtail 后台 Explorer 列表逐行权限按钮重复查询 RecycleEntry 与各子表 path 的 N+1 开销，
同时零修改 Wagtail 源码、零跨请求/跨 worker 陈旧缓存风险。
"""

from content_lifecycle.permissions import (
    begin_recycled_snapshot,
    disable_recycled_snapshot_for_request,
    end_recycled_snapshot,
)

_READ_ONLY_METHODS = ("GET", "HEAD")


class RecycledSnapshotMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method not in _READ_ONLY_METHODS:
            return self.get_response(request)

        token = begin_recycled_snapshot()
        try:
            response = self.get_response(request)
            if getattr(response, "streaming", False):
                # 流式响应在中间件返回后才会迭代，提前关闭快照避免迭代期误用旧状态。
                disable_recycled_snapshot_for_request()
            elif callable(getattr(response, "render", None)) and not getattr(response, "is_rendered", True):
                # 在快照清理前完成普通 TemplateResponse 渲染，覆盖 Wagtail 后台列表的延迟模板渲染阶段。
                response = response.render()
            return response
        finally:
            end_recycled_snapshot(token)
