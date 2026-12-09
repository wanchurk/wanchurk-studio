"""Account groups: a member's private shortcut into the composer picker."""

import json

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import ComposerAccountGroup
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class AccountGroupTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="groups@example.invalid", tos_accepted_at=timezone.now()
        )
        self.org = Organization.objects.create(name="Groups org")
        self.ws = Workspace.objects.create(organization=self.org, name="Groups ws")
        OrgMembership.objects.create(user=self.user, organization=self.org, org_role="owner")
        self.membership = WorkspaceMembership.objects.create(
            user=self.user, workspace=self.ws, workspace_role="owner"
        )
        self.a = SocialAccount.objects.create(
            workspace=self.ws, platform="facebook", account_name="Page A", account_platform_id="pa"
        )
        self.b = SocialAccount.objects.create(
            workspace=self.ws, platform="linkedin_personal", account_name="Profile B", account_platform_id="pb"
        )
        self.disconnected = SocialAccount.objects.create(
            workspace=self.ws,
            platform="facebook",
            account_name="Old page",
            account_platform_id="pc",
            connection_status=SocialAccount.ConnectionStatus.DISCONNECTED,
        )
        self.client.force_login(self.user)
        self.url = reverse("composer:account_groups", kwargs={"workspace_id": self.ws.id})

    def create(self, name, ids):
        return self.client.post(self.url, {"action": "create", "name": name, "account_ids": [str(i) for i in ids]})

    def test_a_disconnected_account_refuses_the_whole_group(self):
        # Silently dropping it would save a group the author did not choose.
        response = self.create("Launch", [self.a.id, self.disconnected.id])
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(ComposerAccountGroup.objects.filter(membership=self.membership).exists())

    def test_create_selects_only_connected_accounts_of_this_workspace(self):
        response = self.create("Launch", [self.a.id, self.b.id])
        self.assertEqual(response.status_code, 201, response.content)
        group = ComposerAccountGroup.objects.get(membership=self.membership, name="Launch")
        self.assertEqual({str(pk) for pk in group.accounts.values_list("pk", flat=True)}, {str(self.a.pk), str(self.b.pk)})
        self.assertEqual(response.json()["group"]["account_ids"], sorted([str(self.a.pk), str(self.b.pk)]))

    def test_duplicate_name_is_refused(self):
        self.create("Launch", [self.a.id])
        again = self.create("Launch", [self.b.id])
        self.assertEqual(again.status_code, 409)

    def test_rename_keeps_selection_and_remove_deletes(self):
        self.create("Launch", [self.a.id])
        group = ComposerAccountGroup.objects.get(membership=self.membership)
        renamed = self.client.post(self.url, {"action": "rename", "group_id": group.pk, "name": "Launch 2"})
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.json()["group"]["account_ids"], [str(self.a.pk)])
        removed = self.client.post(self.url, {"action": "remove", "group_id": group.pk})
        self.assertEqual(removed.status_code, 200)
        self.assertFalse(ComposerAccountGroup.objects.filter(pk=group.pk).exists())

    def test_another_members_group_is_not_reachable(self):
        other = User.objects.create_user(email="other@example.invalid", tos_accepted_at=timezone.now())
        other_membership = WorkspaceMembership.objects.create(
            user=other, workspace=self.ws, workspace_role="owner"
        )
        foreign = ComposerAccountGroup.objects.create(membership=other_membership, name="Theirs")
        foreign.accounts.set([self.a])
        response = self.client.post(self.url, {"action": "remove", "group_id": foreign.pk})
        self.assertEqual(response.status_code, 404)
        self.assertTrue(ComposerAccountGroup.objects.filter(pk=foreign.pk).exists())

    def test_scoped_composer_cannot_manage_groups(self):
        response = self.client.post(
            self.url + f"?account={self.a.pk}", {"action": "create", "name": "Nope", "account_ids": [str(self.a.pk)]}
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ComposerAccountGroup.objects.filter(membership=self.membership).exists())

    def test_composer_renders_own_groups_and_hides_them_when_scoped(self):
        self.create("Launch", [self.a.id])
        page = self.client.get(reverse("composer:compose", kwargs={"workspace_id": self.ws.id}))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "composer-account-groups")
        payload = json.loads(
            page.content.decode().split('id="composer-account-groups"', 1)[1].split(">", 1)[1].split("<", 1)[0]
        )
        self.assertEqual([group["name"] for group in payload], ["Launch"])
        scoped = self.client.get(
            reverse("composer:compose", kwargs={"workspace_id": self.ws.id}), {"account": self.a.pk}
        )
        self.assertContains(scoped, '"account_groups": []' if False else "composer-account-groups")
        scoped_payload = json.loads(
            scoped.content.decode().split('id="composer-account-groups"', 1)[1].split(">", 1)[1].split("<", 1)[0]
        )
        self.assertEqual(scoped_payload, [])
