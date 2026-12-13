from datetime import UTC, datetime
from decimal import Decimal

from django import forms


class RateForm(forms.Form):
    percent = forms.DecimalField(
        label="Referral percentage", min_value=Decimal(0), max_value=Decimal(100), max_digits=5, decimal_places=2
    )
    effective_at = forms.CharField(
        label="Effective from (UTC)",
        max_length=16,
        widget=forms.TextInput(attrs={"type": "datetime-local", "step": 60}),
    )

    def clean_effective_at(self):
        try:
            return datetime.strptime(self.cleaned_data["effective_at"], "%Y-%m-%dT%H:%M").replace(tzinfo=UTC)
        except ValueError as exc:
            raise forms.ValidationError("Enter a date and time in UTC.") from exc
