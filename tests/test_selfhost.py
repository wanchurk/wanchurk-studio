import io
import secrets

import pytest
from django.core.management import call_command
from django.test import override_settings

from apps.accounts.models import User


def start_probe():
    buf = io.StringIO()
    call_command("selfhost_code", "--challenge", stdout=buf)
    value = buf.getvalue().strip()
    assert len(value) == 64
    return value


def instance_response(client, challenge):
    response = client.get("/setup/instance/", secure=True, HTTP_X_STUDIO_CHALLENGE=challenge)
    assert response.status_code == 200 and "no-store" in response["Cache-Control"]
    assert len(response.content) == 64 and response.content != challenge.encode()
    assert not response.cookies
    return response.content


def submit_proof(proof, out):
    from unittest.mock import patch

    with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(proof), encoding="ascii")):
        call_command("selfhost_code", "--issue", stdout=out)


def verified_code(client, out):
    challenge = start_probe()
    submit_proof(instance_response(client, challenge), out)


@pytest.mark.django_db
def test_no_setup_in_regular_studio(client):
    assert client.get("/setup/").status_code == 404
    assert client.get("/health/").status_code == 200


@pytest.mark.django_db
@override_settings(STUDIO_SELF_HOSTED=True, SIGNUP_MODE="closed", APP_URL="https://testserver")
def test_bootstrap_works_only_after_local_operator_code(client):
    url = "/setup/"
    assert client.get(url).status_code == 404
    out = io.StringIO()
    verified_code(client, out)
    code = out.getvalue().strip()
    assert len(code) >= 26
    response = client.get(url)
    assert response.status_code == 200 and b'name="code"' in response.content
    assert code.encode() not in response.content and "no-store" in response["Cache-Control"]
    assert client.post(url, {"code": code}).status_code == 302
    assert b'name="email"' in client.get(url).content
    password = secrets.token_urlsafe(23)
    pending = start_probe()
    result = client.post(
        url, {"site_name": "Harbor Lab", "email": "owner@example.com", "password": password, "confirm": password}
    )
    assert result.status_code == 302 and result.url == "/accounts/login/"
    user = User.objects.get()
    assert user.is_staff and user.is_superuser and user.check_password(password)
    assert user.tos_accepted_at is None
    assert client.get("/setup/instance/", secure=True, HTTP_X_STUDIO_CHALLENGE=pending).status_code == 404
    assert client.get(url).status_code == 404


@pytest.fixture
def issued(settings, client, db):
    settings.STUDIO_SELF_HOSTED = True
    settings.SIGNUP_MODE = "closed"
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {}
    settings.APP_URL = "https://testserver"
    buf = io.StringIO()
    verified_code(client, buf)
    return buf.getvalue().strip()


def form(**extra):
    password = secrets.token_urlsafe(25)
    return {
        "email": "admin@example.com",
        "password": password,
        "confirm": password,
        "site_name": "Beacon Labs",
        **extra,
    }


def test_existing_account_or_open_registration_is_not_bootstrappable(user, settings, client):
    from django.core.management.base import CommandError

    for enabled, signup in [(True, "closed"), (True, "open"), (False, "closed")]:
        settings.STUDIO_SELF_HOSTED = enabled
        settings.SIGNUP_MODE = signup
        with pytest.raises(CommandError):
            call_command("selfhost_code", "--challenge", stdout=io.StringIO())
        assert client.get("/setup/").status_code == 404
    assert User.objects.count() == 1


def test_only_paired_session_can_finish(issued, client):
    from django.test import Client

    assert client.post("/setup/", form()).status_code == 400
    assert client.post("/setup/", {"code": issued}).status_code == 302
    assert Client().post("/setup/", form()).status_code == 404
    assert Client().get("/setup/").status_code == 404
    assert not User.objects.exists()
    # The renewal comes from a clean installer connection, not the paired browser.
    challenge = start_probe()
    assert client.get("/setup/instance/", secure=True, HTTP_X_STUDIO_CHALLENGE=challenge).status_code == 404
    submit_proof(instance_response(Client(), challenge), io.StringIO())
    assert client.post("/setup/", form()).status_code == 400
    assert not User.objects.exists()


def test_code_and_session_expire(issued, client):
    from django.utils import timezone

    from apps.common.models import FirstRun

    assert client.post("/setup/", {"code": issued}).status_code == 302
    FirstRun.objects.update(expires_at=timezone.now())
    assert client.post("/setup/", form()).status_code == 404
    assert not User.objects.exists()


def test_setup_csrf(issued):
    from django.test import Client

    assert Client(enforce_csrf_checks=True).post("/setup/", {"code": issued}).status_code == 403
    assert not User.objects.exists()


@pytest.mark.parametrize("lang, title", [("en", "Verify this installation"), ("zh", "验证本次安装")])
def test_localized_first_run(issued, client, lang, title):
    client.cookies["ui_lang"] = lang
    html = client.get("/setup/").content.decode()
    assert title in html and "{{" not in html and "{%" not in html
    assert "manage.py selfhost_code" not in html
    assert ("失败恢复，不重装" if lang == "zh" else "Recovery, not reinstallation") in html
    assert ("selfhost/README.zh-CN.md" if lang == "zh" else "selfhost/README.md") in html
    assert client.post("/setup/", {"code": issued}).status_code == 302
    html = client.get("/setup/").content.decode()
    assert ("创建管理员" if lang == "zh" else "Create administrator") in html
    assert 'name="platform"' in html and 'name="site_name"' in html


