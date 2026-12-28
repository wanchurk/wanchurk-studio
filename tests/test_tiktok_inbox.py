"""Offline TikTok draft inbox contracts. All accounts and transports are synthetic."""

import json
import secrets
import socket
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.types import AccountProfile, OAuthTokens


def test_only_inbox_init_and_returned_upload_destination(monkeypatch):
    from providers import tiktok_inbox as api

    calls = []
    target = sample_target()

    def capture(host, method, path, headers, body):
        calls.append((host, method, path, headers, body))
        if method == "PUT":
            return 201, b""
        data = (
            {"status": "SEND_TO_USER_INBOX"}
            if path.endswith("/fetch/")
            else {"publish_id": HANDLE, "upload_url": target}
        )
        return 200, envelope(data)

    monkeypatch.setattr(api, "_exchange", capture)
    key, url = api.initialize("synthetic-bearer", 5)
    assert key == HANDLE and url == target
    api.upload(url, b"video", "video/mp4")
    assert api.status("synthetic-bearer", key) == "inbox"
    assert len(calls) == 3
    assert [c[:3] for c in calls] == [
        ("open.tiktokapis.com", "POST", "/v2/post/publish/inbox/video/init/"),
        ("open-upload.tiktokapis.us", "PUT", "/video/?" + target.split("?")[1]),
        ("open.tiktokapis.com", "POST", "/v2/post/publish/status/fetch/"),
    ]
    assert json.loads(calls[0][-1]) == {
        "source_info": {"source": "FILE_UPLOAD", "chunk_size": 5, "video_size": 5, "total_chunk_count": 1}
    }
    assert calls[0][3]["Authorization"] == calls[2][3]["Authorization"] == "Bearer synthetic-bearer"
    assert json.loads(calls[2][-1]) == {"publish_id": HANDLE}
    assert calls[1][3] == {"Content-Type": "video/mp4", "Content-Length": "5", "Content-Range": "bytes 0-4/5"}
    assert calls[1][-1] == b"video"


HANDLE = "v_inbox_file~v2.123456789"


def sample_target(host="open-upload.tiktokapis.us"):
    return "https://" + host + "/video/?upload_id=8&upload_token=" + "local-only"


def envelope(data, code="ok"):
    return json.dumps({"error": {"code": code}, "data": data}).encode()


@pytest.fixture
def studio(client, organization, org_owner, settings):
    space = Workspace.objects.create(organization=organization, name="North studio")
    member = WorkspaceMembership.objects.create(workspace=space, user=org_owner, workspace_role="owner")
    settings.STUDIO_TIKTOK_INBOX_ENABLED = True
    settings.STUDIO_TIKTOK_INBOX_ORGANIZATION_ID = str(organization.pk)
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        "tiktok": {"client_key": "local-demo", "client_secret": secrets.token_urlsafe()}
    }
    client.defaults["HTTP_HOST"] = "studio.example.com"
    client.force_login(org_owner)
    return SimpleNamespace(
        client=client,
        ws=space,
        org=organization,
        user=org_owner,
        member=member,
        editor=reverse("composer:compose", args=[space.pk]),
    )


def test_editor_has_explicit_inbox_action_but_no_implicit_grant(studio, settings):
    s = studio
    SocialAccount.objects.create(
        workspace=s.ws,
        platform="tiktok",
        account_platform_id="demo",
        account_name="My channel",
        oauth_access_token=secrets.token_urlsafe(),
        missing_scopes=[],
        connection_status="connected",
    )
    result = s.client.get(s.editor, secure=True)
    assert result.status_code == 200
    assert b"video.upload" in result.content and b"data-tt08-account" in result.content
    assert b"data-tt08-start" not in result.content and b'value="save_draft"' in result.content
    settings.STUDIO_TIKTOK_INBOX_ENABLED = False
    assert b"data-tt08-account" not in s.client.get(s.editor, secure=True).content


def connect(s, scope="video.upload", remote="tt-author", bearer=None):
    from apps.social_accounts.views import _create_or_update_account
    from apps.tiktok_inbox.consent import fence_exchange

    tokens = OAuthTokens(
        access_token=bearer or secrets.token_urlsafe(28),
        refresh_token=secrets.token_urlsafe(),
        scope=scope,
        expires_in=86400,
        raw_response={"open_id": remote},
    )
    return _create_or_update_account(
        workspace_id=s.ws.pk,
        platform="tiktok",
        profile=AccountProfile(platform_id=remote, name="Local Studio", handle=remote),
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_in=tokens.expires_in,
        tiktok_consent=("local-demo", tokens, fence_exchange(s.ws.pk, s.ws.organization_id, "local-demo", tokens)),
    )


def test_positive_scope_then_reduced_same_token(studio):
    s = studio
    account = connect(s)
    assert b"data-tt08-start" in s.client.get(s.editor, secure=True).content
    connect(s, "video.publish", bearer=account.oauth_access_token)
    assert b"data-tt08-start" not in s.client.get(s.editor, secure=True).content


def test_confirm_then_only_status(studio, material, wire):
    s = studio
    acct = connect(s)
    sc = prepare(s, acct, material)
    assert not wire.calls
    result = send(s, acct, sc)
    assert result.status_code == 202
    assert send(s, acct, sc).status_code == 409
    from apps.tiktok_inbox.models import Transfer
    from apps.tiktok_inbox.queue import run_due

    job = Transfer.objects.get()
    assert job.state == "queued"
    run_due()
    job.refresh_from_db()
    assert job.state == "processing" and job.publish_id == HANDLE
    assert wire.calls == ["init", "put"]
    for status, expected in [
        ("PROCESSING_UPLOAD", "processing"),
        ("SEND_TO_USER_INBOX", "inbox"),
        ("PROCESSING_UPLOAD", "inbox"),
        ("PUBLISH_COMPLETE", "completed"),
    ]:
        wire.status = status
        advance(job)
        assert job.state == expected
    assert wire.calls == ["init", "put", "poll", "poll", "poll", "poll"]
    assert send(s, acct, sc).status_code == 409 and not PlatformPost.objects.exists() and not Post.objects.exists()


@pytest.fixture
def material(studio, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    # A generated file for the browser run; unit tests may use their own known MP4 container.
    data = demo_video()
    return MediaAsset.objects.create(
        organization=studio.org,
        workspace=studio.ws,
        media_type="video",
        processing_status="completed",
        mime_type="video/mp4",
        file=ContentFile(data, name="vertical.mp4"),
        file_size=len(data),
        filename="vertical.mp4",
        width=360,
        height=640,
        duration=7.2,
    )


def demo_video():
    import subprocess

    return subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "color=c=teal:s=360x640:d=7.2:r=25",
            "-vf",
            "drawbox=x=104:y=193:w=152:h=254:color=yellow:t=8",
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "frag_keyframe+empty_moov",
            "-f",
            "mp4",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
        timeout=15,
    ).stdout


@pytest.fixture
def wire(monkeypatch):
    from providers import tiktok_inbox as api

    w = SimpleNamespace(calls=[], status="SEND_TO_USER_INBOX", err=None, hook=None, target=sample_target(), key=HANDLE)

    def exchange(host, method, path, headers, body):
        action = "put" if method == "PUT" else "init" if path == api.INIT else "poll"
        w.calls.append(action)
        if w.hook:
            w.hook(action)
        if action == w.err:
            raise TimeoutError("transport details must not escape")
        if action == "put":
            assert "Authorization" not in headers and len(body) > 1024
            return 201, b""
        if action == "init":
            assert set(json.loads(body)) == {"source_info"}
            return 200, envelope({"publish_id": w.key, "upload_url": w.target})
        assert path == api.FETCH and json.loads(body) == {"publish_id": w.key}
        return 200, envelope({"status": w.status})

    monkeypatch.setattr(api, "_exchange", exchange)
    return w


def endpoint(s, acct, action):
    return reverse("composer:tt_inbox_" + action, args=[s.ws.pk, acct.pk])


