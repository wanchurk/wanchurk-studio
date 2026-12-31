"""Isolated organization cleanup decisions, without workers or external providers."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from background_task.models import Task
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.members.models import OrgMembership
from apps.organizations import views
from apps.organizations.models import Organization
from apps.organizations.tasks import execute_scheduled_org_deletion
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


def scheduled(org, days=-1):
    now = timezone.now()
    org.deletion_requested_at = now - timezone.timedelta(days=15)
    org.deletion_scheduled_for = now + timezone.timedelta(days=days)
    org.save(update_fields=["deletion_requested_at", "deletion_scheduled_for"])


def lifecycle_reads(queries):
    tables = [Organization._meta.db_table, OrgMembership._meta.db_table]
    return [
        (table, "FOR UPDATE" in sql)
        for row in queries
        for sql in [row["sql"]]
        for table in tables
        if sql.startswith("SELECT") and f'FROM "{table}"' in sql
    ]


@pytest.mark.parametrize("state", ["cancelled", "rescheduled", "no_date", "no_request", "settled"])
def test_delayed_cleanup_decides_on_locked_current_row(user, state):
    org = user.org_memberships.get().organization
    ws = user.last_workspace_id
    scheduled(org)
    if state == "cancelled":
        org.deletion_requested_at = org.deletion_scheduled_for = None
    elif state == "rescheduled":
        org.deletion_requested_at = timezone.now()
        org.deletion_scheduled_for = timezone.now() + timezone.timedelta(days=14)
    elif state == "settled":
        org.deleted_at = timezone.now()
    elif state == "no_request":
        org.deletion_requested_at = None
    else:
        org.deletion_scheduled_for = None
    org.save()
    before = Organization.objects.filter(pk=org.pk).values().get()
    with patch.object(Organization, "hard_delete") as remove, CaptureQueriesContext(connection) as queries:
        execute_scheduled_org_deletion.now(str(org.pk))
    remove.assert_not_called()
    assert Organization.objects.filter(pk=org.pk).values().get() == before
    assert User.objects.filter(pk=user.pk, last_workspace_id=ws).exists()
    assert Workspace.objects.filter(pk=ws, organization=org).exists()
    if connection.features.has_select_for_update:
        assert lifecycle_reads(queries)[0] == (Organization._meta.db_table, True)


def test_due_cleanup_holds_decision_lock_and_preserves_account(user):
    org = user.org_memberships.get().organization
    pk, ws = org.pk, user.last_workspace_id
    scheduled(org)
    with CaptureQueriesContext(connection) as queries:
        execute_scheduled_org_deletion.now(str(pk))
    assert not Organization.objects.filter(pk=pk).exists()
    assert not Workspace.objects.filter(pk=ws).exists()
    user.refresh_from_db()
    assert user.last_workspace_id and user.workspace_memberships.get().workspace_id == user.last_workspace_id
    assert user.org_memberships.count() == 1
    if connection.features.has_select_for_update:
        assert lifecycle_reads(queries)[0] == (Organization._meta.db_table, True)
    with patch.object(Organization, "hard_delete") as remove:
        execute_scheduled_org_deletion.now(str(pk))
    remove.assert_not_called()


@pytest.mark.parametrize(
    "handler", [views._handle_org_deletion, views._handle_cancel_deletion, views._handle_immediate_org_deletion]
)
@pytest.mark.parametrize("role", ["admin", "removed"])
def test_lifecycle_ignores_obsolete_owner_object(user, handler, role):
    # A plain in-memory request context, not a privileged request or a live client.
    membership = user.org_memberships.get()
    org = membership.organization
    if handler != views._handle_org_deletion:
        scheduled(org, days=3)
    old = SimpleNamespace(user=user, org_membership=membership)
    if role == "admin":
        OrgMembership.objects.filter(pk=membership.pk).update(org_role="admin")
    else:
        OrgMembership.objects.filter(pk=membership.pk).delete()
    assert old.org_membership.org_role == "owner"
    before = Organization.objects.filter(pk=org.pk).values().get()
    jobs = list(Task.objects.values_list("pk", flat=True))
    with (
        patch("apps.social_accounts.youtube_compliance.purge_organization") as purge,
        patch("apps.organizations.tasks.execute_scheduled_org_deletion") as queue,
        patch.object(Organization, "hard_delete") as remove,
        patch.object(views.messages, "success") as success,
    ):
        with pytest.raises(PermissionDenied):
            handler(old, org)
        purge.assert_not_called()
        queue.assert_not_called()
        remove.assert_not_called()
        success.assert_not_called()
    assert Organization.objects.filter(pk=org.pk).values().get() == before
    assert list(Task.objects.values_list("pk", flat=True)) == jobs


def test_owner_may_cancel_and_schedule_again_without_early_cleanup(client, user):
    org = user.org_memberships.get().organization
    url = reverse("organizations:settings")
    client.force_login(user)

    def submit(action):
        with CaptureQueriesContext(connection) as queries:
            response = client.post(url, {"action": action, "organization_context": str(org.pk)})
        assert response.status_code == 302 and response.url == url
        org.refresh_from_db()
        if connection.features.has_select_for_update:
            locks = [table for table, locked in lifecycle_reads(queries) if locked]
            assert locks[:2] == [Organization._meta.db_table, OrgMembership._meta.db_table]

    jobs = Task.objects.filter(
        task_name="apps.organizations.tasks.execute_scheduled_org_deletion", task_params__contains=str(org.pk)
    )
    with patch("apps.social_accounts.youtube_compliance.purge_organization") as purge:
        submit("delete_organization")
        assert org.is_deletion_pending and jobs.count() == 1
        submit("cancel_deletion")
        assert not org.is_deletion_pending and org.deletion_scheduled_for is None and not jobs.exists()
        execute_scheduled_org_deletion.now(str(org.pk))
        assert Organization.objects.filter(pk=org.pk).exists()
        submit("delete_organization")
        assert purge.call_count == 2 and jobs.count() == 1
        when = org.deletion_scheduled_for
        assert when > timezone.now() + timezone.timedelta(days=13)
        execute_scheduled_org_deletion.now(str(org.pk))
        org.refresh_from_db()
        assert org.is_deletion_pending and org.deletion_scheduled_for == when and jobs.count() == 1


def test_cancel_failure_keeps_original_job_and_deadline(client, user, monkeypatch):
    org = user.org_memberships.get().organization
    client.force_login(user)
    url = reverse("organizations:settings")
    with patch("apps.social_accounts.youtube_compliance.purge_organization"):
        response = client.post(url, {"action": "delete_organization", "organization_context": str(org.pk)})
    assert response.status_code == 302
    org.refresh_from_db()
    deadline = org.deletion_scheduled_for
    jobs = Task.objects.filter(
        task_name="apps.organizations.tasks.execute_scheduled_org_deletion", task_params__contains=str(org.pk)
    )
    job = jobs.get().pk
    original = Organization.save

    def fail_cancel(self, *args, **kwargs):
        if self.pk == org.pk and self.deletion_requested_at is None:
            raise RuntimeError("synthetic interrupted cancellation")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Organization, "save", fail_cancel)
    with pytest.raises(RuntimeError, match="synthetic interrupted cancellation"):
        client.post(url, {"action": "cancel_deletion", "organization_context": str(org.pk)})
    org.refresh_from_db()
    assert org.is_deletion_pending and org.deletion_scheduled_for == deadline
    assert list(jobs.values_list("pk", flat=True)) == [job]


@pytest.mark.parametrize("action", ["delete_organization", "cancel_deletion", "delete_organization_now"])
def test_non_owner_post_dispatch_is_side_effect_free(user, action):
    from django.http import QueryDict

    # Exercise only local dispatch with a synthetic admin. No HTTP or platform call.
    current = user.org_memberships.get()
    current.org_role = "admin"
    current.save(update_fields=["org_role"])
    org = current.organization
    if action != "delete_organization":
        scheduled(org, days=4)
    fields = QueryDict(mutable=True)
    fields["organization_context"] = str(org.pk)
    fields["action"] = action
    context = SimpleNamespace(method="POST", POST=fields, org=org, org_membership=current, user=user)

    def state():
        return (
            Organization.objects.filter(pk=org.pk).values().get(),
            list(Task.objects.order_by("pk").values_list("pk", flat=True)),
            list(user.workspace_memberships.values_list("workspace_id", flat=True)),
        )

    baseline = state()
    with (
        patch("apps.social_accounts.youtube_compliance.purge_organization") as purge,
        patch("apps.organizations.tasks.execute_scheduled_org_deletion") as queue,
        patch.object(Organization, "hard_delete") as remove,
    ):
        with pytest.raises(PermissionDenied):
            views.settings_view(context)
        purge.assert_not_called()
        queue.assert_not_called()
        remove.assert_not_called()
    assert baseline == state()


@pytest.mark.django_db(transaction=True)
def test_sweeper_keeps_decision_atomic_until_cascade(user):
    org = user.org_memberships.get().organization
    scheduled(org)
    state = []

    def record_decision(locked):
        state.append((locked.pk, connection.in_atomic_block, locked.is_deletion_pending, locked.deletion_scheduled_for))

    assert not connection.in_atomic_block
    with patch.object(Organization, "hard_delete", autospec=True, side_effect=record_decision):
        execute_scheduled_org_deletion.now(str(org.pk))
    assert state == [(org.pk, True, True, org.deletion_scheduled_for)]
    assert not connection.in_atomic_block
