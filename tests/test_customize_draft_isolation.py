"""Account draft copy: explicit writes, preview-only snapshots, stable visible identity."""

import json

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class CustomizeDraftIsolationTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(email="draft-author@example.invalid", tos_accepted_at=timezone.now())
        org = Organization.objects.create(name="Draft test")
        ws = Workspace.objects.create(organization=org, name="Draft test")
        OrgMembership.objects.create(user=user, organization=org, org_role="member")
        WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role="contributor")
        self.client.force_login(user)
        self.post = Post.objects.create(workspace=ws, author=user, caption="Shared original")
        self.rows = [
            PlatformPost.objects.create(
                post=self.post,
                social_account=SocialAccount.objects.create(
                    workspace=ws,
                    platform="facebook",
                    account_name="North & South",
                    account_handle="@shared",
                    account_platform_id="fixture-" + key,
                    connection_status="connected",
                ),
                platform_specific_caption=key + " original",
                status="draft",
            )
            for key in ("A", "B")
        ]
        self.a, self.b = [str(row.social_account_id) for row in self.rows]
        self.save = reverse("composer:save_post_edit", args=[ws.pk, self.post.pk])
        self.preview = reverse("composer:preview", args=[ws.pk])
        self.edit = reverse("composer:compose_edit", args=[ws.pk, self.post.pk])
        self.data = {"action": "save_draft", "caption": self.post.caption, "selected_accounts": f"{self.a},{self.b}"}

    def saved_event(self, response):
        self.assertIn(response.status_code, (200, 204))
        event = json.loads(response.headers.get("HX-Trigger", "{}")).get("postSaved")
        if response.status_code == 200:
            self.assertEqual(response.headers["Content-Type"].split(";")[0], "application/json")
            body = response.json()
            self.assertFalse(body.get("errors"))
            event = event or body.get("postSaved", body)
        self.assertIsInstance(event, dict)
        self.assertEqual((event.get("postId"), event.get("action")), (str(self.post.pk), "save_draft"))
        return event

    def assert_saved(self, fields, expected_a):
        sibling_before = PlatformPost.objects.filter(pk=self.rows[1].pk).values().get()
        response = self.client.post(self.save, {**self.data, **fields}, HTTP_HX_REQUEST="true")
        self.saved_event(response)
        self.rows[0].refresh_from_db()
        self.assertEqual(self.rows[0].platform_specific_caption, expected_a)
        self.assertEqual(PlatformPost.objects.filter(pk=self.rows[1].pk).values().get(), sibling_before)
        self.post.refresh_from_db()
        self.assertEqual(self.post.caption, "Shared original")

    def test_old_open_tab_empty_unopened_sibling_is_not_a_delete(self):
        self.assert_saved({f"override_caption_{self.a}": "A revised", f"override_caption_{self.b}": ""}, "A revised")

    def test_unedited_preview_snapshot_is_not_written_back(self):
        self.assert_saved(
            {f"override_set_caption_{self.a}": "A revised", f"override_saved_caption_{self.b}": "stale B"},
            "A revised",
        )

    def test_intentional_blank_and_restore_shared_are_distinct(self):
        self.assert_saved({f"override_set_caption_{self.a}": ""}, "")
        self.assert_saved({f"override_inherit_caption_{self.a}": "1"}, None)
        self.assertEqual(self.rows[0].effective_caption, "Shared original")

    def test_scoped_editor_keeps_the_same_visible_reference(self):
        for lang in ("en", "zh"):
            self.client.cookies["ui_lang"] = lang
            full = self.client.get(self.edit)
            single = self.client.get(self.edit, {"account": self.b})
            self.assertIn("#fixture-B", full.context["char_limits"][self.b].get("identity", ""))
            self.assertEqual(
                full.context["char_limits"][self.b]["identity"], single.context["char_limits"][self.b]["identity"]
            )
            self.assertNotIn(self.a, single.context["char_limits"])

    def test_preview_resolves_both_rows_without_saving(self):
        response = self.client.post(
            self.preview,
            {
                **self.data,
                f"override_set_caption_{self.a}": "A preview",
                f"override_saved_caption_{self.b}": "B original",
            },
        )
        self.assertEqual(response.status_code, 200)
        snapshots = {str(p["account"].pk): p["caption"] for p in response.context["previews"]}
        self.assertEqual(snapshots, {self.a: "A preview", self.b: "B original"})
        self.rows[0].refresh_from_db()
        self.assertEqual(self.rows[0].platform_specific_caption, "A original")

    def test_one_selected_twin_previews_with_the_same_visible_picker_number(self):
        for lang in ("en", "zh"):
            self.client.cookies["ui_lang"] = lang
            expected = self.client.get(self.edit).context["char_limits"][self.b]["identity"]
            for scope in ({}, {"account_scope": self.b}):
                response = self.client.post(self.preview, {"selected_accounts": self.b, **scope})
                self.assertEqual(response.status_code, 200)
                self.assertEqual([p.get("identity") for p in response.context["previews"]], [expected])
                self.assertContains(response, "#fixture-B")

    def test_scoped_save_changes_only_the_authored_approved_copy(self):
        PlatformPost.objects.filter(post=self.post).update(status="approved")
        sibling = PlatformPost.objects.filter(pk=self.rows[1].pk).values().get()
        response = self.client.post(
            self.save,
            {
                **self.data,
                "selected_accounts": self.a,
                "account_scope": self.a,
                f"override_set_caption_{self.a}": "A edit",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertIn(response.status_code, (200, 204))
        self.rows[0].refresh_from_db()
        self.assertEqual((self.rows[0].platform_specific_caption, self.rows[0].status), ("A edit", "pending_review"))
        self.assertEqual(PlatformPost.objects.filter(pk=self.rows[1].pk).values().get(), sibling)
        receipt = self.saved_event(response)
        self.assertEqual((receipt["action"], receipt["reviewRequiredFor"]), ("save_draft", [self.a]))

    def test_shared_draft_with_no_account_list_does_not_deselect_children(self):
        before = list(PlatformPost.objects.filter(post=self.post).order_by("pk").values())
        response = self.client.post(
            self.save, {"action": "save_draft", "caption": "Shared edited"}, HTTP_HX_REQUEST="true"
        )
        self.assertIn(response.status_code, (200, 204))
        self.assertEqual(list(PlatformPost.objects.filter(post=self.post).order_by("pk").values()), before)
        self.post.refresh_from_db()
        self.assertEqual(self.post.caption, "Shared edited")

    def test_visible_unchanged_video_panel_leaves_sibling_metadata_and_timestamp_untouched(self):
        # A real panel posts its display defaults even when the author never opened it.
        sibling = self.rows[1]
        acct = sibling.social_account
        acct.platform = "youtube"
        acct.save(update_fields=["platform"])
        sibling.platform_extra = {"post_type": "short", "tags": ["June, July"]}
        sibling.save(update_fields=["platform_extra"])
        self.assert_saved(
            {
                f"override_set_caption_{self.a}": "A revised",
                f"yt_privacy_status_{self.b}": "public",
                f"yt_tags_{self.b}": "June, July",
                f"yt_thumbnail_asset_id_{self.b}": "",
            },
            "A revised",
        )
        # A real setting change still works; none of the other fields were edited.
        response = self.client.post(
            self.save,
            {**self.data, f"yt_privacy_status_{self.b}": "private", f"yt_tags_{self.b}": "June, July"},
            HTTP_HX_REQUEST="true",
        )
        self.assertIn(response.status_code, (200, 204))
        sibling.refresh_from_db()
        self.assertEqual(
            sibling.platform_extra, {"post_type": "short", "tags": ["June, July"], "privacy_status": "private"}
        )

    def _sibling_panel(self, platform, extra):
        b = self.rows[1]
        b.social_account.platform = platform
        b.social_account.save(update_fields=["platform"])
        b.platform_extra = extra
        b.save(update_fields=["platform_extra"])
        return b

    def test_unedited_pinterest_panel_does_not_write_its_display_defaults_or_erase_metadata(self):
        extra = {"board_id": "fixture-board", "post_type": "pin"}
        b = self._sibling_panel("pinterest", extra)
        fields = {
            f"pin_board_id_{self.b}": "fixture-board",
            f"pin_link_url_{self.b}": "",
            f"pin_alt_text_{self.b}": "",
            f"pin_tag_products_{self.b}": "",
            f"pin_allow_comments_{self.b}": "true",
            f"pin_show_similar_{self.b}": "true",
        }
        self.assert_saved({f"override_set_caption_{self.a}": "A revised", **fields}, "A revised")
        response = self.client.post(self.save, {**self.data, **fields, f"pin_alt_text_{self.b}": "Blue sky"})
        self.assertIn(response.status_code, (200, 204, 302))
        b.refresh_from_db()
        self.assertEqual(b.platform_extra["alt_text"], "Blue sky")
        self.assertEqual(b.platform_extra["post_type"], "pin")

    def test_unedited_tiktok_panel_does_not_write_its_display_defaults_or_erase_metadata(self):
        extra = {"privacy_level": "SELF_ONLY", "post_type": "video", "video_cover_timestamp_ms": 0}
        b = self._sibling_panel("tiktok", extra)
        fields = {f"tiktok_privacy_level_{self.b}": "SELF_ONLY", f"tiktok_video_cover_timestamp_ms_{self.b}": "0"}
        self.assert_saved({f"override_set_caption_{self.a}": "A revised", **fields}, "A revised")
        response = self.client.post(self.save, {**self.data, **fields, f"tiktok_allow_comment_{self.b}": "true"})
        self.assertIn(response.status_code, (200, 204, 302))
        b.refresh_from_db()
        self.assertIs(b.platform_extra["disable_comment"], False)
        self.assertEqual((b.platform_extra["post_type"], b.platform_extra["video_cover_timestamp_ms"]), ("video", 0))

    def test_supported_title_and_first_comment_write_only_the_authored_account(self):
        a = self.rows[0]
        a.social_account.platform = "youtube"
        a.social_account.save(update_fields=["platform"])
        self.assert_saved(
            {
                f"override_set_title_{self.a}": "My title",
                f"override_set_first_comment_{self.a}": "My first comment",
                f"override_saved_caption_{self.b}": "Transport only",
            },
            "A original",
        )
        self.assertEqual(
            (a.platform_specific_title, a.platform_specific_first_comment), ("My title", "My first comment")
        )

    def test_readonly_scoped_preview_preserves_content_of_both_rows(self):
        a, b = self.rows
        PlatformPost.objects.filter(pk=b.pk).update(status="published")  # pre-existing fixture; no delivery
        before = list(PlatformPost.objects.filter(post=self.post).order_by("pk").values())
        page = self.client.get(self.edit, {"account": self.b})
        self.assertTrue(page.context["post_is_readonly"])
        self.assertEqual(page.context.get("account_overrides"), {self.b: {"caption": "B original"}})
        self.assertNotContains(page, 'id="override-editor"')
        preview = self.client.post(
            self.preview,
            {
                "account_scope": self.b,
                "selected_accounts": self.b,
                "caption": "Shared original",
                f"override_saved_caption_{self.b}": "B original",
            },
        )
        self.assertEqual([p["caption"] for p in preview.context["previews"]], ["B original"])
        self.assertEqual(list(PlatformPost.objects.filter(post=self.post).order_by("pk").values()), before)
