"""Tests for the ?account= scoped composer save paths.

Regression coverage for the bug where opening a post from the calendar with
``?account=<id>`` rendered only that account, so saving (or the 30-second
autosave) deleted every sibling PlatformPost — including already-published
ones, cascading away their PublishLog history.
"""

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from apps.accounts.models import User
from apps.approvals.models import ApprovalAction, PostComment
from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.publisher.models import PublishLog
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class AccountScopeTestsBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="owner@example.com",
            password="testpass123",
            tos_accepted_at=timezone.now(),
        )
        self.org = Organization.objects.create(name="Test Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="Test Workspace")
        OrgMembership.objects.create(
            user=self.user,
            organization=self.org,
            org_role=OrgMembership.OrgRole.OWNER,
        )
        WorkspaceMembership.objects.create(
            user=self.user,
            workspace=self.workspace,
            workspace_role=WorkspaceMembership.WorkspaceRole.OWNER,
        )
        self.client.force_login(self.user)

        self.youtube = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="youtube",
            account_platform_id="yt-1",
            account_name="YT Channel",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.tiktok = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="tiktok",
            account_platform_id="tt-1",
            account_name="janschmitz51",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )

        self.post = Post.objects.create(workspace=self.workspace, author=self.user, caption="hello")
        self.yt_pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.youtube,
            status=PlatformPost.Status.PUBLISHED,
            platform_post_id="yt-video-1",
            published_at=timezone.now(),
        )
        self.tt_pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.tiktok,
            status=PlatformPost.Status.FAILED,
            publish_error="TikTok API error 403: unaudited_client_can_only_post_to_private_accounts",
        )

        self.save_url = reverse(
            "composer:save_post_edit",
            kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id},
        )
        self.autosave_url = reverse(
            "composer:autosave_edit",
            kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id},
        )

    def _attach(self, media_type, filename, post=None):
        asset = MediaAsset.objects.create(
            organization=self.org,
            workspace=self.workspace,
            uploaded_by=self.user,
            file=f"test/{filename}",
            filename=filename,
            media_type=media_type,
            mime_type="video/mp4" if media_type == MediaAsset.MediaType.VIDEO else "image/jpeg",
        )
        if post is not None:
            PostMedia.objects.create(post=post, media_asset=asset)
        return asset

    def _payload(self, **overrides):
        payload = {
            "action": "save_draft",
            "title": self.post.title,
            "caption": self.post.caption,
            "tags": "",
            "selected_accounts": str(self.tiktok.id),
            "account_scope": str(self.tiktok.id),
        }
        payload.update(overrides)
        return payload


class ScopedFeedbackTests(AccountScopeTestsBase):
    """Only explicitly attributed history belongs on a calendar account page."""

    def setUp(self):
        super().setUp()
        WorkspaceMembership.objects.filter(user=self.user, workspace=self.workspace).update(
            workspace_role="contributor"
        )
        self.post = Post.objects.create(workspace=self.workspace, author=self.user, caption="Opening hours")
        self.row = PlatformPost.objects.create(post=self.post, social_account=self.tiktok, status="changes_requested")
        self.url = reverse("composer:compose_edit", args=[self.workspace.pk, self.post.pk])
        self.own = self.note(self.row, 'Keep "Save Draft" & the 9 am opening time.')
        self.bundle = self.note(None, "The whole-post wording needs review.")
        self.comment = PostComment.objects.create(post=self.post, author=self.user, body="Shared discussion only.")

    def note(self, row, text):
        return ApprovalAction.objects.create(
            post=self.post, platform_post=row, user=self.user, action="changes_requested", comment=text
        )

    def check_page(self, account, visible, hidden):
        for lang in ("en", "zh"):
            with self.subTest(lang=lang, account=account):
                self.client.cookies["ui_lang"] = lang
                page = self.client.get(self.url, {"account": str(account.pk)} if account else {})
                self.assertEqual(page.status_code, 200)
                body = page.content.decode()
                for text in visible:
                    self.assertTrue(escape(text) in body, f"Missing reviewer text in {lang}: {text}")
                for text in hidden:
                    self.assertFalse(escape(text) in body, f"Unexpected text in {lang}: {text}")
                if account:
                    for action in ("approve", "request_changes", "reject", "add_comment"):
                        url = reverse(f"approvals:{action}", args=[self.workspace.pk, self.post.pk])
                        self.assertFalse(url in body, f"Whole-post action exposed: {action}")

    def test_single_destination_preserves_own_feedback_not_unattributed_notes(self):
        self.check_page(self.tiktok, [self.own.comment], [self.bundle.comment, self.comment.body])
        self.check_page(self.youtube, [], [self.own.comment, self.bundle.comment, self.comment.body])

    def test_two_accounts_and_full_post_keep_their_respective_histories(self):
        sibling = PlatformPost.objects.create(post=self.post, social_account=self.youtube, status="changes_requested")
        other = self.note(sibling, "Use the weekend hours for the other store.")
        self.check_page(self.tiktok, [self.own.comment], [other.comment, self.bundle.comment, self.comment.body])
        self.check_page(self.youtube, [other.comment], [self.own.comment, self.bundle.comment, self.comment.body])
        self.check_page(None, [self.own.comment, other.comment, self.bundle.comment, self.comment.body], [])


