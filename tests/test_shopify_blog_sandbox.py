"""Exercise the opt-in HTTP surface against synthetic merchants and a local database."""

import pytest
from django.test import Client
from django.utils import timezone

from apps.accounts.models import User
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db
ARTICLE = {"title": "Season notes", "body": "Tea & linen"}


def root(workspace):
    return f"/workspace/{workspace.pk}/integrations/shopify-blog/sandbox/"


def destination(target, workspace=None):
    return f"{root(workspace or target.workspace)}{target.shop}/{target.blog_id}/"


@pytest.fixture
def team(organization, org_owner, client):
    ws = Workspace.objects.create(name="Editorial", organization=organization)
    WorkspaceMembership.objects.create(workspace=ws, user=org_owner, workspace_role="owner")
    client.force_login(org_owner)
    return ws


def test_empty_sandbox_catalog(settings, team, client):
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = True
    response = client.get(root(team))
    assert response.status_code == 200
    assert response.json() == {"mode": "synthetic", "targets": []}


def test_unconfirmed_fixture_is_not_a_protected_destination(team, client, enabled):
    from apps.shopify_blog.models import SandboxBlogTarget, SandboxDraft

    target = SandboxBlogTarget.objects.create(workspace=team, shop="unchecked", blog_id=41)
    assert client.get(root(team)).json()["targets"] == []
    assert client.post(destination(target) + "bind/").status_code == 404
    assert client.post(destination(target) + "drafts/", ARTICLE).status_code == 404
    target.refresh_from_db()
    assert not target.bound and not SandboxDraft.objects.exists()


@pytest.fixture
def targets(team, org_owner):
    from apps.shopify_blog.models import SandboxBlogTarget

    org = Organization.objects.create(name="Another fixture organization")
    other = Workspace.objects.create(organization=org, name=team.name)
    OrgMembership.objects.create(organization=org, user=org_owner, org_role="owner")
    WorkspaceMembership.objects.create(workspace=other, user=org_owner, workspace_role="owner")
    return [
        SandboxBlogTarget.objects.create(workspace=ws, shop=shop, blog_id=blog_id, protected_fixture=True)
        for ws, shop, blog_id in [(team, "shop-a", 41), (team, "shop-a", 42), (other, "shop-b", 41)]
    ]


@pytest.fixture
def enabled(settings):
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = True


def test_private_draft_round_trip_uses_only_bound_destination(enabled, targets, org_owner, record_property):
    from background_task.models import Task

    from apps.composer.models import PlatformPost, Post
    from apps.publisher.models import PublishLog
    from apps.shopify_blog.models import SandboxDraft

    a, sibling, b = targets
    client = Client(enforce_csrf_checks=True)
    client.force_login(org_owner)
    catalog = client.get(root(a.workspace), secure=True)
    assert catalog.status_code == 200
    assert [(row["shop"], row["blog_id"], row["bound"]) for row in catalog.json()["targets"]] == [
        ("shop-a", 41, False),
        ("shop-a", 42, False),
    ]
    headers = {"HTTP_X_CSRFTOKEN": client.cookies["csrftoken"].value, "HTTP_ORIGIN": "https://testserver"}
    target = destination(a)
    models = [Post, PlatformPost, PublishLog, Task]
    before = [m.objects.count() for m in models]
    assert client.post(target + "bind/", secure=True, **headers).status_code == 200
    saved = client.post(target + "drafts/", ARTICLE, secure=True, **headers)
    assert saved.status_code == 201
    receipt = saved.json()
    assert receipt["mode"] == "synthetic" and receipt["state"] == "hidden_draft"
    expected = {
        "blogId": "gid://shopify/Blog/41",
        "author": {"name": "Studio sandbox"},
        "title": ARTICLE["title"],
        "body": "Tea &amp; linen",
        "isPublished": False,
    }
    draft = SandboxDraft.objects.get()
    assert draft.target_id == a.pk and draft.author_id == org_owner.pk and str(draft.pk) == receipt["id"]
    assert draft.article_input == expected and "publishDate" not in draft.article_input
    readback = client.get(target + f"drafts/{draft.pk}/", secure=True)
    assert readback.status_code == 200 and "no-store" in readback["Cache-Control"]
    assert readback.json()["article"] == expected and readback.json()["mode"] == "synthetic"
    for untouched in [sibling, b]:
        untouched.refresh_from_db()
        assert not untouched.bound
    after = [m.objects.count() for m in models]
    assert after == before
    record_property("http_create", saved.status_code)
    record_property("http_readback", readback.status_code)
    record_property("local_drafts", SandboxDraft.objects.count())
    record_property("is_published", str(draft.article_input["isPublished"]).lower())
    record_property("publish_date_present", str("publishDate" in draft.article_input).lower())
    for model, prior, current in zip(models, before, after, strict=True):
        record_property("delta_" + model.__name__, current - prior)


