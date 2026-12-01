"""Forms for the Unified Social Inbox."""

from django import forms

from .conversations import MESSAGES_PER_PAGE
from .models import InboxMessage, InboxSLAConfig, SavedReply


class ReplyForm(forms.Form):
    body = forms.CharField(
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": "Write a reply...",
                "class": "form-input w-full",
            }
        ),
    )


class InternalNoteForm(forms.Form):
    body = forms.CharField(
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "placeholder": "Add an internal note...",
                "class": "form-input w-full",
            }
        ),
    )


class AssignForm(forms.Form):
    assigned_to = forms.UUIDField(required=False)


class StatusForm(forms.Form):
    status = forms.ChoiceField(choices=InboxMessage.Status.choices)


class SentimentForm(forms.Form):
    sentiment = forms.ChoiceField(choices=InboxMessage.Sentiment.choices)


class BulkActionForm(forms.Form):
    message_ids = forms.CharField(max_length=MESSAGES_PER_PAGE * 40)
    action = forms.ChoiceField(
        choices=[
            ("mark_read", "Mark as Read"),
            ("resolve", "Resolve"),
            ("archive", "Archive"),
            ("assign", "Assign"),
        ]
    )
    value = forms.CharField(required=False)

    def clean_value(self):
        value = self.cleaned_data["value"]
        if self.cleaned_data.get("action") == "assign":
            if hasattr(self.data, "getlist") and len(self.data.getlist(self.add_prefix("value"))) > 1:
                raise forms.ValidationError("Select one team member.")
            field = forms.UUIDField()
            target = field.clean(value)
            # UUIDField also accepts misplaced hyphens; never repair a malformed target.
            if str(self.data.get(self.add_prefix("value"))).lower() not in (str(target), target.hex):
                raise forms.ValidationError(field.error_messages["invalid"], code="invalid")
            return target
        return value

    def clean_message_ids(self):
        ids = self.cleaned_data["message_ids"].split(",")
        if len(ids) > MESSAGES_PER_PAGE:
            raise forms.ValidationError("Select at most one page of messages.")
        field = forms.UUIDField()
        return list(dict.fromkeys(field.clean(value.strip()) for value in ids))


class SavedReplyForm(forms.ModelForm):
    class Meta:
        model = SavedReply
        fields = ["title", "body"]
        widgets = {
            "title": forms.TextInput(
                attrs={
                    "class": "form-input w-full",
                    "placeholder": "Reply title",
                }
            ),
            "body": forms.Textarea(
                attrs={
                    "class": "form-input w-full",
                    "rows": 4,
                    "placeholder": "Reply body. Use {sender_name}, {account_name}, {post_url} for variables.",
                }
            ),
        }


class SLAConfigForm(forms.ModelForm):
    class Meta:
        model = InboxSLAConfig
        fields = ["target_response_minutes", "is_active", "auto_resolve_on_reply"]
        widgets = {
            "target_response_minutes": forms.NumberInput(
                attrs={
                    "class": "form-input w-full",
                    "min": 1,
                }
            ),
        }
