"""X Studio acceptance tests. Never contact X."""

import base64
import hashlib
import json
import secrets
import uuid
from contextlib import closing
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DEFAULT_DB_ALIAS, connection, connections
from django.db.utils import ConnectionHandler
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.members.models import WorkspaceMembership
from apps.publisher.tasks import run_publish_cycle
from apps.social_accounts.models import PlatformVisibility, SocialAccount, XDelivery, XFlow, XGrant, XOutboundControl
from apps.social_accounts.tasks import check_social_account_health
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db(transaction=True)

APP = "1" * 18
OWNER = "2" * 18
MEDIA = "3" * 18
SCOPES = "tweet.read users.read tweet.write media offline.access"
MESSAGE = "5" * 18
ORIGIN = "https://studio.example.com"
CALLBACK = "/social-accounts/callback/x/"


def _commit_x_visibility(visible: bool) -> None:
    """Commit an out-of-band admin visibility toggle without locking the caller's transaction."""
    primary = connections[DEFAULT_DB_ALIAS].settings_dict
    options = {k: v for k, v in primary["OPTIONS"].items() if k != "pool"}
    config = {**primary, "OPTIONS": options, "AUTOCOMMIT": True, "CONN_MAX_AGE": 0}
    with closing(ConnectionHandler({DEFAULT_DB_ALIAS: config})[DEFAULT_DB_ALIAS]) as db, db.cursor() as cursor:
        cursor.execute(
            "UPDATE social_accounts_platform_visibility SET is_visible = %s WHERE platform = %s",
            [visible, "x"],
        )


@pytest.fixture(scope="module", autouse=True)
def _restore_x_control_migration_defaults(django_db_setup, django_db_blocker):
    """Restore 0031_x_outbound_control committed defaults after transactional flushes."""
    yield
    with django_db_blocker.unblock():
        PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": False})
        XOutboundControl.objects.update_or_create(pk=1, defaults={"pending": None})


@pytest.fixture
def ws(client, org_owner, organization, settings):
    settings.APP_URL = ORIGIN
    settings.STUDIO_X_CLIENT_ID = APP
    settings.STUDIO_X_ENABLED = True
    settings.STUDIO_X_ORGANIZATION_ID = str(organization.pk)
    settings.STUDIO_X_CLIENT_SECRET = secrets.token_urlsafe(38)
    PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": True})
    XOutboundControl.objects.update_or_create(pk=1, defaults={"pending": None})
    space = Workspace.objects.create(organization=organization, name="My workspace")
    WorkspaceMembership.objects.create(workspace=space, user=org_owner, workspace_role="owner")
    client.defaults["HTTP_HOST"] = "studio.example.com"
    client.force_login(org_owner)
    try:
        yield space
    finally:
        PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": False})
        XOutboundControl.objects.update_or_create(pk=1, defaults={"pending": None})


def route(name, ws, *ids):
    return reverse("social_accounts:" + name, args=[ws.pk, *ids])


def launch(client, ws, acct=None):
    result = client.post(
        route("reconnect", ws, acct.pk) if acct else route("connect", ws), {"platform": "x"}, secure=True
    )
    assert result.status_code == 302
    dest = urlsplit(result.url)
    assert dest.hostname == "x.com" and dest.scheme == "https"
    args = parse_qs(dest.query)
    assert args["redirect_uri"] == [ORIGIN + CALLBACK]
    assert dest.path == "/i/oauth2/authorize"
    assert args["scope"] == [SCOPES] and args["code_challenge_method"] == ["S256"]
    assert args["client_id"] == [APP] and args["response_type"] == ["code"]
    assert "client_secret" not in args and "code_verifier" not in args
    return {k: v[0] for k, v in args.items()}


def test_channel_entry_and_proof(client, ws, settings):
    url = route("connect", ws)
    assert b'value="x"' in client.get(url, secure=True).content
    a, b = launch(client, ws), launch(client, ws)
    assert len(a["state"]) >= 43 and len(a["code_challenge"]) == 43
    assert a["state"] != b["state"] and a["code_challenge"] != b["code_challenge"]
    settings.STUDIO_X_ENABLED = False
    assert b'value="x"' not in client.get(url, secure=True).content
    assert not SocialAccount.objects.filter(platform="x").exists()


@pytest.mark.parametrize("reason", ["disabled", "hidden", "client", "secret", "other_org", "http", "debug"])
def test_fail_closed(client, ws, settings, reason):
    if reason == "disabled":
        settings.STUDIO_X_ENABLED = False
    if reason == "hidden":
        PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": False})
    if reason == "client":
        settings.STUDIO_X_CLIENT_ID = ""
    if reason == "secret":
        settings.STUDIO_X_CLIENT_SECRET = ""
    if reason == "other_org":
        settings.STUDIO_X_ORGANIZATION_ID = str(uuid.uuid4())
    if reason == "http":
        settings.APP_URL = "http://studio.example.com"
    if reason == "debug":
        settings.DEBUG = True
    url = route("connect", ws)
    assert b'value="x"' not in client.get(url, secure=True).content
    assert not client.post(url, {"platform": "x"}, secure=True).get("Location", "").startswith("https://x.com")


def test_private_callback(client):
    response = client.get(CALLBACK, {"code": "not-a-code"}, secure=True)
    assert response.status_code == 404 and response["Referrer-Policy"] == "no-referrer"


