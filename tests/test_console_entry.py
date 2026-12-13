"""The operations entry point is separate from the member workspace, not a new auth system."""

import re
from html import escape
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth.models import Group, Permission
from django.test import Client
from django.urls import reverse
from django.utils.html import strip_tags

from apps.referrals.models import Referral

pytestmark = pytest.mark.django_db


@pytest.fixture
def client(client):
    # Exercise the real auth rate limit without sharing other suites' loopback counter.
    client.defaults["REMOTE_ADDR"] = "192.0.2.32"
    return client


@pytest.fixture
def view_grant():
    return Permission.objects.get(content_type__app_label="platform_ops", codename="view_operations")


@pytest.fixture
def operator(user, view_grant):
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    user.user_permissions.add(view_grant)
    return user


def _settings_sidebar(page):
    assert page.status_code == 200
    return page.content.decode().split('<nav class="sidebar-nav ', 1)[1].split("</nav>", 1)[0]


def _assert_customer_page(page):
    assert page.status_code == 200
    body = page.content.decode()
    assert "/operations/" not in body
    assert 'data-member-nav="operations"' not in body
    assert "会员运营后台" not in body and "Membership operations" not in body


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("superuser", [False, True])
def test_authorized_operators_see_only_customer_navigation(client, operator, lang, superuser):
    if superuser:
        operator.is_superuser = True
        operator.save(update_fields=["is_superuser"])
    calendar = reverse("calendar:calendar", args=[operator.last_workspace_id])
    client.force_login(operator)
    client.cookies["ui_lang"] = lang
    home = client.get("/")
    _assert_customer_page(home)
    assert calendar in home.content.decode()
    for path in (calendar, reverse("referrals:home")):
        page = client.get(path)
        _assert_customer_page(page)
        assert b'data-member-nav="referrals"' in page.content
    _assert_customer_page(client.get(reverse("accounts:settings")))
    assert client.get("/operations/").status_code == 200
    if superuser:
        admin = client.get(reverse("admin:index"))
        assert admin.status_code == 200 and b'href="/operations/"' in admin.content


@pytest.mark.parametrize(("staff", "grant"), [(False, False), (True, False), (False, True)])
def test_workspace_default_without_platform_access(client, user, view_grant, staff, grant):
    user.is_staff = staff
    user.save(update_fields=["is_staff"])
    if grant:
        user.user_permissions.add(view_grant)
    client.force_login(user)
    home = client.get("/")
    assert home.status_code == 200 and b'href="/operations/"' not in home.content
    assert reverse("calendar:calendar", args=[user.last_workspace_id]) in home.content.decode()
    assert 'href="/operations/"' not in _settings_sidebar(client.get(reverse("api_keys:list")))
    assert client.get("/operations/").status_code == 403


@pytest.mark.parametrize("route", ["api_keys:list", "workspaces:settings"])
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_settings_sidebars_do_not_expose_operations(client, operator, lang, route):
    client.force_login(operator)
    client.cookies["ui_lang"] = lang
    path = reverse(route, args=[operator.last_workspace_id] if route == "workspaces:settings" else [])
    page = client.get(path)
    _assert_customer_page(page)
    assert 'href="/referrals/"' not in _settings_sidebar(page)


def test_group_grant_changes_console_access_not_customer_navigation(client, user, view_grant):
    group = Group.objects.create(name="Synthetic operations readers")
    group.permissions.add(view_grant)
    user.groups.add(group)
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    client.force_login(user)
    settings_url = reverse("api_keys:list")
    _assert_customer_page(client.get("/"))
    _assert_customer_page(client.get(settings_url))
    assert client.get("/operations/").status_code == 200
    group.permissions.remove(view_grant)
    home = client.get("/")
    assert home.status_code == 200 and b'href="/operations/"' not in home.content
    assert reverse("calendar:calendar", args=[user.last_workspace_id]) in home.content.decode()
    assert 'href="/operations/"' not in _settings_sidebar(client.get(settings_url))
    assert client.get("/operations/").status_code == 403


