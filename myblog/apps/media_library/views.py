from functools import cache, wraps

from django.http import HttpResponseNotFound, HttpResponseRedirect
from wagtail.images.views.images import URLGeneratorView

from .access import is_active_media_superuser
from .storage import has_private_media_prefix


@cache
def install_private_image_url_generator_guard():
    """Wagtail's signed image URL generator is not a private-media gateway."""
    original = URLGeneratorView.get

    @wraps(original)
    def guarded_get(view, request, image_id, *args, **kwargs):
        image = view.model.objects.filter(pk=image_id, file__startswith="p/").only("public_id", "file").first()
        if image is not None and has_private_media_prefix(image.file.name):
            response = (
                HttpResponseRedirect(image.gateway_url)
                if is_active_media_superuser(request) else HttpResponseNotFound()
            )
            response["Cache-Control"] = "private, no-store"
            return response
        return original(view, request, image_id, *args, **kwargs)

    URLGeneratorView.get = guarded_get
