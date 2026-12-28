"""Workspace navigation and the local-only author desk. Existing routes remain the only write path."""

from uuid import uuid4

import pytest

from apps.members.models import WorkspaceMembership
from apps.shopify_blog.models import SandboxBlogTarget, SandboxMerchant
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture
def desk(settings, organization, org_owner, client):
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = True
    ws = Workspace.objects.create(organization=organization, name="Field Notes")
    WorkspaceMembership.objects.create(workspace=ws, user=org_owner, workspace_role="owner")
    org_owner.last_workspace_id = ws.pk
    org_owner.save(update_fields=["last_workspace_id"])
    m = SandboxMerchant.objects.create(
        workspace=ws, organization=organization, principal=org_owner, shop="linen", generation=1, active=True
    )
    t = SandboxBlogTarget.objects.create(workspace=ws, shop=m.shop, blog_id=17, bound=True, protected_fixture=True)
    client.force_login(org_owner)
    return ws, m, t, f"/workspace/{ws.pk}/integrations/shopify-blog/sandbox/"


def test_signed_in_home_has_real_desk_entry(desk, client):
    _, m, t, prefix = desk
    assert client.get(prefix + m.shop + "/session/").json()["authorized"] is True
    assert client.get(prefix).json()["targets"] == [{"shop": m.shop, "blog_id": t.blog_id, "bound": True}]
    home = client.get("/")
    assert home.status_code == 200 and b"data-member-home" in home.content
    assert f'href="{prefix}desk/"'.encode() in home.content
    page = client.get(prefix + "desk/")
    assert (
        page.status_code == 200 and page["Content-Type"].startswith("text/html") and b"data-blog-desk" in page.content
    )


@pytest.mark.parametrize(
    "state",
    ["disabled", "revoked", "unbound", "unprotected", "different_principal", "archived", "viewer", "foreign_tenant"],
)
def test_unavailable_desk_is_not_in_navigation_or_via_any_direct_page(desk, client, settings, org_owner, state):
    from django.utils import timezone

    from apps.accounts.models import User
    from apps.members.models import OrgMembership
    from apps.organizations.models import Organization
    from apps.shopify_blog.models import SandboxDraft, SandboxDraftRequest

    ws, m, t, p = desk
    d = SandboxDraft.objects.create(
        target=t, author=org_owner, article_input={"title": "Private fixture", "body": "held", "isPublished": False}
    )
    if state == "disabled":
        settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = False
    elif state == "revoked":
        m.active = False
        m.save(update_fields=["active"])
    elif state in ("unbound", "unprotected"):
        field = "bound" if state == "unbound" else "protected_fixture"
        setattr(t, field, False)
        t.save(update_fields=[field])
    elif state == "different_principal":
        m.principal = User.objects.create_user(email="different-merchant@example.test", tos_accepted_at=timezone.now())
        m.save(update_fields=["principal"])
    elif state == "archived":
        ws.is_archived = True
        ws.save(update_fields=["is_archived"])
    elif state == "viewer":
        WorkspaceMembership.objects.filter(workspace=ws, user=org_owner).update(workspace_role="viewer")
    else:
        another = Organization.objects.create(name="Another fixture tenant")
        OrgMembership.objects.create(user=org_owner, organization=another, org_role="owner")
        Workspace.objects.filter(pk=ws.pk).update(organization=another)
    assert b"data-shopify-desk-nav" not in client.get("/").content
    for path in [p + "desk/", p + f"desk/targets/{t.pk}/", p + f"desk/targets/{t.pk}/read/{d.pk}/"]:
        q = client.get(path)
        assert q.status_code == (403 if state == "viewer" else 404) and b"Private fixture" not in q.content
    assert SandboxDraft.objects.count() == 1 and not SandboxDraftRequest.objects.exists()


def test_default_off_every_old_and_new_route_remains_guarded(desk, client, settings, org_owner):
    from apps.shopify_blog.models import SandboxDraft, SandboxDraftRequest

    ws, m, t, p = desk
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = False
    base = p + f"{t.shop}/{t.blog_id}/"
    d = SandboxDraft.objects.create(target=t, author=org_owner, article_input={"title": "kept", "isPublished": False})
    root = base + f"drafts/{d.pk}/"
    args = {"HTTP_X_SANDBOX_REVISION": m.revision, "HTTP_X_SANDBOX_REQUEST_ID": str(uuid4())}
    for address in [
        p,
        p + f"{t.shop}/session/",
        root,
        p + "desk/",
        p + f"desk/targets/{t.pk}/",
        p + f"desk/targets/{t.pk}/read/{d.pk}/",
    ]:
        assert client.get(address, **args).status_code == 404
    for address in [
        p + f"{t.shop}/session/authorize/",
        p + f"{t.shop}/session/revoke/",
        base + "bind/",
        base + "drafts/",
        base + f"requests/{uuid4()}/reconcile/",
        root + "edit/",
        root + "schedule/",
        root + f"schedule/{uuid4()}/cancel/",
    ]:
        assert client.post(address, {"title": "untouched", "body": "fixture"}, **args).status_code == 404
    assert SandboxDraft.objects.count() == 1 and not SandboxDraftRequest.objects.exists()


