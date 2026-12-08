import re

from wagtail import blocks
from wagtail.blocks.base import BlockWidget

from blog.blocks import has_interactive_html
from content_blocks.blocks.interactive_html import (
    interactive_html_dev_trial_enabled,
    interactive_html_public_enabled,
    is_interactive_html_superuser,
)
from content_lifecycle.forms import CustomBasePageAdminForm


class BlogTrialPageAdminForm(CustomBasePageAdminForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.allow_trial_body = (
            (interactive_html_dev_trial_enabled() or interactive_html_public_enabled())
            and is_interactive_html_superuser(self.for_user)
        )
        body_field = self.fields.get("body")
        if body_field is not None and not self.allow_trial_body:
            # Alter the editor only: the storage declaration must always round-trip
            # imported and historical bodies, regardless of the runtime flags.
            body_field.widget = BlockWidget(blocks.StreamBlock([
                (name, child) for name, child in body_field.block.child_blocks.items()
                if name != "interactive_html"
            ]))

    def clean(self):
        data = super().clean()
        if "body" in self.fields and not self.allow_trial_body and (
            has_interactive_html(data.get("body"))
            or has_interactive_html(self.instance.body)
            # Wagtail otherwise discards unknown blocks submitted to the smaller widget.
            or any(value == "interactive_html" and re.fullmatch(
                rf"{re.escape(self.add_prefix('body'))}-[0-9]+-type", key,
            ) for key, value in self.data.items())
        ):
            # A preview POST can otherwise write the source to Wagtail FormState
            # without ever reaching Page.save() or Page.save_revision().
            self.add_error("body", "不允许通过此表单提交交互式 HTML。")
        return data
