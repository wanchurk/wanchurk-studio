"""Reopen a real upload and exercise shared-credential failures without network I/O."""

import shutil
from pathlib import Path

import httpx
import pytest
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.urls import reverse

from apps.composer.models import PlatformPost, Post
from apps.media_library import tasks
from apps.media_library.models import MediaAsset
from apps.media_library.services import create_version
from apps.social_accounts.models import SocialAccount
from apps.tiktok_inbox import consent, queue
from apps.tiktok_inbox.models import Transfer, UploadFence, UploadGrant
from providers import tiktok_inbox as api
from providers.tiktok import TikTokProvider
from tests import test_tiktok_inbox as base

studio = base.studio
wire = base.wire
material = base.material


@pytest.mark.parametrize("phase", ["pending", "processing"])
@pytest.mark.parametrize(
    "change", ["none", "swap-before-open", "swap-after-open", "trim", "after-preview", "after-confirm"]
)
def test_reopen_during_upload(studio, settings, tmp_path, wire, monkeypatch, phase, change):
    s = studio
    settings.MEDIA_ROOT = tmp_path
    account = base.connect(s)
    _, sheet = base._editor_page(s, account)
    draft, binding = base._first_save(s, sheet, "Original draft")
    post = Post.objects.get(pk=draft)
    raw = base.demo_video()
    complete = tasks.process_media_asset.now
    deferred = []
    monkeypatch.setattr(tasks, "process_media_asset", deferred.append)
    if not shutil.which("ffprobe"):
        monkeypatch.setattr(tasks, "extract_video_metadata", base._decoded_video_metadata)
    upload = reverse("composer:upload_media_post", args=[s.ws.pk, draft])
    response = s.client.post(
        upload,
        {"file": SimpleUploadedFile("reopen.mp4", raw, content_type="video/mp4"), "_tt08_page": binding},
        secure=True,
    )
    assert response.status_code == 200
    uid = response["X-Uploaded-Asset-Id"]
    asset = MediaAsset.objects.get(pk=uid)
    assert deferred == [uid] and asset.processing_status == "pending"
    path = Path(asset.file.path)
    swapped = raw[:-1] + bytes([raw[-1] ^ 1])
    if change == "swap-before-open":
        path.write_bytes(swapped)
    preview = base.endpoint(s, account, "preview")
    form = {}

    def reopen():
        assert MediaAsset.objects.get(pk=uid).processing_status == phase
        form.update(base.selection(s, account, asset, post))
        assert s.client.post(preview, form, secure=True).status_code == 400

    if phase == "pending":
        reopen()
    else:
        process_video = tasks._process_video

        def during_processing(row):
            reopen()
            process_video(row)

        monkeypatch.setattr(tasks, "_process_video", during_processing)
    complete(uid)
    asset.refresh_from_db()
    assert form and asset.processing_status == "completed" and asset.duration > 0 and asset.thumbnail
    assert not wire.calls and not Transfer.objects.exists()
    if change == "swap-after-open":
        path.write_bytes(swapped)
    if change == "trim":
        create_version(asset, asset.file, "Trimmed to 0.0s - 2.5s", s.user)
    res = s.client.post(preview, form, secure=True)
    if change in ("swap-before-open", "swap-after-open", "trim"):
        assert res.status_code == 400 and not wire.calls and not Transfer.objects.exists()
        return
    assert res.status_code == 200
    assert res.json()["size"] == len(raw) and res.json()["poster"].startswith("data:image/jpeg;base64,")
    if change == "after-preview":
        MediaAsset.objects.filter(pk=uid).update(duration=asset.duration + 1)
    data = {**form, "ticket": res.json()["ticket"], "confirm": "inbox"}
    result = base.send(s, account, data)
    if change == "after-preview":
        assert result.status_code == 400 and not Transfer.objects.exists() and not wire.calls
        return
    assert result.status_code == 202 and base.send(s, account, data).status_code == 409
    job = Transfer.objects.get()
    if change == "after-confirm":
        MediaAsset.objects.filter(pk=uid).update(thumbnail="replaced.jpg")
    uploaded = []
    exchange = api._exchange

    def capture(host, method, target, headers, body):
        if method == "PUT":
            uploaded.append(body)
        return exchange(host, method, target, headers, body)

    monkeypatch.setattr(api, "_exchange", capture)
    queue.process(job.pk)
    queue.process(job.pk)
    job.refresh_from_db()
    if change == "after-confirm":
        assert job.state == "blocked" and not wire.calls and not uploaded
    else:
        assert job.state == "processing" and wire.calls == ["init", "put"] and uploaded == [raw]
        assert base.send(s, account, base.prepare(s, account, asset, post)).status_code == 409
    post.refresh_from_db()
    assert post.caption == "Original draft" and not PlatformPost.objects.exists()


