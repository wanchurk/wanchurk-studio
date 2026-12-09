"""The visible split button and the submitted action must tell the same story."""

import json
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path
from subprocess import run

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.composer.services import create_post
from apps.members.models import CustomRole, OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class SplitButton(HTMLParser):
    """Read first-paint state, before JavaScript can mask a wrong HTML submit value."""

    def __init__(self, html):
        super().__init__()
        self.action = {}
        self.labels = {}
        self.options = {}
        self.choice_bindings = {}
        self.proposal = None
        self.anchor = {}
        self.draft = {}
        self._label = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "button" and attrs.get("id") == "publish-action-btn":
            self.action = attrs
        if tag == "span" and attrs.get("id") in ("publish-action-label", "publish-mode-label"):
            self._label = attrs["id"]
            self.labels[self._label] = ""
        if attrs.get("id") == "composer-draft-mode":
            self.draft = {
                "mode": attrs["data-mode"],
                "label": attrs["data-label"],
                "actionLabel": attrs["data-action-label"],
            }
        if attrs.get("id") == "publish-anchor":
            self.anchor = attrs
        if tag == "button" and attrs.get("id") == "publish-propose-time":
            self.proposal = attrs
        if tag == "button" and "data-mode" in attrs:
            self.options[attrs["data-mode"]] = attrs
        if tag == "button" and "data-publish-choice" in attrs:
            self.choice_bindings[attrs["data-publish-choice"]] = attrs

    def handle_data(self, data):
        if self._label:
            self.labels[self._label] += data.strip()

    def handle_endtag(self, tag):
        if tag == "span":
            self._label = None


