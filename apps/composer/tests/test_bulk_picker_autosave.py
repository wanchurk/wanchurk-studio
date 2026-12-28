"""The account picker stages delivery choices; only an explicit save commits them."""

import json
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


@pytest.fixture
def scheduled(client, org_owner, organization):
    ws = Workspace.objects.create(organization=organization, name="Picker fixture")
    WorkspaceMembership.objects.create(user=org_owner, workspace=ws, workspace_role="owner")
    client.force_login(org_owner)
    accounts = [
        SocialAccount.objects.create(workspace=ws, platform="facebook", account_platform_id=name, account_name=name)
        for name in ("First", "Sibling", "Not scheduled")
    ]
    when = timezone.now() + timedelta(days=3)
    post = Post.objects.create(
        workspace=ws,
        author=org_owner,
        title="Original title",
        caption="Original caption",
        first_comment="Original comment",
        internal_notes="Original notes",
        tags=["original"],
        scheduled_at=when,
    )
    for account in accounts[:2]:
        PlatformPost.objects.create(post=post, social_account=account, scheduled_at=when, status="scheduled")
    return post, accounts


def content(post):
    return {
        "title": post.title,
        "caption": post.caption,
        "first_comment": post.first_comment,
        "internal_notes": post.internal_notes,
        "tags": ",".join(post.tags),
    }


def deliveries(post):
    return list(post.platform_posts.order_by("pk").values())


@pytest.mark.parametrize("choice", ["clear", "all"])
def test_unchanged_autosave_does_not_touch_parent_or_deliveries(client, scheduled, choice):
    post, accounts = scheduled
    before = deliveries(post)
    updated = post.updated_at
    selection = "" if choice == "clear" else ",".join(str(account.pk) for account in accounts)
    url = reverse("composer:autosave_edit", args=[post.workspace_id, post.pk])
    # A cached version of the composer still sends the complete form.
    response = client.post(url, {**content(post), "selected_accounts": selection})
    assert response.status_code in (200, 204)
    assert deliveries(post) == before
    post.refresh_from_db()
    assert post.updated_at == updated


def test_editing_only_text_after_a_picker_change_leaves_delivery_set_intact(client, scheduled):
    post, accounts = scheduled
    before, saved_content = deliveries(post), content(post)
    url = reverse("composer:autosave_edit", args=[post.workspace_id, post.pk])
    # A selection replacing both scheduled accounts is still not a save command.
    response = client.post(url, {"caption": "Edited caption", "selected_accounts": str(accounts[2].pk)})
    assert response.status_code == 200
    post.refresh_from_db()
    assert content(post) == {**saved_content, "caption": "Edited caption"}
    assert deliveries(post) == before


def test_picker_only_autosave_does_not_create_empty_draft(client, scheduled):
    post, accounts = scheduled
    url = reverse("composer:autosave", args=[post.workspace_id])
    before = set(post.workspace.posts.values_list("pk", flat=True))
    response = client.post(url, {"title": "", "caption": "", "tags": "", "selected_accounts": str(accounts[2].pk)})
    assert response.status_code in (200, 204)
    assert set(post.workspace.posts.values_list("pk", flat=True)) == before


def test_text_only_autosave_can_create_then_edit_one_draft_without_deliveries(client, scheduled):
    post, accounts = scheduled
    url = reverse("composer:autosave", args=[post.workspace_id])
    response = client.post(url, {"caption": "New caption", "selected_accounts": str(accounts[2].pk)})
    assert response.status_code == 200
    result = json.loads(response.headers["HX-Trigger"])["autosaved"]
    draft = post.workspace.posts.get(pk=result["postId"])
    assert result["isNew"] and draft.caption == "New caption"
    assert not draft.platform_posts.exists()
    response = client.post(url, {"_autosave_post_id": str(draft.pk), "caption": "Second edit"})
    assert response.status_code == 200
    assert json.loads(response.headers["HX-Trigger"])["autosaved"] == {"postId": str(draft.pk), "isNew": False}
    draft.refresh_from_db()
    assert draft.caption == "Second edit" and post.workspace.posts.count() == 2


def test_pending_media_alone_can_still_create_a_draft(client, scheduled):
    post, _ = scheduled
    asset = MediaAsset.objects.create(
        workspace=post.workspace, organization=post.workspace.organization, media_type="image", filename="fixture.png"
    )
    session = client.session
    session[f"pending_media_{post.workspace_id}"] = [str(asset.pk)]
    session.save()
    response = client.post(
        reverse("composer:autosave", args=[post.workspace_id]), {"caption": "", "pending_media_ids": str(asset.pk)}
    )
    assert response.status_code == 200
    draft_id = json.loads(response.headers["HX-Trigger"])["autosaved"]["postId"]
    assert PostMedia.objects.filter(post_id=draft_id, media_asset=asset).exists()


def test_explicit_scoped_save_commits_only_shown_deselection(client, scheduled):
    post, accounts = scheduled
    sibling = post.platform_posts.filter(social_account=accounts[1]).values().get()
    url = reverse("composer:save_post_edit", args=[post.workspace_id, post.pk])
    response = client.post(
        url, {**content(post), "action": "save_draft", "selected_accounts": "", "account_scope": str(accounts[0].pk)}
    )
    assert response.status_code == 302
    assert deliveries(post) == [sibling]
