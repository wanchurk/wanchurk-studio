"""A member's private shortcuts to sets of posting accounts; no post or account is written."""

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

from .models import ComposerAccountGroup


def _group_data(group, accounts):
    return {"id": str(group.pk), "name": group.name, "account_ids": sorted(str(a.pk) for a in accounts)}


def groups_for(request, social_accounts, *, scoped=False, readonly=False):
    """Groups shown above the picker, restricted to accounts this page already lists."""
    if scoped or readonly or not getattr(request, "workspace_membership", None):
        return {"groups": [], "can_manage": False}
    visible = Prefetch("accounts", queryset=social_accounts.only("pk"), to_attr="visible_accounts")
    return {
        "groups": [
            _group_data(group, group.visible_accounts)
            for group in request.workspace_membership.account_groups.prefetch_related(visible)
        ],
        "can_manage": True,
    }


def _error(request, message, status=400):
    return JsonResponse({"error": lookup(message) if is_chinese(request) else message}, status=status)


def _connected(workspace_id):
    return (
        SocialAccount.objects.for_workspace(workspace_id)
        .exclude(platform__in=("discord", "x", "wordpress"))
        .filter(connection_status=SocialAccount.ConnectionStatus.CONNECTED)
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
    if any(key in request.GET or key in request.POST for key in ("account", "account_scope")):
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


OAUTH_GROUP_SESSION_KEY = "social_oauth_group_id"


def store_pending_connect_group(request, workspace_id, platform: str) -> None:
    """Validate optional ``group_id`` on connect POST (requires ``create_posts``) and stash in session."""
    membership = getattr(request, "workspace_membership", None)
    if not membership or not membership.effective_permissions.get("create_posts"):
        request.session.pop(OAUTH_GROUP_SESSION_KEY, None)
        return
    raw_gid = request.POST.get("group_id", "").strip()
    if raw_gid:
        try:
            grp = membership.account_groups.filter(pk=UUID(raw_gid)).first()
        except ValueError:
            grp = None
        if grp:
            request.session[OAUTH_GROUP_SESSION_KEY] = {
                "workspace_id": str(workspace_id),
                "membership_id": str(membership.pk),
                "group_id": str(grp.pk),
            }
        else:
            request.session.pop(OAUTH_GROUP_SESSION_KEY, None)
    elif platform != "youtube" or request.POST.getlist("youtube_consent") != ["yes"]:
        request.session.pop(OAUTH_GROUP_SESSION_KEY, None)


def attach_pending_connect_group(request, workspace_id, account, *, membership=None, consume: bool = True) -> None:
    """Attach a newly connected account to an optional pending group owned by this membership."""
    pending = (
        request.session.pop(OAUTH_GROUP_SESSION_KEY, None) if consume else request.session.get(OAUTH_GROUP_SESSION_KEY)
    )
    if not isinstance(pending, dict) or pending.get("workspace_id") != str(workspace_id):
        return
    if str(account.workspace_id) != str(workspace_id):
        return
    if (
        account.platform in ("discord", "x", "wordpress")
        or account.connection_status != SocialAccount.ConnectionStatus.CONNECTED
    ):
        return
    if membership is None:
        membership = getattr(request, "workspace_membership", None)
    if (
        not membership
        or str(membership.pk) != pending.get("membership_id")
        or not membership.effective_permissions.get("create_posts")
    ):
        return
    try:
        grp = membership.account_groups.filter(pk=UUID(pending.get("group_id", ""))).first()
    except (TypeError, ValueError):
        return
    if grp:
        grp.accounts.add(account)
