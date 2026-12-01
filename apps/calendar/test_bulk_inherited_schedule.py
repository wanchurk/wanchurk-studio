"""A reviewed action on one account must not change another account's delivery time."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.db.models.functions import Coalesce
from django.urls import reverse

from apps.calendar.models import PostingSlot, Queue, QueueEntry
from apps.calendar.test_bulk_actions import BulkActionBase
from apps.calendar.test_publish_selection import Markup
from apps.composer.models import PlatformPost, Post
from apps.composer.services import transition_platform_post
from apps.social_accounts.models import SocialAccount

NOW = datetime(2026, 11, 30, 8, tzinfo=UTC)
SLOT = NOW.replace(hour=12)


def delivery(row, at=NOW):
    """Effective instant and membership in the publisher's read-only due query."""
    rows = PlatformPost.objects.filter(pk=row.pk).annotate(effective_at=Coalesce("scheduled_at", "post__scheduled_at"))
    due = (
        rows.filter(status="scheduled", effective_at__lte=at)
        .exclude(retry_count__gt=0, next_retry_at__gt=at)
        .exclude(post__platform_posts__status="on_hold")
    )
    return rows.values_list("effective_at", flat=True).get(), due.exists()


def stored_state(post):
    return (
        Post.objects.values_list("scheduled_at", "proposed_publish_at", "updated_at").get(pk=post.pk),
        list(post.platform_posts.order_by("pk").values_list("pk", "status", "scheduled_at", "updated_at")),
        list(post.queue_entries.order_by("pk").values_list("pk", "position", "assigned_slot_datetime")),
    )