class Wire:
    def __init__(self):
        self.calls = []
        self.access = secrets.token_urlsafe(36)
        self.refresh = secrets.token_urlsafe(40)
        self.rotated = secrets.token_urlsafe(40)
        self.next_access = secrets.token_urlsafe(36)
        self.states = ["pending", "succeeded"]
        self.owner = OWNER
        self.token = dict(
            access_token=self.access, refresh_token=self.refresh, token_type="bearer", scope=SCOPES, expires_in=7200
        )
        self.me = dict(id=OWNER, name="Studio QA", username="example_x")
        self.post = dict(id=MESSAGE)
        self.metrics = dict(
            id=MESSAGE,
            author_id=OWNER,
            public_metrics=dict(impression_count=6, like_count=2, retweet_count=0, reply_count=1, quote_count=0),
        )
        self.failure = {}
        self.after = lambda op: None
        self.headers = {}

    def __call__(self, host, timeout):
        assert host == "api.x.com" and 0 < timeout <= 15
        return self

    def request(self, method, path, body=None, headers=None):
        endpoint = urlsplit(path).path
        code = 200
        if endpoint == "/2/oauth2/token":
            assert method == "POST"
            if parse_qs(body.decode())["grant_type"] == ["authorization_code"]:
                op, value = "token", self.token
            else:
                op, value = "refresh", dict(self.token, access_token=self.next_access, refresh_token=self.rotated)
        elif (method, endpoint) == ("GET", "/2/users/me"):
            op, value = "me", dict(data=self.me)
        elif (method, path) == ("POST", "/2/tweets"):
            op, value, code = "post", dict(data=self.post), 201
        elif (method, endpoint) == ("GET", "/2/tweets/" + MESSAGE):
            op, value = "metrics", dict(data=self.metrics)
        elif (method, path) == ("POST", "/2/media/upload"):
            op, value = "image", dict(data=dict(id=MEDIA))
        elif (method, path) == ("POST", "/2/media/upload/initialize"):
            op, value = "init", dict(data=dict(id=MEDIA))
        elif (method, path) == ("POST", "/2/media/upload/" + MEDIA + "/append"):
            op, value, code = "chunk", {}, 204
        elif (method, path) == ("POST", "/2/media/upload/" + MEDIA + "/finalize") or (method, endpoint) == (
            "GET",
            "/2/media/upload",
        ):
            op = "final" if method == "POST" else "check"
            state = self.states.pop(0)
            value = dict(data=dict(id=MEDIA, processing_info=dict(state=state, check_after_secs=17)))
        else:
            raise AssertionError("Unexpected transport")
        self.calls.append((op, body, headers, path))
        self.status, self.body = self.failure.get(op, (code, value))
        self.after(op)

    def getresponse(self):
        if self.status == 0:
            raise TimeoutError(self.access)
        return self

    def getheader(self, k, default=None):
        return self.headers.get(k.lower(), default)

    def read(self, *a):
        return b"" if self.status == 204 else json.dumps(self.body).encode()

    def close(self):
        pass

    @property
    def ops(self):
        return [k[0] for k in self.calls]


@pytest.fixture
def wire():
    transport = Wire()
    with patch("http.client.HTTPSConnection", transport):
        yield transport


def finish(client, args, **changes):
    return client.get(
        CALLBACK, dict({"state": args["state"], "code": secrets.token_urlsafe(24)}, **changes), secure=True
    )


def test_once(client, ws, wire, settings, caplog):
    auth = launch(client, ws)
    flow = XFlow.objects.get()
    assert flow.pk != auth["state"] and flow.verifier
    with connection.cursor() as c:
        c.execute("select verifier from social_accounts_xflow")
        assert flow.verifier not in c.fetchone()[0]
    result = finish(client, auth)
    assert result.status_code == 302 and result.url == route("list", ws)
    assert wire.ops == ["token", "me"]
    fields = parse_qs(wire.calls[0][1].decode())
    assert fields["redirect_uri"] == [ORIGIN + CALLBACK]
    assert (
        base64.urlsafe_b64encode(hashlib.sha256(fields["code_verifier"][0].encode()).digest()).decode().rstrip("=")
        == auth["code_challenge"]
    )
    assert (
        wire.calls[0][2]["Authorization"]
        == "Basic " + base64.b64encode((APP + ":" + settings.STUDIO_X_CLIENT_SECRET).encode()).decode()
    )
    assert wire.calls[1][2]["Authorization"] == "Bearer " + wire.access
    grant = XGrant.objects.get()
    account = ws.social_accounts.get()
    assert (
        grant.access_token == wire.access
        and grant.refresh_token == wire.refresh
        and grant.remote_id == account.account_platform_id == OWNER
        and not account.oauth_access_token
    )
    with connection.cursor() as c:
        c.execute("select access_token,refresh_token from social_accounts_xgrant")
        a, b = c.fetchone()
        assert wire.access not in a and wire.refresh not in b
    assert finish(client, auth).url != route("list", ws) and len(wire.calls) == 2
    html = client.get(route("list", ws), secure=True).content.decode()
    assert all(
        k not in html + caplog.text + str(result.headers)
        for k in [wire.access, wire.refresh, flow.verifier, auth["state"], settings.STUDIO_X_CLIENT_SECRET]
    )


@pytest.mark.parametrize(
    "case",
    [
        "session",
        "expired",
        "state",
        "issuer",
        "user",
        "archived",
        "other_org",
        "role",
        "denied",
        "cross",
        "secret",
        "scope",
        "offline",
        "token",
        "id",
        "handle",
        "revoked",
        "logout",
        "rotated",
        "replay",
        "error",
    ],
)
def test_boundaries(client, ws, wire, user, settings, case):
    auth = launch(client, ws)
    extra = {}
    if case == "session":
        client.force_login(user)
        client.session.cycle_key()
        client.logout()
        client.force_login(user)
    if case == "expired":
        XFlow.objects.update(expires_at=timezone.now())
    if case == "state":
        extra["state"] = secrets.token_urlsafe(32)
    if case == "issuer":
        extra["iss"] = "https://example.com"
    if case == "user":
        XFlow.objects.update(actor=type(user).objects.create_user(email="other@example.com"))
    if case == "archived":
        Workspace.objects.filter(pk=ws.pk).update(is_archived=True)
    if case == "other_org":
        settings.STUDIO_X_ORGANIZATION_ID = str(uuid.uuid4())
    if case == "role":
        WorkspaceMembership.objects.filter(workspace=ws).update(workspace_role="viewer")
    if case == "denied":
        extra["error"] = "access_denied"
    if case == "cross":
        XFlow.objects.update(organization_id=uuid.uuid4())
    if case == "secret":
        settings.STUDIO_X_CLIENT_SECRET = ""
    if case == "scope":
        wire.token["scope"] += " dm.read"
    if case == "offline":
        wire.token.pop("refresh_token")
    if case == "token":
        wire.token["scope"] = "tweet.read"
    if case == "id":
        wire.me["id"] = "invalid"
    if case == "handle":
        wire.me["username"] = "bad/name"
    if case == "revoked":
        wire.after = lambda op: (
            WorkspaceMembership.objects.filter(workspace=ws).update(workspace_role="viewer") if op == "me" else None
        )
    if case == "logout":
        from django.contrib.sessions.models import Session

        sid = client.session.session_key
        wire.after = lambda op: Session.objects.filter(pk=sid).delete() if op == "me" else None
    if case == "rotated":
        settings.STUDIO_X_CLIENT_ID = OWNER
    if case == "replay":
        extra["code"] = ["aa", "bb"]
    if case == "error":
        wire.failure["me"] = (402, {"detail": wire.access})
    res = finish(client, auth, **extra)
    assert res.status_code in [302, 400, 403, 404] and not XGrant.objects.exists() and not ws.social_accounts.exists()
    if case in ["id", "handle", "revoked", "logout", "error"]:
        assert wire.ops == ["token", "me"]
    elif case in ["scope", "token", "offline"]:
        assert wire.ops == ["token"]
    else:
        assert not wire.ops
    assert res["Referrer-Policy"] == "no-referrer" and wire.access not in str(res.headers) + res.content.decode()


@pytest.fixture
def bound(client, ws, wire):
    result = finish(client, launch(client, ws))
    assert result.status_code == 302 and result.url == route("list", ws)
    wire.calls.clear()
    return ws.social_accounts.get()