def selection(s, acct, asset, post=None):
    import re

    path = s.editor if not post else reverse("composer:compose_edit", args=[s.ws.pk, post.pk])
    page = s.client.get(path, secure=True).content.decode()
    if not post:
        sheet = re.search('name="_tt08_page" value="([^"]+)"', page).group(1)
        page2 = s.client.post(
            reverse("composer:attach_pending_media", args=[s.ws.pk]),
            {"media_asset_id": asset.pk, "_tt08_page": sheet},
            secure=True,
        ).content.decode()
    else:
        page2 = page
    proof = re.search('data-tt08-account="' + str(acct.pk) + '"[^>]*data-proof="([^"]+)"', page).group(1)
    video = re.search('data-asset-id="' + str(asset.pk) + '"[^>]*data-inbox-version="([^"]+)"', page2).group(1)
    return {"proof": proof, "asset": str(asset.pk), "version": video, "post": str(post.pk) if post else ""}


def prepare(s, acct, asset, post=None):
    chosen = selection(s, acct, asset, post)
    r = s.client.post(endpoint(s, acct, "preview"), chosen, secure=True)
    assert r.status_code == 200
    return {**chosen, "ticket": r.json()["ticket"], "confirm": "inbox"}


def send(s, acct, data):
    return s.client.post(endpoint(s, acct, "send"), data, secure=True)


def advance(job):
    from apps.tiktok_inbox.queue import run_due

    type(job).objects.filter(pk=job.pk).update(next_at=timezone.now() - timedelta(seconds=1))
    run_due()
    job.refresh_from_db()


@pytest.mark.parametrize("host", ["open-upload.tiktokapis.us", "open-upload.tiktokapis.com"])
def test_returned_url_preserved_and_no_authorization(host, monkeypatch):
    from providers import tiktok_inbox as api

    seen = []

    def capture(name, method, path, headers, body):
        assert not any(k.lower() in ("authorization", "cookie", "referer") for k in headers)
        seen.append((name, method, path))
        return 201, b""

    monkeypatch.setattr(api, "_exchange", capture)
    url = sample_target(host) + "%2B%2F%3D&part=2"
    api.upload(url, b"abc", "video/quicktime")
    assert seen == [(host, "PUT", "/video/?" + url.split("?", 1)[1])]


@pytest.mark.parametrize(
    "variant",
    [
        "http",
        "unexpected",
        "private",
        "userinfo",
        "port",
        "encoded",
        "fragment",
        "blank",
        "missing",
        "twice",
        "path",
        "newline",
        "overlong",
        "scheme",
        "empty",
        "wrongtype",
    ],
)
def test_untrusted_upload_location_is_never_contacted(variant, monkeypatch):
    from providers import tiktok_inbox as api

    good = sample_target()
    host = "open-upload.tiktokapis.us"
    url = {
        "http": good.replace("https", "http"),
        "unexpected": sample_target(host + ".example.org"),
        "private": sample_target("127.0.0.1"),
        "userinfo": sample_target("local@" + host),
        "port": sample_target(host + ":8000"),
        "encoded": sample_target("%2f" + host),
        "fragment": good + "#extra",
        "blank": good.rsplit("=", 1)[0] + "=",
        "missing": good.split("&")[0],
        "twice": good + "&upload_id=9",
        "path": good.replace("/video/", "/other/"),
        "newline": good + "\r\n",
        "overlong": good + "X" * 300,
        "scheme": good.replace("https:", "file:"),
        "empty": "",
        "wrongtype": None,
    }[variant]
    monkeypatch.setattr(api, "_exchange", lambda *_: pytest.fail("unexpected transport"))
    with pytest.raises(api.InboxError, match="destination"):
        api.upload(url, b"abc", "video/mp4")


@pytest.mark.parametrize(
    "bad",
    [
        "127.0.0.1",
        "::1",
        "0.0.0.0",
        "192.168.1.1",
        "169.254.169.254",
        "fd00::5",
        "100.64.0.1",
        "::ffff:127.0.0.1",
        "224.0.0.8",
        "2001:db8::5",
        "192.0.2.22",
        "::",
    ],
)
def test_mixed_dns_fails_before_connect(bad, monkeypatch):
    from providers import tiktok_inbox as api

    addresses = [
        (socket.AF_INET, 1, 6, "", ("8.8.8.8", 443)),
        (socket.AF_INET6 if ":" in bad else socket.AF_INET, 1, 6, "", (bad, 443)),
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: addresses)
    monkeypatch.setattr(socket, "socket", lambda *a: pytest.fail("blocked before connect"))
    with pytest.raises(api.InboxError):
        api._connect("open-upload.tiktokapis.us", 5)


@pytest.mark.parametrize("peer", ["8.8.8.8", "127.0.0.1"])
def test_pinned_ip_peer_and_tls_name(monkeypatch, peer):
    from unittest.mock import MagicMock

    from providers import tiktok_inbox as api

    host = "open-upload.tiktokapis.us"
    calls = []
    sock = MagicMock()
    sock.__enter__.return_value = sock
    sock.getpeername.return_value = (peer, 443)
    tls = MagicMock()

    def dns(name, port, **kw):
        calls.append(name)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(socket, "socket", lambda *a: sock)
    monkeypatch.setattr(api.ssl, "create_default_context", lambda: tls)
    if peer == "127.0.0.1":
        with pytest.raises(api.InboxError):
            api._connect(host, 3)
        tls.wrap_socket.assert_not_called()
    else:
        api._connect(host, 3)
        tls.wrap_socket.assert_called_once_with(sock, server_hostname=host)
    assert calls == [host]
    sock.connect.assert_called_once_with(("8.8.8.8", 443))


@pytest.mark.parametrize("code", [200, 202, 206, 301, 302, 303, 307, 308, 400, 403, 416, 429, 500, 503])
def test_single_put_never_retries_or_follows_redirects(monkeypatch, code):
    from unittest.mock import MagicMock

    from providers import tiktok_inbox as api

    conn = MagicMock()
    res = conn.getresponse.return_value.__enter__.return_value
    res.status = code
    monkeypatch.setattr(api.http.client, "HTTPSConnection", lambda *a, **k: conn)
    monkeypatch.setattr(api, "_connect", lambda *a: object())
    with pytest.raises(api.InboxError):
        api.upload(sample_target(), b"body", "video/mp4")
    conn.request.assert_called_once()
    assert conn.request.call_args.args[0] == "PUT"
    assert "Authorization" not in conn.request.call_args.kwargs["headers"]
    res.read.assert_not_called()
    conn.close.assert_called_once()


def test_low_level_failure_does_not_expose_location(monkeypatch, caplog):
    from unittest.mock import MagicMock

    from providers import tiktok_inbox as api

    conn = MagicMock()
    conn.request.side_effect = TimeoutError("never-show-private-part " + sample_target())
    monkeypatch.setattr(api.http.client, "HTTPSConnection", lambda *a, **k: conn)
    monkeypatch.setattr(api, "_connect", lambda *a: object())
    with pytest.raises(api.InboxError) as err:
        api.upload(sample_target(), b"body", "video/mp4")
    assert str(err.value) == "unknown" and err.value.__context__ is None
    assert all(word not in caplog.text for word in ("never-show-private-part", "upload_token", "local-only"))


@pytest.mark.parametrize(
    ("http", "code", "reason"),
    [
        (401, "access_token_invalid", "authorization"),
        (400, "token_not_authorized_for_specified_publish_id", "authorization"),
        (200, "scope_not_authorized", "authorization"),
        (403, "spam_risk_too_many_pending_share", "limited"),
        (429, "rate_limit_exceeded", "limited"),
        (403, "spam_risk_user_banned_from_posting", "rejected"),
        (302, "ok", "unknown"),
        (503, "internal_error", "unknown"),
        (200, "unrecognized", "unknown"),
    ],
)
def test_api_failures_are_classified_without_forwarding_text(monkeypatch, http, code, reason):
    from providers import tiktok_inbox as api

    monkeypatch.setattr(api, "_exchange", lambda *a: (http, envelope({"status": "SEND_TO_USER_INBOX"}, code)))
    with pytest.raises(api.InboxError) as err:
        api.status("synthetic", HANDLE)
    assert err.value.reason == reason


@pytest.mark.parametrize(
    "handle",
    [
        None,
        7,
        "",
        "v_pub_file~123",
        "v_inbox_url~123",
        "v_inbox_file~",
        "v_inbox_file~1234\n",
        "v_inbox_file~" + "z" * 52,
    ],
)
def test_invalid_or_direct_handles_are_not_polled(handle, monkeypatch):
    from providers import tiktok_inbox as api

    monkeypatch.setattr(api, "_exchange", lambda *a: pytest.fail("unexpected call"))
    with pytest.raises(api.InboxError):
        api.status("synthetic", handle)


