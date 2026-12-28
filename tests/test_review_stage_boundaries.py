"""Two-stage review must stop at the acting member's own stage."""

import re

import pytest
from django.urls import reverse

from apps.approvals import services
from apps.approvals.models import ApprovalAction
from apps.composer.models import PlatformPost
from apps.members.models import WorkspaceMembership
from tests import test_editor_material_scope as qa

pytestmark = pytest.mark.django_db
ws = qa.ws
page = qa.page
local_media = qa.local_media


@pytest.fixture(autouse=True)
def two_stage(ws):
    ws.approval_workflow_mode = "required_internal_and_client"
    ws.save(update_fields=["approval_workflow_mode"])


def control(client, post):
    response = client.get(reverse("calendar:publish_tab_approvals", args=[post.workspace_id]))
    assert response.status_code == 200
    return re.findall('name="reviewed_bundle" value="(' + str(post.pk) + ':[^"]+)"', response.content.decode())


@pytest.mark.parametrize("op", ["approve", "reject", "request_changes", "bulk-approve", "bulk-reject"])
def test_internal_acts_only_on_internal_row(client, user, page, op):
    post, one, two = qa.ordinary_pair(page, user, "pending_review", "pending_client")
    before = PlatformPost.objects.filter(pk=two.pk).values().get()
    proof = control(client, post)
    assert len(proof) == 1
    data = {"reviewed_bundle": proof[0], "comment": "Review notes"}
    if op.startswith("bulk-"):
        data.update(action=op[5:], post_ids=[str(post.pk)])
        url = reverse("approvals:bulk_action", args=[page.workspace_id])
    else:
        url = reverse("approvals:" + op, args=[page.workspace_id, post.pk])
    assert client.post(url, data).status_code == 204
    one.refresh_from_db()
    assert (
        one.status
        == {"approve": "pending_client", "reject": "rejected", "request_changes": "changes_requested"}[
            op.removeprefix("bulk-")
        ]
    )
    assert PlatformPost.objects.filter(pk=two.pk).values().get() == before
    assert not control(client, post)


def test_fresh_list_offers_no_second_internal_approval(client, page, user):
    post, one, _ = qa.ordinary_pair(page, user, "pending_review", "draft")
    (proof,) = control(client, post)
    url = reverse("approvals:approve", args=[page.workspace_id, post.pk])
    assert client.post(url, {"reviewed_bundle": proof}).status_code == 204
    one.refresh_from_db()
    assert one.status == "pending_client" and not control(client, post)
    assert ApprovalAction.objects.filter(post=post).count() == 1


@pytest.mark.parametrize("decision", ["approve_post", "request_changes", "reject_post"])
@pytest.mark.parametrize("shape", ["post", "row"])
def test_service_does_not_finalize_client_stage_on_behalf_of_staff(page, user, decision, shape):
    post, one, other = qa.ordinary_pair(page, user, "pending_client", "draft")
    snapshot = list(post.platform_posts.order_by("pk").values())
    result = getattr(services, decision)(one if shape == "row" else post, user, page.workspace, "Review")
    assert not result and list(post.platform_posts.order_by("pk").values()) == snapshot
    assert not ApprovalAction.objects.filter(post=post).exists()


def test_client_signs_only_awaiting_client_and_not_internal(client, page, user):
    post, one, other = qa.ordinary_pair(page, user, "pending_review", "pending_client")
    WorkspaceMembership.objects.filter(workspace=page.workspace, user=user).update(workspace_role="client")
    before = PlatformPost.objects.filter(pk=one.pk).values().get()
    (proof,) = control(client, post)
    response = client.post(reverse("approvals:approve", args=[page.workspace_id, post.pk]), {"reviewed_bundle": proof})
    other.refresh_from_db()
    assert response.status_code == 204 and other.status == "approved"
    assert PlatformPost.objects.filter(pk=one.pk).values().get() == before


@pytest.mark.parametrize("state", ["pending_client", "pending_review"])
def test_two_stage_chips_are_not_an_approval_surface(client, page, user, state):
    post, one, _ = qa.ordinary_pair(page, user, state, "draft")
    before = PlatformPost.objects.filter(pk=one.pk).values().get()
    response = client.post(
        reverse("composer:transition_platform_post", args=[page.workspace_id, post.pk, one.pk]),
        {"target_status": "approved"},
    )
    assert response.status_code in {400, 409}
    assert PlatformPost.objects.filter(pk=one.pk).values().get() == before


def test_two_stage_old_single_approval_never_finishes_client_step(client, page, user):
    post, row, _, _ = qa.fixtures.existing(user, page, "pending_client")
    response = client.post(reverse("approvals:approve", args=[page.workspace_id, post.pk]))
    row.refresh_from_db()
    assert (
        response.status_code == 409
        and row.status == "pending_client"
        and not ApprovalAction.objects.filter(post=post).exists()
    )