def test_reconnect(client, ws, wire, bound):
    first = bound.xgrant.generation
    wire.me["id"] = MESSAGE
    assert finish(client, launch(client, ws, bound)).url != route("list", ws)
    assert XGrant.objects.get().generation == first
    wire.me["id"] = OWNER
    auth = launch(client, ws, bound)
    assert finish(client, launch(client, ws, bound)).url == route("list", ws)
    assert XGrant.objects.get().generation != first
    wire.calls.clear()
    assert finish(client, auth).url != route("list", ws) and not wire.ops
    assert client.post(route("disconnect", ws, bound.pk), secure=True).status_code == 302
    grant = XGrant.objects.get()
    assert (
        not grant.access_token
        and not grant.refresh_token
        and grant.account.connection_status == "disconnected"
        and not wire.ops
    )
    assert finish(client, launch(client, ws, bound)).url == route("list", ws) and XGrant.objects.count() == 1


def form(client, bound):
    url = route("x_publish", bound.workspace, bound.pk)
    res = client.get(url, secure=True)
    assert res.status_code == 200 and bound.account_platform_id in res.content.decode()
    return url, dict(ticket=res.context["ticket"], action="now", caption="Studio update", confirm="yes")


def submit(client, bound, **changes):
    path, data = form(client, bound)
    data.update(changes)
    return client.post(path, data, secure=True)


def cycle():
    with patch("apps.publisher.engine.PublishEngine.poll_and_publish", return_value=0):
        run_publish_cycle.now()


def picture():
    buf = BytesIO()
    Image.new("RGB", (24, 24), "green").save(buf, format="PNG")
    return SimpleUploadedFile("image.png", buf.getvalue(), content_type="image/png")


def clip():
    return SimpleUploadedFile("sample.mp4", b"\0\0\0\x18ftypisom" + b"0" * 1024, content_type="video/mp4")


def test_specific_editor(client, ws, bound, wire):
    main = client.get(reverse("composer:compose", args=[ws.pk]), secure=True)
    assert b'id="x-menu"' in main.content
    url, body = form(client, bound)
    assert url in main.content.decode() and url in client.get(route("list", ws), secure=True).content.decode()
    assert client.post(url, body, secure=True).status_code == 302
    assert client.post(url, body, secure=True).status_code == 409
    assert submit(client, bound).status_code == 409
    assert XDelivery.objects.count() == 1 and not wire.ops
    cycle()
    cycle()
    job = XDelivery.objects.get()
    assert job.post_id == MESSAGE and job.status == "published" and not job.metrics and wire.ops == ["post"]
    assert json.loads(wire.calls[0][1]) == {"text": "Studio update"}
    assert "https://x.com/i/status/" + MESSAGE in client.get(url, secure=True).content.decode()


@pytest.mark.parametrize(
    "case",
    ["future", "cancel", "disconnect", "role", "archive", "other_org", "rotated", "hidden", "approval", "expired"],
)
def test_worker_checks(client, ws, bound, wire, case, settings):
    assert submit(client, bound, action="schedule", when="2035-12-01T17:30").status_code == 302
    job = XDelivery.objects.get()
    cycle()
    assert not wire.ops
    if case == "cancel":
        assert client.post(route("x_cancel", ws, bound.pk, job.pk), secure=True).status_code == 302
    if case == "disconnect":
        client.post(route("disconnect", ws, bound.pk), secure=True)
    if case == "role":
        WorkspaceMembership.objects.filter(workspace=ws).update(workspace_role="viewer")
    if case == "archive":
        Workspace.objects.filter(pk=ws.pk).update(is_archived=True)
    if case == "other_org":
        settings.STUDIO_X_ORGANIZATION_ID = str(uuid.uuid4())
    if case == "rotated":
        XGrant.objects.update(generation=uuid.uuid4())
    if case == "hidden":
        PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": False})
    if case == "approval":
        Workspace.objects.filter(pk=ws.pk).update(approval_workflow_mode="required_internal")
    if case == "expired":
        XGrant.objects.update(expires_at=timezone.now(), refresh_token="")
    XDelivery.objects.update(due_at=timezone.now())
    cycle()
    job.refresh_from_db()
    if case == "future":
        assert job.status == "published" and wire.ops == ["post"]
    elif case == "hidden":
        assert job.status == "scheduled" and not wire.ops
    else:
        assert job.status in ("blocked", "revoked", "cancelled", "reconnected") and not wire.ops


@pytest.mark.parametrize("kind", ["image", "video", "timeout", "failed", "in_progress", "wrong_id"])
def test_media(client, ws, bound, wire, kind):
    assert submit(client, bound, attachment=picture() if kind == "image" else clip()).status_code == 302
    if kind == "timeout":
        wire.failure["chunk"] = (0, {})
    if kind == "failed":
        wire.states = ["failed"]
    if kind == "in_progress":
        wire.states = ["in_progress", "pending"]
    if kind == "wrong_id":
        wire.failure["final"] = (200, dict(data=dict(id=OWNER)))
    cycle()
    job = XDelivery.objects.get()
    if kind == "image":
        assert wire.ops == ["image", "post"] and json.loads(wire.calls[0][1])["media_category"] == "tweet_image"
    else:
        assert wire.ops[:2] == ["init", "chunk"]
        assert (
            json.loads(wire.calls[0][1])["media_category"] == "tweet_video"
            and base64.b64decode(json.loads(wire.calls[1][1])["media"]) == clip().read()
        )
        if kind in ("failed", "timeout", "wrong_id"):
            assert job.status in ("media_failed", "unavailable") and "post" not in wire.ops
            return
        assert job.status == "processing" and job.retry_at > timezone.now() + timedelta(seconds=14)
        cycle()
        assert wire.ops == ["init", "chunk", "final"]
        XDelivery.objects.update(retry_at=None)
        cycle()
        job.refresh_from_db()
        if kind == "in_progress":
            assert job.status == "processing" and wire.ops[-1] == "check"
            return
        assert wire.ops == ["init", "chunk", "final", "check", "post"]
    assert job.status == "published" and job.post_id == MESSAGE and not job.attachment and not job.size
    assert json.loads(wire.calls[-1][1]) == dict(text="Studio update", media=dict(media_ids=[MEDIA]))