@pytest.mark.parametrize("size", [0, -1, True, 64000001])
def test_invalid_sizes_never_initialize(monkeypatch, size):
    from providers import tiktok_inbox as api

    monkeypatch.setattr(api, "_exchange", lambda *a: pytest.fail("unexpected call"))
    with pytest.raises(api.InboxError):
        api.initialize("synthetic", size)


@pytest.mark.parametrize(
    ("state", "why", "expected"),
    [
        ("FAILED", "auth_removed", "authorization"),
        ("FAILED", "spam_risk_too_many_posts", "limited"),
        ("FAILED", "duration_check_failed", "failed"),
        ("FAILED", "internal", "failed"),
        ("PROCESSING_UPLOAD", "", "processing"),
        ("PUBLISH_COMPLETE", "", "completed"),
        ("SEND_TO_USER_INBOX", "", "inbox"),
    ],
)
def test_final_status_categories(monkeypatch, state, why, expected):
    from providers import tiktok_inbox as api

    monkeypatch.setattr(api, "_exchange", lambda *a: (200, envelope({"status": state, "fail_reason": why})))
    assert api.status("synthetic", HANDLE) == expected


@pytest.mark.parametrize(
    "data",
    [
        {"status": "PUBLISH_COMPLETE", "publish_id": "v_pub_file~123"},
        {"status": "UNSPECIFIED"},
        {"status": "PROCESSING_DOWNLOAD"},
        {},
        None,
    ],
)
def test_invalid_status_does_not_mean_delivered(monkeypatch, data):
    from providers import tiktok_inbox as api

    monkeypatch.setattr(api, "_exchange", lambda *a: (200, envelope(data)))
    with pytest.raises(api.InboxError, match="unknown"):
        api.status("synthetic", HANDLE)


@pytest.mark.parametrize(
    "scope", [None, "", "video.publish", "video.upload.extra", "VIDEO.UPLOAD", "user.info.basic,video.list"]
)
def test_requested_or_missing_permissions_never_imply_grant(studio, scope):
    from django.core.exceptions import PermissionDenied

    from apps.tiktok_inbox.consent import check

    a = connect(studio, scope)
    assert a.missing_scopes == []
    with pytest.raises(PermissionDenied):
        check(a)


