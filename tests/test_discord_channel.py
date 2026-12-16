"""Discord Studio acceptance tests. Never contact Discord."""

import base64
import hashlib
import json
import secrets
import uuid
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.members.models import OrgMembership, WorkspaceMembership
from apps.publisher.tasks import run_publish_cycle
from apps.social_accounts.models import DiscordDelivery, DiscordFlow, DiscordGrant, PlatformVisibility, SocialAccount
from apps.social_accounts.tasks import check_social_account_health
from apps.workspaces.models import Workspace

APP = "1" * 18
GUILD = "2" * 18
CHANNEL = "3" * 18
HOOK = "4" * 18
MESSAGE = "5" * 18
ORIGIN = "https://studio.example.com"
CALLBACK = "/social-accounts/callback/discord/"


@pytest.fixture
def ws(client, org_owner, organization, settings):
    settings.APP_URL = ORIGIN
    settings.STUDIO_DISCORD_CLIENT_ID = APP
    settings.STUDIO_DISCORD_ENABLED = True
    space = Workspace.objects.create(organization=organization, name="My workspace")
    WorkspaceMembership.objects.create(workspace=space, user=org_owner, workspace_role="owner")
    client.force_login(org_owner)
    return space


def route(name, ws, *ids):
    return reverse("social_accounts:" + name, args=[ws.pk, *ids])


def launch(client, ws, acct=None):
    result = client.post(
        route("reconnect", ws, acct.pk) if acct else route("connect", ws), {"platform": "discord"}, secure=True
    )
    assert result.status_code == 302
    dest = urlsplit(result.url)
    assert dest.hostname == "discord.com" and dest.scheme == "https"
    args = parse_qs(dest.query)
    assert args["redirect_uri"] == [ORIGIN + CALLBACK]
    assert args["scope"] == ["webhook.incoming"] and args["code_challenge_method"] == ["S256"]
    assert args["client_id"] == [APP] and args["response_type"] == ["code"]
    assert "client_secret" not in args and "code_verifier" not in args
    return {k: v[0] for k, v in args.items()}


def test_channel_entry_and_proof(client, ws, settings):
    url = route("connect", ws)
    assert b'value="discord"' in client.get(url, secure=True).content
    a, b = launch(client, ws), launch(client, ws)
    assert len(a["state"]) >= 43 and len(a["code_challenge"]) == 43
    assert a["state"] != b["state"] and a["code_challenge"] != b["code_challenge"]
    settings.STUDIO_DISCORD_ENABLED = False
    assert b'value="discord"' not in client.get(url, secure=True).content
    assert not SocialAccount.objects.filter(platform="discord").exists()


@pytest.mark.parametrize("reason", ["disabled", "hidden", "client", "http", "debug"])
def test_fail_closed(client, ws, settings, reason):
    if reason == "disabled":
        settings.STUDIO_DISCORD_ENABLED = False
    if reason == "hidden":
        PlatformVisibility.objects.update_or_create(platform="discord", defaults={"is_visible": False})
    if reason == "client":
        settings.STUDIO_DISCORD_CLIENT_ID = ""
    if reason == "http":
        settings.APP_URL = "http://studio.example.com"
    if reason == "debug":
        settings.DEBUG = True
    url = route("connect", ws)
    assert b'value="discord"' not in client.get(url, secure=True).content
    assert (
        not client.post(url, {"platform": "discord"}, secure=True).get("Location", "").startswith("https://discord.com")
    )


class Wire:
    def __init__(self):
        self.secret = secrets.token_urlsafe(50)
        self.hook = dict(type=1, id=HOOK, guild_id=GUILD, channel_id=CHANNEL, application_id=APP, token=self.secret)
        self.token = {"scope": "", "webhook": self.hook.copy()}
        self.result = dict(id=MESSAGE, channel_id=CHANNEL, webhook_id=HOOK)
        self.calls = []
        self.failure = {}

    def __call__(self, host, **kwargs):
        assert host == "discord.com" and kwargs["timeout"] > 0
        return self

    def request(self, method, path, body=None, headers=None):
        assert self.secret not in repr(headers)
        if path == "/api/oauth2/token" and method == "POST":
            kind = "exchange"
        else:
            expected = f"/api/v10/webhooks/{self.hook['id']}/{self.secret}"
            if not path.startswith(expected):
                raise AssertionError("Not the authorized endpoint")
            suffix = path[len(expected) :]
            kind = {("GET", ""): "verify", ("POST", "?wait=true"): "send", ("GET", "/messages/" + MESSAGE): "read"}[
                (method, suffix)
            ]
        self.calls.append((kind, body, headers))

    def getresponse(self):
        kind = self.calls[-1][0]
        self.status, data = self.failure.get(
            kind, (200, {"exchange": self.token, "verify": self.hook, "send": self.result, "read": self.result}[kind])
        )
        if isinstance(data, Exception):
            raise data
        self.raw = json.dumps(data).encode() if not isinstance(data, bytes) else data
        return self

    def read(self, *args):
        return self.raw

    def getheader(self, key, *args):
        return None

    def close(self):
        pass

    @property
    def ops(self):
        return [x[0] for x in self.calls]