@pytest.mark.parametrize(
    "code,status",
    [
        (401, "revoked"),
        (402, "credits"),
        (403, "forbidden"),
        (429, "scheduled"),
        (400, "rejected"),
        (503, "unknown"),
        (0, "unknown"),
        (201, "unknown"),
    ],
)
def test_uncertain_delivery(client, ws, bound, wire, code, status, caplog):
    wire.failure["post"] = (code, {"detail": wire.access})
    wire.headers["retry-after"] = "98"
    assert submit(client, bound).status_code == 302
    cycle()
    cycle()
    job = XDelivery.objects.get()
    assert wire.ops == ["post"] and job.status == status and not job.post_id
    assert wire.access not in caplog.text
    if code == 401:
        assert (
            SocialAccount.expired_connections(ws.pk).filter(pk=bound.pk).exists()
            and not XGrant.objects.get().access_token
        )
    if code == 429:
        assert job.retry_at > timezone.now() + timedelta(seconds=95)
    if status == "unknown":
        if code in (503, 0):
            assert XOutboundControl.objects.get(pk=1).pending is not None
            assert client.get(route("x_publish", ws, bound.pk), secure=True).status_code == 404
            XOutboundControl.objects.filter(pk=1).update(pending=None)
        assert submit(client, bound).status_code == 409


@pytest.mark.parametrize("error", [0, 400, 401, 402, 403, 429, 200])
def test_rotating_credentials(client, ws, bound, wire, error):
    assert submit(client, bound).status_code == 302
    XGrant.objects.update(expires_at=timezone.now())
    if error != 200:
        wire.failure["refresh"] = (error, {})
    cycle()
    cycle()
    grant = XGrant.objects.get()
    assert parse_qs(wire.calls[0][1].decode()) == dict(grant_type=["refresh_token"], refresh_token=[wire.refresh])
    assert wire.calls[0][2]["Authorization"].startswith("Basic ")
    if error == 200:
        assert (
            wire.ops == ["refresh", "post"]
            and grant.refresh_token == wire.rotated
            and grant.access_token == wire.next_access
        )
        assert wire.calls[1][2]["Authorization"] == "Bearer " + wire.next_access
    else:
        assert wire.ops == ["refresh"]
        if error in (400, 401, 0):
            assert not grant.refresh_token and grant.account.needs_reconnect


@pytest.mark.parametrize(
    "incorrect", ["form", "date", "weight", "long", "empty", "file", "consent", "extra", "ambiguous"]
)
def test_input(client, ws, bound, wire, incorrect):
    path, d = form(client, bound)
    if incorrect == "date":
        d.update(action="schedule", when="2020-01-01T12:30")
    if incorrect == "form":
        d.update(ticket="not signed")
    if incorrect == "weight":
        d.update(caption="测" * 141)
    if incorrect == "long":
        d.update(caption="a" * 281)
    if incorrect == "empty":
        d.update(caption="  ")
    if incorrect == "file":
        d.update(attachment=SimpleUploadedFile("a.txt", b"abc"))
    if incorrect == "consent":
        d.pop("confirm")
    if incorrect == "extra":
        d.update(reply_to=MESSAGE)
    if incorrect == "ambiguous":
        d.update(action=["schedule", "now"])
    assert (
        client.post(path, d, secure=True).status_code in [400, 403] and not XDelivery.objects.exists() and not wire.ops
    )


def sync_path(ws, bound, job):
    return route("x_sync", ws, bound.pk, job.pk)


def read_metrics(client, ws, bound, job):
    return client.post(sync_path(ws, bound, job), {"confirm": "read"}, secure=True)


@pytest.fixture
def published(client, bound, wire, settings):
    settings.STUDIO_X_METRICS_ENABLED = True
    assert submit(client, bound).status_code == 302
    cycle()
    assert wire.ops == ["post"]
    job = XDelivery.objects.get()
    assert job.post_id == MESSAGE and job.status == "published"
    wire.calls.clear()
    return job


def test_manual_metrics(client, ws, bound, published, wire):
    url = sync_path(ws, bound, published)
    assert client.get(url, secure=True).status_code == 405
    assert client.post(url, {}, secure=True).status_code == 400
    page = client.get(route("x_publish", ws, bound.pk), secure=True)
    assert url in page.content.decode() and b"confirm" in page.content
    check_social_account_health.now(str(bound.pk))
    cycle()
    cycle()
    assert not wire.ops
    assert read_metrics(client, ws, bound, published).status_code == 302
    assert wire.ops == ["metrics"] and parse_qs(urlsplit(wire.calls[0][3]).query) == {
        "tweet.fields": ["author_id,public_metrics"]
    }
    published.refresh_from_db()
    assert published.post_id == MESSAGE and published.metrics == wire.metrics["public_metrics"] and published.synced_at
    read_metrics(client, ws, bound, published)
    cycle()
    assert wire.ops == ["metrics"]
    html = client.get(route("x_publish", ws, bound.pk), secure=True).content.decode()
    assert "Impressions" in html and "Reposts" in html and "Quotes" in html


@pytest.mark.parametrize(
    "case",
    [
        "disabled",
        "grant",
        "org",
        "hidden",
        "role",
        "not_published",
        "no_confirm",
        "other_work",
        "author",
        "id",
        "missing",
        "counter",
        "negative",
        "timeout",
        401,
        402,
        403,
        429,
        500,
    ],
)
def test_metrics_read_guards(client, ws, bound, published, wire, settings, case):
    XDelivery.objects.update(metrics={"like_count": 42}, synced_at=timezone.now() - timedelta(hours=2))
    if case == "disabled":
        settings.STUDIO_X_METRICS_ENABLED = False
    if case == "grant":
        XGrant.objects.update(remote_id=MEDIA)
    if case == "org":
        settings.STUDIO_X_ORGANIZATION_ID = str(uuid.uuid4())
    if case == "hidden":
        PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": False})
    if case == "role":
        WorkspaceMembership.objects.filter(workspace=ws).update(workspace_role="viewer")
    if case == "not_published":
        XDelivery.objects.update(status="unknown")
    if case == "other_work":
        XDelivery.objects.update(organization_id=uuid.uuid4())
    if case == "author":
        wire.metrics["author_id"] = MEDIA
    if case == "id":
        wire.metrics["id"] = MEDIA
    if case == "missing":
        wire.metrics["public_metrics"].pop("impression_count")
    if case == "counter":
        wire.metrics["public_metrics"]["like_count"] = True
    if case == "negative":
        wire.metrics["public_metrics"]["like_count"] = -1
    if case == "timeout":
        wire.failure["metrics"] = (0, {})
    if isinstance(case, int):
        wire.failure["metrics"] = (case, {})
    if case == "no_confirm":
        client.post(sync_path(ws, bound, published), {}, secure=True)
    else:
        read_metrics(client, ws, bound, published)
        read_metrics(client, ws, bound, published)
    published.refresh_from_db()
    assert published.metrics == {"like_count": 42} and published.post_id == MESSAGE
    if case in ["disabled", "grant", "org", "hidden", "role", "not_published", "other_work", "no_confirm"]:
        assert not wire.ops
    else:
        assert wire.ops == ["metrics"] and published.status == "published" and published.sync_status != "synced"


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("target", ["list", "detail", "connect", "sidebar", "expired"])
def test_csp(client, ws, bound, wire, lang, target, settings):
    settings.CSP_REPORT_ONLY = False
    client.cookies["ui_lang"] = lang
    if target in ("sidebar", "expired"):
        from apps.social_accounts.error_messages import RECONNECT_MESSAGE

        SocialAccount.objects.filter(pk=bound.pk).update(connection_status="error", last_error=RECONNECT_MESSAGE)
    url = {
        "list": route("list", ws),
        "detail": route("detail", ws, bound.pk),
        "connect": route("connect", ws),
        "sidebar": reverse("composer:compose", args=[ws.pk]),
        "expired": route("list", ws) + "?health=expired",
    }[target]
    page = client.get(url, secure=True)
    assert page.status_code == 200
    assert (route("connect", ws) if target == "connect" else route("reconnect", ws, bound.pk)) in page.content.decode()
    actions = next(
        p.strip().split()[1:] for p in page["Content-Security-Policy"].split(";") if p.strip().startswith("form-action")
    )
    assert set(actions) == set(settings.CSP_FORM_ACTION) | {"https://x.com"} and not wire.ops