def test_existing_oauth_flow_uses_returned_not_requested_scopes(studio, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    import httpx
    from django.core.exceptions import PermissionDenied

    from apps.tiktok_inbox.consent import check
    from apps.tiktok_inbox.models import UploadGrant

    s = studio
    token = secrets.token_urlsafe()
    calls = []

    def wire(client, request, **kwargs):
        calls.append(request.url.path)
        if request.url.path == "/v2/oauth/token/":
            return httpx.Response(
                200,
                json={"access_token": token, "scope": scope, "expires_in": 3600, "open_id": "tt-demo"},
                request=request,
            )
        assert request.url.path == "/v2/user/info/"
        return httpx.Response(
            200,
            json={"error": {"code": "ok"}, "data": {"user": {"open_id": "tt-demo", "display_name": "Studio"}}},
            request=request,
        )

    monkeypatch.setattr(httpx.Client, "send", wire)
    for scope in ("video.upload", "video.publish"):
        result = s.client.post(reverse("social_accounts:connect", args=[s.ws.pk]), {"platform": "tiktok"}, secure=True)
        assert result.status_code == 302
        args = parse_qs(urlsplit(result.url).query)
        assert "video.upload" in args["scope"][0]
        state = args["state"][0]
        callback = urlsplit(args["redirect_uri"][0]).path
        assert s.client.get(callback, {"state": state, "code": "synthetic-only"}, secure=True).status_code == 302
        account = SocialAccount.objects.get(workspace=s.ws, platform="tiktok")
        grant = UploadGrant.objects.get()
        if scope == "video.upload":
            assert check(account)[1] == grant.generation
        else:
            assert not grant.receipt
            with pytest.raises(PermissionDenied):
                check(account)
    assert calls == ["/v2/oauth/token/", "/v2/user/info/"] * 2


@pytest.mark.parametrize(
    "scenario", ["rotate", "reduced", "no_scopes", "wrong_id", "app_changed", "expired", "connection_error"]
)
def test_refresh_only_preserves_same_positive_grant(studio, wire, material, scenario, settings):
    from apps.tiktok_inbox.models import Transfer
    from apps.tiktok_inbox.queue import run_due

    s = studio
    a = connect(s)
    ticket = prepare(s, a, material)
    assert send(s, a, ticket).status_code == 202
    if scenario == "app_changed":
        settings.PLATFORM_CREDENTIALS_FROM_ENV["tiktok"]["client_key"] = "rotated"
    elif scenario == "connection_error":
        SocialAccount.objects.filter(pk=a.pk).update(connection_status="error")
    elif scenario == "expired":
        SocialAccount.objects.filter(pk=a.pk).update(token_expires_at=timezone.now() - timedelta(minutes=1))
    else:
        updated = OAuthTokens(
            access_token=secrets.token_urlsafe(),
            scope={"reduced": "video.publish", "no_scopes": None}.get(scenario, "video.upload"),
            expires_in=4500,
            raw_response={"open_id": "another" if scenario == "wrong_id" else a.account_platform_id},
        )
        provider = SimpleNamespace(credentials={"client_key": "local-demo"}, refresh_token=lambda _: updated)
        assert a.refresh_oauth_token(provider, enqueue_backfill=False) == updated.access_token
    run_due()
    job = Transfer.objects.get()
    assert job.state == ("processing" if scenario == "rotate" else "blocked")
    assert wire.calls == (["init", "put"] if scenario == "rotate" else [])


@pytest.mark.parametrize(
    "scenario",
    [
        "member",
        "workspace",
        "org-member",
        "archived",
        "pending-delete",
        "required_internal",
        "required_internal_and_client",
        "viewer",
        "editor",
        "custom-no-upload",
        "expired",
        "missing",
        "unavailable",
        "org-switch",
        "disabled",
        "disconnect",
        "same-account-new-grant",
        "same-id-changed-bytes",
        "blank",
        "gone",
        "new-version",
        "org-mismatch",
        "workspace-mismatch",
        "processing-failed",
    ],
)
@pytest.mark.parametrize("moment", ["before-init", "before-put"])
def test_enforcement_at_each_phase(studio, wire, material, scenario, moment, settings):
    from apps.media_library.models import MediaAssetVersion
    from apps.members.models import CustomRole, OrgMembership
    from apps.social_accounts.models import PlatformVisibility
    from apps.tiktok_inbox.models import Transfer, UploadGrant
    from apps.tiktok_inbox.queue import process

    s = studio
    a = connect(s)
    form = prepare(s, a, material)
    assert send(s, a, form).status_code == 202
    job = Transfer.objects.get()

    def mutate():
        person = WorkspaceMembership.objects.filter(pk=s.member.pk)
        accounts = SocialAccount.objects.filter(pk=a.pk)
        assets = MediaAsset.objects.filter(pk=material.pk)
        if scenario == "member":
            person.delete()
        elif scenario == "workspace":
            accounts.update(workspace=Workspace.objects.create(organization=s.org, name="Other"))
        elif scenario == "org-member":
            OrgMembership.objects.filter(organization=s.org, user=s.user).delete()
        elif scenario == "archived":
            Workspace.objects.filter(pk=s.ws.pk).update(is_archived=True)
        elif scenario == "pending-delete":
            s.org.deletion_requested_at = timezone.now()
            s.org.save()
        elif scenario.startswith("required"):
            Workspace.objects.filter(pk=s.ws.pk).update(approval_workflow_mode=scenario)
        elif scenario in ("viewer", "editor"):
            person.update(workspace_role=scenario)
        elif scenario == "custom-no-upload":
            person.update(
                custom_role=CustomRole.objects.create(
                    organization=s.org, name="No uploads", permissions={"create_posts": True, "publish_directly": True}
                )
            )
        elif scenario == "expired":
            UploadGrant.objects.filter(account=a).update(expires_at=timezone.now() - timedelta(seconds=2))
        elif scenario == "missing":
            accounts.update(missing_scopes=["video.upload"])
        elif scenario == "unavailable":
            PlatformVisibility.objects.update_or_create(platform="tiktok", defaults={"is_visible": False})
        elif scenario == "org-switch":
            settings.STUDIO_TIKTOK_INBOX_ORGANIZATION_ID = str(s.user.pk)
        elif scenario == "disabled":
            settings.STUDIO_TIKTOK_INBOX_ENABLED = False
        elif scenario == "disconnect":
            accounts.delete()
        elif scenario == "same-account-new-grant":
            connect(s, bearer=a.oauth_access_token)
        elif scenario == "same-id-changed-bytes":
            Path(material.file.path).write_bytes(b"z" * material.file_size)
        elif scenario == "blank":
            assets.update(file="")
        elif scenario == "gone":
            assets.delete()
        elif scenario == "new-version":
            assets.update(
                current_version=MediaAssetVersion.objects.create(
                    media_asset=material, version_number=1, file=material.file
                )
            )
        elif scenario == "org-mismatch":
            assets.update(organization=None)
        elif scenario == "workspace-mismatch":
            assets.update(workspace=Workspace.objects.create(organization=s.org, name="Other"))
        elif scenario == "processing-failed":
            assets.update(processing_status="failed")
        else:
            pytest.fail("invalid test")

    if moment == "before-init":
        mutate()
    else:
        wire.hook = lambda action: mutate() if action == "init" else None
    process(job.pk)
    job.refresh_from_db()
    assert job.state == "blocked" and not job.put_at
    assert wire.calls == ([] if moment == "before-init" else ["init"])


@pytest.mark.parametrize("moment", ["init", "put", "poll"])
def test_timeout_is_not_a_retry(studio, material, wire, moment, caplog):
    from django.db import connection

    from apps.tiktok_inbox.models import Transfer
    from apps.tiktok_inbox.queue import run_due

    s = studio
    a = connect(s)
    data = prepare(s, a, material)
    wire.err = moment
    assert send(s, a, data).status_code == 202
    run_due()
    job = Transfer.objects.get()
    if moment == "poll":
        advance(job)
    assert job.state == "unknown" and (bool(job.publish_id) == (moment != "init"))
    assert send(s, a, prepare(s, a, material)).status_code == 409
    assert "transport details" not in caplog.text
    if moment == "init":
        assert job.next_at is None and wire.calls == ["init"]
        advance(job)
        assert wire.calls == ["init"]
    else:
        with connection.cursor() as cur:
            cur.execute("SELECT publish_id FROM tiktok_inbox_transfer")
            raw = cur.fetchone()[0]
            assert raw and HANDLE not in raw
        wire.err = None
        advance(job)
        assert job.state == "inbox" and wire.calls.count("init") == wire.calls.count("put") == 1
        wire.err = "poll"
        advance(job)
        assert job.state == "inbox"


@pytest.mark.parametrize("checkpoint", ["reserved", "remembered", "put-intent", "put-accepted"])
def test_recovery_is_fetch_only(studio, material, wire, checkpoint):
    from apps.tiktok_inbox import queue as q
    from apps.tiktok_inbox.models import Transfer

    s = studio
    a = connect(s)
    form = prepare(s, a, material)
    assert send(s, a, form).status_code == 202
    job, _, _ = q._claim(Transfer.objects.get().pk)
    if checkpoint != "reserved":
        job = q._remember(job, HANDLE)
    if checkpoint in ("put-intent", "put-accepted"):
        job, _ = q._before_put(job)
    if checkpoint == "put-accepted":
        q._finish(job, "processing")
    wire.status = "PROCESSING_UPLOAD"
    advance(job)
    assert wire.calls == ([] if checkpoint == "reserved" else ["poll"])
    assert job.state == ("unknown" if checkpoint == "reserved" else "processing")
    assert send(s, a, prepare(s, a, material)).status_code == 409


@pytest.mark.parametrize(
    "what",
    [
        "asset",
        "version",
        "post",
        "ticket",
        "confirm",
        "proof",
        "extra",
        "duplicate",
        "another-account",
        "other-session",
        "other-workspace",
        "actor",
        "csrf",
        "non-https",
    ],
)
def test_reject_stale_or_cross_boundaries(studio, material, wire, what):
    from django.test import Client

    from apps.tiktok_inbox.models import Transfer

    s = studio
    a = connect(s)
    form = prepare(s, a, material)
    path = endpoint(s, a, "send")
    client = s.client
    if what in form:
        form[what] = str(s.org.pk)
    elif what == "extra":
        form["post_info"] = "x"
    elif what == "duplicate":
        form["asset"] = [form["asset"]] * 2
    elif what == "another-account":
        path = endpoint(s, connect(s, remote="other"), "send")
    elif what == "other-session":
        client = Client()
        client.force_login(s.user)
    elif what == "other-workspace":
        other = Workspace.objects.create(organization=s.org, name="B")
        WorkspaceMembership.objects.create(workspace=other, user=s.user, workspace_role="owner")
        path = reverse("composer:tt_inbox_send", args=[other.pk, a.pk])
    elif what == "actor":
        s.member.workspace_role = "editor"
        s.member.save()
    elif what == "csrf":
        client = Client(enforce_csrf_checks=True)
        client.cookies.update(s.client.cookies)
    result = client.post(path, form, secure=what != "non-https")
    assert result.status_code in (400, 403, 404)
    assert not Transfer.objects.exists() and not wire.calls


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "new-attachment",
        "removed",
        "pending_review",
        "pending_client",
        "approved",
        "scheduled",
        "published",
        "replaced",
        "override",
    ],
)
def test_existing_draft_and_scheduled_sibling(studio, material, wire, change):
    from apps.tiktok_inbox.models import Transfer
    from apps.tiktok_inbox.queue import run_due

    s = studio
    a = connect(s)
    post = Post.objects.create(workspace=s.ws, author=s.user, caption="Do not alter this")
    entry = PlatformPost.objects.create(post=post, social_account=a, platform_extra={"privacy_level": "SELF_ONLY"})
    other = SocialAccount.objects.create(
        workspace=s.ws, platform="facebook", account_name="Another account", account_platform_id="alt"
    )
    sibling = PlatformPost.objects.create(
        post=post,
        social_account=other,
        status="scheduled",
        scheduled_at=timezone.now() + timedelta(days=2),
        platform_extra={"post_type": "reel"},
    )
    link = PostMedia.objects.create(post=post, media_asset=material)
    snapshot = PlatformPost.objects.values().get(pk=sibling.pk)
    payload = prepare(s, a, material, post)
    if change == "removed":
        link.delete()
    elif change == "replaced":
        Path(material.file.path).write_bytes(b"x" * material.file_size)
    elif change == "new-attachment":
        PostMedia.objects.create(
            post=post, media_asset=MediaAsset.objects.create(organization=s.org, workspace=s.ws, media_type="image")
        )
    elif change == "override":
        entry.platform_specific_media = [str(s.org.pk)]
        entry.save()
    elif change != "none":
        entry.status = change
        entry.save()
    before = PlatformPost.objects.values().get(pk=entry.pk)
    response = send(s, a, payload)
    assert response.status_code == (202 if change == "none" else 400)
    run_due()
    assert Transfer.objects.count() == int(change == "none") and wire.calls == (
        ["init", "put"] if change == "none" else []
    )
    assert (
        PlatformPost.objects.values().get(pk=sibling.pk) == snapshot
        and PlatformPost.objects.values().get(pk=entry.pk) == before
    )
    post.refresh_from_db()
    assert post.caption == "Do not alter this" and not post.published_at


@pytest.mark.django_db(transaction=True)
def test_two_users_two_tickets_one_init_one_put(studio, material, wire):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections
    from django.test import Client

    from apps.accounts.models import User
    from apps.members.models import OrgMembership
    from apps.tiktok_inbox.models import Transfer
    from apps.tiktok_inbox.queue import process

    s = studio
    a = connect(s)
    user = User.objects.create_user(email="other@example.com", name="Second editor", tos_accepted_at=timezone.now())
    OrgMembership.objects.create(organization=s.org, user=user)
    WorkspaceMembership.objects.create(workspace=s.ws, user=user, workspace_role="manager")
    c = Client()
    c.force_login(user)
    two = SimpleNamespace(client=c, ws=s.ws, editor=s.editor)
    payloads = [(x, prepare(x, a, material)) for x in [s, two]]

    def post(row):
        try:
            return send(row[0], a, row[1]).status_code
        finally:
            connections.close_all()

    def run(pk):
        try:
            process(pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(post, payloads)) == [202, 409]
        job = Transfer.objects.get()
        list(pool.map(run, [job.pk] * 2))
    assert wire.calls == ["init", "put"]
    job.refresh_from_db()
    assert job.state == "processing"
    for actor, client in [(s.user, s.client), (user, c)]:
        html = client.get(endpoint(s, a, "history"), secure=True).content
        assert (b'data-tt08-state="processing"' in html) == (job.actor_id == actor.pk)