def _queued(s, account, asset):
    assert base.send(s, account, base.prepare(s, account, asset)).status_code == 202
    return Transfer.objects.get(account_id=account.pk)


def _assert_invalidated(account, before, fence, stale):
    after = UploadGrant.objects.get(account=account)
    assert not after.receipt and not after.credential and after.expires_at is None
    assert after.generation != before.generation
    assert UploadFence.objects.get(pk=fence.pk).revision != fence.revision
    with pytest.raises(PermissionDenied):
        consent.check(account)
    with pytest.raises(PermissionDenied), transaction.atomic():
        consent.record(account, stale)
    assert not UploadGrant.objects.get(account=account).receipt


@pytest.mark.parametrize(
    ("step", "http", "error", "invalid"),
    [
        ("init", 200, "scope_not_authorized", True),
        ("init", 403, "scope_permission_missed", True),
        ("init", 401, "access_token_invalid", True),
        ("init", 400, "access_token_expired", True),
        ("poll", 403, "scope_not_authorized", True),
        ("poll", 401, "access_token_invalid", True),
        ("poll", 401, "token_not_authorized_for_specified_publish_id", False),
        ("poll", 400, "token_not_authorized_for_specified_publish_id", False),
        ("init", 403, "token_not_authorized_for_specified_publish_id", False),
        ("init", 429, "rate_limit_exceeded", False),
        ("init", 503, "scope_not_authorized", False),
        ("init", 403, "invalid_param", False),
        ("init", 0, "timeout", False),
    ],
)
def test_credential_refusal(studio, material, wire, monkeypatch, step, http, error, invalid):
    s = studio
    account = base.connect(s)
    other = base._sibling_space(s)
    shared = base.connect(other, bearer=account.oauth_access_token)
    neighbor = base.connect(other, remote="unrelated")
    untouched = UploadGrant.objects.values().get(account=neighbor)
    stale = base._local_observation(other, shared)
    before = UploadGrant.objects.get(account=shared)
    fence = UploadFence.objects.get(pk=before.credential)
    material.workspace = None
    material.save(update_fields=["workspace"])
    job = _queued(s, account, material)
    peer = _queued(other, shared, material)
    exchange = api._exchange
    attempts = []

    def refuse(host, method, path, headers, body):
        if path == (api.INIT if step == "init" else api.FETCH) and not attempts:
            attempts.append(path)
            if not http:
                raise TimeoutError
            return http, base.envelope({}, error)
        return exchange(host, method, path, headers, body)

    if step == "poll":
        queue.process(job.pk)
        Transfer.objects.filter(pk=job.pk).update(next_at=job.created_at)
    monkeypatch.setattr(api, "_exchange", refuse)
    queue.process(job.pk)
    job.refresh_from_db()
    assert len(attempts) == 1 and UploadGrant.objects.values().get(account=neighbor) == untouched
    assert wire.calls == (["init", "put"] if step == "poll" else [])
    wire.calls.clear()
    queue.process(peer.pk)
    peer.refresh_from_db()
    if invalid:
        assert job.state == "authorization" and peer.state == "blocked" and not wire.calls
        assert not UploadGrant.objects.get(account=account).receipt
        _assert_invalidated(shared, before, fence, stale)
    else:
        assert UploadGrant.objects.get(account=shared).receipt == before.receipt
        assert UploadFence.objects.get(pk=fence.pk).revision == fence.revision
        assert wire.calls == ["init", "put"] and peer.state == "processing"


