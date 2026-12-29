"""X control transactions only: no provider, transport, dispatcher loop or simulated channel."""

import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connections, transaction
from django.utils import timezone

from apps.members.models import WorkspaceMembership
from apps.social_accounts import discord, x_channel, x_control, x_delivery
from apps.social_accounts.models import PlatformVisibility, SocialAccount, XDelivery, XGrant, XOutboundControl
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def controls(organization, settings):
    settings.APP_URL = "https://studio.example.test"
    settings.STUDIO_X_ENABLED = True
    settings.STUDIO_X_SITEWIDE = True
    settings.STUDIO_X_ORGANIZATION_ID = str(organization.pk)
    settings.STUDIO_X_CLIENT_ID = "local-control-application"
    settings.STUDIO_X_CLIENT_SECRET = secrets.token_urlsafe(28)
    settings.STUDIO_DISCORD_ENABLED = True
    settings.STUDIO_DISCORD_CLIENT_ID = "10000000000000001"
    # Explicit test setup, never a transition in the product.
    PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": True})
    PlatformVisibility.objects.update_or_create(platform="discord", defaults={"is_visible": True})
    XOutboundControl.objects.update_or_create(pk=1, defaults={"pending": None})
    return organization


@pytest.fixture
def job(controls, org_owner, settings):
    ws = Workspace.objects.create(organization=controls, name="Local control fixture", approval_workflow_mode="none")
    WorkspaceMembership.objects.create(workspace=ws, user=org_owner, workspace_role="owner")
    account = SocialAccount(workspace=ws, platform="x", account_platform_id="129", account_name="Fixture")
    account.connection_status = "connected"
    SocialAccount.objects.bulk_create([account])
    grant = XGrant.objects.create(
        account=account,
        workspace_id=ws.pk,
        organization_id=controls.pk,
        connected_by=org_owner,
        remote_id="129",
        client_id=settings.STUDIO_X_CLIENT_ID,
        expires_at=timezone.now() + timedelta(days=1),
    )
    return XDelivery.objects.create(
        pk=uuid4(),
        actor=org_owner,
        account=account,
        organization_id=controls.pk,
        workspace=ws,
        generation=grant.generation,
        remote_id=grant.remote_id,
        caption="Local fixture",
        due_at=timezone.now() - timedelta(minutes=1),
        fingerprint="fixture",
        status="sending",
        claimed_at=timezone.now(),
    )


@pytest.mark.parametrize("state", ["open", "manual_stop", "missing_visibility", "missing_control", "pending"])
def test_only_an_explicit_confirmed_permission_allows_admission(controls, state):
    if state == "manual_stop":
        PlatformVisibility.objects.filter(platform="x").update(is_visible=False)
    elif state == "missing_visibility":
        PlatformVisibility.objects.filter(platform="x").delete()
    elif state == "missing_control":
        XOutboundControl.objects.filter(pk=1).delete()
    elif state == "pending":
        XOutboundControl.objects.filter(pk=1).update(pending=uuid4())
    assert x_channel.available(controls.pk) is (state == "open")
    assert (x_control.reserve() is not None) is (state == "open")
    assert discord.available()


def test_confirmed_stop_outlives_separate_terminal_store_rollback(controls, job):
    ticket = uuid4()
    XOutboundControl.objects.filter(pk=1).update(pending=ticket)
    original = XDelivery.objects.values().get(pk=job.pk)
    with transaction.atomic():
        assert x_control.record_outcome(ticket, credits=True)
        x_delivery.finish(job, "credits")
        assert XDelivery.objects.get(pk=job.pk).status == "credits"
        transaction.set_rollback(True)  # only the local bookkeeping transaction
    assert XDelivery.objects.values().get(pk=job.pk) == original
    assert not PlatformVisibility.objects.get(platform="x").is_visible
    assert XOutboundControl.objects.get(pk=1).pending is None
    assert not x_delivery.due().filter(pk=job.pk).exists()
    assert not x_delivery.claim(job.pk)
    assert discord.available()


def test_uncertain_control_write_leaves_committed_hold_and_denies_another_reader(controls):
    ticket = x_control.reserve()
    assert ticket is not None
    with transaction.atomic():
        XOutboundControl.objects.select_for_update().get(pk=1)
        assert not x_control.record_outcome(ticket, credits=True)
    assert XOutboundControl.objects.get(pk=1).pending == ticket
    assert PlatformVisibility.objects.get(platform="x").is_visible  # not itself an active permit
    assert not x_channel.available(controls.pk) and x_control.reserve() is None
    assert discord.available()


def test_uncommitted_visibility_is_not_an_authorization(controls):
    with transaction.atomic():
        PlatformVisibility.objects.filter(platform="x").update(is_visible=False)
        assert not x_channel.available(controls.pk) and x_control.reserve() is None
        transaction.set_rollback(True)
    assert x_channel.available(controls.pk)