def test_flag_defaults_to_closed_on_every_direct_operation(settings, client, targets, org_owner):
    from apps.shopify_blog.models import SandboxDraft

    assert settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED is False
    a = targets[0]
    draft = SandboxDraft.objects.create(target=a, author=org_owner, article_input={"fixture": "before"})
    base = destination(a)
    assert client.get(root(a.workspace)).status_code == 404
    assert client.post(base + "bind/").status_code == 404
    assert client.post(base + "drafts/", ARTICLE).status_code == 404
    assert client.get(base + f"drafts/{draft.pk}/").status_code == 404
    a.refresh_from_db()
    assert not a.bound and list(SandboxDraft.objects.values_list("pk", flat=True)) == [draft.pk]


def test_binding_refuses_mixed_workspace_shop_and_blog(enabled, client, targets):
    from apps.shopify_blog.models import SandboxBlogTarget, SandboxDraft

    a, _, b = targets
    # The same user is authorized in BOTH workspaces; a role alone cannot pick a destination.
    for base in [destination(b, a.workspace), destination(a, b.workspace), root(a.workspace) + "shop-a/77/"]:
        assert client.post(base + "bind/").status_code == 404
        assert client.post(base + "drafts/", ARTICLE).status_code == 404
    assert not SandboxBlogTarget.objects.filter(bound=True).exists()
    assert not SandboxDraft.objects.exists()


def test_two_shops_with_same_blog_number_do_not_share_readback(enabled, client, targets):
    from apps.shopify_blog.models import SandboxDraft

    a, sibling, b = targets
    drafts = []
    for item in [a, sibling, b]:
        base = destination(item)
        assert client.post(base + "bind/").status_code == 200
        response = client.post(base + "drafts/", {**ARTICLE, "title": item.shop})
        assert response.status_code == 201
        drafts.append(response.json()["id"])
    for item, draft_id in zip([a, sibling, b], drafts, strict=True):
        for test_id in drafts:
            r = client.get(destination(item) + f"drafts/{test_id}/")
            assert r.status_code == (200 if test_id == draft_id else 404)
    assert SandboxDraft.objects.count() == 3


def test_unbound_destination_and_missing_csrf_cannot_write(enabled, client, org_owner, targets):
    from apps.shopify_blog.models import SandboxDraft

    target = targets[0]
    base = destination(target)
    assert client.post(base + "drafts/", ARTICLE).status_code == 404
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(org_owner)
    assert strict.post(base + "bind/").status_code == 403
    assert client.get(base + "bind/").status_code == 405
    target.refresh_from_db()
    assert not target.bound
    assert client.post(base + "bind/").status_code == 200
    assert strict.post(base + "drafts/", ARTICLE).status_code == 403
    assert not SandboxDraft.objects.exists()