class ScopedSaveTests(AccountScopeTestsBase):
    def test_scoped_save_keeps_published_sibling(self):
        response = self.client.post(self.save_url, data=self._payload())
        self.assertIn(response.status_code, (200, 204, 302))
        self.assertTrue(PlatformPost.objects.filter(id=self.yt_pp.id).exists())
        self.yt_pp.refresh_from_db()
        self.assertEqual(self.yt_pp.status, PlatformPost.Status.PUBLISHED)

    def test_scoped_autosave_keeps_published_sibling_and_logs(self):
        log = PublishLog.objects.create(platform_post=self.yt_pp, attempt_number=1, status_code=200)
        response = self.client.post(
            self.autosave_url,
            data={
                "title": "Test post",
                "caption": "hello",
                "selected_accounts": str(self.tiktok.id),
                "account_scope": str(self.tiktok.id),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(PlatformPost.objects.filter(id=self.yt_pp.id).exists())
        self.assertTrue(PublishLog.objects.filter(id=log.id).exists())

    def test_unscoped_deselect_never_deletes_published_row(self):
        # Even the full (unscoped) composer must not hard-delete a published
        # PlatformPost when its account is deselected.
        payload = self._payload()
        del payload["account_scope"]
        response = self.client.post(self.save_url, data=payload)
        self.assertIn(response.status_code, (200, 204, 302))
        self.assertTrue(PlatformPost.objects.filter(id=self.yt_pp.id).exists())

    def test_unscoped_deselect_still_deletes_draft_row(self):
        # Existing behavior preserved: deselecting a draft account removes it.
        self.yt_pp.status = PlatformPost.Status.DRAFT
        self.yt_pp.published_at = None
        self.yt_pp.save(update_fields=["status", "published_at"])
        payload = self._payload()
        del payload["account_scope"]
        response = self.client.post(self.save_url, data=payload)
        self.assertIn(response.status_code, (200, 204, 302))
        self.assertFalse(PlatformPost.objects.filter(id=self.yt_pp.id).exists())

    def test_malformed_scope_rejected_with_400(self):
        # The hidden input is server-rendered from a validated UUID, so a
        # malformed value is a crafted/corrupted request — reject it instead
        # of silently doing partial work.
        response = self.client.post(self.save_url, data=self._payload(account_scope="not-a-uuid"))
        self.assertEqual(response.status_code, 400)
        self.assertTrue(PlatformPost.objects.filter(id=self.yt_pp.id).exists())
        self.assertTrue(PlatformPost.objects.filter(id=self.tt_pp.id).exists())

    def test_malformed_account_param_renders_unscoped(self):
        # ?account=<garbage> must not 500 and must not scope the composer —
        # otherwise the garbage value round-trips into account_scope.
        edit_url = reverse(
            "composer:compose_edit",
            kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id},
        )
        response = self.client.get(edit_url + "?account=not-a-uuid")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        self.assertNotIn('name="account_scope"', body)

    def test_valid_account_param_renders_scope_input(self):
        edit_url = reverse(
            "composer:compose_edit",
            kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id},
        )
        response = self.client.get(edit_url + f"?account={self.tiktok.id}")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        self.assertIn('name="account_scope"', body)
        self.assertIn(f'value="{self.tiktok.id}"', body)

    def test_garbage_selected_accounts_entries_ignored(self):
        response = self.client.post(
            self.save_url,
            data=self._payload(selected_accounts=f"not-a-uuid,{self.tiktok.id}", account_scope=str(self.tiktok.id)),
        )
        self.assertIn(response.status_code, (200, 204, 302))
        self.assertTrue(PlatformPost.objects.filter(id=self.tt_pp.id).exists())
        self.assertTrue(PlatformPost.objects.filter(id=self.yt_pp.id).exists())

    def test_scoped_publish_now_does_not_touch_draft_sibling(self):
        # TikTok only publishes video, and the composer refuses to schedule it
        # without one.
        self._attach(MediaAsset.MediaType.VIDEO, "clip.mp4", post=self.post)
        self.yt_pp.status = PlatformPost.Status.DRAFT
        self.yt_pp.published_at = None
        self.yt_pp.save(update_fields=["status", "published_at"])
        response = self.client.post(self.save_url, data=self._payload(action="publish_now"))
        self.assertIn(response.status_code, (200, 204, 302))

        self.yt_pp.refresh_from_db()
        self.tt_pp.refresh_from_db()
        self.assertEqual(self.yt_pp.status, PlatformPost.Status.DRAFT)
        self.assertIsNone(self.yt_pp.scheduled_at)
        self.assertEqual(self.tt_pp.status, PlatformPost.Status.SCHEDULED)
        self.assertIsNotNone(self.tt_pp.scheduled_at)

    def test_scoped_publish_now_does_not_reschedule_published_sibling(self):
        self._attach(MediaAsset.MediaType.VIDEO, "clip.mp4", post=self.post)
        response = self.client.post(self.save_url, data=self._payload(action="publish_now"))
        self.assertIn(response.status_code, (200, 204, 302))

        self.yt_pp.refresh_from_db()
        self.assertEqual(self.yt_pp.status, PlatformPost.Status.PUBLISHED)
        self.assertIsNone(self.yt_pp.scheduled_at)