def test_new_page_has_no_private_body_or_alternate_write_path(desk, client, org_owner):
    from django.test import Client

    from apps.shopify_blog.models import SandboxDraft, SandboxDraftRequest

    _, m, t, p = desk
    dest = p + f"{t.shop}/{t.blog_id}/drafts/"
    page = p + f"desk/targets/{t.pk}/"
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(org_owner)
    res = strict.get(page, secure=True)
    assert res.status_code == 200 and "no-store" in res["Cache-Control"] and b'hx-history="false"' in res.content
    assert ('action="' + dest + '"').encode() in res.content and b"data-desk-empty" in res.content
    key = str(uuid4())
    hdr = {"HTTP_X_SANDBOX_REVISION": m.revision, "HTTP_X_SANDBOX_REQUEST_ID": key}
    values = {"title": "<Tea> & linen", "body": "Line one & two"}
    assert strict.post(dest, values, secure=True, **hdr).status_code == 403
    csrf = {"HTTP_X_CSRFTOKEN": strict.cookies["csrftoken"].value, "HTTP_ORIGIN": "https://testserver"}
    assert strict.post(page, values, secure=True, **csrf).status_code == 405
    first = strict.post(dest, values, secure=True, **hdr, **csrf)
    again = strict.post(dest, values, secure=True, **hdr, **csrf)
    assert (first.status_code, again.status_code) == (201, 200) and first.json() == again.json()
    d = SandboxDraft.objects.get()
    assert str(d.pk) == first.json()["id"] and SandboxDraftRequest.objects.count() == 1
    listing = client.get(page)
    assert b"&lt;Tea&gt; &amp; linen" in listing.content and b"Line one" not in listing.content
    detail = client.get(page + f"read/{d.pk}/")
    assert detail.status_code == 200 and b"data-detail-url" in detail.content and b"Line one" not in detail.content
    assert (
        client.get(dest + f"{d.pk}/", **{"HTTP_X_SANDBOX_REVISION": m.revision}).json()["article"]["body"]
        == "Line one &amp; two"
    )


def test_other_authors_wrong_target_and_unconfirmed_effect_are_not_listed(desk, client, org_owner):
    from django.utils import timezone

    from apps.accounts.models import User
    from apps.shopify_blog.models import SandboxDraft

    ws, m, t, p = desk
    other = User.objects.create_user(email="other-author@example.test", tos_accepted_at=timezone.now())
    sibling = SandboxBlogTarget.objects.create(
        workspace=ws, shop=m.shop, blog_id=18, bound=True, protected_fixture=True
    )
    d = SandboxDraft.objects.create(
        target=t, author=other, article_input={"title": "Another author only", "isPublished": False}
    )
    s = SandboxDraft.objects.create(
        target=sibling, author=org_owner, article_input={"title": "Sibling only", "isPublished": False}
    )
    m.fixture_outcome = "lost_ack"
    m.save(update_fields=["fixture_outcome"])
    q = client.post(
        p + f"{t.shop}/{t.blog_id}/drafts/",
        {"title": "Not confirmed", "body": "Fixture"},
        HTTP_X_SANDBOX_REVISION=m.revision,
        HTTP_X_SANDBOX_REQUEST_ID=str(uuid4()),
    )
    assert q.status_code == 202
    unknown = SandboxDraft.objects.get(origin_request_id=q.json()["request_id"])
    target = p + f"desk/targets/{t.pk}/"
    r = client.get(target)
    assert b"data-desk-empty" in r.content
    for text in [b"Another author only", b"Sibling only", b"Not confirmed"]:
        assert text not in r.content
    for draft in [d, s, unknown]:
        assert client.get(target + f"read/{draft.pk}/").status_code == 404
    # Multiple blogs require a real choice, never a write to whichever sorted first.
    choice = client.get(p + "desk/")
    assert b"data-write" not in choice.content and b"data-destination" not in choice.content
    assert b"Sibling only" in client.get(p + f"desk/targets/{sibling.pk}/").content


def test_enrolled_editor_is_eligible_but_same_role_without_grant_is_not(desk, org_owner, client):
    ws, m, t, p = desk
    WorkspaceMembership.objects.filter(user=org_owner, workspace=ws).update(workspace_role="editor")
    assert client.get(p + "desk/").status_code == 200 and b"data-shopify-desk-nav" in client.get("/").content
    assert client.post(p + f"{m.shop}/session/authorize/", HTTP_X_SANDBOX_REVISION=m.revision).status_code == 403
    m.active = False
    m.save(update_fields=["active"])
    assert client.get(p + "desk/").status_code == 404 and b"data-shopify-desk-nav" not in client.get("/").content