@pytest.mark.parametrize(
    "extra", [{"isPublished": "true"}, {"publishDate": "later"}, {"blogId": "42"}, {"shop": "shop-b"}]
)
def test_draft_fields_cannot_select_another_action_or_destination(enabled, client, targets, extra):
    from apps.shopify_blog.models import SandboxDraft

    base = destination(targets[0])
    assert client.post(base + "bind/").status_code == 200
    assert client.post(base + "drafts/", {**ARTICLE, **extra}).status_code == 400
    assert not SandboxDraft.objects.exists()


def test_drafts_require_current_membership_permission_and_author(enabled, targets, client):
    from apps.shopify_blog.models import SandboxDraft

    a, _, b = targets
    base = destination(a)
    assert client.post(base + "bind/").status_code == 200
    response = client.post(base + "drafts/", ARTICLE)
    assert response.status_code == 201
    url = base + f"drafts/{response.json()['id']}/"
    client.logout()
    assert client.get(url).status_code in (302, 403)
    editor = User.objects.create_user(email="author@example.test", tos_accepted_at=timezone.now())
    ws = a.workspace
    # A workspace member with an org role only in a different tenant must not inherit that role here.
    OrgMembership.objects.create(organization=b.workspace.organization, user=editor, org_role="owner")
    membership = WorkspaceMembership.objects.create(workspace=ws, user=editor, workspace_role="editor")
    client.force_login(editor)
    assert client.post(base + "drafts/", ARTICLE).status_code == 403
    OrgMembership.objects.create(organization=ws.organization, user=editor, org_role="member")
    assert client.get(url).status_code == 404
    assert client.post(base + "bind/").status_code == 403
    assert client.post(base + "drafts/", ARTICLE).status_code == 201
    membership.workspace_role = "viewer"
    membership.save(update_fields=["workspace_role"])
    assert client.post(base + "drafts/", ARTICLE).status_code == 403
    assert client.get(url).status_code == 403
    assert client.post(destination(b) + "bind/").status_code == 403
    assert SandboxDraft.objects.count() == 2


def test_offline_receiver_rechecks_bound_target_and_hidden_input(enabled, targets, client, org_owner, settings):
    from apps.shopify_blog.models import SandboxBlogTarget, SandboxDraft
    from apps.shopify_blog.transport import DraftRejectedError, receive_hidden_draft

    a = targets[0]
    assert client.post(destination(a) + "bind/").status_code == 200
    a.refresh_from_db()
    envelope = {
        **ARTICLE,
        "author": {"name": "Studio sandbox"},
        "blogId": "gid://shopify/Blog/41",
        "isPublished": False,
    }
    for invalid in [
        {**envelope, "blogId": "gid://shopify/Blog/42"},
        {**envelope, "isPublished": True},
        {**envelope, "publishDate": None},
    ]:
        with pytest.raises(DraftRejectedError):
            receive_hidden_draft(a, org_owner, invalid)
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = False
    with pytest.raises(DraftRejectedError):
        receive_hidden_draft(a, org_owner, envelope)
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = True
    SandboxBlogTarget.objects.filter(pk=a.pk).update(protected_fixture=False)
    with pytest.raises(DraftRejectedError):
        receive_hidden_draft(a, org_owner, envelope)  # The caller's earlier snapshot is not authoritative.
    assert not SandboxDraft.objects.exists()


def test_switching_off_hides_an_existing_draft_without_deleting_it(enabled, settings, targets, client):
    from apps.shopify_blog.models import SandboxDraft

    a = targets[0]
    base = destination(a)
    assert client.post(base + "bind/").status_code == 200
    saved = client.post(base + "drafts/", ARTICLE)
    assert saved.status_code == 201
    url = base + f"drafts/{saved.json()['id']}/"
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = False
    assert client.get(url).status_code == 404 and client.post(base + "drafts/", ARTICLE).status_code == 404
    assert SandboxDraft.objects.count() == 1
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = True
    assert client.get(url).status_code == 200
    a.workspace.is_archived = True
    a.workspace.save(update_fields=["is_archived"])
    assert client.get(url).status_code == 404 and client.post(base + "drafts/", ARTICLE).status_code == 404