@pytest.fixture
def wire():
    w = Wire()
    with patch("http.client.HTTPSConnection", w):
        yield w


def finish(client, args, **changes):
    params = dict(state=args["state"], code=secrets.token_urlsafe(24), iss="https://discord.com", guild_id=GUILD)
    params.update(changes)
    return client.get(CALLBACK, params, HTTP_HOST="studio.example.com", secure=True)


def test_pair_once(client, ws, wire, caplog):
    auth = launch(client, ws)
    flow = DiscordFlow.objects.get()
    assert flow.state_hash != auth["state"]
    response = finish(client, auth)
    assert response.status_code == 302 and response.url == route("list", ws)
    assert wire.ops == ["exchange", "verify"]
    fields = parse_qs(wire.calls[0][1].decode())
    proof = fields["code_verifier"][0]
    assert fields["grant_type"] == ["authorization_code"] and fields["redirect_uri"] == [ORIGIN + CALLBACK]
    assert (
        "client_secret" not in fields
        and base64.urlsafe_b64encode(hashlib.sha256(proof.encode()).digest()).decode().rstrip("=")
        == auth["code_challenge"]
    )
    account = ws.social_accounts.get()
    assert account.account_platform_id == CHANNEL and not account.oauth_access_token
    grant = DiscordGrant.objects.get(account=account)
    assert grant.hook_token == wire.secret
    with connection.cursor() as c:
        c.execute("select hook_token from social_accounts_discordgrant")
        assert wire.secret not in c.fetchone()[0]
    page = client.get(response.url, secure=True).content.decode()
    assert GUILD in page and CHANNEL in page
    for item in (wire.secret, proof, auth["state"], fields["code"][0], "/webhooks/"):
        assert item not in page + caplog.text + str(response.headers)
    assert response["Referrer-Policy"] == "no-referrer" and "no-store" in response["Cache-Control"]
    finish(client, auth)
    assert wire.ops == ["exchange", "verify"] and ws.social_accounts.count() == 1
    assert not DiscordFlow.objects.exclude(verifier=None).exists()


@pytest.mark.parametrize(
    "reason",
    [
        "session",
        "actor",
        "org",
        "archived",
        "permission",
        "expired",
        "issuer",
        "guild",
        "state",
        "duplicate",
        "denied",
        "hidden",
        "disabled",
        "changed_client",
        "deletion",
    ],
)
def test_callback_closed(client, ws, wire, user, reason, settings):
    args = launch(client, ws)
    kw = {}
    if reason == "session":
        client.logout()
        client.force_login(user)
    if reason == "actor":
        client.logout()
    if reason == "org":
        OrgMembership.objects.filter(user=user).delete()
    if reason == "archived":
        ws.is_archived = True
        ws.save()
    if reason == "permission":
        ws.memberships.update(workspace_role="editor")
    if reason == "expired":
        DiscordFlow.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    if reason == "issuer":
        kw["iss"] = "https://example.com"
    if reason == "guild":
        kw["guild_id"] = "bad"
    if reason == "state":
        kw["state"] = secrets.token_urlsafe(32)
    if reason == "duplicate":
        kw["state"] = [args["state"]] * 2
    if reason == "denied":
        kw.update(error="denied", error_description=wire.secret)
    if reason == "hidden":
        PlatformVisibility.objects.update_or_create(platform="discord", defaults={"is_visible": False})
    if reason == "disabled":
        settings.STUDIO_DISCORD_ENABLED = False
    if reason == "changed_client":
        settings.STUDIO_DISCORD_CLIENT_ID = "7" * 18
    if reason == "deletion":
        ws.organization.deletion_requested_at = timezone.now()
        ws.organization.save()
    result = finish(client, args, **kw)
    assert not wire.ops and not DiscordGrant.objects.exists() and not ws.social_accounts.exists()
    assert result.status_code in (302, 400, 403, 404) and not result.get("Location", "").startswith(
        "https://discord.com"
    )
    assert all(
        x not in str(result.headers) + result.content.decode()
        for x in (args["state"], wire.secret, "?code=", "?state=")
    )