@pytest.mark.parametrize(
    "field,value",
    [
        ("password", "short"),
        ("confirm", "other"),
        ("site_name", "<bad>"),
        ("platform", "x"),
        ("platform", "youtube"),
        ("client_secret", "incomplete"),
        ("email", "not-an-email"),
    ],
)
def test_invalid_input_is_not_saved_or_reflected(issued, client, field, value):
    assert client.post("/setup/", {"code": issued}).status_code == 302
    data = form(**{field: value})
    result = client.post("/setup/", data)
    assert result.status_code == 400
    assert data["confirm"].encode() not in result.content and data["password"].encode() not in result.content
    assert not User.objects.exists()


@pytest.mark.parametrize("platform,key", [("tiktok", "client_key"), ("youtube", "client_id")])
def test_first_app_credentials_are_encrypted_and_scoped(issued, client, platform, key):
    from allauth.account.models import EmailAddress
    from django.db import connection

    from apps.common.branding import resolve_brand_name
    from apps.common.models import FirstRun
    from apps.credentials.models import PlatformCredential, resolve_platform_credentials
    from apps.members.models import OrgMembership
    from apps.workspaces.models import Workspace

    assert client.post("/setup/", {"code": issued}).status_code == 302
    app = secrets.token_urlsafe(14)
    value = secrets.token_urlsafe(27)
    response = client.post("/setup/", form(platform=platform, client_id=app, client_secret=value))
    assert response.status_code == 302 and value.encode() not in response.content
    owner = User.objects.get()
    assert EmailAddress.objects.filter(user=owner, primary=True, verified=False).exists()
    org = OrgMembership.objects.get(user=owner).organization
    assert org.name == resolve_brand_name() == "Beacon Labs"
    assert Workspace.objects.get().organization == org
    assert PlatformCredential.objects.get().organization == org
    creds = resolve_platform_credentials(platform, org.pk)
    assert creds[key] == app and creds["client_secret"] == value
    with connection.cursor() as cur:
        cur.execute("SELECT credentials FROM credentials_platform_credential")
        stored = cur.fetchone()[0]
        assert value not in stored and app not in stored
    row = FirstRun.objects.get()
    assert row.completed_at and not row.code_hash and not row.session_hash and row.expires_at is None
    assert "Beacon Labs" in client.get("/accounts/login/").content.decode()


def test_env_config_is_not_shadowed(issued, client, settings):
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {"youtube": {"client_id": secrets.token_urlsafe(12)}}
    assert client.post("/setup/", {"code": issued}).status_code == 302
    assert (
        client.post(
            "/setup/", form(platform="youtube", client_id=secrets.token_hex(15), client_secret=secrets.token_hex(19))
        ).status_code
        == 400
    )
    assert not User.objects.exists()


@pytest.mark.django_db
@override_settings(STUDIO_SELF_HOSTED=True, SIGNUP_MODE="closed", APP_URL="https://testserver")
def test_cannot_issue_without_instance_verification(client):
    from django.core.management.base import CommandError

    from apps.common.models import FirstRun

    assert client.get("/health/", secure=True).json() == {"status": "ok"}
    output = io.StringIO()
    with pytest.raises(CommandError):
        call_command("selfhost_code", stdout=output)
    assert not output.getvalue()
    assert not FirstRun.objects.exclude(code_hash="").exists()


@pytest.mark.django_db
@override_settings(STUDIO_SELF_HOSTED=True, SIGNUP_MODE="closed", APP_URL="https://testserver")
def test_only_the_current_installation_can_confirm_a_live_probe(client, settings):
    from django.core.management.base import CommandError
    from django.utils import timezone

    from apps.common.models import FirstRun

    url = "/setup/instance/"
    challenge = start_probe()
    headers = {"HTTP_X_STUDIO_CHALLENGE": challenge}
    assert client.get(url, secure=True).status_code == 404
    assert client.get(url, secure=True, HTTP_X_STUDIO_CHALLENGE=secrets.token_hex(32)).status_code == 404
    assert client.get(url, **headers).status_code == 404
    assert client.get(url, secure=True, HTTP_HOST="other.example.com", **headers).status_code == 404
    assert client.post(url, secure=True, **headers).status_code == 405
    with override_settings(SECRET_KEY=secrets.token_hex(48)):
        assert client.get(url, secure=True, **headers).status_code == 404
    with override_settings(STUDIO_SELF_HOSTED=False):
        assert client.get(url, secure=True, **headers).status_code == 404
    old = instance_response(client, challenge)
    current = start_probe()
    response = instance_response(client, current)
    assert old != response and client.get(url, secure=True, **headers).status_code == 404
    assert client.get("/setup/").status_code == 404
    out = io.StringIO()
    for bad in (b"", client.get("/health/").content, old, response[:-1], response + b"x", current.encode()):
        with pytest.raises(CommandError):
            submit_proof(bad, out)
        assert not out.getvalue() and not FirstRun.objects.get().code_hash
    FirstRun.objects.update(challenge_expires_at=timezone.now())
    assert client.get(url, secure=True, HTTP_X_STUDIO_CHALLENGE=current).status_code == 404
    with pytest.raises(CommandError):
        submit_proof(response, out)
    assert not out.getvalue()
    proof = instance_response(client, start_probe())
    submit_proof(proof + b"\r\n", out)
    assert len(out.getvalue().strip()) == 32
    state = FirstRun.objects.get()
    assert state.code_hash and not state.challenge_hash and not state.challenge_expires_at
    with pytest.raises(CommandError):
        submit_proof(proof, io.StringIO())
    assert FirstRun.objects.get().code_hash == state.code_hash


