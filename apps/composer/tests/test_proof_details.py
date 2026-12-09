"""Additional receipt controls. A projection is a read-only check, not another save."""

import json
import os
import sys

from django.test import RequestFactory, TestCase

sys.path.insert(0, os.path.dirname(__file__))

import test_receipts

from apps.composer.models import PlatformPost
from apps.composer.views import _saved_response
from apps.members.models import WorkspaceMembership


class DraftProofDetails(TestCase):
    setUp = test_receipts.DraftReceiptTests.setUp
    send = test_receipts.DraftReceiptTests.send
    state = test_receipts.DraftReceiptTests.state

    def test_scoped_positive_ack_matches_stored_multiline_no_copy_in_headers(self):
        a, b = self.ids
        text = "Editorial margin — 保留换行\n" + "Another line of ordinary notes. " * 9
        body = {
            **self.base,
            "action": "save_draft",
            "selected_accounts": a,
            "account_scope": a,
            "override_set_caption_" + a: text,
            "override_set_first_comment_" + a: "",
            "override_inherit_title_" + a: "1",
        }
        before = PlatformPost.objects.filter(pk=self.b.pk).values().get()
        res = self.send("save_post_edit", body)
        self.assertEqual(res.status_code, 204)
        event = json.loads(res["HX-Trigger"])["postSaved"]
        self.assertIs(event["accountTextConfirmed"], True)
        self.assertIs(event["selectionConfirmed"], True)
        self.a.refresh_from_db()
        self.assertEqual(
            (self.a.platform_specific_caption, self.a.platform_specific_first_comment, self.a.platform_specific_title),
            (text, "", None),
        )
        self.assertEqual(PlatformPost.objects.filter(pk=self.b.pk).values().get(), before)
        for value in res.headers.values():
            self.assertNotIn("Editorial margin", value)
            self.assertNotIn("Stored B", value)
            self.assertNotIn(b, value)
            self.assertNotIn(str(self.b.pk), value)

    def test_readonly_match_is_not_a_conflict_but_different_null_is(self):
        a, b = self.ids
        original = PlatformPost.objects.filter(pk=self.b.pk).values().get()
        res = self.send(
            "save_post_edit",
            {
                **self.base,
                "action": "save_draft",
                "override_set_caption_" + b: "Stored B",
                "override_set_caption_" + a: "Edited A",
            },
        )
        self.assertEqual(res.status_code, 204)
        self.assertIs(json.loads(res["HX-Trigger"])["postSaved"]["accountTextConfirmed"], True)
        self.assertEqual(PlatformPost.objects.filter(pk=self.b.pk).values().get(), original)
        before = self.state()
        res = self.send("save_post_edit", {**self.base, "action": "save_draft", "override_inherit_caption_" + b: "1"})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self.state(), before)

    def test_pure_receipt_compares_the_actual_fields_not_just_a_successful_action(self):
        a, b = self.ids
        req = RequestFactory().post("/", {**self.base, "action": "save_draft"})
        req.workspace_membership = WorkspaceMembership.objects.get(user=self.post.author, workspace=self.ws)
        before = self.state()
        for attempt, expected in [("Stored B", True), ("An uncommitted value", False), ("", False), (None, False)]:
            r = _saved_response(
                req, self.post, "save_draft", text_edits={a: {"caption": "Stored A"}, b: {"caption": attempt}}
            )
            self.assertIs(json.loads(r["HX-Trigger"])["postSaved"]["accountTextConfirmed"], expected)
        self.assertEqual(self.state(), before)
