"""Each selected Facebook Page shows a one-click Reel / video-post choice."""

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class FacebookPublishToggleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="fb-toggle@example.invalid", tos_accepted_at=timezone.now())
        org = Organization.objects.create(name="FB toggle org")
        self.ws = Workspace.objects.create(organization=org, name="FB ws")
        OrgMembership.objects.create(user=self.user, organization=org, org_role="owner")
        WorkspaceMembership.objects.create(user=self.user, workspace=self.ws, workspace_role="owner")
        self.page = SocialAccount.objects.create(
            workspace=self.ws, platform="facebook", account_name="Aura Page", account_platform_id="fb-1"
        )
        self.linkedin = SocialAccount.objects.create(
            workspace=self.ws, platform="linkedin_personal", account_name="Owner", account_platform_id="li-1"
        )
        self.client.force_login(self.user)

    def page_html(self):
        response = self.client.get(reverse("composer:compose", kwargs={"workspace_id": self.ws.id}))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_one_row_above_the_accounts_sets_every_selected_page(self):
        # Twenty-odd pages each carrying their own toggle turned the row into noise;
        # one control applies the choice to whatever Facebook pages are selected.
        html = self.page_html()
        self.assertIn("data-fb-publish-row", html)
        self.assertEqual(html.count('data-fb-all="reel"'), 1)
        self.assertEqual(html.count('data-fb-all="video"'), 1)
        self.assertNotIn("data-fb-toggle=", html)

    def test_the_panel_select_no_longer_submits_a_second_value(self):
        # The choice travels in one hidden field per account; a named <select>
        # inside the panel would submit it twice.
        html = self.page_html()
        # One hidden field per Page carries the choice; the panel select is a view
        # of the same state and must not submit a second value.
        # A single occurrence means the only field carrying the choice is the
        # hidden input; the panel select now binds the same Alpine state.
        self.assertEqual(html.count("'facebook_post_type_' + accId"), 1)
        self.assertIn('<select x-model="facebookPostType"', html)