class ScopedDraftWorkflowTests(AccountScopeTestsBase):
    def setUp(self):
        super().setUp()
        self.workspace.approval_workflow_mode = "required_internal"
        self.workspace.timezone = "UTC"
        self.workspace.save(update_fields=["approval_workflow_mode", "timezone"])
        self.membership = WorkspaceMembership.objects.get(workspace=self.workspace, user=self.user)
        self.membership.workspace_role = "contributor"
        self.membership.save(update_fields=["workspace_role"])
        self.account = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="facebook",
            account_platform_id="author-store",
            account_name="Author store",
        )
        self.when = (timezone.now() + timedelta(days=14)).replace(hour=16, minute=30, second=0, microsecond=0)
        self.post = Post.objects.create(
            workspace=self.workspace, author=self.user, caption="Hours", proposed_publish_at=self.when
        )
        self.row = PlatformPost.objects.create(post=self.post, social_account=self.account, status="draft")
        self.url = reverse("composer:compose_edit", args=[self.workspace.pk, self.post.pk])
        self.save_url = reverse("composer:save_post_edit", args=[self.workspace.pk, self.post.pk])
        self.fields = {
            "caption": self.post.caption,
            "selected_accounts": str(self.account.pk),
            "account_scope": str(self.account.pk),
        }

    def page(self, account):
        response = self.client.get(self.url, {"account": str(account.pk)} if account else {})
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def save(self, fields, action, **extra):
        return self.client.post(self.save_url, {**fields, "action": action, **extra}, HTTP_HX_REQUEST="true")

    def add_sibling(self):
        return PlatformPost.objects.create(post=self.post, social_account=self.youtube, status="draft")

    def test_shared_proposal_links_to_full_editor_in_both_languages_and_persists_there(self):
        sibling = self.add_sibling()
        for lang, hint in (("en", "The proposed time is shared"), ("zh", "建议发布时间由所有账号共用")):
            self.client.cookies["ui_lang"] = lang
            scoped = self.page(self.account)
            self.assertTrue(hint in scoped and f'href="{self.url}"' in scoped)
            self.assertRegex(scoped, r"<time[^>]*>[^<]*16:30 UTC</time>")
            self.assertFalse('id="publish-propose-time"' in scoped)
            self.assertNotRegex(scoped, r'<input[^>]+name="scheduled_time"')
        full = self.page(None)
        self.assertRegex(full, r'<input[^>]+name="scheduled_time"[^>]+value="16:30"')
        fields = {"caption": self.post.caption, "selected_accounts": f"{self.account.pk},{self.youtube.pk}"}
        self.assertEqual(
            self.save(fields, "save_draft", scheduled_date=self.when.date(), scheduled_time="09:00").status_code, 204
        )
        self.post.refresh_from_db()
        self.assertEqual(self.post.proposed_publish_at, self.when.replace(hour=9, minute=0))
        self.assertRegex(self.page(None), r'<input[^>]+name="scheduled_time"[^>]+value="09:00"')
        self.assertIsNone(self.post.scheduled_at)
        self.assertEqual(
            list(self.post.platform_posts.order_by("pk").values_list("status", "scheduled_at")), [("draft", None)] * 2
        )
        self.assertTrue(self.post.platform_posts.filter(pk=sibling.pk).exists())

    def test_previously_editable_proposal_cannot_be_silently_discarded_after_a_second_destination_is_added(self):
        self.assertRegex(self.page(self.account), r'<input[^>]+name="scheduled_time"[^>]+value="16:30"')
        sibling = self.add_sibling()  # Another editor adds a destination while this normal form is open.
        old_sibling = PlatformPost.objects.filter(pk=sibling.pk).values().get()
        response = self.save(self.fields, "save_draft", scheduled_date=self.when.date(), scheduled_time="09:00")
        self.assertGreaterEqual(response.status_code, 400, "A discarded proposed time must not get a save receipt")
        self.assertNotIn("HX-Trigger", response.headers)
        self.assertIn("errors", response.json())
        self.assertEqual(self.save(self.fields, "save_draft").status_code, 204)
        self.post.refresh_from_db()
        self.assertEqual(self.post.proposed_publish_at, self.when)
        self.assertIsNone(self.post.scheduled_at)
        self.assertEqual(PlatformPost.objects.filter(pk=sibling.pk).values().get(), old_sibling)

    def test_direct_scheduler_keeps_the_single_account_schedule_controls_without_scheduling_on_get(self):
        self.add_sibling()
        self.workspace.approval_workflow_mode = "optional"
        self.workspace.save(update_fields=["approval_workflow_mode"])
        self.membership.workspace_role = "owner"
        self.membership.save(update_fields=["workspace_role"])
        page = self.page(self.account)
        self.assertRegex(page, r'<button[^>]+data-mode="schedule"[^>]*>')
        self.assertRegex(page, r'<input[^>]+name="scheduled_time"[^>]+value="16:30"')
        response = self.save(self.fields, "save_draft", scheduled_date=self.when.date(), scheduled_time="16:30")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(self.post.platform_posts.exclude(scheduled_at=None).exists())

    def test_pending_account_hides_submit_without_hiding_the_other_drafts_workflow(self):
        self.add_sibling()
        self.row.status = "pending_review"
        self.row.save(update_fields=["status"])
        for lang in ("en", "zh"):
            self.client.cookies["ui_lang"] = lang
            self.assertFalse('value="submit_for_approval"' in self.page(self.account))
            self.assertTrue('value="submit_for_approval"' in self.page(self.youtube))
            self.assertTrue('value="submit_for_approval"' in self.page(None))

    def test_two_open_draft_forms_submit_once_without_resetting_reminder_or_touching_sibling(self):
        from apps.approvals.models import ApprovalReminder

        sibling = self.add_sibling()
        old_sibling = PlatformPost.objects.filter(pk=sibling.pk).values().get()
        for _ in range(2):  # Two normal tabs opened when this account was still a draft.
            self.assertTrue('value="submit_for_approval"' in self.page(self.account))
        first = self.save(self.fields, "submit_for_approval")
        self.assertEqual(first.status_code, 204)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "pending_review")
        self.assertEqual(self.post.approval_actions.get().platform_post_id, self.row.pk)
        reminder = ApprovalReminder.objects.get(post=self.post, stage="pending_review")
        reminder.reminder_count, reminder.last_reminder_at, reminder.escalated = 2, timezone.now(), True
        reminder.save()
        remembered = ApprovalReminder.objects.filter(pk=reminder.pk).values().get()
        second = self.save(self.fields, "submit_for_approval")
        self.assertEqual(self.post.approval_actions.count(), 1, "The old submit button recorded another submission")
        self.assertEqual(ApprovalReminder.objects.filter(pk=reminder.pk).values().get(), remembered)
        self.assertEqual(PlatformPost.objects.filter(pk=sibling.pk).values().get(), old_sibling)
        self.assertEqual(second.status_code, 409)
        self.assertNotIn("HX-Trigger", second.headers)
        self.assertEqual(first.headers.get("HX-Redirect"), f"{self.url}?account={self.account.pk}")