@pytest.mark.parametrize("code", [200, 202])
def test_require_create_ack(client, bound, wire, code):
    wire.failure["post"] = (code, {"data": {"id": MESSAGE}})
    assert submit(client, bound).status_code == 302
    cycle()
    cycle()
    assert XDelivery.objects.get().status == "unknown" and wire.ops == ["post"]


def test_do_not_broadcast_same_copy(client, ws, bound, wire):
    assert submit(client, bound).status_code == 302
    wire.me.update(id=MEDIA, username="second")
    assert finish(client, launch(client, ws)).url == route("list", ws)
    other = ws.social_accounts.get(account_platform_id=MEDIA)
    wire.calls.clear()
    assert submit(client, other).status_code == 409 and not wire.ops


def test_cross_workspace_callback(client, ws, bound, wire, user):
    secondary = Workspace.objects.create(name="Two", organization=ws.organization)
    WorkspaceMembership.objects.create(workspace=secondary, user=user, workspace_role="owner")
    auth = launch(client, secondary)
    response = finish(client, auth)
    assert (
        response.url != route("list", secondary)
        and not secondary.social_accounts.exists()
        and XGrant.objects.get().workspace_id == ws.pk
    )


@pytest.mark.parametrize(
    "case",
    [
        "shadow",
        "revoke",
        "unknown",
        "worker_duplicate",
        "cancel_media",
        "same_session",
        "limits",
        "stale",
        "timeout_after",
        "seat",
        "method",
    ],
)
def test_delivery_edges(client, ws, bound, wire, settings, case):
    path, d = form(client, bound)
    if case == "shadow":
        settings.STUDIO_X_ENABLED = False
        assert client.get(path, secure=True).status_code == 404 and not wire.ops
        return
    if case == "seat":
        assert not XGrant.objects.exclude(account=bound).exists()
        assert not bound.oauth_refresh_token
        return
    if case == "method":
        assert client.get(route("disconnect", ws, bound.pk), secure=True).status_code == 405 and not wire.ops
        return
    if case == "same_session":
        segment = Client(HTTP_HOST="studio.example.com")
        segment.force_login(bound.xgrant.connected_by)
        assert segment.post(path, d, secure=True).status_code == 403 and not XDelivery.objects.exists()
        return
    if case == "stale":
        finish(client, launch(client, ws, bound))
        wire.calls.clear()
        assert client.post(path, d, secure=True).status_code == 403 and not XDelivery.objects.exists()
        return
    if case == "cancel_media":
        d["attachment"] = clip()
    assert client.post(path, d, secure=True).status_code == 302
    job = XDelivery.objects.get()
    if case == "unknown":
        XDelivery.objects.update(status="sending", claimed_at=timezone.now() - timedelta(minutes=8))
        cycle()
        cycle()
        job.refresh_from_db()
        assert job.status == "unknown" and not wire.ops
        return
    if case == "revoke":
        auth = launch(client, ws, bound)
        client.post(route("disconnect", ws, bound.pk), secure=True)
        finish(client, auth)
        cycle()
        assert not wire.ops and XDelivery.objects.get().status == "cancelled"
        return
    if case == "limits":
        wire.failure["post"] = (429, {})
        for _ in range(4):
            XGrant.objects.update(retry_at=None)
            XDelivery.objects.update(retry_at=None)
            cycle()
        assert wire.ops == ["post"] * 3 and XDelivery.objects.get().status == "limited"
        return
    cycle()
    if case == "cancel_media":
        assert client.post(route("x_cancel", ws, bound.pk, job.pk), secure=True).status_code == 302
        XDelivery.objects.update(retry_at=None)
        cycle()
        assert XDelivery.objects.get().status == "cancelled" and wire.ops == ["init", "chunk", "final"]
        return
    if case == "timeout_after":
        settings.STUDIO_X_METRICS_ENABLED = True
        wire.failure["metrics"] = (0, {})
        read_metrics(client, ws, bound, job)
        cycle()
        assert wire.ops == ["post", "metrics"] and XDelivery.objects.get().post_id == MESSAGE
        return
    from apps.social_accounts.x_delivery import deliver

    deliver(job.pk)
    assert wire.ops == ["post"]


@pytest.mark.parametrize("action", ["schedule", "now", "cancel", "metrics"])
def test_native_https_csrf(client, ws, bound, wire, settings, action):
    settings.STUDIO_X_METRICS_ENABLED = True
    if action in ("cancel", "metrics"):
        assert submit(client, bound).status_code == 302
        if action == "metrics":
            cycle()
    native = Client(enforce_csrf_checks=True, HTTP_HOST="studio.example.com")
    native.cookies = client.cookies.copy()
    url = route("x_publish", ws, bound.pk)
    response = native.get(url, secure=True)
    policy = response["Referrer-Policy"]
    assert "no-store" in response["Cache-Control"]
    body = {"csrfmiddlewaretoken": native.cookies["csrftoken"].value}
    target = url
    if action in ("schedule", "now"):
        body.update(
            action=action,
            confirm="yes",
            ticket=response.context["ticket"],
            when="2035-12-01T17:30",
            caption="Request with CSRF",
        )
    elif action == "cancel":
        target = route("x_cancel", ws, bound.pk, XDelivery.objects.get().pk)
    else:
        body.update(confirm="read")
        target = route("x_sync", ws, bound.pk, XDelivery.objects.get().pk)
    assert native.post(target, body, secure=True, HTTP_ORIGIN="null").status_code == 403
    origin = (
        {"HTTP_ORIGIN": ORIGIN, "HTTP_REFERER": ORIGIN + url} if policy == "same-origin" else {"HTTP_ORIGIN": "null"}
    )
    assert native.post(target, body, secure=True, **origin).status_code == 302
    assert policy == "same-origin"
    assert wire.ops == (["post", "metrics"] if action == "metrics" else [])
    assert XDelivery.objects.get().status == (
        "published" if action == "metrics" else "cancelled" if action == "cancel" else "scheduled"
    )