@pytest.mark.parametrize("side", ["exchange", "verify"])
@pytest.mark.parametrize("field", ["channel_id", "guild_id", "type", "application_id", "id", "token"])
def test_reject_wrong_target(client, ws, wire, side, field):
    target = wire.hook if side == "verify" else wire.token["webhook"]
    target[field] = 2 if field == "type" else "8" * 18
    finish(client, launch(client, ws))
    assert not DiscordGrant.objects.exists() and not ws.social_accounts.exists()
    assert not DiscordFlow.objects.exclude(verifier=None).exists()


@pytest.fixture
def bound(client, ws, wire):
    assert finish(client, launch(client, ws)).status_code == 302
    acct = ws.social_accounts.get()
    wire.calls.clear()
    return acct


def form(client, bound):
    url = route("discord_publish", bound.workspace, bound.pk)
    res = client.get(url, secure=True)
    assert res.status_code == 200 and CHANNEL in res.content.decode()
    return url, dict(ticket=res.context["ticket"], caption="Update @everyone <@123>", action="now")


def submit(client, bound, **changes):
    url, data = form(client, bound)
    data.update(changes)
    return client.post(url, data, secure=True)


def cycle():
    with patch("apps.publisher.engine.PublishEngine.poll_and_publish", return_value=0):
        run_publish_cycle.now()


def test_channel_is_independent(client, bound, ws, wire):
    url, data = form(client, bound)
    assert client.post(url, data, secure=True).status_code == 302
    assert client.post(url, data, secure=True).status_code in (302, 409)
    assert not wire.ops and DiscordDelivery.objects.count() == 1
    cycle()
    cycle()
    job = DiscordDelivery.objects.get()
    assert job.status == "published" and job.message_id == MESSAGE and job.read_back
    assert wire.ops == ["verify", "send", "read"]
    body = json.loads(wire.calls[1][1])
    assert body == {"content": data["caption"], "allowed_mentions": {"parse": []}, "tts": False}
    assert client.post(url, data, secure=True).status_code in (302, 409)
    assert DiscordDelivery.objects.count() == 1 and not ws.posts.exists()
    page = client.get(url, secure=True).content.decode()
    assert "Published" in page and MESSAGE in page and wire.secret not in page


def test_two_forms_and_delayed_send(client, bound, wire):
    url, one = form(client, bound)
    _, two = form(client, bound)
    assert one["ticket"] != two["ticket"]
    future = timezone.now() + timedelta(days=1)
    one.update(
        action="schedule",
        when=future.strftime("%Y-%m-%dT%H:%M"),
        attachment=SimpleUploadedFile("info.txt", b"one file"),
    )
    assert client.post(url, one, secure=True).status_code == 302
    assert client.post(url, two, secure=True).status_code == 302
    cycle()
    assert wire.ops == ["verify", "send", "read"] and not DiscordDelivery.objects.get(status="published").size
    job = DiscordDelivery.objects.get(status="scheduled")
    assert bytes(job.attachment) == b"one file"
    assert job.due_at == future.replace(second=0, microsecond=0)
    DiscordDelivery.objects.filter(pk=job.pk).update(due_at=timezone.now() - timedelta(seconds=2))
    cycle()
    assert wire.ops.count("send") == 2 and b"one file" in wire.calls[4][1]
    job.refresh_from_db()
    assert job.status == "published" and not job.attachment


@pytest.mark.parametrize("kind", ["jpg", "mp4", "pdf", "txt"])
def test_file(client, bound, wire, kind):
    blob = BytesIO()
    Image.new("RGB", (40, 24)).save(blob, "JPEG")
    payload = {
        "jpg": blob.getvalue(),
        "txt": "双语文本".encode(),
        "mp4": bytes.fromhex("000000186674797069736f6d") + b"x" * 40,
        "pdf": b"%PDF-1.5 file",
    }[kind]
    res = submit(
        client,
        bound,
        attachment=SimpleUploadedFile("article." + kind, payload),
        caption="" if kind == "txt" else "Image",
    )
    assert res.status_code == 302
    cycle()
    assert wire.ops == ["verify", "send", "read"]
    _, body, headers = wire.calls[1]
    assert headers["Content-Type"].startswith("multipart/form-data;")
    assert all(x in body for x in (b"payload_json", b"files[0]", payload, b"allowed_mentions", b"parse"))
    assert not DiscordDelivery.objects.get().attachment