def test_first_operator_login_requires_terms_then_opens_customer_home(operator):
    operator.tos_accepted_at = None
    operator.save(update_fields=["tos_accepted_at"])
    client = Client(enforce_csrf_checks=True, REMOTE_ADDR="192.0.2.30")
    signin = reverse("account_login")
    client.get(signin)
    login = client.post(
        signin,
        {"login": operator.email, "password": "testpass123", "csrfmiddlewaretoken": client.cookies["csrftoken"].value},
        follow=True,
    )
    terms = reverse("accounts:accept_terms")
    assert login.status_code == 200 and login.wsgi_request.path == terms
    assert client.get("/operations/").url == terms
    assert client.post(terms, {"agree": "on"}).status_code == 403
    form = {"csrfmiddlewaretoken": client.cookies["csrftoken"].value}
    refused = client.post(terms, form)
    operator.refresh_from_db()
    assert refused.status_code == 200 and operator.tos_accepted_at is None
    accepted = client.post(terms, {**form, "agree": "on"}, follow=True)
    operator.refresh_from_db()
    assert operator.tos_accepted_at is not None
    assert accepted.status_code == 200 and accepted.wsgi_request.path == "/"
    _assert_customer_page(accepted)
    assert client.get("/operations/").status_code == 200


@pytest.mark.parametrize(
    ("name", "clause"), [("legal:terms", "Agreement to These Terms"), ("legal:privacy", "Data We Collect")]
)
def test_pending_consent_can_read_the_linked_agreements_but_does_not_accept_them(client, operator, name, clause):
    operator.tos_accepted_at = None
    operator.save(update_fields=["tos_accepted_at"])
    client.force_login(operator)
    terms = reverse("accounts:accept_terms")
    policy = reverse(name)
    assert f'href="{policy}"' in client.get(terms).content.decode()
    document = client.get(policy)
    assert document.status_code == 200 and clause in document.content.decode()
    assert client.head(policy).status_code == 200
    assert client.post(policy, {"agree": "on"}).url == terms
    operator.refresh_from_db()
    assert operator.tos_accepted_at is None
    for protected in ("/operations/", reverse("api_keys:list")):
        assert client.get(protected).url == terms


@pytest.mark.parametrize(
    ("lang", "label", "pitch"),
    [("zh", "会员运营后台", "社交媒体排期"), ("en", "Membership operations", "Social media scheduling")],
)
def test_bookmark_login_names_the_console_without_promoting_signup(client, settings, lang, label, pitch):
    settings.CUSTOM_SIGNUP_URL = "/join-test/"
    client.cookies["ui_lang"] = lang
    target = "/operations/receipts/import/?source=bookmark"
    login = client.get(target)
    url = urlsplit(login.url)
    assert login.status_code == 302 and url.path == reverse("account_login")
    assert parse_qs(url.query) == {"next": [target]}
    page = client.get(login.url)
    assert page.status_code == 200
    html = page.content.decode()
    heading = re.search(r"<h1\b[^>]*>(.*?)</h1>", html, re.S)
    assert heading and strip_tags(heading[1]).strip() == label
    assert pitch not in html and ("还没有账号？" if lang == "zh" else "Don't have an account?") not in html
    assert 'href="/accounts/signup/' not in html and 'href="/join-test/' not in html
    assert f'href="{reverse("account_reset_password")}"' in html


@pytest.mark.parametrize(
    "target", ["", "/referrals/?from=/operations/", "/operations/unknown/", "https://other.example.com/operations/"]
)
def test_other_login_destinations_keep_the_front_signup_link(client, target):
    page = client.get(reverse("account_login"), {"next": target})
    assert page.status_code == 200
    html = page.content.decode()
    assert "Social media scheduling" in html and 'href="/accounts/signup/' in html


