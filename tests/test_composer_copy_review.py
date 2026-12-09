"""An author's ordinary save or initial submission reviews only the copies that changed."""

import json
from html.parser import HTMLParser
from pathlib import Path
from subprocess import run

import pytest
from background_task.models import CompletedTask, Task
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.calendar.models import QueueEntry
from apps.common.models import EmailSendCounter
from apps.composer.account_overrides import copy_changed
from apps.composer.models import PlatformPost, Post
from apps.composer.publish_modes import delivery_edit_requires_review
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.notifications.models import Notification
from apps.organizations.models import Organization
from apps.publisher.models import PublishLog
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

SHARED = "Shared original"
NEW = "Shared revision"
OWN = "Account original"
UNTOUCHED = object()


@pytest.fixture
def author_post(db, client):
    author = User.objects.create_user(email="copy-author@example.invalid", tos_accepted_at=timezone.now())
    org = Organization.objects.create(name="Editorial tests")
    ws = Workspace.objects.create(organization=org, name="Copy desk", approval_workflow_mode="required_internal")
    OrgMembership.objects.create(user=author, organization=org, org_role="member")
    membership = WorkspaceMembership.objects.create(user=author, workspace=ws, workspace_role="contributor")
    perms = membership.effective_permissions
    assert perms["create_posts"] and not (perms.get("approve_posts") or perms.get("publish_directly"))
    assert not (author.is_staff or author.is_superuser)
    client.force_login(author)
    return Post.objects.create(workspace=ws, author=author, caption=SHARED)


def copy_row(post, name, status, *, platform="facebook", **fields):
    account = SocialAccount.objects.create(workspace=post.workspace, platform=platform, account_platform_id=name)
    return PlatformPost.objects.create(post=post, social_account=account, status=status, **fields)


def side_effect_counts():
    return {
        model._meta.db_table: model.objects.count()
        for model in (QueueEntry, PublishLog, Task, CompletedTask, EmailSendCounter, Notification)
    }


@pytest.mark.parametrize("action", ["save_draft", "submit_for_approval"])
@pytest.mark.parametrize(
    "field, old, shared, edit, expected_override, expected_stage",
    [
        pytest.param("caption", OWN, SHARED, UNTOUCHED, OWN, "approved", id="untouched-copy"),
        pytest.param(
            "caption", OWN, SHARED, "New account copy", "New account copy", "pending_review", id="account-edit"
        ),
        pytest.param("caption", None, SHARED, "", "", "pending_review", id="author-empty"),
        pytest.param("caption", None, NEW, UNTOUCHED, None, "pending_review", id="shared-inherited"),
        pytest.param("caption", None, NEW, SHARED, SHARED, "approved", id="pin-old-while-shared-changes"),
        pytest.param("caption", NEW, NEW, None, None, "approved", id="restore-to-equal-new-shared"),
        pytest.param("caption", SHARED, NEW, None, None, "pending_review", id="restore-to-different-new-shared"),
        pytest.param("title", OWN, SHARED, "New title", "New title", "pending_review", id="account-title"),
        pytest.param("first_comment", "", SHARED, None, None, "pending_review", id="restore-empty-first-comment"),
    ],
)
def test_mixed_copy_review(author_post, client, action, field, old, shared, edit, expected_override, expected_stage):
    post = author_post
    setattr(post, field, SHARED)
    post.save(update_fields=[field])
    # DEV.to has an editable title; Facebook supports captions and first comments. Neither needs media here.
    platform = "devto" if field == "title" else "facebook"
    override_field = f"platform_specific_{field}"
    a = copy_row(post, "A", "approved", platform=platform, **{override_field: old})
    b = copy_row(post, "B", "draft", platform=platform)
    c = copy_row(post, "C", "approved", platform=platform, **{override_field: ""})
    sibling = PlatformPost.objects.values().get(pk=c.pk)
    quiet = side_effect_counts()
    assert not post.approval_actions.exists() and not post.approval_reminders.exists() and not post.versions.exists()

    data = {
        "action": action,
        "selected_accounts": ",".join(str(row.social_account_id) for row in (a, b, c)),
        "caption": post.caption,
        field: shared,
        f"override_saved_{field}_{c.social_account_id}": "",  # The unedited sibling's preview value, not a write.
    }
    key = f"{field}_{a.social_account_id}"
    if edit is UNTOUCHED:
        if old is not None:
            data[f"override_saved_{key}"] = old
    elif edit is None:
        data[f"override_inherit_{key}"] = "1"
    else:
        data[f"override_set_{key}"] = edit
    response = client.post(
        reverse("composer:save_post_edit", args=[post.workspace_id, post.pk]), data, HTTP_HX_REQUEST="true"
    )
    assert response.status_code == 204

    post.refresh_from_db()
    rows = {pp.pk: pp for pp in post.platform_posts.select_related("post")}
    assert rows.keys() == {a.pk, b.pk, c.pk}
    assert getattr(post, field) == shared and post.scheduled_at is None
    assert all(pp.scheduled_at is None and pp.published_at is None for pp in rows.values())
    assert side_effect_counts() == quiet
    submitted = action == "submit_for_approval"
    assert list(post.approval_actions.values_list("action", "user_id", "platform_post_id")) == (
        [("submitted", post.author_id, None)] if submitted else []
    )
    assert list(post.approval_reminders.values_list("stage", "reminder_count")) == (
        [("pending_review", 0)] if submitted else []
    )
    version = post.versions.get()
    assert version.version_number == 1 and version.created_by_id == post.author_id
    assert version.snapshot[field] == shared
    assert {pp["social_account_id"]: pp[f"{field}_override"] for pp in version.snapshot["platform_posts"]} == {
        str(a.social_account_id): expected_override,
        str(b.social_account_id): None,
        str(c.social_account_id): "",
    }
    effective = f"effective_{field}"
    observed = {pk: (getattr(pp, override_field), getattr(pp, effective), pp.status) for pk, pp in rows.items()}
    assert observed == {
        a.pk: (expected_override, shared if expected_override is None else expected_override, expected_stage),
        b.pk: (None, shared, "pending_review" if submitted else "draft"),
        c.pk: ("", "", "approved"),
    }
    assert PlatformPost.objects.values().get(pk=c.pk) == sibling


