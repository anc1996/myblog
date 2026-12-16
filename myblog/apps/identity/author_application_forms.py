"""作者申请及审核动作的输入；状态、账号与站点不接受表单赋值。"""

from django import forms

from identity.models import AuthorApplication


class AuthorApplicationForm(forms.ModelForm):
    class Meta:
        model = AuthorApplication
        fields = ["proposed_name", "statement"]
        widgets = {"statement": forms.Textarea(attrs={"rows": 5})}


class ApproveAuthorApplicationForm(forms.ModelForm):
    class Meta:
        model = AuthorApplication
        fields = ["result_message"]
        widgets = {"result_message": forms.Textarea(attrs={"rows": 3})}


class RejectAuthorApplicationForm(ApproveAuthorApplicationForm):
    result_message = forms.CharField(
        label="驳回说明（申请人可见）",
        max_length=AuthorApplication._meta.get_field("result_message").max_length,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
