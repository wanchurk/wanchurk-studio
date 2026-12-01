"""Read-only organization calendar filter, including bookmarked selections."""

from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post, Tag
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class StartTags(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.elements = []
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def matching(self, tag, **attrs):
        return [a for name, a in self.elements if name == tag and all(a.get(k) == v for k, v in attrs.items())]


class CalendarWorkspaceFilterTests(TestCase):
    when = datetime(2032, 4, 14, 12, tzinfo=UTC)
    tag = "QA & #春+50% / 'one'"

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(email="picker@example.com", tos_accepted_at=timezone.now())
        primary = Workspace.objects.get(id=cls.user.last_workspace_id)
        primary.name = "QA Alpha"
        primary.save(update_fields=["name"])
        org = primary.organization
        other_org = Organization.objects.create(name="QA Other Org")
        cls.spaces = {"alpha": primary}
        cls.channels = {}
        cls.chips = {}
        for key in ("alpha", "bravo", "cobalt", "archived", "nonmember", "foreign"):
            if key != "alpha":
                cls.spaces[key] = Workspace.objects.create(
                    organization=other_org if key == "foreign" else org,
                    name=f"QA {key.title()}",
                    is_archived=key == "archived",
                )
                if key != "nonmember":
                    WorkspaceMembership.objects.create(user=cls.user, workspace=cls.spaces[key])
            ws = cls.spaces[key]
            # No connection hooks, tokens or publishing tasks are needed for a calendar fixture.
            [account] = SocialAccount.objects.bulk_create(
                [SocialAccount(workspace=ws, account_name=f"QA {key}", platform="bluesky", account_platform_id=key)]
            )
            cls.channels[key] = str(account.pk)
            Tag.objects.create(workspace=ws, name=cls.tag)
            post = Post.objects.create(workspace=ws, caption=f"QA chip {key}", scheduled_at=cls.when, tags=[cls.tag])
            PlatformPost.objects.bulk_create([PlatformPost(post=post, social_account=account, status="draft")])
            cls.chips[key] = reverse("composer:compose_edit", kwargs={"workspace_id": ws.pk, "post_id": post.pk})
        cls.url = reverse("organizations:cross_workspace_calendar")

    def setUp(self):
        self.client.force_login(self.user)

    def get_calendar(self, **params):
        return self.client.get(self.url, {"view": "day", "date": self.when.date().isoformat(), **params})

    def assert_chips(self, response, *keys):
        self.assertEqual(response.status_code, 200)
        links = [
            a["href"] for a in StartTags(response).matching("a") if "cross-post-chip" in a.get("class", "").split()
        ]
        self.assertCountEqual(links, [self.chips[key] for key in keys])

    def test_explicit_workspace_parameters_only_select_the_accessible_intersection(self):
        bravo = str(self.spaces["bravo"].pk)
        excluded = [str(self.spaces[key].pk) for key in ("archived", "nonmember", "foreign")]
        self.assert_chips(self.get_calendar(), "alpha", "bravo", "cobalt")
        self.assert_chips(self.get_calendar(workspace=[bravo, *excluded, bravo, "malformed"]), "bravo")
        self.assert_chips(self.get_calendar(workspace=excluded))
        self.assert_chips(self.get_calendar(workspace="malformed"))
        self.assert_chips(self.get_calendar(workspace=""))

    def test_picker_states_match_the_visible_chips_and_create_targets(self):
        eligible = {key: str(self.spaces[key].pk) for key in ("alpha", "bravo", "cobalt")}
        for filters, chosen in [
            ({}, list(eligible)),
            ({"workspace": [eligible["bravo"]] * 2}, ["bravo"]),
            ({"workspace": ""}, []),
        ]:
            with self.subTest(filters=filters):
                response = self.get_calendar(**filters)
                self.assert_chips(response, *chosen)
                page = StartTags(response)
                boxes = page.matching("input", name="workspace", type="checkbox")
                self.assertCountEqual([box["value"] for box in boxes], eligible.values())
                self.assertCountEqual(
                    [box["value"] for box in boxes if "checked" in box], [eligible[k] for k in chosen]
                )
                targets = {
                    urlsplit(a["href"]).path for a in page.matching("a") if "cal-add-btn" in a.get("class", "").split()
                }
                expected = (
                    {reverse("composer:compose", kwargs={"workspace_id": eligible[chosen[0]]})} if chosen else set()
                )
                self.assertEqual(targets, expected)

    def test_view_and_date_links_preserve_encoded_filters_and_explicit_workspace_state(self):
        day = self.when.date()
        bravo = str(self.spaces["bravo"].pk)
        filters = {"channel": self.channels["bravo"], "status": "draft", "tag": self.tag}
        for language in ("en", "zh"):
            self.client.cookies["ui_lang"] = language
            for raw, canonical in (([bravo, bravo, str(self.spaces["archived"].pk)], [bravo]), (["malformed"], [""])):
                with self.subTest(language=language, workspace=raw):
                    response = self.get_calendar(workspace=raw, **filters)
                    hrefs = [urlsplit(a["href"]) for a in StartTags(response).matching("a") if "href" in a]
                    queries = [parse_qs(h.query, keep_blank_values=True) for h in hrefs if h.path in ("", self.url)]
                    expected = {k: [v] for k, v in filters.items()} | {"workspace": canonical}
                    for view in ("day", "week", "month"):
                        self.assertIn({**expected, "view": [view], "date": [day.isoformat()]}, queries)
                    for delta in (-1, 1):
                        self.assertIn(
                            {**expected, "view": ["day"], "date": [(day + timedelta(days=delta)).isoformat()]}, queries
                        )
                    self.assertIn({**expected, "view": ["day"]}, queries)  # Today

    def test_current_channel_and_tag_remain_selected_when_their_workspace_is_cleared(self):
        response = self.get_calendar(workspace="", channel=self.channels["bravo"], tag=self.tag, status="draft")
        self.assert_chips(response)
        options = StartTags(response).matching("option")
        for value in (self.channels["bravo"], self.tag, "draft"):
            self.assertTrue(any(a.get("value") == value and "selected" in a for a in options), value)
        self.assertFalse(any(a.get("value") == self.channels["foreign"] for a in options))

    def test_malformed_channel_does_not_remove_the_filter_or_raise(self):
        self.assert_chips(self.get_calendar(channel="not-a-channel"))

    def test_calendar_advertises_only_read_methods(self):
        response = self.client.options(self.url)
        self.assertEqual(response.status_code, 405)
        self.assertEqual(set(response["Allow"].split(", ")), {"GET", "HEAD"})

    def test_no_workspace_membership_has_no_choices_or_targets(self):
        # Skip automatic provisioning: this synthetic org member has no workspace grants.
        [viewer] = User.objects.bulk_create([User(email="viewer@example.com", tos_accepted_at=timezone.now())])
        OrgMembership.objects.create(user=viewer, organization=self.spaces["alpha"].organization)
        self.client.force_login(viewer)
        for params in ({}, {"workspace": str(self.spaces["alpha"].pk)}):
            response = self.get_calendar(**params)
            self.assert_chips(response)
            self.assertEqual(StartTags(response).matching("input", name="workspace"), [])

    def test_navigation_writes_nothing_beyond_the_sites_optional_session_refresh(self):
        for sliding in (False, True):
            with self.subTest(sliding=sliding), self.settings(SESSION_SAVE_EVERY_REQUEST=sliding):
                with CaptureQueriesContext(connection) as queries:
                    self.assert_chips(self.get_calendar(workspace=""))
                    self.assert_chips(self.get_calendar(workspace=self.spaces["cobalt"].pk), "cobalt")
                    self.assert_chips(self.get_calendar(), "alpha", "bravo", "cobalt")
                statements = [q["sql"] for q in queries.captured_queries]
                self.assertTrue(statements)
                allowed = ("SELECT ",)
                if sliding:
                    # This is the site's existing authenticated-session expiry, not calendar state.
                    refresh = 'UPDATE "django_session" SET'
                    self.assertTrue(any(sql.startswith(refresh) for sql in statements))
                    allowed += (refresh, "SAVEPOINT ", "RELEASE SAVEPOINT ")
                self.assertTrue(all(sql.startswith(allowed) for sql in statements))