@pytest.mark.parametrize("op", ["final", "image", "check", "init", "chunk"])
@pytest.mark.parametrize("info", [None, "missing", "succeeded"])
def test_accepted_not_ready(client, bound, wire, op, info):
    data = {"id": MEDIA}
    if info != "missing":
        data["processing_info"] = {"state": "succeeded"} if info else None
    wire.failure[op] = (202, {"data": data})
    assert submit(client, bound, attachment=picture() if op == "image" else clip()).status_code == 302
    cycle()
    if op == "check":
        XDelivery.objects.update(retry_at=None)
        cycle()
    job = XDelivery.objects.get()
    assert "post" not in wire.ops and not job.post_id and job.status in ("processing", "media_failed")
    if job.status == "processing":
        assert job.retry_at > timezone.now() and job.media_id == MEDIA
    cycle()
    assert "post" not in wire.ops


@pytest.mark.parametrize("status", [200, 201])
@pytest.mark.parametrize("op", ["final", "check"])
@pytest.mark.parametrize("missing", [False, True])
def test_video_needs_processing_proof(client, bound, wire, status, op, missing):
    value = {"id": MEDIA}
    if not missing:
        value["processing_info"] = None
    wire.failure[op] = (status, {"data": value})
    assert submit(client, bound, attachment=clip()).status_code == 302
    cycle()
    if op == "check":
        XDelivery.objects.update(retry_at=None)
        cycle()
    job = XDelivery.objects.get()
    assert job.status in ("processing", "media_failed") and not job.post_id and "post" not in wire.ops


@pytest.mark.parametrize("mode", ["required_internal", "required_internal_and_client"])
def test_mandatory_approval_before_queue_and_delivery(client, ws, bound, wire, mode):
    assert submit(client, bound).status_code == 302
    path, body = form(client, bound)
    body["caption"] = "Blocked by changed policy"
    Workspace.objects.filter(pk=ws.pk).update(approval_workflow_mode=mode)
    assert client.post(path, body, secure=True).status_code == 403
    assert b'id="x-send"' not in client.get(path, secure=True).content
    cycle()
    assert XDelivery.objects.get().status == "blocked" and not wire.ops


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("operation", ["claim", "refresh"])
def test_two_database_sessions(client, bound, wire, operation):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections, transaction

    from apps.social_accounts.x_delivery import claim, fresh_token

    assert submit(client, bound).status_code == 302
    job = XDelivery.objects.get()
    XGrant.objects.update(expires_at=timezone.now())
    barrier = Barrier(2, timeout=12)

    def attempt():
        try:
            with connection.cursor() as cur:
                cur.execute("SELECT pg_backend_pid()")
                pid = cur.fetchone()[0]
            barrier.wait()
            if operation == "claim":
                return pid, claim(job.pk)
            with transaction.atomic():
                locked = XGrant.objects.select_for_update().get(pk=bound.pk)
                return pid, fresh_token(bound, locked) == wire.next_access
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(attempt) for _ in range(2)]
        values = [f.result(timeout=18) for f in results]
    assert len({pid for pid, _ in values}) == 2
    if operation == "claim":
        assert sum(accepted for _, accepted in values) == 1 and not wire.ops
        assert XDelivery.objects.get().status == "sending"
    else:
        assert all(ok for _, ok in values) and wire.ops == ["refresh"]
        assert XGrant.objects.get().refresh_token == wire.rotated


@pytest.mark.parametrize("action", ["now", "schedule"])
def test_native_empty_file_input_is_text_only(client, bound, wire, action):
    from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart

    path, data = form(client, bound)
    data.update(action=action, when="2035-12-01T17:30" if action == "schedule" else "")
    end = f"--{BOUNDARY}--\r\n".encode()
    # A browser includes a file part with an empty filename when no file was chosen.
    body = encode_multipart(BOUNDARY, data).removesuffix(end) + (
        f"--{BOUNDARY}\r\n".encode()
        + b'Content-Disposition: form-data; name="attachment"; filename=""\r\n'
        + b"Content-Type: application/octet-stream\r\n\r\n\r\n"
        + end
    )
    response = client.generic("POST", path, body, content_type=MULTIPART_CONTENT, secure=True)
    assert response.status_code == 302 and response.url == path
    job = XDelivery.objects.get()
    assert job.account_id == bound.pk and job.status == "scheduled" and job.caption == data["caption"]
    assert not job.attachment and not job.size and not job.mime and not wire.ops
    assert (job.due_at > timezone.now()) == (action == "schedule")
    assert client.generic("POST", path, body, content_type=MULTIPART_CONTENT, secure=True).status_code == 409
    assert XDelivery.objects.count() == 1 and not wire.ops


@pytest.mark.parametrize("case", ["name", "whitespace", "duplicate", "mixed", "empty", "unknown", "urlencoded"])
def test_invalid_attachment_never_silently_becomes_text(client, bound, wire, case):
    from urllib.parse import urlencode

    path, data = form(client, bound)
    data.update(attachment="")
    if case == "name":
        data["attachment"] = "image.png"
    elif case == "whitespace":
        data["attachment"] = " "
    elif case == "duplicate":
        data["attachment"] = ["", ""]
    elif case == "mixed":
        data["attachment"] = ["", picture()]
    elif case == "empty":
        data["caption"] = "  "
    elif case == "unknown":
        data["unexpected"] = ""
    if case == "urlencoded":
        response = client.post(path, urlencode(data), content_type="application/x-www-form-urlencoded", secure=True)
    else:
        response = client.post(path, data, secure=True)
    assert response.status_code == 400 and not XDelivery.objects.exists() and not wire.ops


def test_sitewide_is_explicit_and_reversible(client, ws, settings):
    from apps.social_accounts.views import _get_configured_platforms, _get_visible_platform_choices
    from apps.social_accounts.x_channel import allowed

    owner = ws.organization_id
    other = uuid.uuid4()
    assert allowed(owner) and not allowed(other)
    settings.STUDIO_X_SITEWIDE = True
    assert allowed(other), "A second valid organization must be eligible in sitewide mode"
    assert allowed(owner) and allowed(str(other))
    assert "x" in dict(_get_visible_platform_choices(other)) and "x" in _get_configured_platforms(other)
    assert not any(allowed(k) for k in (None, "", "*", "invalid", uuid.UUID(int=0), True, 1))
    settings.STUDIO_X_SITEWIDE = False
    assert allowed(owner) and not allowed(other)
    settings.STUDIO_X_SITEWIDE = True
    settings.STUDIO_X_ENABLED = False
    assert not allowed(owner) and not allowed(other)