def test_direct_post_still_classifies_unexpected_inbox_as_failure(studio, monkeypatch):
    from unittest.mock import Mock

    from apps.publisher import engine
    from apps.tiktok_inbox.models import Transfer
    from providers.types import PublishState, PublishStatus

    a = connect(studio)
    post = Post.objects.create(workspace=studio.ws, author=studio.user)
    pp = PlatformPost.objects.create(
        post=post, social_account=a, status="publishing", platform_post_id="v_pub_file~test"
    )
    remote = Mock(publish_is_async=True)
    remote.check_publish_status.return_value = PublishStatus(
        state=PublishState.INBOX, error="Finish this post on TikTok"
    )
    monkeypatch.setattr(engine, "_provider_and_access_token", lambda *args, **kwargs: (remote, "synthetic"))
    PlatformPost.objects.filter(pk=pp.pk).update(updated_at=timezone.now() - timedelta(minutes=2))
    engine.PublishEngine().confirm_pending_publishes()
    pp.refresh_from_db()
    assert pp.status == "failed" and not pp.published_at and not Transfer.objects.exists()
    remote.publish_post.assert_not_called()


def _profile_interrupted(s, a, flow, scope, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    import httpx
    from django.test import Client

    from apps.onboarding.models import ConnectionLink
    from apps.tiktok_inbox.models import UploadGrant

    calls = []
    during = []

    def fake(client, request, **kwargs):
        calls.append(request.url.path)
        if request.url.path == "/v2/oauth/token/":
            return httpx.Response(
                200,
                json={
                    "access_token": a.oauth_access_token,
                    "scope": scope,
                    "expires_in": 3600,
                    "open_id": a.account_platform_id,
                },
                request=request,
            )
        assert request.url.path == "/v2/user/info/"
        during.append(bool(UploadGrant.objects.get(account_id=a.pk).receipt))
        raise TimeoutError("profile unavailable")

    monkeypatch.setattr(httpx.Client, "send", fake)
    if flow == "invited":
        link = ConnectionLink.objects.create(
            workspace=s.ws, created_by=s.user, expires_at=timezone.now() + timedelta(hours=1)
        )
        client = Client(HTTP_HOST="studio.example.com")
        start = reverse("onboarding:connection_oauth_start", args=[link.token])
    else:
        client = s.client
        start = reverse("social_accounts:connect", args=[s.ws.pk])
    res = client.post(start, {"platform": "tiktok"}, secure=True)
    assert res.status_code == 302
    args = parse_qs(urlsplit(res.url).query)
    callback = urlsplit(args["redirect_uri"][0]).path
    result = client.get(callback, {"state": args["state"][0], "code": "synthetic-interruption"}, secure=True)
    assert result.status_code == 302 and calls == ["/v2/oauth/token/", "/v2/user/info/"]
    return during


@pytest.mark.parametrize("flow", ["regular", "invited"])
@pytest.mark.parametrize("moment", ["before-init", "before-put"])
@pytest.mark.parametrize("scope", ["video.publish", None, "video.upload"])
def test_grant_before_interrupted_profile(studio, material, wire, flow, moment, scope, monkeypatch):
    from apps.tiktok_inbox.models import Transfer, UploadGrant
    from apps.tiktok_inbox.queue import process

    s = studio
    a = connect(s)
    neighbour = connect(s, remote="untouched")
    ticket = prepare(s, a, material)
    assert send(s, a, ticket).status_code == 202
    job = Transfer.objects.get()
    original = UploadGrant.objects.get(account=a)
    before = UploadGrant.objects.values().get(account=neighbour)
    seen = []

    def reduce():
        seen.extend(_profile_interrupted(s, a, flow, scope, monkeypatch))

    if moment == "before-init":
        reduce()
    else:
        wire.hook = lambda step: reduce() if step == "init" else None
    process(job.pk)
    job.refresh_from_db()
    current = UploadGrant.objects.get(account=a)
    positive = scope == "video.upload"
    assert wire.calls == (["init", "put"] if positive else ["init"] if moment == "before-put" else [])
    assert (
        seen == [positive]
        and bool(current.receipt) == positive
        and (current.generation == original.generation) == positive
    )
    assert job.state == ("processing" if positive else "blocked")
    assert UploadGrant.objects.values().get(account=neighbour) == before
    assert SocialAccount.objects.get(pk=a.pk).oauth_access_token == a.oauth_access_token
    assert not PlatformPost.objects.exists()


def _cut(material, actor, complete):
    from apps.media_library.services import create_version
    from apps.media_library.tasks import process_video_trim

    keyframes(material)
    v = create_version(material, material.file, "Trimmed to 0.0s - 2.5s", actor)
    if complete:
        process_video_trim.now(str(v.pk), 0.0, 2.5)
        v.refresh_from_db()
        material.refresh_from_db()
        assert (
            v.file.name != material.file.name
            and v.duration == material.duration == _decoded_video_metadata(v.file.path)["duration_seconds"]
            and 2.4 <= v.duration <= 2.6
        )
        assert v.file_size == len(Path(v.file.path).read_bytes()) > 1024
    return v


@pytest.mark.parametrize("where", ["new", "saved"])
def test_finalized_trim_only_not_original(studio, material, monkeypatch, where):
    import hashlib

    from apps.tiktok_inbox.models import Transfer
    from apps.tiktok_inbox.queue import run_due
    from providers import tiktok_inbox as api

    s = studio
    a = connect(s)
    v = _cut(material, s.user, True)
    original = Path(material.file.path).read_bytes()
    edited = Path(v.file.path).read_bytes()
    assert original != edited
    post = None
    if where == "saved":
        post = Post.objects.create(workspace=s.ws, author=s.user)
        PlatformPost.objects.create(post=post, social_account=a)
        PostMedia.objects.create(post=post, media_asset=material)
    chosen = selection(s, a, material, post)
    preview = s.client.post(endpoint(s, a, "preview"), chosen, secure=True)
    assert preview.status_code == 200
    captured = []
    sizes = []

    def capture(host, method, path, headers, body):
        if method == "PUT":
            captured.append((body == edited, body == original, headers["Content-Type"], headers["Content-Length"]))
            return 201, b""
        assert path == api.INIT
        sizes.append(json.loads(body)["source_info"]["video_size"])
        return 200, envelope({"publish_id": HANDLE, "upload_url": sample_target()})

    monkeypatch.setattr(api, "_exchange", capture)
    result = send(s, a, {**chosen, "ticket": preview.json()["ticket"], "confirm": "inbox"})
    assert result.status_code == 202
    run_due()
    assert captured == [(True, False, "video/mp4", str(len(edited)))] and sizes == [len(edited)]
    j = Transfer.objects.get()
    assert j.state == "processing" and j.content_hash == hashlib.sha256(edited).hexdigest()
    assert (
        preview.json()["size"] == len(edited)
        and preview.json()["revision"] == v.version_number
        and preview.json()["poster"].startswith("data:image/jpeg;base64,")
    )
    assert Path(material.file.path).read_bytes() == original


@pytest.mark.parametrize(
    "case", ["pending", "missing", "unlinked", "size", "changed-in-place", "before-put", "wrong-owner"]
)
def test_wrong_or_incomplete_version_never_falls_back(studio, material, wire, case):
    from apps.tiktok_inbox.models import Transfer
    from apps.tiktok_inbox.queue import run_due

    s = studio
    a = connect(s)
    v = _cut(material, s.user, case != "pending")
    if case in ("changed-in-place", "before-put"):
        form = prepare(s, a, material)
        assert send(s, a, form).status_code == 202

        def replace():
            Path(v.file.path).write_bytes(b"0" * v.file_size)

        if case == "before-put":
            wire.hook = lambda step: replace() if step == "init" else None
        else:
            replace()
        run_due()
        assert wire.calls == (["init"] if case == "before-put" else []) and Transfer.objects.get().state == "blocked"
    else:
        payload = selection(s, a, material)
        if case == "missing":
            v.file = ""
            v.save(update_fields=["file"])
        if case == "unlinked":
            MediaAsset.objects.filter(pk=material.pk).update(current_version=None)
        if case == "size":
            v.file_size += 1
            v.save(update_fields=["file_size"])
        if case == "wrong-owner":
            v.media_asset = MediaAsset.objects.create(workspace=s.ws, organization=s.org, media_type="video")
            v.save(update_fields=["media_asset"])
        assert s.client.post(endpoint(s, a, "preview"), payload, secure=True).status_code == 400
        assert not Transfer.objects.exists() and not wire.calls


def keyframes(material):
    import subprocess
    from pathlib import Path

    path = Path(material.file.path)
    source = path.read_bytes()
    assert source[4:8] == b"ftyp"
    encoded = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-i",
            "pipe:0",
            "-g",
            "12",
            "-bf",
            "0",
            "-vcodec",
            "libx264",
            "-movflags",
            "frag_keyframe+empty_moov",
            "-f",
            "mp4",
            "pipe:1",
        ],
        input=source,
        capture_output=True,
        check=True,
        timeout=15,
    ).stdout
    assert len(encoded) > 1024 and encoded != source
    path.write_bytes(encoded)
    material.file_size = len(encoded)
    material.save(update_fields=["file_size"])
    material.refresh_from_db()