@pytest.mark.parametrize(
    "reason",
    [
        "wrong_session",
        "wrong_target",
        "tampered",
        "approval",
        "role",
        "upload",
        "many",
        "unsupported",
        "over",
        "empty",
        "past",
        "action",
        "quota",
        "large",
        "long",
        "missing_date",
        "duplicate_field",
    ],
)
def test_invalid_form_never_creates_job(client, ws, bound, wire, settings, reason):
    url, data = form(client, bound)
    if reason == "wrong_session":
        client.logout()
        client.force_login(ws.memberships.get().user)
    if reason == "wrong_target":
        url = route("discord_publish", ws, uuid.uuid4())
    if reason == "tampered":
        data["ticket"] += "x"
    if reason == "approval":
        ws.approval_workflow_mode = "required_internal_and_client"
        ws.save()
    if reason == "role":
        ws.memberships.update(workspace_role="contributor")
    if reason == "upload":
        from apps.members.models import CustomRole

        ws.memberships.update(
            custom_role=CustomRole.objects.create(
                organization=ws.organization,
                name="No uploads",
                permissions={"publish_directly": True, "create_posts": True},
            )
        )
        data["attachment"] = SimpleUploadedFile("info.txt", b"note")
    if reason == "many":
        data["attachment"] = [SimpleUploadedFile("file.txt", b"content") for _ in range(2)]
    if reason == "unsupported":
        data["attachment"] = SimpleUploadedFile("a.html", b"<script>x</script>")
    if reason == "over":
        data["caption"] = "x" * 2001
    if reason == "empty":
        data["caption"] = "  "
    if reason == "past":
        data.update(action="schedule", when="2000-01-01T00:00")
    if reason == "action":
        data["action"] = "other"
    if reason == "quota":
        settings.STORAGE_QUOTA_ENABLED = True
        data["attachment"] = SimpleUploadedFile("a.txt", b"quota")
    if reason == "large":
        data["attachment"] = SimpleUploadedFile("a.txt", b"a" * (10 * 1024 * 1024 + 1))
    if reason == "long":
        data["caption"] = "😄" * 1001
    if reason == "missing_date":
        data["action"] = "schedule"
    if reason == "duplicate_field":
        data["action"] = ["schedule", "now"]
    with patch("apps.media_library.quotas.used_storage_bytes", return_value=2**60 if reason == "quota" else 0):
        assert client.post(url, data, secure=True).status_code in (400, 403, 404, 409, 413)
    assert not wire.ops and not DiscordDelivery.objects.exists()


@pytest.mark.parametrize("stage", ["verify", "send"])
@pytest.mark.parametrize("status", [403, 404, 429, 500, 204, 0, 400])
def test_failure_policy(client, bound, wire, stage, status, caplog):
    assert submit(client, bound).status_code == 302
    wire.failure[stage] = (
        status,
        {"message": wire.secret, "retry_after": 67.4} if status else TimeoutError(wire.secret),
    )
    cycle()
    cycle()
    job = DiscordDelivery.objects.get()
    bound.refresh_from_db()
    assert (
        wire.secret
        not in caplog.text
        + client.get(route("discord_publish", bound.workspace, bound.pk), secure=True).content.decode()
    )
    assert wire.ops.count("send") == int(stage == "send")
    if status in (403, 404):
        assert bound.needs_reconnect and job.status == "revoked"
    elif status == 429:
        assert (
            job.status == "scheduled"
            and job.retry_at > timezone.now() + timedelta(seconds=60)
            and not bound.needs_reconnect
        )
        DiscordDelivery.objects.update(retry_at=timezone.now())
        DiscordGrant.objects.update(retry_at=timezone.now())
        wire.failure.clear()
        cycle()
        job.refresh_from_db()
        assert job.status == "published"
    elif status == 400:
        assert job.status == "rejected"
    elif stage == "send":
        assert job.status == "unknown" and not job.message_id
    else:
        assert not bound.needs_reconnect and job.status == "unavailable"