class BulkInheritedScheduleTests(BulkActionBase):
    def setUp(self):
        super().setUp()
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        self.client.force_login(self.owner)

    def _queue_two_accounts(self):
        queue = Queue.objects.create(workspace=self.workspace, social_account=self.account, name="Active")
        Queue.objects.create(
            workspace=self.workspace, social_account=self.other_account, name="Inactive", is_active=False
        )
        PostingSlot.objects.create(social_account=self.account, day_of_week=SLOT.weekday(), time=SLOT.time())
        response = self.client.post(
            reverse("composer:save_post", args=[self.workspace.pk]),
            {
                "action": "add_to_queue",
                "caption": "Two destinations",
                "selected_accounts": f"{self.account.pk},{self.other_account.pk}",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 204)
        post = Post.objects.get(pk=json.loads(response.headers["HX-Trigger"])["postSaved"]["postId"])
        a, b = (post.platform_posts.get(social_account=account) for account in (self.account, self.other_account))
        self.assertEqual((a.status, a.scheduled_at, b.status, b.scheduled_at), ("scheduled", SLOT, "scheduled", None))
        entry = QueueEntry.objects.get(post=post)
        self.assertEqual((entry.queue_id, entry.assigned_slot_datetime, post.scheduled_at), (queue.pk, SLOT, SLOT))
        return a, b, entry

    def _review(self, *selected, tab="queue"):
        params = {"mode": "list", "tab": tab}
        if len(selected) == 1:
            params["channel"] = str(selected[0].social_account_id)
        response = self.client.get(reverse("calendar:calendar", args=[self.workspace.pk]), params)
        self.assertEqual(response.status_code, 200)
        rows = Markup(response).rows()
        self.assertEqual(set(rows), {str(row.pk) for row in selected})
        return {key: attrs["data-bulk-version"] for key, attrs in rows.items()}

    def _confirm(self, versions, action="publish"):
        return self.client.post(
            reverse("calendar:bulk_platform_action", args=[self.workspace.pk]),
            {"action": action, "platform_post_ids": list(versions), "expected_versions": json.dumps(versions)},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    def test_publish_one_of_two_composer_queue_accounts_keeps_the_other_out_of_the_due_set(self):
        a, b, entry = self._queue_two_accounts()
        self.assertEqual((delivery(a), delivery(b)), ((SLOT, False), (SLOT, False)))
        versions = self._review(a)
        self.assertEqual(self._confirm(versions).json(), {"action": "publish", "count": 1})
        entry.refresh_from_db()
        self.assertEqual((entry.assigned_slot_datetime, delivery(a)), (NOW, (NOW, True)))
        b.refresh_from_db()
        self.assertEqual((b.status, b.scheduled_at), ("scheduled", None))
        self.assertEqual(delivery(b), (SLOT, False))
        self.assertEqual(delivery(b, SLOT), (SLOT, True))

    def test_publish_does_not_give_an_initially_undated_scheduled_sibling_a_delivery_time(self):
        a = self._pp("draft")
        b = self._pp("draft", post=a.post, account=self.other_account)
        # The transition service accepts a child with no explicit or parent time.
        a.post.proposed_publish_at = SLOT
        a.post.save(update_fields=["proposed_publish_at"])
        transition_platform_post(b, "scheduled")
        b.refresh_from_db()
        self.assertEqual((b.status, b.scheduled_at, b.post.scheduled_at), ("scheduled", None, None))
        self.assertEqual(delivery(b, SLOT), (None, False))

        self.assertEqual(self._confirm(self._review(a, tab="drafts")).json(), {"action": "publish", "count": 1})
        self.assertEqual(delivery(a), (NOW, True))
        self.assertEqual(delivery(b, SLOT), (None, False))
        a.post.refresh_from_db()
        self.assertIsNone(a.post.proposed_publish_at)  # A did commit a real time.

    def test_draft_does_not_postpone_an_inherited_sibling_to_an_explicit_siblings_later_slot(self):
        a, b, entry = self._queue_two_accounts()
        third = SocialAccount.objects.create(
            workspace=self.workspace, platform="bluesky", account_platform_id="third-desk", account_name="Third desk"
        )
        later = SLOT + timedelta(days=1)
        c = self._pp("scheduled", scheduled_at=later, post=a.post, account=third)
        mirror = QueueEntry.objects.create(
            queue=Queue.objects.create(workspace=self.workspace, social_account=third, name="Third"),
            post=a.post,
            assigned_slot_datetime=later,
        )
        self.assertEqual((delivery(b, SLOT), delivery(c, SLOT)), ((SLOT, True), (later, False)))

        self.assertEqual(self._confirm(self._review(a), "draft").json(), {"action": "draft", "count": 1})
        a.refresh_from_db()
        self.assertEqual((a.status, a.scheduled_at), ("draft", None))
        self.assertFalse(QueueEntry.objects.filter(pk=entry.pk).exists())
        mirror.refresh_from_db()
        self.assertEqual((mirror.assigned_slot_datetime, delivery(c, SLOT)), (later, (later, False)))
        self.assertEqual(delivery(b, SLOT), (SLOT, True))

    def test_delete_does_not_unschedule_the_last_inherited_sibling(self):
        a, b, entry = self._queue_two_accounts()
        self.assertEqual(delivery(b, SLOT), (SLOT, True))
        self.assertEqual(self._confirm(self._review(a), "delete").json(), {"action": "delete", "count": 1})
        self.assertFalse(PlatformPost.objects.filter(pk=a.pk).exists())
        self.assertFalse(QueueEntry.objects.filter(pk=entry.pk).exists())
        self.assertEqual(delivery(b, SLOT), (SLOT, True))

    def test_skipped_earlier_inheritor_is_not_delayed_when_another_selected_row_changes(self):
        a, b, entry = self._queue_two_accounts()
        earlier = NOW - timedelta(hours=1)
        Post.objects.filter(pk=a.post_id).update(scheduled_at=earlier)
        self.assertEqual(delivery(b, earlier), (earlier, True))
        self.assertEqual(self._confirm(self._review(a, b)).json(), {"action": "publish", "count": 1})
        entry.refresh_from_db()
        self.assertEqual((entry.assigned_slot_datetime, delivery(a)), (NOW, (NOW, True)))
        self.assertEqual(delivery(b, earlier), (earlier, True))

    def test_publish_at_or_after_the_existing_slot_is_a_noop(self):
        a, b, _ = self._queue_two_accounts()
        versions = self._review(a)
        before = stored_state(a.post)
        for when in (SLOT, SLOT + timedelta(minutes=1)):
            with self.subTest(when=when):
                self.clock.return_value = when
                self.assertEqual(self._confirm(versions).json(), {"action": "publish", "count": 0})
                self.assertEqual(stored_state(a.post), before)
                self.assertEqual(delivery(b, when), (SLOT, True))

    def test_stale_confirmation_after_a_shared_schedule_edit_cannot_write(self):
        a, b, _ = self._queue_two_accounts()
        versions = self._review(a)
        later = SLOT + timedelta(days=1)
        Post.objects.filter(pk=a.post_id).update(scheduled_at=later)
        before = stored_state(a.post)
        self.assertEqual(self._confirm(versions).status_code, 409)
        self.assertEqual(stored_state(a.post), before)
        self.assertEqual(delivery(b, SLOT), (later, False))

    def test_publishing_sibling_keeps_its_inherited_time(self):
        a, b, _ = self._queue_two_accounts()
        PlatformPost.objects.filter(pk=b.pk).update(status="publishing")
        self.assertEqual(self._confirm(self._review(a)).json(), {"action": "publish", "count": 1})
        b.refresh_from_db()
        self.assertEqual((b.status, b.scheduled_at, delivery(b)), ("publishing", None, (SLOT, False)))

    def test_reconciliation_resumes_when_the_last_inheriting_row_gets_its_own_time(self):
        a, b, entry = self._queue_two_accounts()
        self.assertEqual(self._confirm(self._review(b)).json(), {"action": "publish", "count": 1})
        a.post.refresh_from_db()
        entry.refresh_from_db()
        self.assertEqual((a.post.scheduled_at, delivery(b)), (NOW, (NOW, True)))
        self.assertEqual((entry.assigned_slot_datetime, delivery(a)), (SLOT, (SLOT, False)))