@pytest.mark.parametrize("flow", ["regular", "invited"])
@pytest.mark.parametrize("scope", ["video.publish", None, "video.upload"])
def test_fence_checkpoint(studio, flow, scope, monkeypatch):
    from apps.tiktok_inbox import consent as c
    from apps.tiktok_inbox.models import UploadGrant

    s = studio
    a = connect(s)
    neighbour = connect(s, remote="untouched")
    hook = c.fence_exchange
    route = []

    def sample(ws, org, client, tokens):
        old = UploadGrant.objects.get(account=a)
        route.extend(
            [
                str(ws) == str(s.ws.pk),
                str(org) == str(s.ws.organization_id),
                client == "local-demo",
                tokens.scope == scope,
                tokens.access_token == a.oauth_access_token,
                old.receipt == c._proof(a, client, tokens.access_token),
                c._permits_upload(tokens),
            ]
        )
        stamp = hook(ws, org, client, tokens)
        route.append(bool(UploadGrant.objects.get(account=a).receipt))
        return stamp

    monkeypatch.setattr(c, "fence_exchange", sample)
    before = _profile_interrupted(s, a, flow, scope, monkeypatch)
    assert (route, before) == ([True] * 6 + [scope == "video.upload"] * 2, [scope == "video.upload"]), "".join(
        str(int(x)) for x in route + before
    )
    assert bool(UploadGrant.objects.get(account=neighbour).receipt)


def _editor_page(s, a):
    import re

    html = s.client.get(s.editor, secure=True).content.decode()
    proof = re.search('data-tt08-account="' + str(a.pk) + '"[^>]*data-proof="([^"]+)"', html).group(1)
    sheet = re.search('name="_tt08_page" value="([^"]+)"', html)
    return proof, sheet.group(1) if sheet else ""


def _pick(s, page, asset):
    import re

    attach = reverse("composer:attach_pending_media", args=[s.ws.pk])
    res = s.client.post(attach, {"media_asset_id": asset.pk, "_tt08_page": page}, secure=True)
    assert res.status_code == 200
    return re.search(
        'data-asset-id="' + str(asset.pk) + '"[^>]*data-inbox-version="([^"]+)"', res.content.decode()
    ).group(1)


def _first_save(s, page, caption):
    res = s.client.post(
        reverse("composer:autosave", args=[s.ws.pk]), {"caption": caption, "_tt08_page": page}, secure=True
    )
    assert res.status_code == 200
    event = json.loads(res["HX-Trigger"])["autosaved"]
    assert event["isNew"]
    return event["postId"], event.get("inboxPage", "")


@pytest.mark.parametrize(
    "route",
    [
        "before",
        "after",
        "other-page",
        "other-binding",
        "other-post",
        "no-binding",
        "extra-media",
        "removed",
        "waiting-review",
    ],
)
def test_autosave_page_isolation(studio, material, wire, route):
    from apps.tiktok_inbox.models import Transfer

    s = studio
    a = connect(s)
    proof, page = _editor_page(s, a)
    other_proof, second = _editor_page(s, a)
    if route == "before":
        first = _pick(s, page, material)
    other_id, different_binding = _first_save(s, second, "Sibling")
    assert not PostMedia.objects.filter(post_id=other_id).exists()
    draft, binding = _first_save(s, page, "Original")
    if route != "before":
        first = _pick(s, binding, material)
    assert list(PostMedia.objects.values_list("post_id", "media_asset_id")) == [
        (Post.objects.get(pk=draft).pk, material.pk)
    ]
    payload = {"asset": str(material.pk), "proof": proof, "post": draft, "version": first, "binding": binding}
    if route == "other-page":
        payload["proof"] = other_proof
    if route == "other-binding":
        payload["binding"] = different_binding
    if route == "other-post":
        payload["post"] = other_id
    if route == "no-binding":
        payload.pop("binding")
    if route == "extra-media":
        PostMedia.objects.create(
            post_id=draft,
            media_asset=MediaAsset.objects.create(workspace=s.ws, organization=s.org, media_type="image"),
            position=3,
        )
    if route == "removed":
        PostMedia.objects.filter(post_id=draft).delete()
    if route == "waiting-review":
        PlatformPost.objects.create(post_id=draft, social_account=a, status="pending_review")
    reply = s.client.post(endpoint(s, a, "preview"), payload, secure=True)
    if route in ("before", "after"):
        assert reply.status_code == 200 and binding and page != second and page != binding
        full = {**payload, "ticket": reply.json()["ticket"], "confirm": "inbox"}
        assert send(s, a, {**full, "binding": different_binding}).status_code in (400, 403)
        assert send(s, a, full).status_code == 202 and str(Transfer.objects.get().post_id) == draft
        assert send(s, a, full).status_code == 409
    else:
        assert reply.status_code in (400, 403) and not Transfer.objects.exists()
    assert not wire.calls and not PostMedia.objects.filter(post_id=other_id).exists()
    assert Post.objects.get(pk=other_id).caption == "Sibling"


@pytest.mark.parametrize("which", ["own", "borrow", "multiple", "cleared"])
def test_unsaved_editor_requires_only_its_own_selection(studio, material, wire, which):
    from apps.tiktok_inbox.models import Transfer

    s = studio
    a = connect(s)
    proof, page = _editor_page(s, a)
    other_proof, _ = _editor_page(s, a)
    stamp = _pick(s, page, material)
    if which == "multiple":
        second = MediaAsset.objects.create(
            workspace=s.ws, organization=s.org, media_type="image", file=ContentFile(b"test", name="synthetic.jpg")
        )
        res = s.client.post(
            reverse("composer:attach_pending_media", args=[s.ws.pk]),
            {"media_asset_id": second.pk, "_tt08_page": page},
            secure=True,
        )
        assert res.status_code == 200
    if which == "cleared":
        assert (
            s.client.post(
                reverse("composer:remove_pending_media", args=[s.ws.pk, material.pk]), {"_tt08_page": page}, secure=True
            ).status_code
            == 200
        )
    data = {
        "asset": str(material.pk),
        "proof": other_proof if which == "borrow" else proof,
        "post": "",
        "version": stamp,
    }
    res = s.client.post(endpoint(s, a, "preview"), data, secure=True)
    assert res.status_code == 200 if which == "own" else res.status_code in (400, 403)
    assert not wire.calls and not Transfer.objects.exists() and not Post.objects.exists()


def test_saved_picker_does_not_mutate_a_reviewed_sibling(studio, material, wire):
    from apps.tiktok_inbox.models import Transfer

    s = studio
    a = connect(s)
    _, page = _editor_page(s, a)
    draft, binding = _first_save(s, page, "Body")
    sibling = connect(s, remote="second")
    row = PlatformPost.objects.create(post_id=draft, social_account=sibling, status="approved")
    res = s.client.post(
        reverse("composer:attach_pending_media", args=[s.ws.pk]),
        {"media_asset_id": material.pk, "_tt08_page": binding},
        secure=True,
    )
    row.refresh_from_db()
    assert res.status_code in (400, 403, 409) and row.status == "approved"
    assert not PostMedia.objects.exists() and not Transfer.objects.exists() and not wire.calls