def test_allauth_keeps_console_bookmark_across_form_error_and_checks_csrf(operator, django_user_model):
    client = Client(enforce_csrf_checks=True, REMOTE_ADDR="192.0.2.31")
    member = django_user_model.objects.create_user(email="bookmark-member@example.com")
    Referral.objects.create(referrer=operator, member=member)
    target = reverse("member_ops:promoter", args=[operator.pk]) + "?people=2&receipts=3"
    page = client.get(target, follow=True)
    login = reverse("account_login")
    assert page.status_code == 200 and page.wsgi_request.path == login
    html = page.content.decode()
    assert f'name="next" value="{escape(target)}"' in html and 'name="csrfmiddlewaretoken"' in html
    payload = {"login": operator.email, "password": "testpass123", "next": target}
    assert client.post(login, payload).status_code == 403
    payload["csrfmiddlewaretoken"] = client.cookies["csrftoken"].value
    invalid = client.post(login, {**payload, "password": "wrong-synthetic-password"})
    assert invalid.status_code == 200 and "Membership operations" in invalid.content.decode()
    assert 'href="/accounts/signup/' not in invalid.content.decode()
    assert f'name="next" value="{escape(target)}"' in invalid.content.decode()
    signed_in = client.post(login, payload)
    assert signed_in.status_code == 302 and signed_in.url == target
    assert client.get(signed_in.url).status_code == 200


def test_explicit_front_next_wins_for_operator(client, operator):
    target = reverse("api_keys:list")
    login = client.post(reverse("account_login"), {"login": operator.email, "password": "testpass123", "next": target})
    assert login.status_code == 302 and login.url == target
    assert client.get(target).status_code == 200


def test_bookmarked_login_authenticates_a_member_without_granting_console_access(client, user):
    signed_in = client.post(
        reverse("account_login"), {"login": user.email, "password": "testpass123", "next": "/operations/"}, follow=True
    )
    assert signed_in.status_code == 403 and signed_in.wsgi_request.user == user
    home = client.get("/")
    assert home.status_code == 200 and b'href="/operations/"' not in home.content
    assert reverse("calendar:calendar", args=[user.last_workspace_id]) in home.content.decode()


def test_disallowed_next_never_redirects_off_site(client, user):
    signed_in = client.post(
        reverse("account_login"),
        {"login": user.email, "password": "testpass123", "next": "https://other.example.com/operations/"},
    )
    assert signed_in.status_code == 302 and signed_in.url == "/"
    home = client.get(signed_in.url)
    assert home.status_code == 200 and b"data-member-home" in home.content
    assert reverse("calendar:calendar", args=[user.last_workspace_id]) in home.content.decode()


def test_console_logout_requires_csrf_ends_session_and_returns_to_console_signin(operator):
    client = Client(enforce_csrf_checks=True)
    client.force_login(operator)
    client.cookies["ui_lang"] = "zh"
    logout = reverse("accounts:logout")
    assert client.get("/operations/").status_code == 200
    data = {"return_to": "operations", "next": "/referrals/"}
    assert client.post(logout, data).status_code == 403
    assert client.get("/operations/").status_code == 200
    signed_out = client.post(logout, {**data, "csrfmiddlewaretoken": client.cookies["csrftoken"].value}, follow=True)
    assert signed_out.status_code == 200 and not signed_out.wsgi_request.user.is_authenticated
    location = urlsplit(signed_out.redirect_chain[-1][0])
    assert location.path == reverse("account_login") and parse_qs(location.query) == {"next": ["/operations/"]}
    html = signed_out.content.decode()
    assert "会员运营后台" in html and "社交媒体排期" not in html and 'href="/accounts/signup/' not in html
    assert client.get("/operations/").status_code == 302


@pytest.mark.parametrize(
    ("method", "data"),
    [
        ("post", {}),
        ("post", {"return_to": "https://other.example.com/operations/"}),
        ("get", {"return_to": "operations"}),
    ],
)
def test_other_logouts_keep_the_ordinary_login(client, user, method, data):
    client.force_login(user)
    response = getattr(client, method)(reverse("accounts:logout"), data, follow=True)
    assert response.status_code == 200 and not response.wsgi_request.user.is_authenticated
    assert response.redirect_chain == [(reverse("account_login"), 302)]
    assert "Social media scheduling" in response.content.decode()