def test_control_receipts_are_owned_and_cannot_reopen_manual_stop(controls):
    first = x_control.reserve()
    assert first is not None and x_control.record_outcome(first, credits=False)
    second = x_control.reserve()
    assert second is not None and first != second
    assert not x_control.record_outcome(first, credits=False)
    assert XOutboundControl.objects.get(pk=1).pending == second
    PlatformVisibility.objects.filter(platform="x").update(is_visible=False)
    assert x_control.record_outcome(second, credits=False)
    assert not x_channel.available(controls.pk) and not x_control.record_outcome(second, credits=False)
    assert not PlatformVisibility.objects.get(platform="x").is_visible


def test_trial_and_feature_switch_do_not_expand(controls, settings):
    settings.STUDIO_X_SITEWIDE = False
    assert x_channel.available(controls.pk) and not x_channel.available(uuid4())
    ticket = x_control.reserve()
    assert ticket is not None and x_control.record_outcome(ticket, credits=True)
    assert x_channel.available(controls.pk) and not x_channel.available(uuid4())
    settings.STUDIO_X_ENABLED = False
    assert not x_channel.available(controls.pk) and x_control.reserve() is None
    assert XOutboundControl.objects.get(pk=1).pending is None


def test_dispatch_admission_keeps_member_and_generation_checks(controls, job):
    with transaction.atomic():
        account, grant = x_delivery.lock_target(job)
        assert account.pk == job.account_id and grant.generation == job.generation
    old = job.generation
    job.generation = uuid4()
    with transaction.atomic(), pytest.raises(PermissionDenied):
        x_delivery.lock_target(job)
    job.generation = old
    WorkspaceMembership.objects.filter(workspace_id=job.workspace_id, user_id=job.actor_id).update(
        workspace_role="viewer"
    )
    with transaction.atomic(), pytest.raises(PermissionDenied):
        x_delivery.lock_target(job)


@pytest.mark.parametrize("status", ["scheduled", "processing", "sending", "unknown", "credits"])
def test_closed_dispatch_gate_does_not_mutate_the_job(controls, job, status):
    XDelivery.objects.filter(pk=job.pk).update(status=status)
    original = XDelivery.objects.values().get(pk=job.pk)
    PlatformVisibility.objects.filter(platform="x").update(is_visible=False)
    assert not x_delivery.claim(job.pk)
    with transaction.atomic(), pytest.raises(PermissionDenied):
        x_delivery.lock_target(job)
    assert XDelivery.objects.values().get(pk=job.pk) == original


def test_non_x_choices_and_rows_are_not_mutated_by_x_control(controls):
    def choices():
        return dict(PlatformVisibility.visible_choices(controls.pk))

    before = choices()
    other_rows = list(PlatformVisibility.objects.exclude(platform="x").order_by("pk").values())
    assert "x" in before and "discord" in before
    ticket = x_control.reserve()
    assert ticket is not None and x_control.record_outcome(ticket, credits=True)
    assert choices() == {key: value for key, value in before.items() if key != "x"}
    assert list(PlatformVisibility.objects.exclude(platform="x").order_by("pk").values()) == other_rows


def test_open_gate_claims_a_due_row_only_once_without_dispatch(controls, job):
    assert not x_delivery.claim(job.pk)  # fixture is already claimed
    fresh = XDelivery.objects.create(
        pk=uuid4(),
        actor=job.actor,
        workspace=job.workspace,
        organization_id=job.organization_id,
        account=job.account,
        generation=job.generation,
        remote_id=job.remote_id,
        caption="Fresh fixture",
        fingerprint="other",
        due_at=timezone.now(),
    )
    assert x_delivery.claim(fresh.pk)
    first = XDelivery.objects.values().get(pk=fresh.pk)
    assert first["status"] == "sending" and first["claimed_at"] is not None
    assert not x_delivery.claim(fresh.pk)
    assert XDelivery.objects.values().get(pk=fresh.pk) == first


def test_two_control_clients_cannot_both_hold_the_same_outbound_slot(controls):
    rendezvous = Barrier(2)

    def reserve_only():
        try:
            rendezvous.wait(timeout=5)
            return x_control.reserve()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(reserve_only) for _ in range(2)]
        tickets = [value for future in futures if (value := future.result(timeout=10)) is not None]
    assert len(tickets) == 1 and XOutboundControl.objects.get(pk=1).pending == tickets[0]
    assert not x_channel.available(controls.pk)
    assert not x_control.record_outcome(tickets[0], credits=None)
    assert XOutboundControl.objects.get(pk=1).pending == tickets[0]
