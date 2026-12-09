"""Ordinary contributor, own synthetic drafts. Protected values are fixture initial state only."""

import json
import re

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post, PostVersion
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class DraftReceiptTests(TestCase):
    def setUp(self):
        author = User.objects.create_user(email="receipt-author@example.invalid", tos_accepted_at=timezone.now())
        org = Organization.objects.create(name="Receipt editorial room")
        self.ws = Workspace.objects.create(organization=org, name="Receipt room")
        OrgMembership.objects.create(user=author, organization=org, org_role="member")
        role = WorkspaceMembership.objects.create(user=author, workspace=self.ws, workspace_role="contributor")
        assert role.effective_permissions["create_posts"] and not role.effective_permissions.get("publish_directly")
        self.client.force_login(author)
        self.post = Post.objects.create(workspace=self.ws, author=author, caption="Shared original")
        self.a, self.b = [
            PlatformPost.objects.create(
                post=self.post,
                social_account=SocialAccount.objects.bulk_create(
                    [
                        SocialAccount(
                            workspace=self.ws,
                            platform="youtube",
                            account_name="Fixture " + key,
                            account_platform_id=key,
                            connection_status="connected",
                        )
                    ]
                )[0],
                platform_specific_caption="Stored " + key,
                status=status,
            )
            for key, status in (("A", "draft"), ("B", "published"))
        ]
        self.ids = [str(row.social_account_id) for row in (self.a, self.b)]
        self.base = {"selected_accounts": ",".join(self.ids), "caption": self.post.caption}

    def send(self, route, data):
        return self.client.post(
            reverse("composer:" + route, args=[self.ws.pk, self.post.pk]), data, HTTP_HX_REQUEST="true"
        )

    def state(self):
        return (
            Post.objects.filter(pk=self.post.pk).values().get(),
            list(PlatformPost.objects.filter(post=self.post).order_by("pk").values()),
            list(PostVersion.objects.filter(post=self.post).order_by("pk").values()),
        )

    def test_account_only_tick_is_not_a_save_receipt_for_account_text(self):
        before = self.state()
        res = self.send("autosave_edit", {**self.base, "override_set_caption_" + self.ids[0]: "Still on page"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.state(), before)
        self.assertEqual(json.loads(res["HX-Trigger"])["autosaved"]["postId"], str(self.post.pk))
        text = re.sub("<[^>]+>", "", res.content.decode())
        self.assertIn("Save Draft", text, "tick must say which action saves account text, not merely 'Saved HH:MM'")
        self.assertNotRegex(text, r"^Saved\s+\d")

    def test_explicit_edit_of_initially_readonly_account_refuses_whole_draft(self):
        before = self.state()
        data = {
            **self.base,
            "action": "save_draft",
            "caption": "Changed shared",
            "override_set_caption_" + self.ids[0]: "Changed writable copy",
            "override_set_caption_" + self.ids[1]: "Keep this on screen",
        }
        res = self.send("save_post_edit", data)
        self.assertEqual(res.status_code, 409, "published fixture still has old text; don't acknowledge this draft")
        self.assertNotIn("HX-Trigger", res)
        self.assertIn("copy", str(res.json()["errors"]).lower())
        self.assertEqual(self.state(), before)

    def test_untouched_locked_snapshot_does_not_block_a_real_save(self):
        b_before = PlatformPost.objects.filter(pk=self.b.pk).values().get()
        for fields, expected in [
            ({"override_set_caption_" + self.ids[0]: ""}, ""),
            ({"override_inherit_caption_" + self.ids[0]: "1"}, None),
        ]:
            res = self.send(
                "save_post_edit",
                {
                    **self.base,
                    "action": "save_draft",
                    "override_saved_caption_" + self.ids[1]: "Preview only",
                    **fields,
                },
            )
            self.assertEqual(res.status_code, 204)
            self.a.refresh_from_db()
            self.assertEqual(self.a.platform_specific_caption, expected)
            self.assertEqual(PlatformPost.objects.filter(pk=self.b.pk).values().get(), b_before)
            self.assertEqual(json.loads(res["HX-Trigger"])["postSaved"]["action"], "save_draft")

    def test_shared_only_timer_keeps_success_and_never_reconciles_selection(self):
        before = self.state()
        res = self.send("autosave_edit", {"selected_accounts": self.ids[0], "caption": "New shared only"})
        self.assertEqual(res.status_code, 200)
        self.assertRegex(res.content.decode(), r"Saved \d{2}:\d{2}")
        self.post.refresh_from_db()
        self.assertEqual(self.post.caption, "New shared only")
        self.assertEqual(self.state()[1:], before[1:])