@pytest.mark.parametrize(
    "what",
    ["read", "receipt", "expired", "role", "archived", "approval", "hidden", "changed", "stale", "disabled", "cancel"],
)
def test_last_mile(client, bound, ws, wire, settings, what):
    assert submit(client, bound).status_code == 302
    job = DiscordDelivery.objects.get()
    if what == "read":
        wire.failure["read"] = (503, {})
    if what == "receipt":
        wire.result["channel_id"] = "8" * 18
    if what == "expired":
        wire.hook["channel_id"] = "8" * 18
    if what == "role":
        ws.memberships.update(workspace_role="editor")
    if what == "archived":
        ws.is_archived = True
        ws.save()
    if what == "approval":
        ws.approval_workflow_mode = "required_internal"
        ws.save()
    if what == "hidden":
        PlatformVisibility.objects.update_or_create(platform="discord", defaults={"is_visible": False})
    if what == "changed":
        DiscordGrant.objects.update(generation=uuid.uuid4())
    if what == "stale":
        DiscordDelivery.objects.update(status="sending", claimed_at=timezone.now() - timedelta(minutes=20))
    if what == "disabled":
        settings.STUDIO_DISCORD_ENABLED = False
    if what == "cancel":
        assert client.post(route("discord_cancel", ws, bound.pk, job.pk), secure=True).status_code == 302
    cycle()
    cycle()
    job.refresh_from_db()
    assert wire.ops.count("send") == int(what in ("read", "receipt"))
    if what == "read":
        assert job.status == "published" and job.message_id and not job.read_back
    if what in ("receipt", "stale"):
        assert job.status == "unknown"
    if what == "cancel":
        assert job.status == "cancelled"


@pytest.mark.parametrize("mode", ["active", "revoked", "offline", "limited", "disabled"])
def test_health(client, ws, bound, wire, mode, settings):
    submit(client, bound)
    if mode == "revoked":
        wire.failure["verify"] = (404, {})
    if mode == "offline":
        wire.failure["verify"] = (503, {})
    if mode == "limited":
        wire.failure["verify"] = (429, {"retry_after": 15})
    if mode == "disabled":
        settings.STUDIO_DISCORD_ENABLED = False
    check_social_account_health.now(str(bound.pk))
    bound.refresh_from_db()
    assert wire.ops == ([] if mode == "disabled" else ["verify"])
    assert bound.needs_reconnect == (mode == "revoked")
    assert DiscordDelivery.objects.get().status == ("revoked" if mode == "revoked" else "scheduled")


def test_reconnect_disconnect(client, ws, wire, bound):
    assert submit(client, bound).status_code == 302
    stale = launch(client, ws, bound)
    res = client.post(route("disconnect", ws, bound.pk), secure=True)
    assert res.status_code == 302 and not wire.ops
    bound.refresh_from_db()
    assert bound.connection_status == "disconnected" and not bound.discordgrant.hook_token
    finish(client, stale)
    cycle()
    assert not wire.ops and DiscordDelivery.objects.get().status == "cancelled"
    finish(client, launch(client, ws, bound))
    bound.refresh_from_db()
    assert not bound.needs_reconnect and ws.social_accounts.count() == 1
    first = bound.discordgrant.generation
    wire.hook["channel_id"] = wire.token["webhook"]["channel_id"] = "7" * 18
    finish(client, launch(client, ws, bound))
    bound.refresh_from_db()
    assert bound.discordgrant.generation == first and ws.social_accounts.count() == 1


def test_no_cross_workspace(client, ws, wire, bound, user, organization):
    sibling = Workspace.objects.create(organization=organization, name="Sibling")
    WorkspaceMembership.objects.create(user=user, workspace=sibling, workspace_role="owner")
    _, data = form(client, bound)
    assert client.post(route("discord_publish", sibling, bound.pk), data, secure=True).status_code == 404
    assert not DiscordDelivery.objects.exists()
    client.get(route("list", sibling), secure=True)
    assert not wire.ops and not sibling.social_accounts.exists()


@pytest.mark.parametrize("language", ["en", "zh"])
def test_actual_navigation(client, bound, ws, language, wire):
    client.cookies["ui_lang"] = language
    path = route("discord_publish", ws, bound.pk)
    for url in (route("detail", ws, bound.pk), route("list", ws), reverse("composer:compose", args=[ws.pk])):
        page = client.get(url, secure=True)
        assert page.status_code == 200 and path in page.content.decode()
    scoped = client.get(reverse("composer:compose", args=[ws.pk]), {"account": str(bound.pk)}, secure=True)
    assert scoped.status_code == 302 and scoped.url == path
    mixed = client.post(
        reverse("composer:save_post", args=[ws.pk]),
        {"selected_accounts": str(bound.pk), "caption": "Should not enter normal queue", "action": "publish_now"},
        secure=True,
    )
    assert mixed.status_code == 400 and not ws.posts.exists()
    if language == "zh":
        assert "请使用 Discord 频道编辑器" in mixed.content.decode()
    assert not wire.ops


