"""A busy day in the month grid can be opened to show every post it holds."""

from datetime import UTC, datetime

from django.test import TestCase

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class MonthDayExpandTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="expand@example.com",
            password="pw-for-tests-only",
            tos_accepted_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        org = Organization.objects.create(name="Expand org")
        OrgMembership.objects.create(user=self.user, organization=org, org_role="owner")
        self.ws = Workspace.objects.create(organization=org, name="Expand ws", timezone="UTC")
        WorkspaceMembership.objects.create(user=self.user, workspace=self.ws, workspace_role="admin")
        self.account = SocialAccount.objects.create(
            workspace=self.ws, platform="facebook", account_name="Page", account_platform_id="fb-x"
        )
        when = datetime(2027, 3, 9, 9, 0, tzinfo=UTC)
        for index in range(5):
            post = Post.objects.create(workspace=self.ws, author=self.user, caption=f"Busy day {index}")
            PlatformPost.objects.create(
                post=post, social_account=self.account, status="scheduled", scheduled_at=when
            )
        self.client.force_login(self.user)

    def body(self):
        response = self.client.get(
            f"/workspace/{self.ws.id}/calendar/",
            {"mode": "calendar", "view": "month", "date": "2027-03-01"},
        )
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_every_post_of_the_day_is_in_the_page_not_just_three(self):
        html = self.body()
        for index in range(5):
            self.assertIn(f"Busy day {index}", html)

    def test_the_overflow_is_a_toggle_that_can_be_closed_again(self):
        html = self.body()
        self.assertIn("+2 more", html)
        self.assertIn('x-data="{ open: false }"', html)
        self.assertIn("open = true", html)
        self.assertIn("Show less", html)
