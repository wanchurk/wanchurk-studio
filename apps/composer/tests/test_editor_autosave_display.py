"""Normal composer autosave must not reverse a rejected proposal or claim a save in the wrong UI language."""

import json
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class EditorAutosaveDisplayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = User(email="editor-fixture@example.invalid", tos_accepted_at=timezone.now())
        user.set_unusable_password()
        User.objects.bulk_create([user])
        cls.user = user
        org = Organization.objects.create(name="Editor tests")
        cls.ws = Workspace.objects.create(organization=org, name="Drafts", timezone="UTC")
        OrgMembership.objects.create(user=user, organization=org, org_role="member")
        WorkspaceMembership.objects.create(user=user, workspace=cls.ws, workspace_role="contributor")
        cls.account = SocialAccount(workspace=cls.ws, platform="facebook", account_platform_id="display-fixture")
        SocialAccount.objects.bulk_create([cls.account])

    def setUp(self):
        self.client.force_login(self.user)

    def post_and_row(self):
        post = Post.objects.create(workspace=self.ws, author=self.user, caption="Stored draft")
        row = PlatformPost.objects.create(post=post, social_account=self.account, status="draft")
        return post, row

    def autosave(self, post, **fields):
        return self.client.post(
            reverse("composer:autosave_edit", args=[self.ws.pk, post.pk]),
            {"selected_accounts": str(self.account.pk), **fields},
            HTTP_HX_REQUEST="true",
        )

    def test_stale_proposal_tick_rejects_the_whole_edit_for_parent_or_delivery_commit(self):
        when = timezone.now() + timedelta(days=8)
        for lang in ("en", "zh"):
            self.client.cookies["ui_lang"] = lang
            for parent_locked in (False, True):
                with self.subTest(lang=lang, parent_locked=parent_locked):
                    post, row = self.post_and_row()
                    if parent_locked:
                        Post.objects.filter(pk=post.pk).update(scheduled_at=when)
                    else:
                        PlatformPost.objects.filter(pk=row.pk).update(status="scheduled", scheduled_at=when)
                    parent = Post.objects.filter(pk=post.pk)
                    child = PlatformPost.objects.filter(pk=row.pk)
                    before = (parent.values().get(), child.values().get())
                    response = self.autosave(
                        post,
                        time_intent="proposal",
                        scheduled_date="2099-10-05",
                        scheduled_time="10:45",
                        caption="Unsaved text to copy",
                    )
                    self.assertEqual(response.status_code, 409)
                    self.assertNotIn("HX-Trigger", response.headers)
                    reason = response.json()["errors"]["schedule"]
                    self.assertIn("请先复制" if lang == "zh" else "Copy any unsaved edits", reason)
                    self.assertEqual((parent.values().get(), child.values().get()), before)

    def test_normal_changed_and_unchanged_receipts_include_a_localized_time(self):
        for lang, pattern in (("en", r"^Saved \d{2}:\d{2}$"), ("zh", r"^已保存(?:于)?\s*\d{2}:\d{2}$")):
            self.client.cookies["ui_lang"] = lang
            post, row = self.post_and_row()
            for caption in ("Edited draft", "Edited draft"):
                with self.subTest(lang=lang, before=post.caption):
                    before = post.updated_at
                    changed = post.caption != caption
                    response = self.autosave(post, caption=caption)
                    self.assertEqual(response.status_code, 200)
                    self.assertRegex(strip_tags(response.content.decode()).strip(), pattern)
                    receipt = json.loads(response.headers["HX-Trigger"])["autosaved"]
                    self.assertEqual((receipt["postId"], receipt["isNew"]), (str(post.pk), False))
                    post.refresh_from_db()
                    row.refresh_from_db()
                    self.assertEqual((post.caption, row.status, row.scheduled_at), (caption, "draft", None))
                    if not changed:
                        self.assertEqual(post.updated_at, before)

    def test_readonly_confirmed_proposal_uses_the_same_rejection_as_the_timer(self):
        aid = str(self.account.pk)
        for lang, reason in (
            (
                "en",
                "Scheduling or publishing has begun. The proposed time was not saved. Copy any unsaved edits before refreshing.",
            ),
            ("zh", "稿件已进入排期或发布流程，建议时间未保存。请先复制未保存的修改，再刷新页面。"),
        ):
            self.client.cookies["ui_lang"] = lang
            for scope, terminal_stage in (({}, "published"), ({"account_scope": aid}, "publishing")):
                with self.subTest(lang=lang, stage=terminal_stage):
                    fields = {"selected_accounts": aid, "caption": "Originally saved", **scope}
                    created = self.client.post(
                        reverse("composer:save_post", args=[self.ws.pk]),
                        {**fields, "action": "save_draft"},
                        HTTP_HX_REQUEST="true",
                    )
                    self.assertEqual(created.status_code, 204)
                    pid = json.loads(created.headers["HX-Trigger"])["postSaved"]["postId"]
                    parent = Post.objects.filter(pk=pid, workspace=self.ws, author=self.user)
                    child = PlatformPost.objects.filter(post=parent.get(), social_account=self.account)
                    self.assertEqual(child.filter(status="draft").update(status=terminal_stage), 1)
                    before = (parent.values().get(), child.values().get())
                    proposal = {
                        **fields,
                        "caption": "Unsaved text",
                        "time_intent": "proposal",
                        "scheduled_date": "2099-11-02",
                        "scheduled_time": "11:45",
                    }
                    for endpoint, action in (("autosave_edit", {}), ("save_post_edit", {"action": "save_draft"})):
                        response = self.client.post(
                            reverse(f"composer:{endpoint}", args=[self.ws.pk, pid]),
                            {**proposal, **action},
                            HTTP_HX_REQUEST="true",
                        )
                        self.assertEqual(response.status_code, 409, endpoint)
                        self.assertEqual(response.json(), {"errors": {"schedule": reason}})
                        self.assertNotIn("HX-Trigger", response.headers)
                        self.assertEqual((parent.values().get(), child.values().get()), before)

    def test_without_a_proposal_ordinary_text_autosave_still_works(self):
        post, row = self.post_and_row()
        when = timezone.now() + timedelta(days=8)
        PlatformPost.objects.filter(pk=row.pk).update(status="scheduled", scheduled_at=when)
        before = PlatformPost.objects.filter(pk=row.pk).values().get()
        response = self.autosave(post, caption="Edited text, not a new proposal")
        self.assertEqual(response.status_code, 200)
        self.assertIn("autosaved", json.loads(response.headers["HX-Trigger"]))
        post.refresh_from_db()
        self.assertEqual(post.caption, "Edited text, not a new proposal")
        self.assertIsNone(post.proposed_publish_at)
        self.assertEqual(PlatformPost.objects.filter(pk=row.pk).values().get(), before)