class TikTokExtrasSyncTests(AccountScopeTestsBase):
    def _tiktok_payload(self, **tiktok_fields):
        acc = str(self.tiktok.id)
        payload = self._payload()
        payload.update({f"tiktok_{key}_{acc}": value for key, value in tiktok_fields.items()})
        return payload

    def test_tiktok_settings_round_trip_into_platform_extra(self):
        response = self.client.post(
            self.save_url,
            data=self._tiktok_payload(
                privacy_level="SELF_ONLY",
                allow_comment="true",
                brand_content="true",
                is_aigc="true",
            ),
        )
        self.assertIn(response.status_code, (200, 204, 302))
        self.tt_pp.refresh_from_db()
        extra = self.tt_pp.platform_extra
        self.assertEqual(extra["privacy_level"], "SELF_ONLY")
        self.assertFalse(extra["disable_comment"])
        # Duet/Stitch checkboxes absent from POST → both interactions disabled.
        self.assertTrue(extra["disable_duet"])
        self.assertTrue(extra["disable_stitch"])
        self.assertTrue(extra["brand_content_toggle"])
        self.assertFalse(extra["brand_organic_toggle"])
        self.assertTrue(extra["is_aigc"])

    def test_duet_and_stitch_toggle_independently(self):
        # Duet on, Stitch left off → only stitch disabled. Confirms the two
        # interactions are controlled independently (TikTok's per-interaction rule).
        response = self.client.post(
            self.save_url,
            data=self._tiktok_payload(privacy_level="SELF_ONLY", allow_duet="true"),
        )
        self.assertIn(response.status_code, (200, 204, 302))
        self.tt_pp.refresh_from_db()
        self.assertFalse(self.tt_pp.platform_extra["disable_duet"])
        self.assertTrue(self.tt_pp.platform_extra["disable_stitch"])

    def test_invalid_privacy_level_left_unset(self):
        response = self.client.post(self.save_url, data=self._tiktok_payload(privacy_level="BOGUS"))
        self.assertIn(response.status_code, (200, 204, 302))
        self.tt_pp.refresh_from_db()
        self.assertNotIn("privacy_level", self.tt_pp.platform_extra)

    def test_empty_privacy_value_preserves_saved_choice(self):
        # required-validation bypassed (empty select submitted): the rebuild
        # must keep the previously saved privacy level instead of wiping it.
        self.tt_pp.platform_extra = {"privacy_level": "SELF_ONLY"}
        self.tt_pp.save(update_fields=["platform_extra"])
        response = self.client.post(self.save_url, data=self._tiktok_payload(privacy_level=""))
        self.assertIn(response.status_code, (200, 204, 302))
        self.tt_pp.refresh_from_db()
        self.assertEqual(self.tt_pp.platform_extra["privacy_level"], "SELF_ONLY")

    def test_extras_untouched_when_panel_absent_from_post(self):
        self.tt_pp.platform_extra = {"privacy_level": "SELF_ONLY"}
        self.tt_pp.save(update_fields=["platform_extra"])
        # No tiktok_privacy_level_<id> key in the POST at all.
        response = self.client.post(self.save_url, data=self._payload())
        self.assertIn(response.status_code, (200, 204, 302))
        self.tt_pp.refresh_from_db()
        self.assertEqual(self.tt_pp.platform_extra, {"privacy_level": "SELF_ONLY"})