def test_sitewide_budget_exhaustion_stops_every_workspace(client, ws, settings, bound, wire):
    from apps.social_accounts.x_channel import available

    settings.STUDIO_X_SITEWIDE = True
    PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": True})
    second = uuid.uuid4()
    assert available(second) and available(ws.organization_id)
    assert submit(client, bound).status_code == 302
    assert submit(client, bound, caption="Next scheduled update").status_code == 302
    wire.failure["post"] = (402, {})
    cycle()
    assert wire.ops == ["post"] and XDelivery.objects.filter(status="credits").count() == 1
    assert not available(second), "Exhausted shared credits must stop the entire trial"
    assert not available(ws.organization_id) and not bound.can_reconnect
    cycle()
    assert wire.ops == ["post"] and XDelivery.objects.filter(status="scheduled").count() == 1
    assert XGrant.objects.count() == 1 and not settings.STUDIO_X_METRICS_ENABLED


@pytest.fixture
def customer(user, ws, settings):
    from apps.members.models import OrgMembership
    from apps.organizations.models import Organization

    settings.STUDIO_X_SITEWIDE = True
    other = type(user).objects.create_user(email="customer@example.com", tos_accepted_at=timezone.now())
    org = Organization.objects.create(name="Second organization")
    OrgMembership.objects.create(user=other, organization=org, org_role=OrgMembership.OrgRole.OWNER)
    space = Workspace.objects.create(organization=org, name="Separate workspace")
    WorkspaceMembership.objects.create(workspace=space, user=other, workspace_role="owner")
    browser = Client(HTTP_HOST="studio.example.com")
    browser.force_login(other)
    return browser, space


def test_sitewide_existing_identity_cannot_be_shared(client, ws, bound, customer, wire):
    browser, second = customer
    original = XGrant.objects.get().generation
    auth = launch(browser, second)
    finish(browser, auth)
    assert not second.social_accounts.exists(), "One active X identity must not span independent organizations"
    assert XGrant.objects.get().generation == original
    assert bound.workspace_id == ws.pk
    assert client.get(route("x_publish", ws, bound.pk), secure=True).status_code == 200


def test_sitewide_customer_isolated_and_reversible(client, ws, bound, customer, settings, wire):
    from apps.social_accounts.views import _get_configured_platforms, _get_visible_platform_choices

    browser, second = customer
    old_generation = bound.xgrant.generation
    original = XGrant.objects.get(account=bound).access_token
    wire.me.update(id=MEDIA, username="customer_x")
    wire.token.update(access_token=wire.next_access, refresh_token=wire.rotated)
    path = route("connect", second)
    assert b'value="x"' in browser.get(path, secure=True).content
    assert finish(browser, launch(browser, second)).url == route("list", second)
    other = second.social_accounts.get(platform="x")
    assert other.xgrant.organization_id == second.organization_id != ws.organization_id
    assert other.xgrant.access_token != original and other.xgrant.workspace_id == second.pk
    assert not settings.STUDIO_X_METRICS_ENABLED
    wire.calls.clear()
    for requester, space, foreign in [(client, ws, other), (browser, second, bound)]:
        assert requester.get(route("x_publish", space, foreign.pk), secure=True).status_code in (403, 404)
        assert requester.post(route("reconnect", space, foreign.pk), secure=True).status_code in (403, 404)
    url, ticket = form(browser, other)
    assert client.post(route("x_publish", ws, bound.pk), ticket, secure=True).status_code == 403
    assert not XDelivery.objects.exists() and not wire.ops
    assert submit(browser, other, caption="Customer post").status_code == 302
    cycle()
    job = XDelivery.objects.get()
    assert job.status == "published" and job.organization_id == second.organization_id
    assert wire.ops == ["post"] and wire.calls[0][2]["Authorization"] == "Bearer " + wire.next_access
    wire.calls.clear()
    auth = launch(browser, second, other)
    settings.STUDIO_X_SITEWIDE = False
    assert b'value="x"' not in browser.get(path, secure=True).content
    assert browser.get(url, secure=True).status_code == 404
    assert client.get(route("x_publish", ws, bound.pk), secure=True).status_code == 200
    settings.STUDIO_X_SITEWIDE = True
    toggle, _ = PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": False})
    for key in (ws.organization_id, second.organization_id):
        assert "x" not in dict(_get_visible_platform_choices(key)) and "x" not in _get_configured_platforms(key)
    assert b'value="x"' not in browser.get(path, secure=True).content
    assert browser.post(url, ticket, secure=True).status_code == 404
    assert finish(browser, auth).url != route("list", second)
    assert not wire.ops and not bound.can_reconnect and not other.can_reconnect
    assert XDelivery.objects.get().status == "published" and XGrant.objects.count() == 2
    toggle.is_visible = True
    toggle.save()
    assert browser.get(url, secure=True).status_code == 200
    assert b'value="x"' in browser.get(path, secure=True).content
    assert browser.post(route("disconnect", second, other.pk), secure=True).status_code == 302
    assert not XGrant.objects.get(account=other).access_token
    kept = XGrant.objects.get(account=bound)
    assert kept.access_token == original and kept.generation == old_generation
    assert kept.account.connection_status == "connected" and not wire.ops


@pytest.mark.parametrize("case", ["menu", "workspace", "role", "archived", "org", "swapped", "scope"])
def test_sitewide_still_checks_membership(client, ws, wire, customer, settings, case):
    from apps.organizations.models import Organization

    browser, second = customer
    flow = launch(browser, second)
    if case == "menu":
        PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": False})
    if case == "workspace":
        XFlow.objects.update(workspace=ws)
    if case == "role":
        WorkspaceMembership.objects.filter(workspace=second).update(workspace_role="viewer")
    if case == "archived":
        Workspace.objects.filter(pk=second.pk).update(is_archived=True)
    if case == "org":
        Organization.objects.filter(pk=second.organization_id).update(deletion_requested_at=timezone.now())
    if case == "swapped":
        browser = client
    if case == "scope":
        settings.STUDIO_X_SITEWIDE = False
    assert finish(browser, flow).url != route("list", second)
    assert not XGrant.objects.exists() and not wire.ops


@pytest.mark.parametrize("error", [401, 402, 403, 429])
def test_sitewide_credit_stop_during_binding_only_on_payment_error(client, ws, customer, wire, error):
    from apps.social_accounts.x_channel import available

    browser, second = customer
    wire.failure["me"] = (error, {})
    assert finish(browser, launch(browser, second)).url != route("list", second)
    assert not XGrant.objects.exists()
    assert available(ws.organization_id) is (error != 402)
    assert available(second.organization_id) is (error != 402)
    assert wire.ops == ["token", "me"]