def test_shared_only_draft_checks_retained_copies(author_post, client):
    post = author_post
    a = copy_row(post, "A", "approved")
    c = copy_row(post, "C", "approved", platform_specific_caption=OWN)
    sibling = PlatformPost.objects.values().get(pk=c.pk)
    response = client.post(
        reverse("composer:save_post_edit", args=[post.workspace_id, post.pk]),
        {"action": "save_draft", "caption": NEW},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 204
    assert {pp.pk: (pp.effective_caption, pp.status) for pp in post.platform_posts.select_related("post")} == {
        a.pk: (NEW, "pending_review"),
        c.pk: (OWN, "approved"),
    }
    assert PlatformPost.objects.values().get(pk=c.pk) == sibling


@pytest.mark.parametrize("old, new", [(SHARED, ""), ("", NEW)], ids=["to-empty", "from-empty"])
def test_shared_autosave_only_reopens_inherited_caption(author_post, client, old, new):
    assert_shared_edit(author_post, client, old, new, timer=True)


@pytest.mark.parametrize(
    "old, new", [(SHARED, ""), ("", NEW), (SHARED, SHARED)], ids=["to-empty", "from-empty", "unchanged"]
)
def test_shared_draft_save_preserves_fixed_approved_copy(author_post, client, old, new):
    assert_shared_edit(author_post, client, old, new, timer=False)


def assert_shared_edit(post, client, old, new, *, timer):
    post.caption = old
    post.save(update_fields=["caption"])
    a = copy_row(post, "A", "approved")
    b = copy_row(post, "B", "approved", platform_specific_caption=OWN)
    c = copy_row(post, "C", "approved", platform_specific_caption="")
    kept = PlatformPost.objects.filter(pk__in=(b.pk, c.pk)).order_by("pk")
    before = list(kept.values())
    quiet = side_effect_counts()
    data = {"caption": new, "selected_accounts": ",".join(str(pp.social_account_id) for pp in (a, b, c))}
    if not timer:
        data.update(
            {
                "action": "save_draft",
                f"override_saved_caption_{b.social_account_id}": OWN,
                f"override_saved_caption_{c.social_account_id}": "",
            }
        )
    response = client.post(
        reverse("composer:autosave_edit" if timer else "composer:save_post_edit", args=[post.workspace_id, post.pk]),
        data,
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == (200 if timer else 204)
    assert {pp.pk: (pp.effective_caption, pp.status) for pp in post.platform_posts.select_related("post")} == {
        a.pk: (new, "pending_review" if old != new else "approved"),
        b.pk: (OWN, "approved"),
        c.pk: ("", "approved"),
    }
    assert list(kept.values()) == before
    receipt = json.loads(response.headers["HX-Trigger"])["autosaved" if timer else "postSaved"]
    assert receipt["reviewRequiredFor"] == ([str(a.social_account_id)] if old != new else [])
    assert not post.approval_actions.exists() and not post.approval_reminders.exists()
    assert post.versions.count() == (0 if timer else 1)
    assert side_effect_counts() == quiet


class ReviewButtons(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.actions = set()
        self.bindings = []
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if (
            tag == "button"
            and attrs.get("name") == "action"
            and "for_approval" in (attrs.get(":value") or attrs.get("value", ""))
        ):
            self.bindings.append(attrs)
        if (
            tag == "button"
            and attrs.get("name") == "action"
            and "hidden" not in attrs
            and (action := attrs.get("value")) in ("submit_for_approval", "resubmit_for_approval")
        ):
            self.actions.add(action)


@pytest.mark.parametrize("returned_state", ["changes_requested", "rejected"])
def test_initial_and_repeat_choices_follow_bundled_entry_states(author_post, client, returned_state):
    post = author_post
    a = copy_row(post, "A", "draft")
    b = copy_row(post, "B", returned_state)
    edit = reverse("composer:compose_edit", args=[post.workspace_id, post.pk])
    for language in ("en", "zh"):
        client.cookies["ui_lang"] = language
        assert ReviewButtons(client.get(edit)).actions == {"submit_for_approval", "resubmit_for_approval"}
        assert ReviewButtons(client.get(edit, {"account": a.social_account_id})).actions == {"submit_for_approval"}
        assert ReviewButtons(client.get(edit, {"account": b.social_account_id})).actions == {"resubmit_for_approval"}
    quiet = side_effect_counts()
    response = client.post(
        reverse("composer:save_post_edit", args=[post.workspace_id, post.pk]),
        {
            "action": "submit_for_approval",
            "caption": SHARED,
            "selected_accounts": f"{a.social_account_id},{b.social_account_id}",
        },
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 204
    # Initial submission already admits returned drafts; repeat submission does not admit fresh drafts.
    assert dict(post.platform_posts.values_list("pk", "status")) == {a.pk: "pending_review", b.pk: "pending_review"}
    assert list(post.approval_actions.values_list("action", "platform_post_id")) == [("submitted", None)]
    assert side_effect_counts() == quiet
    assert ReviewButtons(client.get(edit)).actions == set()


@pytest.mark.parametrize("timer", [False, True], ids=["manual", "autosave"])
def test_scoped_save_updates_original_page_review_controls(author_post, client, timer):
    post = author_post
    a = copy_row(post, "A", "approved")
    # A scoped shared-text timer may edit a single-account post. On a multi-account post the scoped
    # author edits only A's override. B remains outside the scope of both the page and the receipt.
    other = Post.objects.create(workspace=post.workspace, author=post.author) if timer else post
    b = copy_row(other, "B", "approved", platform_specific_caption=OWN)
    kept = PlatformPost.objects.values().get(pk=b.pk)
    scope = str(a.social_account_id)
    args = [post.workspace_id, post.pk]
    page = client.get(reverse("composer:compose_edit", args=args), {"account": scope})
    data = {"account_scope": scope, "selected_accounts": scope, "caption": NEW if timer else SHARED}
    if not timer:
        data.update({"action": "save_draft", f"override_set_caption_{scope}": NEW})
    response = client.post(
        reverse("composer:autosave_edit" if timer else "composer:save_post_edit", args=args),
        data,
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == (200 if timer else 204)
    a = PlatformPost.objects.select_related("post").get(pk=a.pk)
    assert (a.effective_caption, a.status) == (NEW, "pending_review")
    assert PlatformPost.objects.values().get(pk=b.pk) == kept
    assert "HX-Redirect" not in response.headers and "HX-Refresh" not in response.headers
    assert str(b.social_account_id) not in page.content.decode() + str(response.headers) + response.content.decode()
    assert str(b.pk) not in page.content.decode() + str(response.headers) + response.content.decode()
    fixture = {
        "html": page.content.decode(),
        "buttons": ReviewButtons(page).bindings,
        "receipt": json.loads(response.headers["HX-Trigger"]),
        "timer": timer,
    }
    result = run(
        ["node", str(Path(__file__).with_name("composer_review_controls.cjs"))],
        input=json.dumps(fixture),
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("action", ["schedule", "publish_now", "add_to_queue", "add_to_queue_priority"])
def test_delivery_edit_decision_is_based_on_effective_copy(action):
    # Pure policy only: no sender, scheduling endpoint, queue, database or request.
    before = {"caption": SHARED, "title": "", "first_comment": "", "tags": ()}
    after = {**before, "caption": NEW}
    stored = {"caption": None, "title": None, "first_comment": None}
    for edits, expected in (({}, True), ({"caption": SHARED}, False), ({"caption": ""}, True)):
        changed = {"A"} if copy_changed(before, after, stored, edits) else set()
        assert delivery_edit_requires_review(action, changed) is expected
        assert not delivery_edit_requires_review("save_draft", changed)
        assert not delivery_edit_requires_review("submit_for_approval", changed)