@pytest.mark.parametrize("event", ["refused", "revoked"])
@pytest.mark.parametrize("boundary", ["app", "organization", "rotation", "stale-transfer", "disabled"])
def test_observation_binds_actual_request(studio, material, wire, monkeypatch, settings, event, boundary):
    from apps.organizations.models import Organization
    from apps.workspaces.models import Workspace
    from providers.types import OAuthTokens

    s = studio
    source = base.connect(s)
    peer = base._sibling_space(s)
    shared = base.connect(peer, bearer=source.oauth_access_token)
    job = _queued(s, source, material)
    before = UploadGrant.objects.get(account=shared)
    fence = UploadFence.objects.get(pk=before.credential)
    separate = base._sibling_space(s)
    if boundary == "organization":
        separate.org = Organization.objects.create(name="Separate")
        separate.ws = Workspace.objects.create(organization=separate.org, name="Isolated")
        settings.STUDIO_TIKTOK_INBOX_ORGANIZATION_ID = str(separate.org.pk)
    other = base.connect(separate, bearer=source.oauth_access_token if boundary in ("app", "organization") else None)
    if boundary == "app":
        key = "other-app"
        tokens = OAuthTokens(
            access_token=source.oauth_access_token,
            expires_in=3600,
            scope="video.upload",
            raw_response={"open_id": other.account_platform_id},
        )
        check = consent.fence_exchange(separate.ws.pk, s.org.pk, key, tokens)
        with transaction.atomic():
            consent.record(other, (key, tokens, check))
    settings.STUDIO_TIKTOK_INBOX_ORGANIZATION_ID = str(s.org.pk)
    preserved = UploadGrant.objects.values().get(account=other)
    assert preserved["credential"] and preserved["credential"] != before.credential
    late = []

    def change_after_request():
        if boundary == "rotation":
            fresh = base.connect(peer)
            late.append(UploadGrant.objects.values().get(account=fresh))
        elif boundary == "stale-transfer":
            Transfer.objects.filter(pk=job.pk).update(revision=99, state="unknown")
        elif boundary == "disabled":
            settings.STUDIO_TIKTOK_INBOX_ENABLED = False
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {
            "tiktok": {**settings.PLATFORM_CREDENTIALS_FROM_ENV["tiktok"], "client_key": "other-app"}
        }

    if event == "refused":

        def refusal(*args):
            change_after_request()
            return 403, base.envelope({}, "scope_not_authorized")

        monkeypatch.setattr(api, "_exchange", refusal)
        queue.process(job.pk)
    else:

        def revoked(self, token):
            change_after_request()
            return True

        monkeypatch.setattr(TikTokProvider, "revoke_token", revoked)
        url = reverse("social_accounts:disconnect", args=[s.ws.pk, source.pk])
        assert s.client.post(url, secure=True).status_code == 302
    assert not wire.calls and UploadGrant.objects.values().get(account=other) == preserved
    assert UploadFence.objects.get(pk=fence.pk).revision != fence.revision
    if boundary == "rotation":
        assert len(late) == 1 and UploadGrant.objects.values().get(account=shared) == late[0]
    else:
        assert not UploadGrant.objects.get(account=shared).receipt
    if boundary == "stale-transfer":
        job.refresh_from_db()
        assert job.state == "unknown" and job.revision == 99