class FacebookVideoSettingsTests(AccountScopeTestsBase):
    def setUp(self):
        super().setUp()
        self.facebook = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="facebook",
            account_platform_id="fb-page-1",
            account_name="Facebook Page",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.facebook_pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.facebook,
            status=PlatformPost.Status.DRAFT,
        )
        self.video = MediaAsset.objects.create(
            organization=self.org,
            workspace=self.workspace,
            uploaded_by=self.user,
            file="test/facebook-reel.mp4",
            filename="facebook-reel.mp4",
            media_type=MediaAsset.MediaType.VIDEO,
            mime_type="video/mp4",
        )
        PostMedia.objects.create(post=self.post, media_asset=self.video)

    def _facebook_payload(self, post_type=None):
        """A composer submit for the Facebook account.

        The hidden ``facebook_panel_<id>`` marker is what the composer renders
        for every selected Facebook account, video attached or not; the select
        itself is only submitted when exactly one video is attached.
        """
        account_id = str(self.facebook.id)
        fields = {f"facebook_panel_{account_id}": "1"}
        if post_type is not None:
            fields[f"facebook_post_type_{account_id}"] = post_type
        return self._payload(
            selected_accounts=account_id,
            account_scope=account_id,
            **fields,
        )

    def test_facebook_reel_choice_round_trips_into_platform_extra(self):
        response = self.client.post(self.save_url, data=self._facebook_payload("reel"))

        self.assertIn(response.status_code, (200, 204, 302))
        self.facebook_pp.refresh_from_db()
        self.assertEqual(self.facebook_pp.platform_extra["post_type"], "reel")

    def test_choosing_regular_video_clears_the_hint_rather_than_recording_it(self):
        """A lone video already infers VIDEO, so the hint would only restate it.

        Recording it could only go wrong: swap the attachment for an image
        through the media endpoints and a stored "video" would still route the
        image to Facebook's video endpoint.
        """
        self.facebook_pp.platform_extra = {"post_type": "reel", "audience": "public"}
        self.facebook_pp.save(update_fields=["platform_extra"])

        response = self.client.post(self.save_url, data=self._facebook_payload("video"))

        self.assertIn(response.status_code, (200, 204, 302))
        self.facebook_pp.refresh_from_db()
        self.assertEqual(self.facebook_pp.platform_extra, {"audience": "public"})

    def test_facebook_reel_choice_is_cleared_when_video_is_removed(self):
        self.facebook_pp.platform_extra = {"post_type": "reel", "audience": "public"}
        self.facebook_pp.save(update_fields=["platform_extra"])
        self.post.media_attachments.all().delete()

        response = self.client.post(self.save_url, data=self._facebook_payload())

        self.assertIn(response.status_code, (200, 204, 302))
        self.facebook_pp.refresh_from_db()
        self.assertEqual(self.facebook_pp.platform_extra, {"audience": "public"})

    def test_a_save_without_the_panel_leaves_the_choice_untouched(self):
        """A save that never rendered the panel must not rewrite its extras.

        Same guarantee the TikTok branch spells out: only the form that showed
        the control may change what the control controls.
        """
        self.facebook_pp.platform_extra = {"post_type": "reel"}
        self.facebook_pp.save(update_fields=["platform_extra"])
        account_id = str(self.facebook.id)

        response = self.client.post(
            self.save_url,
            data=self._payload(selected_accounts=account_id, account_scope=account_id),
        )

        self.assertIn(response.status_code, (200, 204, 302))
        self.facebook_pp.refresh_from_db()
        self.assertEqual(self.facebook_pp.platform_extra, {"post_type": "reel"})

    def test_facebook_reel_choice_is_rejected_for_multiple_attachments(self):
        image = MediaAsset.objects.create(
            organization=self.org,
            workspace=self.workspace,
            uploaded_by=self.user,
            file="test/facebook-image.jpg",
            filename="facebook-image.jpg",
            media_type=MediaAsset.MediaType.IMAGE,
            mime_type="image/jpeg",
        )
        PostMedia.objects.create(post=self.post, media_asset=image, position=1)

        response = self.client.post(self.save_url, data=self._facebook_payload("reel"))

        self.assertIn(response.status_code, (200, 204, 302))
        self.facebook_pp.refresh_from_db()
        self.assertNotIn("post_type", self.facebook_pp.platform_extra)