def _decoded_video_metadata(path):
    """Measure decoded video from the fixture with FFmpeg where ffprobe is not installed."""
    import subprocess
    from fractions import Fraction

    lines = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:v:0", "-f", "framecrc", "-"],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.splitlines()
    scale = Fraction(next(line.split(": ")[1] for line in lines if line.startswith("#tb 0:")))
    dims = next(line.split(": ")[1] for line in lines if line.startswith("#dimensions 0:"))
    w, h = map(int, dims.split("x"))
    length = sum(int(line.split(",")[3]) for line in lines if line.startswith("0,"))
    assert length > 0 and h > w > 0
    return {"duration_seconds": float(length * scale), "width": w, "height": h}


@pytest.mark.parametrize("stage", ["new", "autosaved", "reopened"])
@pytest.mark.parametrize("change", ["none", "different-bytes", "cut", "metadata-after-preview"])
def test_original_editor_upload_after_processing(studio, wire, tmp_path, settings, monkeypatch, stage, change):
    import hashlib
    import re

    from django.core.files.uploadedfile import SimpleUploadedFile

    from apps.media_library import tasks
    from apps.media_library.services import create_version
    from apps.tiktok_inbox.models import Transfer
    from apps.tiktok_inbox.queue import process

    s = studio
    settings.MEDIA_ROOT = tmp_path
    a = connect(s)
    proof, marker = _editor_page(s, a)
    raw = demo_video()
    completed = tasks.process_media_asset.now
    deferred = []
    monkeypatch.setattr(tasks, "process_media_asset", deferred.append)
    draft = ""
    extra = {}
    if stage != "new":
        draft, marker = _first_save(s, marker, "My video")
        extra = {"binding": marker}
        if stage == "reopened":
            editor = s.client.get(reverse("composer:compose_edit", args=[s.ws.pk, draft]), secure=True).content.decode()
            proof = re.search('data-tt08-account="' + str(a.pk) + '"[^>]*data-proof="([^"]+)"', editor).group(1)
            marker = ""
            extra = {}
    upload = (
        reverse("composer:upload_media_post", args=[s.ws.pk, draft])
        if draft
        else reverse("composer:upload_media", args=[s.ws.pk])
    )
    fields = {"file": SimpleUploadedFile("my-clip.mp4", raw, content_type="video/mp4")}
    if marker:
        fields["_tt08_page"] = marker
    r = s.client.post(upload, fields, secure=True)
    assert r.status_code == 200
    uid = r["X-Uploaded-Asset-Id"]
    asset = MediaAsset.objects.get(pk=uid)
    assert deferred == [uid] and asset.processing_status == "pending" and not asset.current_version_id
    stamp = re.search('data-asset-id="' + uid + '"[^>]*data-inbox-version="([^"]+)"', r.content.decode()).group(1)
    form = {"proof": proof, "version": stamp, "asset": uid, "post": draft, **extra}
    url = endpoint(s, a, "preview")
    assert s.client.post(url, form, secure=True).status_code == 400
    import shutil

    if not shutil.which("ffprobe"):
        monkeypatch.setattr(tasks, "extract_video_metadata", _decoded_video_metadata)
    completed(uid)
    asset.refresh_from_db()
    assert asset.processing_status == "completed" and asset.duration > 0 and asset.thumbnail and asset.width > 0
    assert not wire.calls and not Transfer.objects.exists()
    if change == "different-bytes":
        path = Path(asset.file.path)
        path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    elif change == "cut":
        create_version(asset, asset.file, "Trimmed to 0.0s - 2.5s", s.user)
    pre = s.client.post(url, form, secure=True)
    if change in ("different-bytes", "cut"):
        assert pre.status_code == 400 and not wire.calls and not Transfer.objects.exists()
        return
    assert pre.status_code == 200
    assert (
        pre.json()["size"] == len(raw)
        and not pre.json()["revision"]
        and pre.json()["poster"].startswith("data:image/jpeg;base64,")
    )
    if change == "metadata-after-preview":
        MediaAsset.objects.filter(pk=uid).update(duration=asset.duration + 1)
    result = send(s, a, {**form, "ticket": pre.json()["ticket"], "confirm": "inbox"})
    if change == "metadata-after-preview":
        assert result.status_code == 400 and not Transfer.objects.exists() and not wire.calls
        return
    assert result.status_code == 202
    transfer = Transfer.objects.get()
    assert transfer.asset_id == asset.pk and transfer.content_hash == hashlib.sha256(raw).hexdigest() and not wire.calls
    process(transfer.pk)
    assert wire.calls == ["init", "put"] and not PlatformPost.objects.exists()


@pytest.mark.parametrize("stage", ["new", "bound"])
@pytest.mark.parametrize("method", ["autosave", "save"])
@pytest.mark.parametrize("hours", [1, 25])
def test_ordinary_draft_lifetime_follows_live_session(studio, wire, monkeypatch, stage, method, hours):
    import time

    from django.core import signing

    from apps.tiktok_inbox.models import Transfer

    s = studio
    a = connect(s)
    other = SocialAccount.objects.create(
        workspace=s.ws,
        platform="facebook",
        account_platform_id="independent",
        account_name="Notebook",
        connection_status="connected",
    )
    _, marker = _editor_page(s, a)
    assert marker
    draft = ""
    if stage == "bound":
        draft, marker = _first_save(s, marker, "First draft")
    # Advance only the signer clock, not the server or the authenticated test session.
    clock = time.time() + hours * 3600
    monkeypatch.setattr(signing, "time", SimpleNamespace(time=lambda: clock))
    name = "autosave" if method == "autosave" else "save_post"
    path = reverse("composer:" + name + ("_edit" if draft else ""), args=[s.ws.pk, draft] if draft else [s.ws.pk])
    form = {
        "caption": "Still editing",
        "selected_accounts": str(other.pk),
        "_tt08_page": marker,
        "_autosave_post_id": draft,
    }
    if method == "save":
        form["action"] = "save_draft"
    result = s.client.post(path, form, secure=True, HTTP_HX_REQUEST="true")
    assert result.wsgi_request.user.pk == s.user.pk
    assert result.status_code == (200 if method == "autosave" else 204)
    post = Post.objects.get()
    assert post.caption == "Still editing" and post.author_id == s.user.pk and (not draft or str(post.pk) == draft)
    assert (
        not Transfer.objects.exists() and not wire.calls and not PlatformPost.objects.filter(social_account=a).exists()
    )
    if method == "save":
        row = PlatformPost.objects.get()
        assert (
            row.social_account_id == other.pk
            and row.status == "draft"
            and not row.published_at
            and not row.scheduled_at
        )
    else:
        assert not PlatformPost.objects.exists()


def _sibling_space(s):
    ws = Workspace.objects.create(organization=s.org, name="Second studio")
    member = WorkspaceMembership.objects.create(workspace=ws, user=s.user, workspace_role="owner")
    return SimpleNamespace(
        client=s.client, org=s.org, user=s.user, ws=ws, member=member, editor=reverse("composer:compose", args=[ws.pk])
    )


@pytest.mark.parametrize("flow", ["regular", "invited"])
@pytest.mark.parametrize("point", ["pre-init", "pre-put"])
@pytest.mark.parametrize("mode", ["reduced", "missing", "other-token", "retained"])
def test_shared_bearer_negative_evidence(studio, wire, material, monkeypatch, flow, point, mode):
    from apps.tiktok_inbox.models import Transfer, UploadGrant
    from apps.tiktok_inbox.queue import process

    s = studio
    a = connect(s)
    peer = _sibling_space(s)
    b = connect(peer, bearer=a.oauth_access_token if mode != "other-token" else None)
    independent = connect(peer, remote="neighbor")
    before = UploadGrant.objects.values().get(account=independent)
    prior = UploadGrant.objects.get(account=a)
    assert send(s, a, prepare(s, a, material)).status_code == 202
    job = Transfer.objects.get()
    scope = {"missing": None, "retained": "video.upload"}.get(mode, "video.publish")
    seen = []

    def observe():
        seen.extend(_profile_interrupted(peer, b, flow, scope, monkeypatch))

    if point == "pre-init":
        observe()
    else:
        wire.hook = lambda step: observe() if step == "init" else None
    process(job.pk)
    job.refresh_from_db()
    keep = mode in ("retained", "other-token")
    assert seen == [mode == "retained"]
    assert UploadGrant.objects.values().get(account=independent) == before
    assert wire.calls == (["init", "put"] if keep else ["init"] if point == "pre-put" else [])
    current = UploadGrant.objects.get(account=a)
    assert bool(current.receipt) == keep and (current.generation == prior.generation) == keep
    assert job.state == ("processing" if keep else "blocked")
    assert not PlatformPost.objects.exists() and not Post.objects.exists()