@pytest.mark.django_db(transaction=True)
def test_sitewide_two_concurrent_first_binds(client, ws, customer):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections

    browser, second = customer
    operations = [(client, ws, launch(client, ws)), (browser, second, launch(browser, second))]
    barrier = Barrier(2, timeout=10)

    def exchange(flow, code):
        barrier.wait()
        return OWNER, "example_x", (secrets.token_urlsafe(30), secrets.token_urlsafe(32), 7200)

    def done(args):
        requester, space, auth = args
        try:
            response = finish(requester, auth)
            assert response.status_code == 302
            return response.url == route("list", space)
        finally:
            connections.close_all()

    with patch("providers.x.exchange", side_effect=exchange) as mocked, ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(done, operations, timeout=18))
    assert mocked.call_count == 2 and sum(outcomes) == 1
    assert XGrant.objects.count() == SocialAccount.objects.filter(platform="x").count() == 1
    assert XGrant.objects.get().organization_id == operations[outcomes.index(True)][1].organization_id


@pytest.mark.parametrize("case", ["zero", "missing", "deleted", "deleting", "active"])
def test_sitewide_requires_active_configured_organization(client, ws, customer, wire, settings, case):
    from apps.organizations.models import Organization
    from apps.social_accounts.x_channel import allowed, available

    browser, second = customer
    assert allowed(second.organization_id) and available(second.organization_id)
    auth = launch(browser, second)
    if case == "zero":
        settings.STUDIO_X_ORGANIZATION_ID = str(uuid.UUID(int=0))
    if case == "missing":
        settings.STUDIO_X_ORGANIZATION_ID = str(uuid.uuid4())
    if case in ("deleted", "deleting"):
        field = "deleted_at" if case == "deleted" else "deletion_requested_at"
        assert Organization.objects.filter(pk=ws.organization_id).update(**{field: timezone.now()}) == 1
    active = case == "active"
    assert allowed(second.organization_id) is active, "Invalid configured organization cannot expand X access"
    assert available(second.organization_id) is active
    assert (b'value="x"' in browser.get(route("connect", second), secure=True).content) is active
    response = finish(browser, auth)
    if active:
        assert response.url == route("list", second) and wire.ops == ["token", "me"]
        assert XGrant.objects.get().organization_id == second.organization_id
    else:
        assert response.status_code in (302, 404) and not wire.ops and not XGrant.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_sitewide_other_organization_exhausts_credits_during_image_upload(client, ws, bound, customer, wire):
    from concurrent.futures import ThreadPoolExecutor

    from providers import x as x_api

    browser, second = customer
    blocked_auth = launch(browser, second)
    auth = launch(browser, second)
    assert submit(client, bound, attachment=picture()).status_code == 302
    blocked_wire = Wire()
    second_wire = Wire()
    second_wire.failure["me"] = (402, {})

    def run_bind(active_wire, flow_auth):
        try:
            with patch("http.client.HTTPSConnection", active_wire):
                return finish(browser, flow_auth).url != route("list", second)
        finally:
            connections.close_all()

    def during_upload(op):
        if op == "image":
            # While the image upload holds the single outbound control slot, a concurrent
            # call from another organization is denied before any transport starts.
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(run_bind, blocked_wire, blocked_auth).result(timeout=12)

    real_create = x_api.create

    def exhaust_before_post(job, token):
        # Once the image upload releases the control slot, another organization hits 402
        # and commits the sitewide stop before this post can reserve the next slot.
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(run_bind, second_wire, auth).result(timeout=12)
        return real_create(job, token)

    wire.after = during_upload
    with patch("providers.x.create", side_effect=exhaust_before_post):
        cycle()
    assert blocked_wire.ops == []
    assert second_wire.ops == ["token", "me"] and not PlatformVisibility.objects.get(platform="x").is_visible
    assert wire.ops == ["image"], "Do not start the post after a shared credit stop"
    job = XDelivery.objects.get()
    assert job.status == "blocked" and not job.post_id and job.organization_id == ws.organization_id
    assert XGrant.objects.get().account_id == bound.pk
    PlatformVisibility.objects.filter(platform="x").update(is_visible=True)
    cycle()
    assert wire.ops == ["image"]


@pytest.mark.parametrize("after", ["refresh", "init", "chunk", "check", "image"])
def test_sitewide_pause_between_requests(client, ws, bound, customer, wire, after):
    if after == "refresh":
        XGrant.objects.update(expires_at=timezone.now())
    content = picture() if after in ("image", "refresh") else clip()
    assert submit(client, bound, attachment=content).status_code == 302

    def pause(op):
        if op == after:
            _commit_x_visibility(False)

    wire.after = pause
    cycle()
    if after == "check":
        assert XDelivery.objects.get().status == "processing"
        XDelivery.objects.update(retry_at=None)
        cycle()
    assert after in wire.ops and not PlatformVisibility.objects.get(platform="x").is_visible
    assert wire.ops[-1] == after, "Pause must be checked before each new X request"
    assert XDelivery.objects.get().status == "blocked" and XGrant.objects.get().access_token
    if after == "refresh":
        assert XGrant.objects.get().refresh_token == wire.rotated


def test_sitewide_pause_during_exchange(customer, wire):
    browser, space = customer

    def pause(op):
        if op == "token":
            _commit_x_visibility(False)

    wire.after = pause
    assert finish(browser, launch(browser, space)).url != route("list", space)
    assert wire.ops == ["token"], "Do not start identity reads after a pause"
    assert not XGrant.objects.exists()


def test_sitewide_pause_during_metrics_refresh(client, ws, bound, published, customer, wire):
    XGrant.objects.update(expires_at=timezone.now())

    def pause(op):
        if op == "refresh":
            _commit_x_visibility(False)

    wire.after = pause
    assert read_metrics(client, ws, bound, published).status_code == 302
    assert wire.ops == ["refresh"] and XGrant.objects.get().refresh_token == wire.rotated
    published.refresh_from_db()
    assert published.status == "published" and published.post_id == MESSAGE and published.sync_status == "blocked"


def test_sitewide_pause_does_not_revoke_before_refresh(client, ws, bound, customer, wire):
    from apps.social_accounts.x_delivery import fresh_token
    from providers.x import XError

    XGrant.objects.update(expires_at=timezone.now())
    grant = XGrant.objects.get()
    PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": False})
    with pytest.raises(XError, match="^blocked$"):
        fresh_token(bound, grant)
    assert not wire.ops and XGrant.objects.get().refresh_token == wire.refresh
    assert SocialAccount.objects.get(pk=bound.pk).connection_status == "connected"


def test_sitewide_anchor_removed_after_queue(ws, customer, wire):
    from apps.organizations.models import Organization

    browser, second = customer
    assert finish(browser, launch(browser, second)).url == route("list", second)
    account = second.social_accounts.get(platform="x")
    wire.calls.clear()
    assert submit(browser, account).status_code == 302
    assert Organization.objects.filter(pk=ws.organization_id).update(deletion_requested_at=timezone.now()) == 1
    cycle()
    assert not wire.ops and not XDelivery.objects.get().post_id
    assert XGrant.objects.get(account=account).access_token and not account.can_reconnect