class PinterestBoardSelectionTests(AccountScopeTestsBase):
    def setUp(self):
        super().setUp()
        self.pinterest = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="pinterest",
            account_platform_id="pin-1",
            account_name="Pinterest",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.pin_pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.pinterest,
            status=PlatformPost.Status.DRAFT,
        )

    def _pinterest_payload(self, **fields):
        acc = str(self.pinterest.id)
        payload = self._payload(selected_accounts=acc, account_scope=acc)
        payload.update({f"pin_{key}_{acc}": value for key, value in fields.items()})
        return payload

    def test_selected_pinterest_account_requires_board(self):
        response = self.client.post(self.save_url, data=self._pinterest_payload())

        self.assertEqual(response.status_code, 400)
        self.assertIn("pinterest_board", response.json()["errors"])

    def test_selected_pinterest_account_saves_board(self):
        response = self.client.post(self.save_url, data=self._pinterest_payload(board_id="board-123"))

        self.assertIn(response.status_code, (200, 204, 302))
        self.pin_pp.refresh_from_db()
        self.assertEqual(self.pin_pp.platform_extra["board_id"], "board-123")

    def test_missing_board_field_preserves_existing_board(self):
        self.pin_pp.platform_extra = {"board_id": "board-123"}
        self.pin_pp.save(update_fields=["platform_extra"])

        response = self.client.post(self.save_url, data=self._pinterest_payload())

        self.assertIn(response.status_code, (200, 204, 302))
        self.pin_pp.refresh_from_db()
        self.assertEqual(self.pin_pp.platform_extra["board_id"], "board-123")