@pytest.mark.parametrize("enabled", [False, True])
def test_anonymous_read_never_discloses_the_desk(desk, client, settings, enabled):
    _, _, t, p = desk
    client.logout()
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = enabled
    for address in [p + "desk/", p + f"desk/targets/{t.pk}/", p + f"desk/targets/{t.pk}/read/{uuid4()}/"]:
        r = client.get(address)
        assert r.status_code in (302, 403, 404) and b"data-blog-desk" not in r.content


def _extract_shopify_desk_nav_attrs(html: str) -> dict[str, str]:
    from html.parser import HTMLParser

    found: dict[str, str] | None = None

    class _Parser(HTMLParser):
        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            nonlocal found
            if tag == "a" and any(k == "data-shopify-desk-nav" for k, _ in attrs):
                found = {k: (v or "") for k, v in attrs}

    _Parser().feed(html)
    assert found is not None, "Shopify Blog navigation link not rendered"
    return found


def test_navigation_highlights_only_shopify_blog_desk_routes(desk, client, org_owner):
    from django.template.loader import render_to_string
    from django.test import RequestFactory
    from django.urls import ResolverMatch

    from apps.shopify_blog.models import SandboxDraft

    ws, _, t, prefix = desk
    draft = SandboxDraft.objects.create(
        target=t, author=org_owner, article_input={"title": "Nav Check", "body": "Body", "isPublished": False}
    )

    for path in [
        prefix + "desk/",
        prefix + f"desk/targets/{t.pk}/",
        prefix + f"desk/targets/{t.pk}/read/{draft.pk}/",
    ]:
        res = client.get(path)
        assert res.status_code == 200
        assert res.wsgi_request.resolver_match.namespace == "integrations:shopify_blog"
        attrs = _extract_shopify_desk_nav_attrs(res.content.decode())
        assert "active" in attrs.get("class", "").split()
        assert attrs.get("aria-current") == "page"

    home = client.get("/")
    assert home.status_code == 200
    home_attrs = _extract_shopify_desk_nav_attrs(home.content.decode())
    assert "active" not in home_attrs.get("class", "").split()
    assert "aria-current" not in home_attrs

    rf = RequestFactory()
    for url_name in ("desk", "target_desk", "desk_draft"):
        for namespaces in (["other_app"], ["integrations"], [], ["other", "shopify_blog"]):
            req = rf.get("/")
            req.workspace = ws
            req.resolver_match = ResolverMatch(
                func=lambda _r: None,
                args=(),
                kwargs={},
                url_name=url_name,
                app_names=namespaces,
                namespaces=namespaces,
            )
            rendered = render_to_string(
                "partials/_workspace_navigation.html",
                {"sidebar_shopify_blog_desk": True, "ui_is_zh": False},
                request=req,
            )
            attrs = _extract_shopify_desk_nav_attrs(rendered)
            assert "active" not in attrs.get("class", "").split(), (url_name, namespaces)
            assert "aria-current" not in attrs, (url_name, namespaces)

    req_other_route = rf.get("/")
    req_other_route.workspace = ws
    req_other_route.resolver_match = ResolverMatch(
        func=lambda _r: None,
        args=(),
        kwargs={},
        url_name="catalog",
        app_names=["integrations", "shopify_blog"],
        namespaces=["integrations", "shopify_blog"],
    )
    rendered_catalog = render_to_string(
        "partials/_workspace_navigation.html",
        {"sidebar_shopify_blog_desk": True, "ui_is_zh": False},
        request=req_other_route,
    )
    catalog_attrs = _extract_shopify_desk_nav_attrs(rendered_catalog)
    assert "active" not in catalog_attrs.get("class", "").split()
    assert "aria-current" not in catalog_attrs


@pytest.mark.parametrize(
    ("lang", "expected_list", "expected_detail"),
    [
        (
            "zh",
            ("本机模拟", "新建隐藏草稿", "保存隐藏草稿", "我的草稿"),
            ("我的隐藏草稿", "正在读取草稿", "返回我的草稿"),
        ),
        (
            "en",
            ("Local simulation", "New hidden draft", "Save hidden draft", "My drafts"),
            ("My hidden draft", "Reading draft", "Back to my drafts"),
        ),
    ],
)
def test_desk_template_renders_bilingual_copy(desk, client, org_owner, lang, expected_list, expected_detail):
    from apps.shopify_blog.models import SandboxDraft

    _, _, t, prefix = desk
    draft = SandboxDraft.objects.create(
        target=t, author=org_owner, article_input={"title": "Bilingual Fixture", "body": "Body", "isPublished": False}
    )
    client.cookies["ui_lang"] = lang
    list_html = client.get(prefix + f"desk/targets/{t.pk}/").content.decode()
    assert f'data-lang="{lang}"' in list_html
    for snippet in expected_list:
        assert snippet in list_html
    detail_html = client.get(prefix + f"desk/targets/{t.pk}/read/{draft.pk}/").content.decode()
    for snippet in expected_detail:
        assert snippet in detail_html