def _local_observation(s, a, scope="video.upload"):
    from apps.tiktok_inbox import consent

    tokens = OAuthTokens(
        access_token=a.oauth_access_token, expires_in=7200, scope=scope, raw_response={"open_id": a.account_platform_id}
    )
    point = consent.fence_exchange(s.ws.pk, s.org.pk, "local-demo", tokens)
    assert point is not None
    return ("local-demo", tokens, point)


@pytest.mark.parametrize("barrier", ["current", "invalidated", "sibling-invalidated", "different-token"])
def test_profile_write_requires_current_exchange(studio, wire, barrier):
    # A single transactional compare-and-set at the write seam. No live
    # callbacks, concurrent requests or reuse of an OAuth code or state.
    from django.core.exceptions import PermissionDenied
    from django.db import transaction

    from apps.tiktok_inbox import consent
    from apps.tiktok_inbox.models import UploadGrant

    s = studio
    a = connect(s)
    checkpoint = _local_observation(s, a)
    if barrier != "current":
        other = _sibling_space(s) if barrier != "invalidated" else s
        observed = SimpleNamespace(
            oauth_access_token=secrets.token_urlsafe() if barrier == "different-token" else a.oauth_access_token,
            account_platform_id=a.account_platform_id,
        )
        _local_observation(other, observed, "video.publish")
    valid = barrier in ("current", "different-token")
    if not valid:
        assert not UploadGrant.objects.get(account=a).receipt
    saved = False
    try:
        with transaction.atomic():
            locked = SocialAccount.objects.select_for_update().get(pk=a.pk)
            consent.record(locked, checkpoint)
            saved = True
    except PermissionDenied:
        pass
    assert bool(UploadGrant.objects.get(account=a).receipt) == valid
    assert saved == valid and not wire.calls
    assert (b"data-tt08-start" in s.client.get(s.editor, secure=True).content) == valid


@pytest.mark.parametrize("scope", ["video.upload", "video.publish", None])
def test_shared_bearer_refresh(studio, wire, scope):
    from apps.tiktok_inbox.models import UploadGrant

    s = studio
    a = connect(s)
    peer = _sibling_space(s)
    b = connect(peer, bearer=a.oauth_access_token)
    independent = connect(s, remote="not-shared")
    before = UploadGrant.objects.values().get(account=independent)
    original = UploadGrant.objects.get(account=a)
    result = OAuthTokens(
        access_token=b.oauth_access_token, expires_in=3600, scope=scope, raw_response={"open_id": b.account_platform_id}
    )
    provider = SimpleNamespace(credentials={"client_key": "local-demo"}, refresh_token=lambda _: result)
    assert b.refresh_oauth_token(provider, enqueue_backfill=False) == result.access_token
    current = UploadGrant.objects.get(account=a)
    keep = scope == "video.upload"
    assert bool(current.receipt) == keep and (current.generation == original.generation) == keep
    assert bool(UploadGrant.objects.get(account=b).receipt) == keep
    assert UploadGrant.objects.values().get(account=independent) == before and not wire.calls


def test_fresh_scope_is_not_shared_across_workspaces(studio, wire):
    from apps.tiktok_inbox.models import UploadGrant

    s = studio
    a = connect(s)
    peer = _sibling_space(s)
    b = connect(peer, bearer=a.oauth_access_token)
    _local_observation(peer, b, "video.publish")
    new = connect(peer, bearer=b.oauth_access_token)
    assert UploadGrant.objects.get(account=new).receipt
    assert not UploadGrant.objects.get(account=a).receipt
    assert b"data-tt08-start" not in s.client.get(s.editor, secure=True).content
    assert b"data-tt08-start" in s.client.get(peer.editor, secure=True).content and not wire.calls


@pytest.mark.parametrize("mode", ["other-app", "other-tenant", "no-open-id", "wrong-open-id"])
def test_credential_boundary(studio, wire, mode):
    from apps.organizations.models import Organization
    from apps.tiktok_inbox.consent import fence_exchange
    from apps.tiktok_inbox.models import UploadGrant

    s = studio
    a = connect(s)
    before = UploadGrant.objects.values().get(account=a)
    org = Organization.objects.create(name="Separate tenant") if mode == "other-tenant" else s.org
    peer = Workspace.objects.create(organization=org, name="Separate workspace")
    key = "different-app" if mode == "other-app" else "local-demo"
    isolated = mode in ("other-app", "other-tenant")
    subject = a.account_platform_id if isolated else "wrong"
    result = OAuthTokens(
        access_token=a.oauth_access_token,
        expires_in=3600,
        scope="video.publish" if isolated else "video.upload",
        raw_response={} if mode == "no-open-id" else {"open_id": subject},
    )
    fence_exchange(peer.pk, org.pk, key, result)
    current = UploadGrant.objects.values().get(account=a)
    assert (current == before) == isolated and bool(current["receipt"]) == isolated
    assert UploadGrant.objects.count() == 1 and not wire.calls


def test_invitation_records_only_its_workspace(studio, wire, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    import httpx
    from django.test import Client

    from apps.onboarding.models import ConnectionLink, ConnectionLinkUsage
    from apps.tiktok_inbox.consent import check
    from apps.tiktok_inbox.models import UploadGrant

    s = studio
    a = connect(s)
    original = UploadGrant.objects.get(account=a)
    peer = _sibling_space(s)
    calls = []

    def external(client, request, **kwargs):
        calls.append(request.url.path)
        if request.url.path == "/v2/oauth/token/":
            return httpx.Response(
                200,
                json={
                    "access_token": a.oauth_access_token,
                    "expires_in": 3600,
                    "scope": "video.upload",
                    "open_id": a.account_platform_id,
                },
                request=request,
            )
        assert request.url.path == "/v2/user/info/"
        return httpx.Response(
            200,
            json={
                "error": {"code": "ok"},
                "data": {"user": {"open_id": a.account_platform_id, "display_name": "Second"}},
            },
            request=request,
        )

    monkeypatch.setattr(httpx.Client, "send", external)
    link = ConnectionLink.objects.create(
        workspace=peer.ws, created_by=s.user, expires_at=timezone.now() + timedelta(hours=1)
    )
    invite = Client(HTTP_HOST="studio.example.com")
    res = invite.post(
        reverse("onboarding:connection_oauth_start", args=[link.token]), {"platform": "tiktok"}, secure=True
    )
    assert res.status_code == 302
    params = parse_qs(urlsplit(res.url).query)
    response = invite.get(
        urlsplit(params["redirect_uri"][0]).path, {"state": params["state"][0], "code": "synthetic-invite"}, secure=True
    )
    assert response.status_code == 302 and calls == ["/v2/oauth/token/", "/v2/user/info/"]
    b = ConnectionLinkUsage.objects.get(connection_link=link).social_account
    assert b.workspace_id == peer.ws.pk and b.pk != a.pk and check(b)[0] != check(a)[0]
    grant = UploadGrant.objects.get(account=b)
    assert check(a)[1] == original.generation and grant.generation != original.generation
    assert grant.receipt != original.receipt and grant.credential == original.credential and not wire.calls


@pytest.mark.parametrize("bound", [True, False])
def test_superseded_evidence_cannot_modify_login(studio, wire, bound):
    from django.core.exceptions import PermissionDenied

    from apps.social_accounts.views import _create_or_update_account
    from apps.tiktok_inbox.models import UploadGrant

    s = studio
    original = connect(s) if bound else None
    subject = original or SimpleNamespace(account_platform_id="not-linked", oauth_access_token=secrets.token_urlsafe())
    observed = _local_observation(s, subject)
    _local_observation(s, subject, "video.publish")
    before = UploadGrant.objects.values().first()
    with pytest.raises(PermissionDenied):
        _create_or_update_account(
            workspace_id=s.ws.pk,
            platform="tiktok",
            profile=AccountProfile(platform_id=subject.account_platform_id, name="Rejected update"),
            access_token=subject.oauth_access_token,
            expires_in=3600,
            tiktok_consent=observed,
        )
    assert UploadGrant.objects.values().first() == before and not wire.calls
    if original:
        original.refresh_from_db()
        assert original.account_name == "Local Studio" and not before["receipt"]
    else:
        assert not SocialAccount.objects.exists() and before is None