@pytest.mark.django_db
@override_settings(STUDIO_SELF_HOSTED=True, SIGNUP_MODE="closed", APP_URL="http://127.0.0.1:8765")
def test_probe_includes_the_exact_local_port(client):
    challenge = start_probe()
    url = "/setup/instance/"
    assert client.get(url, HTTP_HOST="127.0.0.1", HTTP_X_STUDIO_CHALLENGE=challenge).status_code == 404
    result = client.get(url, HTTP_HOST="127.0.0.1:8765", HTTP_X_STUDIO_CHALLENGE=challenge)
    assert result.status_code == 200
    output = io.StringIO()
    submit_proof(result.content, output)
    assert len(output.getvalue().strip()) == 32


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("ending", [" Labs", " Support"])
def test_custom_brand_appears_verbatim_on_login_even_with_embedded_product(issued, client, settings, language, ending):
    from apps.ui_zh.middleware import brand_text

    name = settings.SHIPPED_BRAND_NAME + ending
    assert client.post("/setup/", {"code": issued}).status_code == 302
    assert client.post("/setup/", form(site_name=name)).status_code == 302
    client.cookies["ui_lang"] = language
    response = client.get("/accounts/login/")
    assert response.status_code == 200
    page = response.content.decode()
    assert f'alt="{name}"' in page
    assert f" · {name}</title>" in page
    assert name + ending not in page
    both = name + " / " + settings.SHIPPED_BRAND_NAME
    assert brand_text(both) == name + " / " + name
    assert brand_text(brand_text(both)) == brand_text(both)


@pytest.mark.parametrize("audience", ["internal", "client"])
@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("caption", ["First run", "QX42 · First run & QX43", "QX44"])
@override_settings(STUDIO_SELF_HOSTED=False)
def test_setup_labels_do_not_change_approval_copy(client, org_owner, organization, audience, language, caption):
    """An installation label isn't a translation instruction for an author's copy."""
    import re
    from html import unescape

    from django.urls import reverse
    from django.utils import timezone

    from apps.composer.models import PlatformPost, Post
    from apps.members.models import WorkspaceMembership
    from apps.social_accounts.models import SocialAccount
    from apps.workspaces.models import Workspace

    workspace = Workspace.objects.create(organization=organization, name="Review Lab")
    reviewer = org_owner
    if audience == "client":
        reviewer = User.objects.create_user(email="visitor@example.com", tos_accepted_at=timezone.now())
    WorkspaceMembership.objects.create(
        workspace=workspace, user=reviewer, workspace_role="client" if audience == "client" else "manager"
    )
    author = User.objects.create_user(email="writer@example.com", tos_accepted_at=timezone.now())
    WorkspaceMembership.objects.create(workspace=workspace, user=author, workspace_role="contributor")
    account = SocialAccount.objects.create(
        workspace=workspace,
        platform="linkedin_personal",
        account_platform_id="local-approval",
        account_name="Local",
        connection_status="connected",
    )
    post = Post.objects.create(workspace=workspace, author=author, caption=caption)
    status = "pending_client" if audience == "client" else "pending_review"
    row = PlatformPost.objects.create(post=post, social_account=account, status=status, platform_specific_caption=None)
    client.force_login(reviewer)
    client.cookies["ui_lang"] = language
    if audience == "client":
        session = client.session
        session["is_portal_session"] = True
        session["portal_workspace_id"] = str(workspace.pk)
        session.save()
        response = client.get(reverse("client_portal:approval_queue"))
        template, marker = "client_portal/_client_card.html", "line-clamp-3"
    else:
        response = client.get(
            reverse("calendar:calendar", kwargs={"workspace_id": workspace.pk}),
            {"mode": "list", "tab": "approvals", "channel": str(account.pk), "approval_status": status},
        )
        template, marker = "approvals/partials/_approval_row.html", "whitespace-pre-wrap mb-3"
    assert response.status_code == 200
    assert template in {t.name for t in response.templates}
    row.refresh_from_db()
    assert row.status == status and row.platform_specific_caption is None and row.effective_caption == caption
    (visible,) = re.findall(rf"<p\b[^>]*{marker}[^>]*>([^<]*)</p>", response.content.decode())
    assert unescape(visible) == row.effective_caption
