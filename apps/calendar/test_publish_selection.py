"""The bulk publisher acts on reviewed, visible per-account rows, never the whole filter."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from html.parser import HTMLParser
from threading import Barrier, Event
from urllib.parse import parse_qs, urlsplit

import pytest
from django.db import connection, connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.calendar.test_bulk_actions import BulkActionBase
from apps.composer.models import PlatformPost, Post
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount


class Markup(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.elements = []
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def rows(self):
        return {attrs["data-bulk-row"]: attrs for _, attrs in self.elements if "data-bulk-row" in attrs}


class PublishSelectionTests(BulkActionBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.calendar = reverse("calendar:calendar", kwargs={"workspace_id": self.workspace.id})
        self.bulk = reverse("calendar:bulk_platform_action", kwargs={"workspace_id": self.workspace.id})

    def test_identical_publish_replay_does_not_retime_the_staggered_drafts(self):
        first, second = self._pp("draft"), self._pp("draft")
        self.assertEqual(self._bulk("publish", first, second).json()["count"], 2)
        first.refresh_from_db()
        second.refresh_from_db()
        times = [first.scheduled_at, second.scheduled_at]
        replay = self._bulk("publish", first, second)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual([first.scheduled_at, second.scheduled_at], times)
        self.assertEqual(replay.json()["count"], 0)

    def test_reviewed_drafts_are_claimed_once_or_not_at_all(self):
        a, b = self._pp("draft"), self._pp("draft", account=self.other_account)
        rows = Markup(self.client.get(self.calendar, {"mode": "list", "tab": "drafts"})).rows()
        self.assertEqual(set(rows), {str(a.id), str(b.id)})
        versions = {key: row["data-bulk-version"] for key, row in rows.items()}

        def confirm(ids):
            return self.client.post(
                self.bulk,
                {
                    "action": "publish",
                    "platform_post_ids": ids,
                    "expected_versions": json.dumps({i: versions[i] for i in ids}),
                },
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )

        self.assertEqual(confirm([str(a.id)]).json()["count"], 1)
        a.refresh_from_db()
        self.assertEqual(a.status, "scheduled")
        # A separate editor subsequently moved it well into the future. The
        # old confirmation must not treat that draft as a fresh Queue action.
        future = timezone.now() + timedelta(days=3)
        a.scheduled_at = future
        a.save(update_fields=["scheduled_at"])
        self.assertEqual(confirm(list(rows)).status_code, 409)
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual(a.scheduled_at, future)
        self.assertEqual(b.status, "draft")

    def test_listing_and_calendar_controls_expose_only_the_editable_visible_targets(self):
        when = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
        self.account.account_handle = "@same-desk"
        self.account.save(update_fields=["account_handle"])
        mine = self._pp("draft", author=self.contributor, scheduled_at=when)
        self._pp("draft", author=self.owner, scheduled_at=when + timedelta(minutes=1))
        self._pp("draft", author=self.contributor, account=self.other_account, scheduled_at=when)
        self._pp("published", author=self.contributor, scheduled_at=when + timedelta(minutes=2))
        future = self._pp("scheduled", author=self.contributor, scheduled_at=when + timedelta(days=65))
        failed = self._pp("failed", author=self.contributor)
        self.client.force_login(self.contributor)
        for config, ids in [
            ({"mode": "list", "tab": "drafts"}, [mine]),
            ({"mode": "list", "tab": "queue"}, [future]),
            ({"mode": "list", "tab": "sent"}, [failed]),
            *(({"mode": "calendar", "view": view, "date": when.date()}, [mine]) for view in ("month", "week", "day")),
        ]:
            with self.subTest(config=config):
                resp = self.client.get(self.calendar, {**config, "channel": str(self.account.id), "tz": "UTC"})
                rows = Markup(resp).rows()
                self.assertEqual(set(rows), {str(pp.pk) for pp in ids})
                self.assertContains(resp, "Select all visible posts")
                self.assertContains(resp, ">Clear selection<")
                for row in rows.values():
                    self.assertEqual(row["role"], "checkbox")
                    self.assertIn("@same-desk", row["data-bulk-label"])
                    self.assertIn("Bluesky", row["data-bulk-label"])
                # Contributors may still draft/delete their own rows, not publish.
                self.assertNotContains(resp, 'data-bulk-action="publish"')

    def test_draft_entrypoint_includes_only_draft_children_with_confirmation(self):
        dr = self._pp("draft")
        self._pp("published", post=dr.post, account=self.other_account)
        resp = self.client.get(reverse("composer:drafts_list", kwargs={"workspace_id": self.workspace.id}))
        self.assertEqual(set(Markup(resp).rows()), {str(dr.id)})
        self.assertContains(resp, "Select all visible posts")
        self.assertContains(resp, 'data-bulk-action="publish"')
        self.assertContains(resp, 'id="bulk-confirmation"')
        self.assertContains(resp, "Target accounts")

    def test_channel_controls_and_initial_filters_travel_with_each_shell(self):
        self._pp("draft")
        self._pp("draft", account=self.other_account)
        for mode in ("list", "calendar"):
            params = {
                "mode": mode,
                "tab": "drafts",
                "view": "week",
                "date": "2027-01-11",
                "channel": [str(self.other_account.id)],
                "tag": "Tag & more",
                "author": str(self.owner.pk),
            }
            response = self.client.get(self.calendar, {**params, "_switch_mode": "1"}, HTTP_HX_REQUEST="true")
            markup = Markup(response)
            self.assertContains(response, 'data-picker="filter-options"', count=1)
            self.assertContains(response, "Select all shown")
            self.assertContains(response, "Clear shown")
            shell = next(a for _, a in markup.elements if "data-publish-query" in a)
            initial = parse_qs(shell["data-publish-query"])
            self.assertEqual(initial["channel"], params["channel"])
            self.assertEqual(initial["date"], [params["date"]])
            self.assertEqual(initial["tag"], [params["tag"]])
            self.assertEqual(initial["author"], [params["author"]])
            self.assertNotIn("_switch_mode", initial)

    def test_approval_selection_cannot_act_on_pending_children_outside_the_filter(self):
        visible = self._pp("pending_review")
        mixed = self._pp("pending_review")
        self._pp("pending_client", post=mixed.post, account=self.other_account)
        url = reverse("calendar:publish_tab_approvals", kwargs={"workspace_id": self.workspace.id})
        response = self.client.get(url, {"channel": str(self.account.id), "approval_status": "pending_review"})
        self.assertContains(response, 'data-picker="approval-posts"', count=1)
        self.assertContains(response, "Clear shown")
        inputs = [a["value"] for _, a in Markup(response).elements if a.get("x-model") == "selectedPosts"]
        self.assertEqual(inputs, [str(visible.post_id)])
        self.assertNotContains(response, "data-bulk-row=")
        # The filtered pill must not count the other channel's pending client.
        self.assertEqual(response.context["pending_client_count"], 0)

    def test_obsolete_browser_publish_without_review_preconditions_is_refused(self):
        pp = self._pp("draft")
        response = self.client.post(
            self.bulk, {"action": "publish", "platform_post_ids": [str(pp.id)]}, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(response.status_code, 409)
        pp.refresh_from_db()
        self.assertEqual(pp.status, "draft")

    def test_review_cannot_schedule_a_disconnected_destination(self):
        self.account.connection_status = "disconnected"
        self.account.save(update_fields=["connection_status"])
        a = self._pp("draft")
        b = self._pp("draft", account=self.other_account)
        rows = Markup(self.client.get(self.calendar, {"mode": "list", "tab": "drafts"})).rows()
        self.assertEqual(rows[str(a.id)]["data-bulk-publishable"], "no")
        response = self.client.post(
            self.bulk,
            {
                "action": "publish",
                "platform_post_ids": list(rows),
                "expected_versions": json.dumps({key: row["data-bulk-version"] for key, row in rows.items()}),
            },
        )
        self.assertEqual(response.status_code, 409)
        for item in (a, b):
            item.refresh_from_db()
            self.assertEqual(item.status, "draft")

    def test_only_the_current_draft_page_can_be_selected(self):
        posts = Post.objects.bulk_create([Post(workspace=self.workspace, author=self.owner) for _ in range(201)])
        items = PlatformPost.objects.bulk_create(
            [PlatformPost(post=p, social_account=self.account, status="draft") for p in posts]
        )
        params = {"mode": "list", "tab": "drafts", "channel": str(self.account.id)}
        first = self.client.get(self.calendar, params)
        second = self.client.get(self.calendar, {**params, "page": 2})
        a, b = set(Markup(first).rows()), set(Markup(second).rows())
        self.assertEqual(len(a), 200)
        self.assertEqual(len(b), 1)
        self.assertFalse(a & b)
        self.assertEqual(a | b, {str(item.id) for item in items})
        next_url = next(v["href"] for tag, v in Markup(first).elements if tag == "a" and v.get("rel") == "next")
        self.assertEqual(set(Markup(self.client.get(next_url)).rows()), b)

    def test_deep_linked_platform_and_author_filters_do_not_add_hidden_targets(self):
        mine = self._pp("draft", author=self.owner)
        self._pp("draft", author=self.contributor)
        self._pp("draft", author=self.owner, account=self.other_account)
        response = self.client.get(
            self.calendar,
            {"mode": "list", "tab": "drafts", "platform": self.account.platform, "author": str(self.owner.pk)},
        )
        self.assertEqual(set(Markup(response).rows()), {str(mine.pk)})

    def test_required_review_drafts_remain_editable_but_not_direct_publish_choices(self):
        self.workspace.approval_workflow_mode = "required_internal"
        self.workspace.save(update_fields=["approval_workflow_mode"])
        draft = self._pp("draft")
        rows = Markup(self.client.get(self.calendar, {"mode": "list", "tab": "drafts"})).rows()
        self.assertEqual(rows[str(draft.id)]["data-bulk-publishable"], "no")

    def test_missing_required_media_is_not_offered_as_publishable(self):
        tiktok = SocialAccount.objects.create(
            workspace=self.workspace, platform="tiktok", account_name="Video desk", account_platform_id="video-qa"
        )
        blocked = self._pp("draft", account=tiktok)
        text = self._pp("draft")
        for lang, reason in (("en", "Not eligible for bulk publishing"), ("zh", "此帖不能批量发布")):
            with self.subTest(lang=lang):
                self.client.cookies["ui_lang"] = lang
                rows = Markup(self.client.get(self.calendar, {"mode": "list", "tab": "drafts"})).rows()
                self.assertEqual(rows[str(blocked.pk)]["data-bulk-publishable"], "no")
                self.assertEqual(rows[str(blocked.pk)]["title"], reason)
                self.assertIn(reason, rows[str(blocked.pk)]["aria-label"])
                self.assertEqual(rows[str(text.pk)]["data-bulk-publishable"], "yes")

    def test_failed_read_copy_uses_the_visitors_language(self):
        messages = {
            "en": "Could not load these posts. Refresh to try again.",
            "zh": "无法加载这些帖子，请刷新后重试。",
        }
        for lang, expected in messages.items():
            with self.subTest(lang=lang):
                self.client.cookies["ui_lang"] = lang
                response = self.client.get(self.calendar, {"mode": "list"}, HTTP_ACCEPT_LANGUAGE="en")
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertEqual({message for message in messages.values() if message in html}, {expected})

    def test_stale_selection_message_uses_the_visitors_language(self):
        pp = self._pp("draft")
        for lang, message in (
            ("en", "The selected posts changed. Refresh and review them again."),
            ("zh", "所选帖子已发生变化，请刷新并重新核对。"),
        ):
            with self.subTest(lang=lang):
                self.client.cookies["ui_lang"] = lang
                res = self.client.post(
                    self.bulk, {"action": "publish", "platform_post_ids": [str(pp.id)], "expected_versions": "{}"}
                )
                self.assertEqual(res.status_code, 409)
                self.assertEqual(res.json()["error"], message)
                pp.refresh_from_db()
                self.assertEqual(pp.status, "draft")
                self.assertIsNone(pp.scheduled_at)

    def test_malformed_id_in_confirmed_batch_returns_400_without_claiming_anything(self):
        pp = self._pp("draft")
        for lang, message in (("en", "Invalid post selection."), ("zh", "所选帖子无效。")):
            with self.subTest(lang=lang):
                self.client.cookies["ui_lang"] = lang
                res = self.client.post(
                    self.bulk,
                    {"action": "publish", "platform_post_ids": [str(pp.pk), "not-a-row"], "expected_versions": "{}"},
                )
                self.assertEqual(res.status_code, 400)
                self.assertEqual(res.json()["error"], message)
                pp.refresh_from_db()
                self.assertEqual(pp.status, "draft")
                self.assertIsNone(pp.scheduled_at)

    def test_calendar_date_and_view_navigation_preserve_the_explicit_channel_filter(self):
        params = {
            "mode": "calendar",
            "view": "week",
            "date": "2027-04-05",
            "channel": [str(self.account.id)],
            "tz": "UTC",
        }
        response = self.client.get(self.calendar, params)
        links = [urlsplit(a["href"]) for tag, a in Markup(response).elements if tag == "a" and "data-publish-nav" in a]
        self.assertGreaterEqual(len(links), 5)
        self.assertTrue(all(parse_qs(url.query).get("channel") == params["channel"] for url in links))

    def test_explicit_date_range_uses_the_account_schedule_in_the_display_timezone(self):
        when = timezone.now().replace(hour=22, minute=0, second=0, microsecond=0)
        local_day = (when + timedelta(days=1)).date().isoformat()  # 07:00 in Tokyo
        inside = self._pp("scheduled", scheduled_at=when)
        outside = self._pp("scheduled", scheduled_at=when)
        outside.scheduled_at = when - timedelta(days=1)  # overrides its parent's time
        outside.save(update_fields=["scheduled_at"])
        params = {"mode": "list", "tab": "queue", "start_date": local_day, "end_date": local_day, "tz": "Asia/Tokyo"}
        result = self.client.get(self.calendar, params)
        self.assertEqual(set(Markup(result).rows()), {str(inside.pk)})
        self.assertEqual(result.context["queue_count"], 1)

    def test_bundled_approval_is_not_pickable_if_another_pending_account_falls_outside_the_date_range(self):
        day = timezone.now().replace(hour=12)
        only = self._pp("pending_review", scheduled_at=day)
        mixed = self._pp("pending_review", scheduled_at=day)
        self._pp("pending_review", account=self.other_account, post=mixed.post, scheduled_at=day + timedelta(days=2))
        response = self.client.get(
            self.calendar,
            {"mode": "list", "tab": "approvals", "start_date": day.date(), "end_date": day.date(), "tz": "UTC"},
        )
        picked = [a["value"] for _, a in Markup(response).elements if a.get("x-model") == "selectedPosts"]
        self.assertEqual(picked, [str(only.post_id)])

    def test_review_cannot_queue_a_destination_whose_displayed_handle_changed(self):
        pp = self._pp("draft")
        rows = Markup(self.client.get(self.calendar, {"mode": "list", "tab": "drafts"})).rows()
        self.account.account_handle = "@renamed"
        self.account.save(update_fields=["account_handle"])
        result = self.client.post(
            self.bulk,
            {
                "action": "publish",
                "platform_post_ids": [str(pp.pk)],
                "expected_versions": json.dumps({i: r["data-bulk-version"] for i, r in rows.items()}),
            },
        )
        self.assertEqual(result.status_code, 409)
        pp.refresh_from_db()
        self.assertEqual(pp.status, "draft")


@pytest.mark.django_db(transaction=True)
def test_simultaneous_confirmations_claim_once(user):
    if connection.vendor != "postgresql":
        pytest.skip("Requires independent PostgreSQL row locks")
    ws = WorkspaceMembership.objects.get(user=user).workspace
    account = SocialAccount.objects.create(
        workspace=ws, platform="bluesky", account_name="Desk", account_platform_id="qa-desk"
    )
    post = Post.objects.create(workspace=ws, author=user, caption="Test fixture")
    row = PlatformPost.objects.create(post=post, social_account=account, status="draft")
    clients = [Client(), Client()]
    for client in clients:
        client.force_login(user)
    url = reverse("calendar:calendar", args=[ws.pk])
    rows = Markup(clients[0].get(url, {"mode": "list", "tab": "drafts"})).rows()
    payload = {
        "action": "publish",
        "platform_post_ids": list(rows),
        "expected_versions": json.dumps({i: r["data-bulk-version"] for i, r in rows.items()}),
    }
    simultaneous = Event()
    race = Barrier(2, action=simultaneous.set, timeout=10)

    def confirm(client):
        # Synchronize the real claim reads on two independent connections. The view
        # now takes the parent rows first (pk order) so a concurrent media edit can't
        # deadlock against it, so that is where the two requests must meet.
        def start_together(execute, sql, params, many, context):
            if 'FROM "composer_post"' in sql and "FOR UPDATE" in sql:
                race.wait()
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(start_together):
                response = client.post(
                    reverse("calendar:bulk_platform_action", args=[ws.pk]),
                    payload,
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                return response.status_code, response.json().get("count", 0)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(confirm, clients)) == [(200, 1), (409, 0)]
    assert simultaneous.is_set(), "Both sessions must have reached the claim query together"
    row.refresh_from_db()
    assert row.status == "scheduled"