@pytest.mark.parametrize(
    "what",
    [
        "unknown_scope",
        "invalid_token",
        "wrong_origin",
        "revoke_during_exchange",
        "changed_app",
        "missing_field",
        "user_changed",
        "stale_form",
        "wrong_workspace",
        "hidden",
        "untrusted_code",
        "url_ignored",
    ],
)
def test_secondary_boundary(client, ws, wire, settings, user, what):
    other = Workspace.objects.create(name="Elsewhere", organization=ws.organization)
    WorkspaceMembership.objects.create(workspace=other, user=user, workspace_role="owner")
    auth = launch(client, ws)
    if what == "unknown_scope":
        wire.token["scope"] = "guilds"
    if what == "invalid_token":
        wire.token["webhook"]["token"] = "./invalid"
    if what == "wrong_origin":
        res = client.get(
            CALLBACK, dict(code="unused", state=auth["state"], iss="https://discord.com", guild_id=GUILD), secure=True
        )
        assert not wire.ops and not DiscordGrant.objects.exists() and auth["state"] not in str(res.headers)
        return
    if what == "missing_field":
        wire.token["webhook"].pop("application_id")
    if what == "changed_app":
        settings.STUDIO_DISCORD_CLIENT_ID = "6" * 18
    if what == "hidden":
        PlatformVisibility.objects.update_or_create(platform="discord", defaults={"is_visible": False})
    if what == "user_changed":
        other_user = type(user).objects.create_user(email="other@example.com", tos_accepted_at=timezone.now())
        client.force_login(other_user)
    if what == "untrusted_code":
        finish(client, auth, code="wrong\r\n")
        assert not wire.ops and not DiscordGrant.objects.exists()
        return
    if what == "revoke_during_exchange":
        orig = wire.getresponse

        def change():
            ws.memberships.update(workspace_role="editor")
            return orig()

        wire.getresponse = change
    if what == "url_ignored":
        wire.token["webhook"]["url"] = "https://example.com/never"
    client.get(route("list", other), secure=True)
    finish(client, auth)
    if what in ("url_ignored", "wrong_workspace", "stale_form"):
        assert not other.social_accounts.exists() and ws.social_accounts.count() == 1
        if what == "stale_form":
            bound = ws.social_accounts.get()
            url, data = form(client, bound)
            finish(client, launch(client, ws, bound))
            assert client.post(url, data, secure=True).status_code == 403 and not DiscordDelivery.objects.exists()
    else:
        assert not DiscordGrant.objects.exists()


def test_prevent_duplicate_after_malformed_receipt(client, bound, wire):
    url, data = form(client, bound)
    wire.failure["send"] = (200, b"truncated")
    client.post(url, data, secure=True)
    cycle()
    client.post(url, data, secure=True)
    cycle()
    assert wire.ops.count("send") == 1 and DiscordDelivery.objects.get().status == "unknown"


def test_rate_limits_stop_and_do_not_revoke(client, bound, wire):
    submit(client, bound)
    wire.failure["send"] = (429, {"retry_after": 2.4})
    for _ in range(6):
        DiscordGrant.objects.update(retry_at=None)
        DiscordDelivery.objects.update(retry_at=None)
        cycle()
    bound.refresh_from_db()
    assert (
        not bound.needs_reconnect and wire.ops.count("send") == 4 and DiscordDelivery.objects.get().status == "limited"
    )


def test_csrf_and_privacy(ws, user, wire):
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(user)
    assert browser.post(route("connect", ws), {"platform": "discord"}, secure=True).status_code == 403
    res = browser.get(
        CALLBACK,
        {"code": wire.secret, "error_description": wire.secret},
        secure=True,
        HTTP_HOST="studio.example.com",
        RAW_URI=CALLBACK + "?" + wire.secret,
    )
    assert all(
        wire.secret not in str(res.wsgi_request.META.get(key, "")) for key in ("QUERY_STRING", "RAW_URI", "REQUEST_URI")
    )
    assert wire.secret not in res.wsgi_request.get_full_path() + str(res.headers) and not wire.ops


def test_anonymous_callback_is_clean(client, ws, wire):
    auth = launch(client, ws)
    client.logout()
    res = finish(client, auth)
    assert res.status_code == 302 and "?" not in res.url and not wire.ops


