"""Private composer picker preferences; none of these actions writes a post or social account."""

from uuid import UUID

from django import forms
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Prefetch
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST

from apps.members.decorators import require_permission, skip_last_workspace_tracking
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.ui_zh.language import is_chinese
from apps.ui_zh.middleware import lookup

from .account_picker import picker_context as display_picker_context
from .models import ComposerAccountGroup


def _group_data(group, accounts):
    return {"id": str(group.pk), "name": group.name, "account_ids": sorted(str(a.pk) for a in accounts)}


def picker_context(request, social_accounts, *, identities, scoped, readonly):
    # Receive the actual compose queryset, already restricted by ?account=.
    groups = []
    if not scoped and not readonly:
        visible = Prefetch("accounts", queryset=social_accounts.only("pk"), to_attr="visible_accounts")
        groups = [
            _group_data(g, g.visible_accounts)
            for g in request.workspace_membership.account_groups.prefetch_related(visible)
        ]
    return {
        **display_picker_context(social_accounts, identities),
        "groups": groups,
        "can_manage": not scoped and not readonly,
    }


def _error(request, message, status=400):
    return JsonResponse({"error": lookup(message) if is_chinese(request) else message}, status=status)


def _connected(workspace_id):
    return SocialAccount.objects.for_workspace(workspace_id).filter(
        connection_status=SocialAccount.ConnectionStatus.CONNECTED
    )


class _AccountSelection(forms.Form):
    account_ids = forms.ModelMultipleChoiceField(queryset=SocialAccount.objects.none())

    def __init__(self, data, workspace_id):
        super().__init__(data)
        self.fields["account_ids"].queryset = _connected(workspace_id).select_for_update().only("pk").order_by("pk")


@skip_last_workspace_tracking
@login_required
@require_permission("create_posts")
@require_POST
@transaction.atomic
def manage_account_groups(request, workspace_id):
    if any(key in data for data in (request.GET, request.POST) for key in ("account", "account_scope")):
        return _error(request, "Open the full composer to manage account groups.", status=403)
    # Serialize changes to this member's groups (including duplicate names), and
    # recheck the role in case the membership changed since URL resolution.
    membership = get_object_or_404(
        WorkspaceMembership.objects.select_for_update(),
        pk=request.workspace_membership.pk,
        workspace_id=workspace_id,
        user=request.user,
    )
    if not membership.effective_permissions.get("create_posts"):
        return _error(request, "You cannot manage account groups in this workspace.", status=403)
    action = request.POST.get("action")
    if action not in {"create", "rename", "replace", "remove"}:
        return _error(request, "Unknown account group action.")
    group = None
    if action != "create":
        try:
            group_id = UUID(request.POST.get("group_id", ""))
        except ValueError:
            return _error(request, "Account group not found.", status=404)
        group = membership.account_groups.filter(pk=group_id).first()
        if group is None:
            return _error(request, "Account group not found.", status=404)
        if action == "remove":
            group.delete()
            return JsonResponse({"removed": str(group_id)})

    name = request.POST.get("name", "").strip()
    if action in {"create", "rename"}:
        if not name or len(name) > ComposerAccountGroup._meta.get_field("name").max_length or "\x00" in name:
            return _error(request, "Enter a group name of 1 to 80 characters.")
        if membership.account_groups.filter(name=name).exclude(pk=group.pk if group else None).exists():
            return _error(request, "You already have a group with that name.", status=409)
        if group is not None:
            group.name = name
            group.save(update_fields=["name"])
            visible = group.accounts.filter(pk__in=_connected(workspace_id)).only("pk")
            return JsonResponse({"group": _group_data(group, visible)})

    form = _AccountSelection(request.POST, workspace_id)
    if not form.is_valid():
        return _error(request, "Select connected accounts from this workspace only.")
    accounts = list(form.cleaned_data["account_ids"])
    if group is None:
        group = membership.account_groups.create(name=name)
    group.accounts.set(accounts)
    return JsonResponse({"group": _group_data(group, accounts)}, status=201 if action == "create" else 200)