@pytest.mark.parametrize("outcome", ["success", "failure", "timeout"])
@pytest.mark.parametrize("point", ["before-init", "before-put"])
def test_shared_disconnect(studio, material, wire, monkeypatch, outcome, point):
    s = studio
    shared = base.connect(s)
    other = base._sibling_space(s)
    departing = base.connect(other, bearer=shared.oauth_access_token)
    neighbor = base.connect(s, remote="unrelated")
    untouched = UploadGrant.objects.values().get(account=neighbor)
    job = _queued(s, shared, material)
    stale = base._local_observation(s, shared)
    before = UploadGrant.objects.get(account=shared)
    fence = UploadFence.objects.get(pk=before.credential)
    attempts = []
    responses = []

    def revoke(self, method, url, *, data):
        attempts.append((method, url.endswith("/oauth/revoke/"), data["token"] == shared.oauth_access_token))
        if outcome == "timeout":
            raise TimeoutError
        return httpx.Response(200, json={}, request=httpx.Request(method, url))

    monkeypatch.setattr(TikTokProvider, "_request", revoke)
    if outcome == "failure":

        def failed(self, token):
            attempts.append(("POST", True, token == shared.oauth_access_token))
            return False

        monkeypatch.setattr(TikTokProvider, "revoke_token", failed)

    def disconnect():
        url = reverse("social_accounts:disconnect", args=[other.ws.pk, departing.pk])
        responses.append(s.client.post(url, secure=True).status_code)

    if point == "before-init":
        disconnect()
    else:
        wire.hook = lambda action: disconnect() if action == "init" else None
    queue.process(job.pk)
    job.refresh_from_db()
    assert responses == [302] and attempts == [("POST", True, True)]
    assert not SocialAccount.objects.filter(pk=departing.pk).exists()
    assert UploadGrant.objects.values().get(account=neighbor) == untouched
    if outcome == "success":
        assert job.state == "blocked" and wire.calls == ([] if point == "before-init" else ["init"])
        _assert_invalidated(shared, before, fence, stale)
    else:
        assert UploadGrant.objects.get(account=shared).generation == before.generation
        assert UploadFence.objects.get(pk=fence.pk).revision == fence.revision
        assert wire.calls == ["init", "put"] and job.state == "processing"


@pytest.mark.parametrize("change", ["none", "before-get", "after-get", "metadata"])
def test_second_reopen_keeps_original_bytes_and_completed_metadata(
    studio, settings, tmp_path, wire, monkeypatch, change
):
    s = studio
    settings.MEDIA_ROOT = tmp_path
    account = base.connect(s)
    post = Post.objects.create(workspace=s.ws, author=s.user, caption="Original draft")
    raw = base.demo_video()
    complete = tasks.process_media_asset.now
    deferred = []
    monkeypatch.setattr(tasks, "process_media_asset", deferred.append)
    if not shutil.which("ffprobe"):
        monkeypatch.setattr(tasks, "extract_video_metadata", base._decoded_video_metadata)
    response = s.client.post(
        reverse("composer:upload_media_post", args=[s.ws.pk, post.pk]),
        {"file": SimpleUploadedFile("again.mp4", raw, content_type="video/mp4")},
        secure=True,
    )
    assert response.status_code == 200 and deferred == [response["X-Uploaded-Asset-Id"]]
    asset = MediaAsset.objects.get(pk=deferred[0])
    old = base.selection(s, account, asset, post)
    url = base.endpoint(s, account, "preview")
    assert s.client.post(url, old, secure=True).status_code == 400
    complete(deferred[0])
    asset.refresh_from_db()
    assert asset.processing_status == "completed" and asset.duration > 0 and asset.thumbnail
    path = Path(asset.file.path)
    swapped = raw[:-1] + bytes([raw[-1] ^ 1])
    if change == "before-get":
        path.write_bytes(swapped)
    form = base.selection(s, account, asset, post)
    if change == "after-get":
        path.write_bytes(swapped)
    if change == "metadata":
        MediaAsset.objects.filter(pk=asset.pk).update(duration=asset.duration + 1)
    assert s.client.post(url, form, secure=True).status_code == (200 if change == "none" else 400)
    assert not wire.calls and not Transfer.objects.exists()


def test_shared_refusal_while_peer_initializes(studio, material, wire, monkeypatch):
    s = studio
    a = base.connect(s)
    other = base._sibling_space(s)
    b = base.connect(other, bearer=a.oauth_access_token)
    material.workspace = None
    material.save(update_fields=["workspace"])
    job = _queued(s, a, material)
    peer = _queued(other, b, material)
    exchange = api._exchange
    calls = []

    def interleaved(host, method, path, headers, body):
        calls.append(method)
        if len(calls) == 1:
            queue.process(job.pk)
        elif len(calls) == 2:
            return 403, base.envelope({}, "scope_not_authorized")
        return exchange(host, method, path, headers, body)

    monkeypatch.setattr(api, "_exchange", interleaved)
    queue.process(peer.pk)
    job.refresh_from_db()
    peer.refresh_from_db()
    assert job.state == "authorization" and peer.publish_id and peer.state == "blocked"
    assert peer.put_at is None and calls == ["POST", "POST"] and wire.calls == ["init"]
