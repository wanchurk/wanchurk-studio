from django import forms
from django.contrib.auth.forms import BaseUserCreationForm
from django.utils.translation import gettext_lazy as _

from apps.accounts.models import User

from .services import email_in_use

EMAIL_IN_USE = _("This email address is already in use.")


class OperatorCreationForm(BaseUserCreationForm):
    name = forms.CharField(label=_("Name"), max_length=255)
    view_site_users = forms.BooleanField(label=_("View site users (read only)"), required=False)
    import_verified_receipts = forms.BooleanField(label=_("Import verified receipts"), required=False)
    manage_referral_rate = forms.BooleanField(label=_("Change the referral rate"), required=False)

    class Meta:
        model = User
        fields = (
            "name",
            "email",
            "password1",
            "password2",
            "view_site_users",
            "import_verified_receipts",
            "manage_referral_rate",
        )
        labels = {"email": _("Email address")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["password1"].label = _("New password")
        self.fields["password2"].label = _("Confirm new password")
        for key in ("name", "email", "password1", "password2"):
            self.fields[key].widget.attrs["class"] = "form-input-styled"

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if email_in_use(email):
            raise forms.ValidationError(EMAIL_IN_USE, code="duplicate_email")
        return email