def test_stop_after_permission_changes_for_binding_manager(client, ws, user, wire, bound):
    writer = type(user).objects.create_user(email="writer@example.com", tos_accepted_at=timezone.now())
    OrgMembership.objects.create(user=writer, organization=ws.organization, org_role="member")
    WorkspaceMembership.objects.create(user=writer, workspace=ws, workspace_role="manager")
    client.force_login(writer)
    submit(client, bound)
    ws.memberships.filter(user=user).update(workspace_role="editor")
    cycle()
    assert not wire.ops and DiscordDelivery.objects.get().status == "blocked"


def test_cleared_file_does_not_become_text(client, bound, wire):
    submit(client, bound, attachment=SimpleUploadedFile("a.txt", b"abcd"))
    DiscordDelivery.objects.update(attachment=b"")
    cycle()
    assert not wire.ops and DiscordDelivery.objects.get().status == "rejected"


def test_disconnected_user_cannot_rebind_via_prior_connect(client, bound, ws, wire):
    auth = launch(client, ws)
    client.post(route("disconnect", ws, bound.pk), secure=True)
    finish(client, auth)
    bound.refresh_from_db()
    assert bound.connection_status == "disconnected" and not bound.discordgrant.hook_token


def test_daylight_saving_boundaries(client, bound, ws, wire):
    ws.timezone = "America/New_York"
    ws.save()
    for stamp in ("2030-03-10T02:30", "2030-11-03T01:30"):
        assert submit(client, bound, action="schedule", when=stamp).status_code == 400
    assert not wire.ops and not DiscordDelivery.objects.exists()


@pytest.mark.parametrize("screen", ["connect", "list", "detail", "sidebar", "expired"])
def test_active_channel_csp(client, ws, bound, wire, settings, screen):
    settings.CSP_REPORT_ONLY = False
    if screen in {"sidebar", "expired"}:
        from apps.social_accounts.error_messages import RECONNECT_MESSAGE

        SocialAccount.objects.filter(pk=bound.pk).update(connection_status="error", last_error=RECONNECT_MESSAGE)
    path = {
        "connect": route("connect", ws),
        "list": route("list", ws),
        "detail": route("detail", ws, bound.pk),
        "sidebar": reverse("composer:compose", args=[ws.pk]),
        "expired": route("list", ws) + "?health=expired",
    }[screen]
    page = client.get(path, secure=True)
    assert page.status_code == 200
    expected = route("connect", ws) if screen == "connect" else route("reconnect", ws, bound.pk)
    assert expected in page.content.decode()

    def policy(response):
        return next(
            v.split()[1:]
            for v in response["Content-Security-Policy"].split(";")
            if v.strip().startswith("form-action ")
        )

    assert set(policy(page)) == set(settings.CSP_FORM_ACTION) | {"https://discord.com"}
    assert "https:" not in policy(page) and "*" not in policy(page)
    settings.STUDIO_DISCORD_ENABLED = False
    assert "https://discord.com" not in policy(client.get(path, secure=True))
    assert not wire.ops


@pytest.mark.parametrize("status", [403, 404, 429, 503])
def test_expiry_visible_in_summary(client, ws, bound, wire, status):
    wire.failure["verify"] = (status, {"retry_after": 90})
    check_social_account_health.now(str(bound.pk))
    expected = status in (403, 404)
    assert SocialAccount.expired_connections(ws.pk).filter(pk=bound.pk).exists() == expected
    page = client.get(route("list", ws), {"health": "expired", "source": "discord"}, secure=True)
    assert page.status_code == 200 and page.context["expired_count"] == int(expected)
    assert ('data-auth-source="discord"' in page.content.decode()) == expected


@pytest.mark.parametrize(
    "edit,manage,ok", [(False, True, False), (False, False, False), (True, False, True), (True, True, True)]
)
def test_other_author_cancel_uses_edit_right(client, ws, user, wire, bound, edit, manage, ok):
    from apps.members.models import CustomRole

    assert submit(client, bound).status_code == 302
    job = DiscordDelivery.objects.get()
    member = type(user).objects.create_user(email="reviewer@example.com", tos_accepted_at=timezone.now())
    OrgMembership.objects.create(user=member, organization=ws.organization, org_role="member")
    role = CustomRole.objects.create(
        organization=ws.organization,
        name="Scoped",
        permissions={"create_posts": True, "manage_social_accounts": manage, "edit_others_posts": edit},
    )
    WorkspaceMembership.objects.create(user=member, workspace=ws, custom_role=role)
    client.force_login(member)
    url = route("discord_cancel", ws, bound.pk, job.pk)
    before = client.get(route("discord_publish", ws, bound.pk), secure=True)
    response = client.post(url, secure=True)
    job.refresh_from_db()
    assert response.status_code == (302 if ok else 403)
    assert job.status == ("cancelled" if ok else "scheduled")
    assert (url in before.content.decode()) == ok and not wire.ops