class VideoOnlyPlatformTests(AccountScopeTestsBase):
    """TikTok and YouTube publish nothing but video, so scheduling a post
    without one only sets up a failure after its other platforms went out."""

    def test_scheduling_tiktok_without_a_video_is_refused(self):
        self._attach(MediaAsset.MediaType.IMAGE, "photo.jpg", post=self.post)

        response = self.client.post(self.save_url, data=self._payload(action="publish_now"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["errors"]["media"],
            "TikTok can only publish videos. Add a video to this post, or deselect that account.",
        )
        self.tt_pp.refresh_from_db()
        self.assertEqual(self.tt_pp.status, PlatformPost.Status.FAILED)

    def test_every_committing_action_is_checked(self):
        for action in ("schedule", "add_to_queue", "add_to_queue_priority", "submit_for_approval"):
            with self.subTest(action=action):
                response = self.client.post(self.save_url, data=self._payload(action=action))
                self.assertEqual(response.status_code, 400)
                self.assertIn("media", response.json()["errors"])

    def test_both_video_platforms_are_named(self):
        both = f"{self.tiktok.id},{self.youtube.id}"
        # Both destinations can be selected only in the full composer, not on
        # the calendar's single-account form used by the other tests here.
        payload = self._payload(action="publish_now", selected_accounts=both)
        payload.pop("account_scope")
        response = self.client.post(self.save_url, data=payload)

        self.assertEqual(response.status_code, 400)
        self.assertIn("TikTok and YouTube can only publish videos", response.json()["errors"]["media"])
        self.assertIn("those accounts", response.json()["errors"]["media"])

    def test_a_draft_may_wait_for_its_video(self):
        response = self.client.post(self.save_url, data=self._payload(action="save_draft"))

        self.assertIn(response.status_code, (200, 204, 302))

    def test_scheduling_with_a_video_attached_is_allowed(self):
        self._attach(MediaAsset.MediaType.IMAGE, "photo.jpg", post=self.post)
        self._attach(MediaAsset.MediaType.VIDEO, "clip.mp4", post=self.post)

        response = self.client.post(self.save_url, data=self._payload(action="publish_now"))

        self.assertIn(response.status_code, (200, 204, 302))
        self.tt_pp.refresh_from_db()
        self.assertEqual(self.tt_pp.status, PlatformPost.Status.SCHEDULED)

    def test_other_platforms_are_not_checked(self):
        facebook = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="facebook",
            account_platform_id="fb-1",
            account_name="Page",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        acc = str(facebook.id)

        response = self.client.post(
            self.save_url,
            data=self._payload(action="publish_now", selected_accounts=acc, account_scope=acc),
        )

        self.assertIn(response.status_code, (200, 204, 302))

    def test_a_new_post_counts_the_video_waiting_in_the_session(self):
        """A post that has never been saved holds its uploads in the session."""
        video = self._attach(MediaAsset.MediaType.VIDEO, "clip.mp4")
        session = self.client.session
        session[f"pending_media_{self.workspace.id}"] = [str(video.id)]
        session.save()
        new_post_url = reverse("composer:save_post", kwargs={"workspace_id": self.workspace.id})
        payload = self._payload(action="publish_now")
        payload.pop("account_scope")

        response = self.client.post(new_post_url, data=payload)

        self.assertIn(response.status_code, (200, 204, 302))

    def test_a_new_post_without_a_video_is_refused(self):
        new_post_url = reverse("composer:save_post", kwargs={"workspace_id": self.workspace.id})
        payload = self._payload(action="publish_now")
        payload.pop("account_scope")

        response = self.client.post(new_post_url, data=payload)

        self.assertEqual(response.status_code, 400)
        self.assertIn("media", response.json()["errors"])

    def _transition(self, target):
        url = reverse(
            "composer:transition_platform_post",
            kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id, "platform_post_id": self.tt_pp.id},
        )
        return self.client.post(url, data={"target_status": target})

    def test_retrying_a_failed_row_without_a_video_is_refused(self):
        """The per-account transition skips save_post, so it checks on its own."""
        response = self._transition("scheduled")

        self.assertEqual(response.status_code, 400)
        self.assertIn("TikTok can only publish videos", response.json()["error"])
        self.tt_pp.refresh_from_db()
        self.assertEqual(self.tt_pp.status, PlatformPost.Status.FAILED)

    def test_retrying_a_failed_row_with_a_video_is_allowed(self):
        self._attach(MediaAsset.MediaType.VIDEO, "clip.mp4", post=self.post)

        response = self._transition("scheduled")

        self.assertEqual(response.status_code, 200)
        self.tt_pp.refresh_from_db()
        self.assertEqual(self.tt_pp.status, PlatformPost.Status.SCHEDULED)

    def _remove(self, attachment):
        url = reverse(
            "composer:remove_media",
            kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id, "media_id": attachment.id},
        )
        return self.client.post(url)

    def _schedule_tiktok(self):
        self.tt_pp.status = PlatformPost.Status.SCHEDULED
        self.tt_pp.scheduled_at = timezone.now() + timedelta(days=1)
        self.tt_pp.save(update_fields=["status", "scheduled_at"])

    def test_removing_the_last_video_of_a_scheduled_tiktok_post_is_refused(self):
        video = self._attach(MediaAsset.MediaType.VIDEO, "clip.mp4", post=self.post)
        self._schedule_tiktok()

        response = self._remove(PostMedia.objects.get(media_asset=video))

        self.assertEqual(response.status_code, 400)
        self.assertIn("scheduled to TikTok, which needs a video", response.content.decode())
        self.assertTrue(PostMedia.objects.filter(media_asset=video).exists())

    def test_removing_one_of_two_videos_is_allowed(self):
        first = self._attach(MediaAsset.MediaType.VIDEO, "a.mp4", post=self.post)
        self._attach(MediaAsset.MediaType.VIDEO, "b.mp4", post=self.post)
        self._schedule_tiktok()

        response = self._remove(PostMedia.objects.get(media_asset=first))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(PostMedia.objects.filter(media_asset=first).exists())

    def test_removing_the_video_of_an_unscheduled_post_is_allowed(self):
        video = self._attach(MediaAsset.MediaType.VIDEO, "clip.mp4", post=self.post)

        response = self._remove(PostMedia.objects.get(media_asset=video))

        self.assertEqual(response.status_code, 200)

    def test_a_video_with_no_stored_file_does_not_count(self):
        """The publisher skips attachments with no file, so the check must too."""
        empty = self._attach(MediaAsset.MediaType.VIDEO, "gone.mp4", post=self.post)
        MediaAsset.objects.filter(pk=empty.pk).update(file="")

        response = self.client.post(self.save_url, data=self._payload(action="publish_now"))

        self.assertEqual(response.status_code, 400)
        self.assertIn("media", response.json()["errors"])


class CsvImportPublishabilityTests(AccountScopeTestsBase):
    """A CSV row carries no media and no Pinterest board, so a dated row for
    TikTok, YouTube or Pinterest can never publish — it is kept as a draft on
    its date instead of being scheduled to fail."""

    def setUp(self):
        super().setUp()
        self.linkedin = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="linkedin_personal",
            account_platform_id="li-1",
            account_name="LinkedIn",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )

    def _import(self, platforms):
        session = self.client.session
        session[f"csv_import_{self.workspace.id}"] = {"rows": [["From the CSV", "2026-12-01", "10:00", platforms]]}
        session[f"csv_mapping_{self.workspace.id}"] = {"caption": 0, "date": 1, "time": 2, "platforms": 3}
        session.save()
        return self.client.post(reverse("composer:csv_confirm_import", kwargs={"workspace_id": self.workspace.id}))

    def _row(self, account):
        return PlatformPost.objects.get(post__caption="From the CSV", social_account=account)

    def test_rows_that_cannot_publish_are_kept_as_drafts_on_their_date(self):
        response = self._import("tiktok,linkedin_personal")

        self.assertEqual(response.status_code, 200)
        tiktok_row = self._row(self.tiktok)
        self.assertEqual(tiktok_row.status, PlatformPost.Status.DRAFT)
        self.assertIsNotNone(tiktok_row.scheduled_at)
        self.assertEqual(self._row(self.linkedin).status, PlatformPost.Status.SCHEDULED)
        self.assertContains(response, "1 TikTok post was kept as draft")

    def test_an_undated_row_is_a_draft_either_way_and_reports_nothing(self):
        session = self.client.session
        session[f"csv_import_{self.workspace.id}"] = {"rows": [["From the CSV", "tiktok"]]}
        session[f"csv_mapping_{self.workspace.id}"] = {"caption": 0, "platforms": 1}
        session.save()

        response = self.client.post(reverse("composer:csv_confirm_import", kwargs={"workspace_id": self.workspace.id}))

        self.assertEqual(self._row(self.tiktok).status, PlatformPost.Status.DRAFT)
        self.assertNotContains(response, "kept as draft")


