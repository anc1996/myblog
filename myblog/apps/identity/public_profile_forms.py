"""公开设置只接受显示选项、确认和当前表单版本。"""

from django import forms


PUBLIC_OPTIONS = ("show_nickname", "show_avatar", "show_bio", "show_articles")


class MemberPublicProfileForm(forms.Form):
    show_nickname = forms.BooleanField(required=False, label="显示昵称")
    show_avatar = forms.BooleanField(required=False, label="显示头像")
    show_bio = forms.BooleanField(required=False, label="显示简介")
    show_articles = forms.BooleanField(required=False, label="显示我的署名文章")
    confirm_username_public = forms.BooleanField(required=False, label="我确认公开登录用户名")
    expected_updated_at = forms.CharField(widget=forms.HiddenInput, max_length=129, strip=False)

    def clean_confirm_username_public(self):
        # CheckboxInput 默认会把某些非空字符串（如 "off"）误判为明确同意。
        return str(self.data.get("confirm_username_public", "")).lower() in {"on", "true", "1"}