@pytest.mark.parametrize("how", ["logout", "expiry", "rotation"])
def test_recheck_live_session_at_commit(client, ws, wire, how, user):
    from django.contrib.sessions.models import Session

    auth = launch(client, ws)
    session_key = client.session.session_key
    original = wire.getresponse

    def revoke():
        if wire.ops[-1] == "verify":
            if how == "logout":
                Session.objects.filter(pk=session_key).delete()
            elif how == "expiry":
                Session.objects.filter(pk=session_key).update(expire_date=timezone.now() - timedelta(seconds=1))
            else:
                user.set_unusable_password()
                user.save(update_fields=["password"])
        return original()

    wire.getresponse = revoke
    result = finish(client, auth)
    assert wire.ops == ["exchange", "verify"] and result.status_code in (302, 400, 403)
    assert not DiscordGrant.objects.exists() and not ws.social_accounts.exists()
    assert auth["state"] not in str(result.headers) + result.content.decode()
    if how in ("logout", "expiry"):
        assert not Session.objects.filter(pk=session_key, expire_date__gt=timezone.now()).exists()


@pytest.mark.parametrize("origin", ["verify", "send", "read", "health", "exchange"])
@pytest.mark.parametrize("source", ["json", "scope", "global"])
def test_global_pause_all_operations(client, ws, bound, wire, origin, source):
    before = launch(client, ws, bound)
    old = bound.discordgrant.generation
    kind = "verify" if origin == "health" else origin
    wire.getheader = lambda name, *args: {
        "X-RateLimit-Scope": "global" if source == "scope" else None,
        "X-RateLimit-Global": "true" if source == "global" else None,
        "Retry-After": "80",
    }.get(name)
    wire.failure[kind] = (429, {"global": source == "json", "retry_after": 65.4})
    if origin == "health":
        check_social_account_health.now(str(bound.pk))
    elif origin == "exchange":
        finish(client, launch(client, ws, bound))
    else:
        submit(client, bound)
        cycle()
    assert wire.ops[-1] == kind
    wire.failure.clear()
    wire.calls.clear()
    finish(client, before)
    check_social_account_health.now(str(bound.pk))
    assert submit(client, bound, caption="new work").status_code == 302
    cycle()
    assert not wire.ops
    assert DiscordDelivery.objects.get(caption="new work").status == "scheduled"
    assert DiscordGrant.objects.get().generation == old
    from apps.social_accounts.models import DiscordCooldown

    assert DiscordCooldown.objects.get().retry_at > timezone.now() + timedelta(seconds=75)
    DiscordCooldown.objects.update(retry_at=timezone.now() - timedelta(seconds=1))
    DiscordGrant.objects.update(retry_at=None)
    DiscordDelivery.objects.update(retry_at=None)
    cycle()
    assert wire.ops.count("send") == 1


def test_global_pause_survives_new_grant_row(client, ws, user, wire, bound):
    from apps.social_accounts import discord as oauth
    from providers.discord import LimitedError

    grant = bound.discordgrant
    oauth.pause(grant, LimitedError(50, True))
    acct = SocialAccount.objects.create(
        workspace=ws,
        platform="discord",
        account_name="New",
        account_platform_id="8" * 18,
        connection_status="connected",
    )
    DiscordGrant.objects.create(
        account=acct,
        workspace_id=ws.pk,
        organization_id=ws.organization_id,
        client_id=APP,
        connected_by=user,
        guild_id=GUILD,
        channel_id=acct.account_platform_id,
        hook_id="7" * 18,
        hook_token=secrets.token_urlsafe(48),
    )
    wire.hook.update(id="7" * 18, channel_id=acct.account_platform_id)
    check_social_account_health.now(str(acct.pk))
    assert not wire.ops
    assert oauth.global_until() > timezone.now() + timedelta(seconds=45)
    oauth.pause(grant, LimitedError(1, True))
    assert oauth.global_until() > timezone.now() + timedelta(seconds=45)