class RequiredMediaTests(PinterestBoardSelectionTests):
    """Pinterest and Instagram need an image or a video; their providers
    refuse a post with nothing attached before calling out."""

    def test_scheduling_a_pin_with_a_board_but_no_media_is_refused(self):
        response = self.client.post(
            self.save_url, data=self._pinterest_payload(board_id="board-1") | {"action": "publish_now"}
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["errors"]["media"],
            "Pinterest needs an image or a video. Add an image or a video to this post, or deselect that account.",
        )

    def test_a_pin_with_an_image_can_be_scheduled(self):
        self._attach(MediaAsset.MediaType.IMAGE, "photo.jpg", post=self.post)

        response = self.client.post(
            self.save_url, data=self._pinterest_payload(board_id="board-1") | {"action": "publish_now"}
        )

        self.assertIn(response.status_code, (200, 204, 302))

    def test_tiktok_and_pinterest_together_ask_for_a_video(self):
        both = f"{self.tiktok.id},{self.pinterest.id}"
        payload = self._pinterest_payload(board_id="board-1") | {
            "action": "publish_now",
            "selected_accounts": both,
        }
        payload.pop("account_scope")

        response = self.client.post(self.save_url, data=payload)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["errors"]["media"],
            "TikTok can only publish videos. Pinterest needs an image or a video. "
            "Add a video to this post, or deselect those accounts.",
        )

    def test_removing_the_last_image_of_a_scheduled_pin_is_refused(self):
        image = self._attach(MediaAsset.MediaType.IMAGE, "photo.jpg", post=self.post)
        self.pin_pp.status = PlatformPost.Status.SCHEDULED
        self.pin_pp.platform_extra = {"board_id": "board-1"}
        self.pin_pp.save(update_fields=["status", "platform_extra"])
        url = reverse(
            "composer:remove_media",
            kwargs={
                "workspace_id": self.workspace.id,
                "post_id": self.post.id,
                "media_id": PostMedia.objects.get(media_asset=image).id,
            },
        )

        response = self.client.post(url)

        self.assertEqual(response.status_code, 400)
        self.assertIn("scheduled to Pinterest, which needs an image or a video", response.content.decode())


class TikTokComposerDefaultsTests(AccountScopeTestsBase):
    """TikTok's audit requires the composer to ship NO default privacy level and
    NO pre-checked interaction toggles. The defaults live in the Alpine init in
    templates/composer/compose.html, so these guard the rendered expressions
    against silently regressing back to a default.
    """

    def setUp(self):
        super().setUp()
        self.compose_url = reverse("composer:compose", kwargs={"workspace_id": self.workspace.id})

    def test_privacy_renders_with_no_default(self):
        response = self.client.get(self.compose_url)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # No pre-selected privacy level (TikTok "no default value" rule)…
        self.assertIn("privacy_level || ''", html)
        self.assertNotIn("privacy_level || 'PUBLIC_TO_EVERYONE'", html)
        # …except when creator-info says SELF_ONLY is the sole legal option for
        # an unaudited app, in which case the form must submit the only valid
        # value instead of falling back to PUBLIC_TO_EVERYONE server-side.
        self.assertIn("opts.length === 1 && opts[0] === 'SELF_ONLY'", html)
        self.assertNotIn("ttPrivacy = opts[0]", html)

    def test_interaction_toggles_unchecked_by_default(self):
        response = self.client.get(self.compose_url)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # Comment / Duet / Stitch start unchecked unless a saved extra explicitly
        # enabled them (=== false). A truthy-but-empty platformExtras[accId] ({})
        # must NOT count as "enabled", so each guard checks its field, not the object.
        self.assertIn("ttAllowComment: platformExtras[accId]?.disable_comment === false", html)
        self.assertIn("ttAllowDuet: platformExtras[accId]?.disable_duet === false", html)
        self.assertIn("ttAllowStitch: platformExtras[accId]?.disable_stitch === false", html)