class PublishModeDefaults(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(email="composer-owner@example.com", tos_accepted_at=timezone.now())
        org = Organization.objects.create(name="Composer review")
        cls.ws = Workspace.objects.create(organization=org, name="Synthetic workspace")
        OrgMembership.objects.create(user=cls.owner, organization=org, org_role="owner")
        cls.membership = WorkspaceMembership.objects.create(user=cls.owner, workspace=cls.ws, workspace_role="owner")
        cls.account = SocialAccount.objects.create(
            workspace=cls.ws, platform="facebook", account_name="Example studio", account_platform_id="local-only"
        )

    def setUp(self):
        self.client.force_login(self.owner)
        self.kwargs = {"workspace_id": self.ws.pk}
        self.compose = reverse("composer:compose", kwargs=self.kwargs)

    def rendered(self, path=None, **query):
        response = self.client.get(path or self.compose, query)
        self.assertEqual(response.status_code, 200)
        return SplitButton(response.content.decode())

    def test_new_post_defaults_to_now_but_opening_creates_nothing(self):
        self.client.cookies["ui_lang"] = "zh"
        button = self.rendered()
        self.assertEqual(button.action["value"], "publish_now")
        self.assertEqual(button.labels["publish-action-label"], "立即发布")
        self.assertEqual(button.labels["publish-mode-label"], "立即")
        self.assertIn("disabled", button.action)
        self.assertEqual(button.options["publish_now"]["data-action-label"], "立即发布")
        self.assertEqual(button.options["add_to_queue"]["data-action-label"], "加入队列")
        self.assertFalse(Post.objects.filter(workspace=self.ws).exists())

    def test_english_new_post_and_available_modes(self):
        button = self.rendered(account=str(self.account.pk))
        self.assertEqual(button.action["value"], "publish_now")
        self.assertNotIn("disabled", button.action)
        self.assertEqual(button.labels["publish-action-label"], "Publish Now")
        self.assertEqual(set(button.options), {"publish_now", "add_to_queue", "add_to_queue_priority", "schedule"})

    def test_calendar_entry_does_not_arm_now_even_when_only_a_date_was_chosen(self):
        date = (timezone.now() + timedelta(days=3)).date().isoformat()
        for query in ({"scheduled_date": date}, {"scheduled_date": date, "scheduled_time": "14:20"}):
            with self.subTest(query=query):
                self.assertEqual(self.rendered(**query).action["value"], "schedule")
        self.assertFalse(Post.objects.exists())

    def test_editing_drafts_and_scheduled_posts_preserves_their_intent(self):
        when = timezone.now() + timedelta(days=4)
        for status, opts, expected in (
            ("draft", {}, "save_draft"),
            ("draft", {"proposed_publish_at": when}, "save_draft"),
            ("scheduled", {"scheduled_at": when}, "schedule"),
        ):
            with self.subTest(expected=expected, opts=opts):
                post = create_post(
                    workspace=self.ws,
                    social_account=self.account,
                    caption="Body",
                    status=status,
                    author=self.owner,
                    **opts,
                )
                url = reverse("composer:compose_edit", kwargs={**self.kwargs, "post_id": post.pk})
                self.assertEqual(self.rendered(url).action["value"], expected)
                self.assertEqual(post.platform_posts.get().status, status)

    def test_no_direct_permission_is_never_offered_publish_now(self):
        self.membership.workspace_role = "contributor"
        self.membership.save(update_fields=["workspace_role"])
        button = self.rendered()
        self.assertEqual(button.action["value"], "save_draft")
        self.assertNotIn("publish_now", button.options)

    def test_required_review_does_not_start_new_post_in_publish_now(self):
        self.ws.approval_workflow_mode = "required_internal"
        self.ws.save(update_fields=["approval_workflow_mode"])
        button = self.rendered()
        self.assertEqual(button.action["value"], "save_draft")
        self.assertNotIn("publish_now", button.options)

    def test_missing_action_or_explicit_save_is_always_draft(self):
        for extra in ({}, {"action": "save_draft"}):
            with self.subTest(extra=extra):
                response = self.client.post(
                    reverse("composer:save_post", kwargs=self.kwargs),
                    {"caption": "Not a send", "selected_accounts": str(self.account.pk), **extra},
                    HTTP_HX_REQUEST="true",
                )
                self.assertEqual(response.status_code, 204)
        children = PlatformPost.objects.filter(social_account=self.account)
        self.assertEqual(children.count(), 2)
        self.assertFalse(children.exclude(status="draft").exists())
        self.assertFalse(children.exclude(scheduled_at=None).exists())

    def test_template_or_unparseable_calendar_intent_does_not_arm_now(self):
        for query in ({"template": "1"}, {"scheduled_date": "not-a-date"}):
            with self.subTest(query=query):
                self.assertEqual(self.rendered(**query).action["value"], "save_draft")

    def test_optional_review_uses_the_displayed_account_stage_and_schedule(self):
        self.ws.approval_workflow_mode = "optional"
        self.ws.save(update_fields=["approval_workflow_mode"])
        when = timezone.now() + timedelta(days=2)
        post = create_post(
            workspace=self.ws,
            social_account=self.account,
            caption="Body",
            status="scheduled",
            scheduled_at=when,
            author=self.owner,
        )
        other = SocialAccount.objects.create(workspace=self.ws, platform="facebook", account_platform_id="other")
        row = PlatformPost.objects.create(post=post, social_account=other, status="draft")
        url = reverse("composer:compose_edit", kwargs={**self.kwargs, "post_id": post.pk})
        self.assertEqual(self.rendered(url, account=other.pk).action["value"], "save_draft")
        for stage in ("pending_review", "pending_client", "on_hold"):
            PlatformPost.objects.filter(pk=row.pk).update(status=stage)
            with self.subTest(stage=stage):
                button = self.rendered(url, account=other.pk)
                self.assertEqual(button.action["value"], "save_draft")
                self.assertNotIn("publish_now", button.options)
        self.assertEqual(self.rendered(url, account=self.account.pk).action["value"], "schedule")

    def test_first_explicit_save_needs_its_own_request_action_and_matching_success(self):
        response = self.client.get(self.compose, {"account": self.account.pk})
        self.assertEqual(response.status_code, 200)
        test = Path(__file__).with_name("publish_mode_interactions.cjs")
        result = run(["node", str(test)], input=response.content, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode())


class AuthorPublishModes(TestCase):
    contributor: User
    direct_author: User

    @classmethod
    def setUpTestData(cls):
        org = Organization.objects.create(name="Author controls")
        cls.ws = Workspace.objects.create(organization=org, name="Composer", approval_workflow_mode="optional")
        cls.account = SocialAccount.objects.create(
            workspace=cls.ws, platform="linkedin_personal", account_platform_id="a"
        )
        cls.other = SocialAccount.objects.create(
            workspace=cls.ws, platform="linkedin_personal", account_platform_id="b"
        )
        direct_author = CustomRole.objects.create(
            organization=org, name="Direct author", permissions={"create_posts": True, "publish_directly": True}
        )
        for name, custom_role in (("contributor", None), ("direct_author", direct_author)):
            user = User.objects.create_user(email=f"{name}@example.com", tos_accepted_at=timezone.now())
            OrgMembership.objects.create(user=user, organization=org, org_role="member")
            membership = WorkspaceMembership.objects.create(
                user=user, workspace=cls.ws, workspace_role="contributor", custom_role=custom_role
            )
            perms = membership.effective_permissions
            assert perms["create_posts"] and not (user.is_staff or user.is_superuser or perms.get("approve_posts"))
            assert bool(perms.get("publish_directly")) == (custom_role is not None)
            setattr(cls, name, user)

    def test_own_approved_and_optional_drafts_offer_scheduling_not_immediate_publish(self):
        self.client.force_login(self.contributor)
        scheduling = {"schedule", "add_to_queue", "add_to_queue_priority"}
        for workflow, stage in (("required_internal", "approved"), ("optional", "draft"), ("optional", None)):
            self.ws.approval_workflow_mode = workflow
            self.ws.save(update_fields=["approval_workflow_mode"])
            kwargs = {"workspace_id": self.ws.pk}
            if stage:
                post = Post.objects.create(workspace=self.ws, author=self.contributor, caption="hi")
                PlatformPost.objects.create(post=post, social_account=self.account, status=stage)
                kwargs["post_id"] = post.pk
            path = reverse("composer:compose_edit" if stage else "composer:compose", kwargs=kwargs)
            for lang in ("en", "zh"):
                with self.subTest(workflow=workflow, stage=stage, lang=lang):
                    self.client.cookies["ui_lang"] = lang
                    response = self.client.get(path, {} if stage else {"account": self.account.pk})
                    self.assertEqual(response.status_code, 200)
                    button = SplitButton(response.content.decode())
                    self.assertNotIn("disabled", button.action)
                    self.assertEqual(button.action["value"], "save_draft")
                    self.assertEqual(set(button.options), scheduling)
                    self.assertIsNotNone(button.proposal)
                    self.assertNotIn("hidden", button.proposal)
                    self.assertEqual(
                        button.options["schedule"]["data-action-label"], "Schedule Post" if lang == "en" else "排期发布"
                    )

    def test_whole_post_can_submit_its_draft_without_reopening_an_approved_account(self):
        self.ws.approval_workflow_mode = "required_internal"
        self.ws.save(update_fields=["approval_workflow_mode"])
        self.client.force_login(self.contributor)
        post = Post.objects.create(workspace=self.ws, author=self.contributor, caption="Approved and new draft")
        approved = PlatformPost.objects.create(post=post, social_account=self.account, status="approved")
        draft = PlatformPost.objects.create(post=post, social_account=self.other, status="draft")
        edit = reverse("composer:compose_edit", args=[self.ws.pk, post.pk])

        class ReviewButtons(HTMLParser):
            def __init__(self):
                super().__init__()
                self.actions = set()

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if (
                    tag == "button"
                    and attrs.get("type") == "submit"
                    and attrs.get("name") == "action"
                    and (action := attrs.get("value")) in {"submit_for_approval", "resubmit_for_approval"}
                ):
                    self.actions.add(action)

        def actions(account=None):
            page = self.client.get(edit, {"account": account.pk} if account else {})
            self.assertEqual(page.status_code, 200)
            buttons = ReviewButtons()
            buttons.feed(page.content.decode())
            return buttons.actions

        for lang in ("en", "zh"):
            self.client.cookies["ui_lang"] = lang
            self.assertEqual(actions(self.account), {"resubmit_for_approval"})
            self.assertEqual(actions(self.other), {"submit_for_approval"})
            self.assertEqual(actions(), {"submit_for_approval", "resubmit_for_approval"})

        response = self.client.post(
            reverse("composer:save_post_edit", args=[self.ws.pk, post.pk]),
            {
                "caption": post.caption,
                "selected_accounts": f"{self.account.pk},{self.other.pk}",
                "action": "submit_for_approval",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            dict(post.platform_posts.values_list("pk", "status")), {approved.pk: "approved", draft.pk: "pending_review"}
        )
        self.assertEqual(response.headers.get("HX-Redirect"), edit)
        self.assertEqual(list(post.approval_actions.values_list("action", flat=True)), ["submitted"])
        self.assertEqual(actions(), {"resubmit_for_approval"})
        self.assertFalse(post.platform_posts.exclude(scheduled_at=None).exists())

    def test_first_ordinary_autosave_has_no_review_change(self):
        self.client.force_login(self.direct_author)
        kwargs = {"workspace_id": self.ws.pk}
        page = self.client.get(reverse("composer:compose", kwargs=kwargs), {"account": self.account.pk})
        response = self.client.post(
            reverse("composer:autosave", kwargs=kwargs), {"caption": "new", "selected_accounts": str(self.account.pk)}
        )
        self.assertEqual(response.status_code, 200)
        receipt = json.loads(response.headers["HX-Trigger"])["autosaved"]
        post = Post.objects.get(pk=receipt["postId"], author=self.direct_author)
        self.assertTrue(receipt["isNew"])
        self.assertEqual(receipt.get("reviewRequiredFor", []), [])
        self.assertFalse(post.platform_posts.exists())
        self.component("receipt", page, id=str(post.pk), receipt=receipt)

    def component(self, mode, page, **data):
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        button = SplitButton(html)
        fixture = {
            "html": html,
            "choices": button.choice_bindings if mode == "selection" else button.options,
            "initial": button.action["value"],
            "effect": button.anchor["x-effect"],
            "draft": button.draft,
            "proposeHidden": button.proposal[":hidden"],
            **data,
        }
        result = run(
            ["node", str(Path(__file__).with_name("publish_mode_interactions.cjs")), mode],
            input=json.dumps(fixture),
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_proposal_and_schedule_are_different_choices(self):
        self.client.force_login(self.contributor)
        url = reverse("composer:compose", kwargs={"workspace_id": self.ws.pk})
        for lang in ("en", "zh"):
            with self.subTest(lang=lang):
                self.client.cookies["ui_lang"] = lang
                self.component("proposal", self.client.get(url, {"account": self.account.pk}))

    def check_saved_reselection(self, workflow, first_stage, kept_stage):
        self.ws.approval_workflow_mode = workflow
        self.ws.save(update_fields=["approval_workflow_mode"])
        self.client.force_login(self.contributor)
        first, kept = str(self.account.pk), str(self.other.pk)
        for lang in ("en", "zh"):
            self.client.cookies["ui_lang"] = lang
            post = Post.objects.create(workspace=self.ws, author=self.contributor, caption="unchanged")
            PlatformPost.objects.create(post=post, social_account=self.account, status=first_stage)
            PlatformPost.objects.create(post=post, social_account=self.other, status=kept_stage)
            kwargs = {"workspace_id": self.ws.pk, "post_id": post.pk}
            page = self.client.get(reverse("composer:compose_edit", kwargs=kwargs))
            fields = {"caption": "unchanged", "selected_accounts": kept}
            tick = self.client.post(reverse("composer:autosave_edit", kwargs=kwargs), fields)
            self.assertEqual(tick.status_code, 200)
            self.assertEqual(post.platform_posts.get(social_account=self.account).status, first_stage)
            saved = self.client.post(
                reverse("composer:save_post_edit", kwargs=kwargs),
                {**fields, "action": "save_draft"},
                HTTP_HX_REQUEST="true",
            )
            self.assertEqual(saved.status_code, 204)
            self.assertEqual(
                list(post.platform_posts.values_list("social_account_id", "status")), [(self.other.pk, kept_stage)]
            )
            self.component(
                "selection",
                page,
                first=first,
                kept=kept,
                tick=json.loads(tick.headers["HX-Trigger"]),
                saved=json.loads(saved.headers["HX-Trigger"]),
                firstAllowed=first_stage == "approved",
                keptAllowed=kept_stage != "pending_review",
                newAllowed=workflow == "optional",
            )

    def test_optional_pending_destination_readded_after_save_is_a_new_draft(self):
        self.check_saved_reselection("optional", "pending_review", "draft")

    def test_required_approved_destination_readded_after_save_needs_approval(self):
        self.check_saved_reselection("required_internal", "approved", "approved")

    def test_optional_new_draft_has_choices_even_when_every_initial_destination_is_pending(self):
        self.check_saved_reselection("optional", "pending_review", "pending_review")

    def test_committed_time_cannot_be_confirmed_as_a_proposal(self):
        self.client.force_login(self.contributor)
        when = (timezone.now() + timedelta(days=5)).replace(second=0, microsecond=0)
        for parent_time, stage in ((when, "draft"), (None, "scheduled"), (when, "scheduled")):
            post = Post.objects.create(
                workspace=self.ws, author=self.contributor, caption="unchanged", scheduled_at=parent_time
            )
            PlatformPost.objects.create(
                post=post,
                social_account=self.account,
                status=stage,
                scheduled_at=when if stage == "scheduled" else None,
            )
            url = reverse("composer:compose_edit", args=[self.ws.pk, post.pk])
            for lang in ("en", "zh"):
                self.client.cookies["ui_lang"] = lang
                for query in ({}, {"account": str(self.account.pk)}):
                    page = self.client.get(url, query)
                    self.assertEqual(page.status_code, 200)
                    button = SplitButton(page.content.decode())
                    self.assertIsNone(button.proposal, "a confirmed time would be silently ignored")
                    self.assertIn("schedule", button.options, "changing a real schedule is still a separate choice")
                    self.assertNotIn("publish_now", button.options)

    def test_scoped_scheduling_explains_its_effect_on_the_shared_proposal(self):
        self.client.force_login(self.contributor)
        post = Post.objects.create(workspace=self.ws, author=self.contributor, caption="original")
        PlatformPost.objects.create(post=post, social_account=self.account, status="draft")
        PlatformPost.objects.create(post=post, social_account=self.other, status="scheduled")
        url = reverse("composer:compose_edit", args=[self.ws.pk, post.pk])
        for lang, warning, false_promise in (
            ("en", "can clear the shared proposed time", "They do not change the shared proposed time"),
            ("zh", "可能清除整稿的建议时间", "不能修改整稿的建议时间"),
        ):
            self.client.cookies["ui_lang"] = lang
            page = self.client.get(url, {"account": self.account.pk})
            text = page.content.decode()
            self.assertTrue(warning in text, "missing warning about the shared proposed time")
            self.assertFalse(false_promise in text)
            self.assertFalse(("Edit it in the full composer." if lang == "en" else "请在整稿中修改。") in text)
            self.assertIsNone(SplitButton(page.content.decode()).proposal)
            self.assertIsNone(SplitButton(self.client.get(url).content.decode()).proposal)

    def test_confirmed_proposal_from_an_open_draft_gets_an_explanation_if_it_is_now_scheduled(self):
        self.client.force_login(self.contributor)
        when = (timezone.now() + timedelta(days=4)).replace(second=0, microsecond=0)
        for lang in ("en", "zh"):
            self.client.cookies["ui_lang"] = lang
            post = Post.objects.create(workspace=self.ws, author=self.contributor, caption="original")
            child = PlatformPost.objects.create(post=post, social_account=self.account, status="draft")
            url = reverse("composer:compose_edit", args=[self.ws.pk, post.pk])
            self.assertIsNotNone(SplitButton(self.client.get(url).content.decode()).proposal)
            # An already committed fixture, not a scheduling request. Submit the original draft normally.
            PlatformPost.objects.filter(pk=child.pk).update(status="scheduled", scheduled_at=when)
            response = self.client.post(
                reverse("composer:save_post_edit", args=[self.ws.pk, post.pk]),
                {
                    "action": "save_draft",
                    "time_intent": "proposal",
                    "selected_accounts": str(self.account.pk),
                    "caption": "unsaved change",
                    "scheduled_date": "2099-10-05",
                    "scheduled_time": "10:45",
                },
                HTTP_HX_REQUEST="true",
            )
            self.assertEqual(response.status_code, 409, "do not acknowledge a proposal that cannot be saved")
            self.assertNotIn("HX-Trigger", response.headers)
            self.assertIn("建议时间" if lang == "zh" else "proposed time", response.json()["errors"]["schedule"])
            post.refresh_from_db()
            child.refresh_from_db()
            self.assertEqual(
                (post.caption, post.proposed_publish_at, child.status, child.scheduled_at),
                ("original", None, "scheduled", when),
            )

    def test_time_intent_tracks_the_confirmed_choice_not_an_open_panel(self):
        self.client.force_login(self.contributor)
        page = self.client.get(reverse("composer:compose", args=[self.ws.pk]), {"account": self.account.pk})
        self.assertTrue('name="time_intent"' in page.content.decode(), "the form must carry the explicit time choice")
        self.component("proposal-intent", page)

    def test_only_confirmed_panel_values_travel_with_the_form(self):
        self.client.force_login(self.contributor)
        url = reverse("composer:compose", args=[self.ws.pk])
        for prefill in ({}, {"scheduled_date": "2099-11-01", "scheduled_time": "10:00"}):
            with self.subTest(prefill=prefill):
                self.component("cancel-time", self.client.get(url, {"account": self.account.pk, **prefill}))

    def test_time_panel_labels_the_workspace_timezone_in_the_page_language(self):
        self.client.force_login(self.contributor)
        url = reverse("composer:compose", args=[self.ws.pk])
        for lang, prefix in (("en", "Timezone"), ("zh", "时区")):
            with self.subTest(lang=lang):
                self.client.cookies["ui_lang"] = lang
                response = self.client.get(url, {"account": self.account.pk})
                panel = (
                    response.content.decode()
                    .split('id="publish-schedule-view"', 1)[1]
                    .split('id="schedule-error"', 1)[0]
                )
                self.assertRegex(panel, rf"<span>{prefix}[:：]</span>\s*<span>{self.ws.effective_timezone}</span>")

    def test_confirmed_proposal_is_saved_on_an_uncommitted_draft_in_both_editors(self):
        self.client.force_login(self.contributor)
        when = (timezone.now() + timedelta(days=6)).replace(second=0, microsecond=0)
        for lang in ("en", "zh"):
            self.client.cookies["ui_lang"] = lang
            for scoped in (False, True):
                with self.subTest(lang=lang, scoped=scoped):
                    post = Post.objects.create(workspace=self.ws, author=self.contributor, caption="original")
                    child = PlatformPost.objects.create(post=post, social_account=self.account, status="draft")
                    aid = str(self.account.pk)
                    url = reverse("composer:compose_edit", args=[self.ws.pk, post.pk])
                    query = {"account": aid} if scoped else {}
                    self.assertIsNotNone(SplitButton(self.client.get(url, query).content.decode()).proposal)
                    response = self.client.post(
                        reverse("composer:save_post_edit", args=[self.ws.pk, post.pk]),
                        {
                            "caption": "original",
                            "selected_accounts": aid,
                            "action": "save_draft",
                            "time_intent": "proposal",
                            "scheduled_date": when.strftime("%Y-%m-%d"),
                            "scheduled_time": when.strftime("%H:%M"),
                            **({"account_scope": aid} if scoped else {}),
                        },
                        HTTP_HX_REQUEST="true",
                    )
                    self.assertEqual(response.status_code, 204)
                    post.refresh_from_db()
                    child.refresh_from_db()
                    self.assertEqual(
                        (post.proposed_publish_at, post.scheduled_at, child.status, child.scheduled_at),
                        (when, None, "draft", None),
                    )
                    reopened = self.client.get(url, query)
                    self.assertIsNotNone(SplitButton(reopened.content.decode()).proposal)
                    self.assertEqual(reopened.context["form"].initial["scheduled_time"], when.strftime("%H:%M"))

    def test_mixed_posts_do_not_reopen_suggestions_during_or_after_publication(self):
        self.client.force_login(self.contributor)
        for stage in ("publishing", "published"):
            post = Post.objects.create(workspace=self.ws, author=self.contributor)
            PlatformPost.objects.create(post=post, social_account=self.account, status="draft")
            PlatformPost.objects.create(post=post, social_account=self.other, status=stage)
            for lang in ("en", "zh"):
                self.client.cookies["ui_lang"] = lang
                url = reverse("composer:compose_edit", args=[self.ws.pk, post.pk])
                page = self.client.get(url)
                self.assertEqual(page.status_code, 200)
                self.assertIsNone(SplitButton(page.content.decode()).proposal)
                self.assertIsNone(
                    SplitButton(self.client.get(url, {"account": self.account.pk}).content.decode()).proposal
                )

    def test_reopened_account_receipt_disarms_the_same_page(self):
        self.client.force_login(self.direct_author)
        for lang in ("en", "zh"):
            self.client.cookies["ui_lang"] = lang
            post = Post.objects.create(workspace=self.ws, author=self.direct_author, caption="original")
            first = PlatformPost.objects.create(post=post, social_account=self.account, status="approved")
            sibling = PlatformPost.objects.create(post=post, social_account=self.other, status="draft")
            kwargs = {"workspace_id": self.ws.pk, "post_id": post.pk}
            page = self.client.get(reverse("composer:compose_edit", kwargs=kwargs))
            response = self.client.post(reverse("composer:autosave_edit", kwargs=kwargs), {"caption": "edited"})
            first.refresh_from_db()
            sibling.refresh_from_db()
            self.assertEqual((first.status, sibling.status), ("pending_review", "draft"))
            self.assertEqual(response.status_code, 200)
            receipt = json.loads(response.headers["HX-Trigger"])["autosaved"]
            with self.subTest(lang=lang):
                self.assertEqual(receipt.get("reviewRequiredFor", []), [str(self.account.pk)])
                self.component(
                    "receipt",
                    page,
                    id=str(post.pk),
                    receipt=receipt,
                    reopened=str(self.account.pk),
                    other=str(self.other.pk),
                )
