"""Telegram is always simulated at the HTTPS boundary. Never configure a real bot here."""

import json
import re
import secrets
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.members.models import OrgMembership, WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


@pytest.fixture
def ws(client, user, organization):
    workspace = Workspace.objects.create(organization=organization, name="Studio QA")
    OrgMembership.objects.create(user=user, organization=organization, org_role="owner")
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="manager")
    client.force_login(user)
    return workspace


@pytest.fixture
def enabled(settings):
    settings.APP_URL = "https://studio.example.com"
    settings.STUDIO_TELEGRAM_ENABLED = True
    settings.STUDIO_TELEGRAM_BOT = "ChannelFixtureBot"
    settings.STUDIO_TELEGRAM_TOKEN = "7584012:" + secrets.token_urlsafe(32)
    settings.STUDIO_TELEGRAM_WEBHOOK_SECRET = secrets.token_urlsafe(32)
    return settings


def connect(ws):
    return reverse("social_accounts:connect", args=[ws.pk])


def test_off_by_default(ws, client):
    assert b'value="telegram"' not in client.get(connect(ws)).content
    assert client.post("/webhooks/telegram/").status_code == 404


def test_manager_starts_private_pairing(ws, client, enabled):
    assert b'value="telegram"' in client.get(connect(ws)).content
    page = client.post(connect(ws), {"platform": "telegram"})
    assert page.status_code == 200
    link = re.search(rb'https://t.me/ChannelFixtureBot[?]start=([a-zA-Z0-9_-]{43})"', page.content)
    assert link and enabled.STUDIO_TELEGRAM_TOKEN.encode() not in page.content
    assert b"startchannel" not in page.content and "no-store" in page["Cache-Control"]
    assert not SocialAccount.objects.filter(workspace=ws).exists()
    assert urlsplit(enabled.APP_URL).scheme == "https"


ACTOR = 50507
CHANNEL = -1009988776655
BOT = 7584012


def hook(client, cfg, uid, payload, key="message"):
    return client.post(
        "/webhooks/telegram/",
        json.dumps({"update_id": uid, key: payload}),
        content_type="application/json",
        HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN=cfg.STUDIO_TELEGRAM_WEBHOOK_SECRET,
    )


def private(actor=ACTOR, **fields):
    return {
        "chat": {"id": actor, "type": "private"},
        "from": {"id": actor, "is_bot": False},
        "date": int(timezone.now().timestamp()),
        **fields,
    }


def start(client, ws, cfg, offset=0):
    page = client.post(connect(ws), {"platform": "telegram"})
    starts = re.findall(rb"[?]start=([a-zA-Z0-9_-]{43})", page.content)
    assert len(starts) == 1
    msg = private(text="/start " + starts[0].decode())
    reply = hook(client, cfg, offset + 101, msg)
    assert reply.status_code == 200
    assert hook(client, cfg, offset + 101, msg).status_code == 204
    assert hook(client, cfg, offset + 102, msg).status_code == 204
    top = reply.json()
    assert top["method"] == "sendMessage" and top["chat_id"] == ACTOR and "allow_paid_broadcast" not in top
    button = top["reply_markup"]["keyboard"][0][0]["request_chat"]
    assert button["chat_is_channel"] and "chat_has_username" not in button
    assert button["user_administrator_rights"]["can_promote_members"]
    assert {k for k, v in button["bot_administrator_rights"].items() if v} == {"can_post_messages", "can_manage_chat"}
    return button["request_id"]


def member(user_id):
    return {
        "user": {"id": user_id, "is_bot": user_id == BOT},
        "status": "administrator",
        "can_post_messages": True,
        "can_promote_members": user_id != BOT,
    }


@pytest.fixture
def api():
    channel = {"type": "channel", "title": "Research & Notes", "id": CHANNEL}
    members = {i: member(i) for i in (ACTOR, BOT)}

    def respond(self, method, params, **kwargs):
        if method == "getChat":
            assert params["chat_id"] == CHANNEL
            return channel
        if method == "getChatMember":
            assert params["chat_id"] == CHANNEL
            return members[params["user_id"]]
        raise AssertionError("unexpected method")

    with patch("http.client.HTTPSConnection.connect", side_effect=AssertionError("no network")):
        yield channel, members, respond


def choose(client, ws, cfg, api, offset=0):
    rid = start(client, ws, cfg, offset)
    shared = {"request_id": rid, "chat_id": CHANNEL, "title": "Not authoritative"}
    with patch("providers.telegram.Bot.call", api[2]):
        assert hook(client, cfg, offset + 103, private(ACTOR + 1, chat_shared=shared)).status_code == 204
        assert (
            hook(client, cfg, offset + 104, private(chat_shared={**shared, "request_id": rid + 1})).status_code == 204
        )
        response = hook(client, cfg, offset + 105, private(chat_shared=shared))
        assert hook(client, cfg, offset + 106, private(chat_shared=shared)).status_code == 204
    assert response.status_code == 200 and not SocialAccount.objects.filter(workspace=ws).exists()
    button = response.json()["reply_markup"]["inline_keyboard"][0][0]
    url = urlsplit(button["url"])
    assert url.netloc == "studio.example.com" and not url.query and len(url.fragment) == 43
    return url.path, url.fragment


def test_signed_private_start(ws, client, enabled):
    assert client.post("/webhooks/telegram/", data="{}", content_type="application/json").status_code == 403
    assert start(client, ws, enabled) > 0


@pytest.mark.parametrize("public", [False, True])
def test_bind_once(ws, client, enabled, api, public):
    if public:
        api[0]["username"] = "channelExample"
    path, proof = choose(client, ws, enabled, api)
    assert proof.encode() not in client.get(path).content
    assert client.post(path, {"proof": "wrong", "chat_id": CHANNEL}).status_code == 403
    with patch("providers.telegram.Bot.call", api[2]):
        assert client.post(path, {"proof": proof}).status_code == 302
        assert client.post(path, {"proof": proof}).status_code == 404
    account = SocialAccount.objects.get(workspace=ws, platform="telegram")
    assert account.account_name == "Research & Notes" and account.account_platform_id == str(CHANNEL)
    assert not account.oauth_access_token and not account.oauth_refresh_token
    assert account.account_handle == ("channelExample" if public else "")


@pytest.mark.parametrize(
    "case", ["actor", "bot", "group", "expired", "manager", "wrong-channel", "excess", "account", "org"]
)
def test_recheck_before_binding(ws, client, user, enabled, api, case):
    from apps.social_accounts.models import TelegramPairing

    path, proof = choose(client, ws, enabled, api)
    if case == "actor":
        api[1][ACTOR]["can_promote_members"] = False
    if case == "bot":
        api[1][BOT]["can_post_messages"] = False
    if case == "group":
        api[0]["type"] = "supergroup"
    if case == "expired":
        TelegramPairing.objects.update(expires=timezone.now() - timedelta(seconds=1))
    if case == "manager":
        WorkspaceMembership.objects.filter(workspace=ws).update(workspace_role="viewer")
    if case == "wrong-channel":
        api[0]["id"] -= 1
    if case == "excess":
        api[1][BOT]["can_delete_messages"] = True
    if case == "org":
        OrgMembership.objects.filter(organization=ws.organization, user=user).delete()
    if case == "account":
        other = type(user).objects.create_user(email="other@example.com", tos_accepted_at=timezone.now())
        OrgMembership.objects.create(user=other, organization=ws.organization, org_role="member")
        WorkspaceMembership.objects.create(user=other, workspace=ws, workspace_role="manager")
        client.force_login(other)
    with patch("providers.telegram.Bot.call", api[2]):
        assert client.post(path, {"proof": proof}).status_code in (403, 404, 409)
    assert not SocialAccount.objects.filter(platform="telegram").exists()


@pytest.fixture
def bound(client, ws, enabled, api):
    path, proof = choose(client, ws, enabled, api)
    with patch("providers.telegram.Bot.call", api[2]):
        assert client.post(path, {"proof": proof}).status_code == 302
    return SocialAccount.objects.get(workspace=ws, platform="telegram")


def target(account, status="scheduled", caption="Visit https://example.com/"):
    from apps.composer.models import PlatformPost, Post

    parent = Post.objects.create(workspace=account.workspace, caption=caption, scheduled_at=timezone.now())
    return PlatformPost.objects.create(social_account=account, post=parent, status=status)


@pytest.mark.parametrize("who", [BOT, ACTOR])
def test_permission_revoked_stops_only_channel(bound, enabled, client, who):
    from apps.composer.models import PlatformPost

    pp = target(bound)
    other = SocialAccount.objects.create(
        workspace=bound.workspace, platform="facebook", account_platform_id="page-fixture"
    )
    sibling = PlatformPost.objects.create(social_account=other, post=pp.post, status="scheduled")
    data = {
        "chat": {"id": CHANNEL, "type": "channel"},
        "date": int(timezone.now().timestamp()),
        "new_chat_member": {**member(who), "status": "left"},
    }
    for _ in range(2):
        assert hook(client, enabled, 107, data, "my_chat_member" if who == BOT else "chat_member").status_code == 204
    bound.refresh_from_db()
    pp.refresh_from_db()
    sibling.refresh_from_db()
    assert bound.needs_reconnect and not bound.telegramgrant.active
    assert pp.status == "failed" and pp.next_retry_at is None and sibling.status == "scheduled"


def test_cross_tenant_existing_channel_cannot_be_claimed(bound, client, user, enabled, api):
    from apps.organizations.models import Organization

    org = Organization.objects.create(name="Another")
    OrgMembership.objects.create(organization=org, user=user, org_role="owner")
    ws = Workspace.objects.create(organization=org, name="Other")
    WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role="manager")
    path, proof = choose(client, ws, enabled, api, offset=200)
    with patch("providers.telegram.Bot.call", api[2]):
        assert client.post(path, {"proof": proof}).status_code == 409
    assert not ws.social_accounts.exists()
    assert bound.telegramgrant.active


def test_disconnect_blocks_pending_confirmation_and_send(bound, client, enabled, api):
    pp = target(bound)
    start(client, bound.workspace, enabled, offset=200)
    assert client.post(reverse("social_accounts:disconnect", args=[bound.workspace_id, bound.pk])).status_code == 302
    from apps.social_accounts.models import TelegramPairing

    assert not TelegramPairing.objects.filter(workspace_id=bound.workspace_id).exists()
    assert not type(pp).objects.filter(pk=pp.pk, status="scheduled").exists()
    assert not SocialAccount.objects.filter(pk=bound.pk).exists()


@pytest.mark.parametrize(("kind", "method"), [("", "sendMessage"), ("image", "sendPhoto"), ("video", "sendVideo")])
def test_publish_uses_only_grant_and_native_upload(bound, api, kind, method, settings, tmp_path):
    from django.core.files.base import ContentFile

    from apps.composer.models import PostMedia
    from apps.media_library.models import MediaAsset
    from apps.publisher.engine import PublishEngine

    settings.MEDIA_ROOT = tmp_path
    pp = target(bound, "publishing")
    pp.platform_extra = {"chat_id": -729, "allow_paid_broadcast": True, "link_url": "https://example.com/offer"}
    pp.save()
    if kind:
        filename = "post.mp4" if kind == "video" else "post.jpg"
        asset = MediaAsset.objects.create(
            workspace=bound.workspace,
            filename=filename,
            media_type=kind,
            file=ContentFile(b"fixture bytes", name=filename),
        )
        PostMedia.objects.create(post=pp.post, media_asset=asset)
    sent = []

    def send(self, op, params, **kwargs):
        if op.startswith("get"):
            return api[2](self, op, params)
        sent.append(op)
        assert params["chat_id"] == CHANNEL and "allow_paid_broadcast" not in params
        text = params.get("caption", params.get("text"))
        assert text == "Visit https://example.com/" + chr(10) + "https://example.com/offer"
        if kind:
            field = "photo" if kind == "image" else "video"
            assert kwargs["files"][field][1].read() == b"fixture bytes"
        return {
            "chat": api[0],
            "message_id": 83,
            "text": text,
            "photo": [{}],
            "video": {"file_id": "fixture"},
            "caption": text,
        }

    engine = PublishEngine()
    with patch("providers.telegram.Bot.call", send):
        result = engine._publish_platform_post(pp)
        assert result["success"] and sent == [method]
        pp.refresh_from_db()
        assert pp.status == "published" and pp.platform_post_id == "83"
        assert not bound.supports_first_comment() and bound.char_limit == 4096
        assert result["response"] == {"telegram_message_id": 83}


@pytest.mark.parametrize("failure", ["timeout", "target", "empty", "unknown"])
def test_uncertain_is_not_retried_or_requeued(bound, api, failure):
    from apps.calendar.delivery_history import requires_platform_check
    from apps.composer.services import require_publishable
    from apps.publisher.engine import PublishEngine
    from providers.telegram import UnavailableError

    pp = target(bound, "publishing")
    writes = []

    def send(self, op, params, **kwargs):
        if op.startswith("get"):
            return api[2](self, op, params)
        writes.append(op)
        if failure == "timeout":
            raise UnavailableError
        if failure == "unknown":
            raise OSError("result lost")
        return {
            "chat": {"id": CHANNEL if failure == "empty" else CHANNEL - 1, "type": "channel"},
            "message_id": 0 if failure == "empty" else 32,
            "text": params["text"],
        }

    engine = PublishEngine()
    with patch("providers.telegram.Bot.call", send), patch.object(engine, "_notify_publish_failed"):
        assert not engine._publish_platform_post(pp)["success"]
        pp.refresh_from_db()
        assert pp.status == "failed" and pp.next_retry_at is None and requires_platform_check([pp])
        assert not engine._get_due_platform_posts()
        with pytest.raises(ValueError):
            require_publishable(pp)
        type(pp).objects.filter(pk=pp.pk).update(status="publishing", publish_error="")
        pp.refresh_from_db()
        assert not engine._publish_platform_post(pp)["success"]
        assert writes == ["sendMessage"]


@pytest.mark.parametrize(
    "case", ["off", "actor", "user", "wrong-ws", "disabled", "missing-file", "over-limit", "lost-rights"]
)
def test_worker_rechecks_before_write(bound, enabled, api, case):
    from apps.composer.models import PostMedia
    from apps.media_library.models import MediaAsset
    from apps.publisher.engine import PublishEngine
    from apps.social_accounts.models import TelegramGrant

    pp = target(bound, "publishing")
    if case == "off":
        enabled.STUDIO_TELEGRAM_ENABLED = False
    if case == "actor":
        api[1][ACTOR]["can_promote_members"] = False
    if case == "user":
        WorkspaceMembership.objects.filter(workspace=bound.workspace).delete()
    if case == "wrong-ws":
        TelegramGrant.objects.filter(account=bound).update(workspace_id=bound.pk)
    if case == "disabled":
        TelegramGrant.objects.filter(account=bound).update(active=False)
    if case == "missing-file":
        PostMedia.objects.create(
            post=pp.post,
            media_asset=MediaAsset.objects.create(workspace=bound.workspace, filename="image.jpg", media_type="image"),
        )
    if case == "over-limit":
        pp.post.caption = "x" * 4097
        pp.post.save()
    if case == "lost-rights":
        api[1][BOT]["can_post_messages"] = False
    engine = PublishEngine()
    with (
        patch("providers.telegram.Bot.call", autospec=True, side_effect=api[2]) as bot,
        patch.object(engine, "_notify_publish_failed"),
    ):
        assert not engine._publish_platform_post(pp)["success"]
        pp.refresh_from_db()
        assert (
            pp.status == "failed"
            and pp.next_retry_at is None
            and not any(c.args[1].startswith("send") for c in bot.call_args_list)
        )


def test_native_scheduling_and_other_targets(bound):
    from apps.composer.models import PlatformPost
    from apps.composer.services import transition_platform_post
    from apps.publisher.engine import PublishEngine

    pp = target(bound, "draft")
    other = SocialAccount.objects.create(workspace=bound.workspace, platform="facebook", account_platform_id="qapage")
    sibling = PlatformPost.objects.create(
        social_account=other, post=pp.post, status="scheduled", scheduled_at=timezone.now()
    )
    engine = PublishEngine()
    transition_platform_post(pp, "scheduled", scheduled_at=timezone.now() + timedelta(hours=1))
    assert {i.pk for i in engine._get_due_platform_posts()} == {sibling.pk}
    PlatformPost.objects.filter(pk=pp.pk).update(scheduled_at=timezone.now() - timedelta(seconds=1))
    assert {i.pk for i in engine._get_due_platform_posts()} == {sibling.pk, pp.pk}


@pytest.mark.parametrize("code", [200, 400, 408, 429, 500])
def test_transport_multipart_no_redirect_token_or_retry(enabled, code, caplog):
    from io import BytesIO

    from providers.telegram import Bot, RefusedError, UnavailableError

    body = {
        "ok": code == 200,
        "result": {"message_id": 12},
        "error_code": code,
        "description": enabled.STUDIO_TELEGRAM_TOKEN,
    }
    with patch("http.client.HTTPSConnection") as connection:
        req = connection.return_value
        req.getresponse.return_value.status = code
        req.getresponse.return_value.read.return_value = json.dumps(body).encode()

        def send():
            return Bot().call(
                "sendPhoto",
                {"chat_id": CHANNEL, "caption": "试用"},
                files={"photo": ("cover.jpg", BytesIO(b"fixture data"), "image/jpeg")},
            )

        if code == 200:
            assert send() == {"message_id": 12}
        else:
            with pytest.raises(RefusedError if code in (400, 429) else UnavailableError) as failure:
                send()
            assert enabled.STUDIO_TELEGRAM_TOKEN not in str(failure.value)
        assert req.request.call_count == 1 and req.close.call_count == 1
        encoded = b"".join(req.request.call_args.kwargs["body"])
        assert b"fixture data" in encoded and "试用".encode() in encoded and str(CHANNEL).encode() in encoded
        assert enabled.STUDIO_TELEGRAM_TOKEN not in caplog.text and b"allow_paid_broadcast" not in encoded


def test_inactive_and_incomplete_are_hidden(ws, client, enabled):
    from apps.credentials.models import PlatformCredential
    from apps.social_accounts.models import PlatformVisibility

    assert "telegram" not in dict(PlatformCredential.connection_choices())
    for field in [
        "STUDIO_TELEGRAM_BOT",
        "STUDIO_TELEGRAM_TOKEN",
        "STUDIO_TELEGRAM_WEBHOOK_SECRET",
        "STUDIO_TELEGRAM_ENABLED",
    ]:
        before = getattr(enabled, field)
        setattr(enabled, field, "")
        assert "telegram" not in dict(PlatformVisibility.visible_choices())
        assert client.post("/webhooks/telegram/", {}).status_code == 404
        setattr(enabled, field, before)
    PlatformVisibility.objects.create(platform="telegram", is_visible=False)
    assert "telegram" not in dict(PlatformVisibility.visible_choices())
    assert client.post(connect(ws), {"platform": "telegram"}).status_code == 302
    assert client.get(reverse("social_accounts:oauth_callback", args=["telegram"])).status_code == 404


def test_bot_link_forward_or_wrong_workspace_is_not_authority(ws, client, user, enabled, api):
    from django.test import Client

    path, proof = choose(client, ws, enabled, api)
    other = Workspace.objects.create(organization=ws.organization, name="Second")
    WorkspaceMembership.objects.create(user=user, workspace=other, workspace_role="manager")
    assert client.post(path.replace(str(ws.pk), str(other.pk)), {"proof": proof}).status_code == 404
    guarded = Client(enforce_csrf_checks=True)
    guarded.force_login(user)
    assert guarded.post(path, {"proof": proof}).status_code == 403
    assert client.get(path).status_code == 200
    assert client.post(path, {"chat_id": CHANNEL}).status_code == 403
    assert not ws.social_accounts.exists()


def test_actor_creator_and_no_contact_for_unrelated_updates(client, ws, api, enabled):
    api[1][ACTOR] = {"status": "creator", "user": {"id": ACTOR, "is_bot": False}}
    assert hook(client, enabled, 100, private(text="unrelated")).status_code == 204
    path, proof = choose(client, ws, enabled, api)
    with patch("providers.telegram.Bot.call", api[2]):
        assert client.post(path, {"proof": proof}).status_code == 302
    account = ws.social_accounts.get()
    change = {
        "chat": {"id": CHANNEL, "type": "channel"},
        "new_chat_member": {"status": "left", "user": {"id": 77, "is_bot": False}},
    }
    assert hook(client, enabled, 120, change, "chat_member").status_code == 204
    assert account.telegramgrant.active


@pytest.mark.parametrize("size,ok", [(1024, True), (1025, False)])
def test_caption_media_boundary(bound, size, ok):
    from apps.composer.models import PostMedia
    from apps.composer.services import require_publishable
    from apps.media_library.models import MediaAsset

    pp = target(bound, "draft", "文" * size)
    PostMedia.objects.create(
        post=pp.post,
        media_asset=MediaAsset.objects.create(
            workspace=bound.workspace, file="x.mp4", filename="x.mp4", media_type="video"
        ),
    )
    if ok:
        require_publishable(pp)
    else:
        with pytest.raises(ValueError):
            require_publishable(pp)


def test_tenant_cannot_change_target_in_pending_post(bound, api):
    from apps.publisher.engine import PublishEngine

    pp = target(bound, "publishing")
    pp.social_account.account_platform_id = str(CHANNEL - 1)
    engine = PublishEngine()
    with (
        patch("providers.telegram.Bot.call", autospec=True, side_effect=api[2]) as bot,
        patch.object(engine, "_notify_publish_failed"),
    ):
        assert not engine._publish_platform_post(pp)["success"]
        assert not bot.called


@pytest.mark.parametrize("state", ["active", "offline", "rate", "revoked", "disabled"])
def test_managed_health_check(bound, api, enabled, state):
    from apps.social_accounts.tasks import check_social_account_health
    from providers.telegram import UnavailableError

    pending = target(bound)
    if state == "disabled":
        enabled.STUDIO_TELEGRAM_ENABLED = False
    if state == "revoked":
        api[1][BOT]["can_post_messages"] = False
    probe = api[2] if state != "offline" else UnavailableError
    with (
        patch("http.client.HTTPSConnection") as connection,
        patch("apps.social_accounts.tasks.retry_failed_subscription") as retry,
    ):
        response = connection.return_value.getresponse.return_value
        response.status = 429
        response.read.return_value = b'{"ok":false,"error_code":429,"parameters":{"retry_after":30}}'
        if state == "rate":
            check_social_account_health.now(str(bound.id))
            assert connection.call_count == 1
        else:
            with patch("providers.telegram.Bot.call", autospec=True, side_effect=probe) as bot:
                check_social_account_health.now(str(bound.id))
                assert bot.call_count == {"disabled": 0, "offline": 1, "revoked": 2, "active": 3}[state]
        retry.assert_not_called()
    bound.refresh_from_db()
    pending.refresh_from_db()
    assert bound.telegramgrant.active == (state != "revoked")
    assert bound.needs_reconnect == (state == "revoked")
    assert pending.status == ("failed" if state == "revoked" else "scheduled")
    if state == "active":
        assert bound.last_health_check_at and not bound.last_error


def test_read_limit_does_not_cancel_other_scheduled_posts(bound):
    from apps.publisher.engine import PublishEngine

    engine = PublishEngine()
    pending = target(bound)
    pp = target(bound, "publishing")
    with patch("http.client.HTTPSConnection") as connection, patch.object(engine, "_notify_publish_failed"):
        res = connection.return_value.getresponse.return_value
        res.status = 429
        res.read.return_value = b'{"ok":false,"error_code":429}'
        assert not engine._publish_platform_post(pp)["success"]
        assert connection.call_count == 1
    pending.refresh_from_db()
    bound.refresh_from_db()
    assert pending.status == "scheduled" and bound.telegramgrant.active and not bound.needs_reconnect


@pytest.mark.parametrize("who", [ACTOR, BOT])
def test_old_membership_change_cannot_invalidate_current_grant(bound, client, enabled, who):
    pp = target(bound)
    event = {
        "chat": {"id": CHANNEL, "type": "channel"},
        "date": int(bound.telegramgrant.granted_at.timestamp()) - 2,
        "new_chat_member": {**member(who), "status": "left"},
    }
    assert hook(client, enabled, 702, event, "my_chat_member" if who == BOT else "chat_member").status_code == 204
    bound.refresh_from_db()
    pp.refresh_from_db()
    assert bound.telegramgrant.active and not bound.needs_reconnect and pp.status == "scheduled"


@pytest.mark.parametrize("change", ["membership", "org", "custom"])
def test_local_rights_checked_again_after_telegram_lookup(bound, api, user, change):
    from apps.members.models import CustomRole
    from apps.publisher.engine import PublishEngine

    role = CustomRole.objects.create(
        name="Temporary", organization=bound.workspace.organization, permissions={"manage_social_accounts": True}
    )
    members = WorkspaceMembership.objects.filter(user=user, workspace=bound.workspace)
    if change == "custom":
        members.update(custom_role=role)
    pp = target(bound, "publishing")
    engine = PublishEngine()
    writes = []

    def guarded(self, method, params, **kw):
        if method.startswith("send"):
            writes.append(method)
            return {"message_id": 3, "text": params["text"], "chat": api[0]}
        result = api[2](self, method, params)
        if params.get("user_id") == ACTOR:
            if change == "membership":
                members.update(workspace_role="viewer")
            if change == "org":
                OrgMembership.objects.filter(user=user, organization=bound.workspace.organization).delete()
            if change == "custom":
                CustomRole.objects.filter(pk=role.pk).update(permissions={})
        return result

    with patch("providers.telegram.Bot.call", guarded), patch.object(engine, "_notify_publish_failed"):
        result = engine._publish_platform_post(pp)
    assert writes == [] and not result["success"]


DIRECT = ("schedule", "add_to_queue", "add_to_queue_priority", "publish_now")


def compose(client, account, action, pp=None, **fields):
    when = timezone.now() + timedelta(days=3)
    args = [account.workspace_id]
    name = "composer:save_post"
    if pp:
        args.append(pp.post_id)
        name += "_edit"
    data = {
        "action": action,
        "caption": "Base text",
        "selected_accounts": str(account.pk),
        "scheduled_date": when.date().isoformat(),
        "scheduled_time": "14:30",
        **fields,
    }
    return client.post(reverse(name, args=args), data)


@pytest.fixture(autouse=True)
def channel_files(settings, tmp_path):
    # The original filename-only fixtures must now resolve to actual local files.
    settings.MEDIA_ROOT = tmp_path
    for name in ("pic.jpg", "clip.mp4", "shared.jpg", "x.mp4"):
        (tmp_path / name).write_bytes(b"synthetic local fixture")


def pending(client, account, kind="image", count=1):
    from apps.media_library.models import MediaAsset

    filename = "clip.mp4" if kind == "video" else "pic.jpg"
    assets = [
        MediaAsset.objects.create(workspace=account.workspace, filename=filename, media_type=kind, file=filename)
        for _ in range(count)
    ]
    session = client.session
    session[f"pending_media_{account.workspace_id}"] = [str(a.pk) for a in assets]
    session.save()
    return assets


@pytest.mark.parametrize("action", DIRECT)
def test_only_direct_publisher_can_commit_channel(client, user, bound, action):
    WorkspaceMembership.objects.filter(user=user, workspace=bound.workspace).update(workspace_role="contributor")
    assert compose(client, bound, action).status_code == 403
    assert not bound.workspace.posts.exists()
    assert compose(client, bound, "save_draft").status_code == 302
    assert bound.platform_posts.get().status == "draft"


@pytest.mark.parametrize("action", DIRECT)
@pytest.mark.parametrize("case", ["two", "caption", "missing"])
def test_mixed_form_denies_before_any_platform_commits(client, bound, action, case):
    other = SocialAccount.objects.create(workspace=bound.workspace, platform="facebook", account_platform_id="fixture")
    assets = pending(client, bound, count=2 if case == "two" else 1)
    picks = [str(a.pk) for a in assets]
    if case == "missing":
        assets[0].delete()
    data = {f"override_caption_{bound.pk}": "a" * 1025 if case == "caption" else "Short"}
    response = compose(
        client, bound, action, selected_accounts=f"{bound.pk},{other.pk}", pending_media_ids=picks, **data
    )
    assert response.status_code == 400 and "telegram" in response.json()["errors"]
    assert not bound.workspace.posts.exists() and not other.platform_posts.exists()
    assert client.session[f"pending_media_{bound.workspace_id}"]


@pytest.mark.parametrize("action", DIRECT)
@pytest.mark.parametrize("kind", ["image", "video"])
def test_first_save_keeps_media_and_caption(client, bound, action, kind):
    from apps.calendar.models import QueueEntry

    (asset,) = pending(client, bound, kind)
    res = compose(
        client, bound, action, pending_media_ids=str(asset.pk), **{f"override_caption_{bound.pk}": "Original"}
    )
    assert res.status_code == 302
    pp = bound.platform_posts.get()
    assert pp.status == "scheduled" and pp.effective_caption == "Original" and pp.scheduled_at
    assert pp.post.media_attachments.get().media_asset_id == asset.pk
    assert f"pending_media_{bound.workspace_id}" not in client.session
    assert QueueEntry.objects.filter(post=pp.post, queue__social_account=bound).exists() == action.startswith(
        "add_to_queue"
    )


def approved(account):
    pp = target(account, "approved", "Base text")
    pp.post.scheduled_at = None
    pp.post.save()
    pp.platform_specific_caption = "Signed text"
    pp.save()
    account.workspace.approval_workflow_mode = "required_internal"
    account.workspace.save()
    return pp


@pytest.mark.parametrize("action", DIRECT)
def test_edited_approved_channel_not_committed(client, bound, action):
    pp = approved(bound)
    result = compose(client, bound, action, pp, **{f"override_caption_{bound.pk}": "New text"})
    pp.refresh_from_db()
    assert (
        result.status_code == 400
        and pp.status == "approved"
        and pp.effective_caption == "Signed text"
        and not pp.scheduled_at
    )
    unchanged = compose(client, bound, action, pp, **{f"override_caption_{bound.pk}": "Signed text"})
    pp.refresh_from_db()
    assert unchanged.status_code == 302 and pp.status == "scheduled"


def test_save_override_returns_just_edited_channel_to_review(client, bound):
    from apps.composer.models import PlatformPost

    pp = approved(bound)
    other = SocialAccount.objects.create(workspace=bound.workspace, platform="facebook", account_platform_id="sibling")
    child = PlatformPost.objects.create(post=pp.post, social_account=other, status="approved")
    assert (
        compose(
            client,
            bound,
            "save_draft",
            pp,
            selected_accounts=f"{bound.pk},{other.pk}",
            **{f"override_caption_{bound.pk}": "New text"},
        ).status_code
        == 302
    )
    pp.refresh_from_db()
    child.refresh_from_db()
    assert pp.effective_caption == "New text" and pp.status == "pending_review" and child.status == "approved"
    assert compose(client, bound, "schedule", pp).status_code == 400


def test_scheduled_channel_cannot_be_rewritten_by_draft_or_autosave(client, user, bound):
    pp = target(bound, "scheduled", "Original")
    pp.post.author = user
    pp.post.save()
    WorkspaceMembership.objects.filter(user=user, workspace=bound.workspace).update(workspace_role="contributor")
    assert compose(client, bound, "save_draft", pp, caption="Replacement").status_code in (400, 403, 409)
    assert client.post(
        reverse("composer:autosave_edit", args=[bound.workspace_id, pp.post_id]), {"caption": "Changed"}
    ).status_code in (400, 403, 409)
    pp.post.refresh_from_db()
    assert pp.post.caption == "Original"


def test_csv_does_not_schedule_for_contributor(client, user, bound):
    WorkspaceMembership.objects.filter(user=user, workspace=bound.workspace).update(workspace_role="contributor")
    sess = client.session
    ws = bound.workspace_id
    sess[f"csv_import_{ws}"] = {"rows": [["Post", (timezone.now() + timedelta(days=2)).date().isoformat(), "telegram"]]}
    sess[f"csv_mapping_{ws}"] = {"caption": 0, "date": 1, "platforms": 2}
    sess.save()
    assert client.post(reverse("composer:csv_confirm_import", args=[ws])).status_code == 200
    assert bound.platform_posts.get().status == "draft"


def test_zh_review_retains_literal_names(ws, client, enabled, api):
    ws.name = "Settings"
    ws.save()
    ws.organization.name = "Home"
    ws.organization.save()
    api[0]["title"] = "Publish"
    client.cookies["ui_lang"] = "zh"
    path, _ = choose(client, ws, enabled, api)
    page = client.get(path).content.decode()
    for value in ("Settings", "Home", "Publish"):
        assert f'translate="no">{value}</span>' in page


def test_real_disconnect_guidance_on_both_surfaces(bound, client):
    for lang, needle in [("en", "channel administrators"), ("zh", "频道管理员")]:
        client.cookies["ui_lang"] = lang
        for view, args in [("list", [bound.workspace_id]), ("detail", [bound.workspace_id, bound.pk])]:
            body = client.get(reverse("social_accounts:" + view, args=args)).content.decode()
            assert needle in body


def test_api_creation_checks_channel_before_scheduling(bound):
    from apps.composer.services import create_post

    with pytest.raises(ValueError, match="Telegram"):
        create_post(
            workspace=bound.workspace,
            social_account=bound,
            caption="big" * 1500,
            status="scheduled",
            scheduled_at=timezone.now() + timedelta(hours=2),
        )
    assert not bound.workspace.posts.exists()


def test_contributor_cannot_move_existing_channel_delivery(client, user, bound):
    pp = target(bound)
    pp.post.author = user
    pp.post.save()
    WorkspaceMembership.objects.filter(user=user, workspace=bound.workspace).update(workspace_role="contributor")
    response = client.post(
        reverse("calendar:reschedule", args=[bound.workspace_id]),
        {"platform_post_id": str(pp.pk), "new_datetime": (timezone.now() + timedelta(days=1)).isoformat()},
    )
    assert response.status_code == 403
    pp.refresh_from_db()
    assert pp.scheduled_at is None


@pytest.mark.parametrize("state", ["scheduled", "approved"])
def test_api_patch_cannot_change_reviewed_or_scheduled_channel_payload(bound, state):
    from django.test import RequestFactory
    from ninja.errors import HttpError

    from apps.api.routers import posts
    from apps.api.schemas import UpdatePostRequest

    pp = target(bound, state, "Unchanged")
    request = RequestFactory().patch("/")
    with (
        patch.object(posts, "enforce_http_rate_limits"),
        patch.object(posts, "_require_perm"),
        patch.object(posts, "_get_workspace_post", return_value=pp.post),
        patch.object(posts, "log_audit_entry"),
        patch.object(posts, "_post_to_response"),
        pytest.raises(HttpError) as exc,
    ):
        posts.update(request, pp.post_id, UpdatePostRequest(caption="Changed"))
    assert exc.value.status_code == 409
    pp.post.refresh_from_db()
    assert pp.post.caption == "Unchanged"


@pytest.mark.parametrize("action", ["add_to_queue", "add_to_queue_priority"])
def test_full_queue_rolls_back_channel_and_keeps_pending_upload(bound, client, action):
    from apps.calendar.services import QueueFullError

    (asset,) = pending(client, bound)
    with patch("apps.calendar.services.add_to_queue", side_effect=QueueFullError("capacity")):
        assert compose(client, bound, action, pending_media_ids=str(asset.pk)).status_code == 400
    assert not bound.workspace.posts.exists()
    assert client.session[f"pending_media_{bound.workspace_id}"] == [str(asset.pk)]


@pytest.mark.parametrize("stage", ["bind", "dispatch"])
def test_final_authority_after_remote_review(ws, user, client, enabled, api, stage):
    from apps.members.models import CustomRole
    from apps.organizations.models import Organization
    from apps.publisher.engine import PublishEngine

    path, proof = choose(client, ws, enabled, api)
    role = CustomRole.objects.create(
        organization=ws.organization, name="Channels", permissions={"manage_social_accounts": True}
    )
    WorkspaceMembership.objects.filter(workspace=ws, user=user).update(custom_role=role)
    writes = []

    def checked(self, method, params, **kwargs):
        if method.startswith("send"):
            writes.append(method)
            return {"message_id": 3, "text": params["text"], "chat": api[0]}
        result = api[2](self, method, params)
        if params.get("user_id") == ACTOR:
            if stage == "bind":
                CustomRole.objects.filter(pk=role.pk).update(permissions={})
            else:
                Organization.objects.filter(pk=ws.organization_id).update(deletion_requested_at=timezone.now())
        return result

    if stage == "bind":
        with patch("providers.telegram.Bot.call", checked):
            assert client.post(path, {"proof": proof}).status_code == 403
        assert not ws.social_accounts.exists()
    else:
        with patch("providers.telegram.Bot.call", api[2]):
            assert client.post(path, {"proof": proof}).status_code == 302
        pp = target(ws.social_accounts.get(), "publishing")
        engine = PublishEngine()
        with patch("providers.telegram.Bot.call", checked), patch.object(engine, "_notify_publish_failed"):
            outcome = engine._publish_platform_post(pp)
        assert writes == [] and not outcome["success"]


@pytest.mark.parametrize(
    "role,action,expected",
    [
        ("contributor", "reslot", 403),
        ("editor", "reorder", 403),
        ("manager", "reslot", 200),
        ("manager", "reorder", 200),
        ("editor", "remove", 403),
    ],
)
def test_channel_queue_requires_publisher(bound, user, client, role, action, expected):
    from apps.calendar.models import QueueEntry

    assert compose(client, bound, "add_to_queue").status_code == 302
    assert compose(client, bound, "add_to_queue").status_code == 302
    a, b = QueueEntry.objects.filter(queue__social_account=bound).order_by("position")
    WorkspaceMembership.objects.filter(workspace=bound.workspace, user=user).update(workspace_role=role)
    args = [bound.workspace_id, a.queue_id]
    ids = f"{b.pk},{a.pk}"
    if action == "reorder":
        route = "queue_reorder"
    else:
        route = "queue_entry_" + action
        args.append(a.pk)
    before = list(bound.platform_posts.order_by("pk").values_list("status", "scheduled_at"))
    res = client.post(reverse("calendar:" + route, args=args), {"entry_ids": ids})
    assert res.status_code == expected
    if expected == 403:
        assert list(bound.platform_posts.order_by("pk").values_list("status", "scheduled_at")) == before
        assert QueueEntry.objects.filter(pk=a.pk, assigned_slot_datetime=a.assigned_slot_datetime).exists()


def test_scoped_submission_cannot_rewrite_other_approved_delivery(client, bound):
    from apps.composer.models import PlatformPost

    pp = target(bound, "approved", "Original")
    other = SocialAccount.objects.create(workspace=bound.workspace, platform="facebook", account_platform_id="sibling")
    sibling = PlatformPost.objects.create(post=pp.post, social_account=other, status="draft")
    with patch("apps.approvals.services._notify_reviewers"):
        result = compose(
            client, other, "submit_for_approval", sibling, account_scope=str(other.pk), caption="Rewritten"
        )
    pp.refresh_from_db()
    sibling.refresh_from_db()
    assert (
        result.status_code == 400
        and pp.status == "approved"
        and pp.effective_caption == "Original"
        and sibling.status == "draft"
    )
    with patch("apps.approvals.services._notify_reviewers"):
        assert (
            compose(
                client, other, "submit_for_approval", sibling, account_scope=str(other.pk), caption="Original"
            ).status_code
            == 302
        )
    pp.refresh_from_db()
    sibling.refresh_from_db()
    assert pp.status == "approved" and sibling.status == "pending_review"


@pytest.mark.parametrize("verb", ["submit_for_approval", "resubmit_for_approval"])
def test_explicit_review_of_changed_override_records_one_action(client, bound, verb):
    from apps.approvals.models import ApprovalReminder

    pp = approved(bound)
    with patch("apps.approvals.services._notify_reviewers") as notify:
        assert compose(client, bound, verb, pp, **{f"override_caption_{bound.pk}": "Revised"}).status_code == 302
    pp.refresh_from_db()
    assert pp.status == "pending_review" and pp.effective_caption == "Revised"
    assert pp.post.approval_actions.filter(action="resubmitted").count() == 1
    assert ApprovalReminder.objects.filter(post=pp.post, stage="pending_review").exists()
    notify.assert_called_once()


def test_status_transition_locks_parent_and_child_before_validation(client, bound):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.composer.models import PlatformPost, Post
    from apps.composer.services import require_publishable

    pp = target(bound, "approved")
    url = reverse("composer:transition_platform_post", args=[bound.workspace_id, pp.post_id, pp.pk])
    captured = []

    def validate(row):
        captured.extend(q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"])
        return require_publishable(row)

    with (
        CaptureQueriesContext(connection) as queries,
        patch("apps.composer.views.require_publishable", side_effect=validate),
    ):
        assert client.post(url, {"target_status": "scheduled"}).status_code == 200
    locked = [
        model._meta.db_table
        for sql in captured
        for model in (Post, PlatformPost)
        if f'FROM "{model._meta.db_table}"' in sql
    ]
    assert locked[:2] == [Post._meta.db_table, PlatformPost._meta.db_table]
    pp.refresh_from_db()
    assert pp.status == "scheduled"


@pytest.mark.parametrize(
    "state", ["approved", "scheduled", "pending_review", "pending_client", "publishing", "on_hold"]
)
def test_channel_media_cannot_be_replaced_or_deleted(client, bound, user, state, tmp_path, settings):
    from apps.composer.models import PostMedia
    from apps.media_library.services import ProtectedAssetError, delete_asset

    pp = target(bound, state)
    (asset,) = pending(client, bound)
    PostMedia.objects.create(post=pp.post, media_asset=asset, position=0)
    from django.core.files.uploadedfile import SimpleUploadedFile

    settings.MEDIA_ROOT = tmp_path
    version = asset.versions.create(
        version_number=1, width=32, height=32, file=SimpleUploadedFile("other.jpg", b"restore fixture")
    )
    WorkspaceMembership.objects.filter(user=user, workspace=bound.workspace).update(workspace_role="contributor")
    url = reverse("media_library:version_restore", args=[bound.workspace_id, asset.pk, version.pk])
    assert client.post(url).status_code == 409
    asset.refresh_from_db()
    assert asset.file.name == "pic.jpg" and asset.versions.count() == 1
    with patch("django.db.models.fields.files.FieldFile.delete") as cleanup, pytest.raises(ProtectedAssetError):
        delete_asset(asset)
    cleanup.assert_not_called()


def test_channel_draft_media_still_editable(client, bound, tmp_path, settings):
    from apps.composer.models import PostMedia

    pp = target(bound, "draft")
    (asset,) = pending(client, bound)
    PostMedia.objects.create(post=pp.post, media_asset=asset, position=0)
    from django.core.files.uploadedfile import SimpleUploadedFile

    settings.MEDIA_ROOT = tmp_path
    version = asset.versions.create(
        version_number=1, width=32, height=32, file=SimpleUploadedFile("other.jpg", b"restore fixture")
    )
    assert (
        client.post(
            reverse("media_library:version_restore", args=[bound.workspace_id, asset.pk, version.pk])
        ).status_code
        == 302
    )
    asset.refresh_from_db()
    assert asset.file.name == version.file.name


@pytest.mark.parametrize("stage", ["before", "after", "autosave", "draft", "unavailable", "stale"])
def test_shared_picker_before_and_after_autosave(client, bound, stage):
    from apps.media_library.models import MediaAsset

    ws = bound.workspace
    asset = MediaAsset.objects.create(
        organization=ws.organization, filename="shared.jpg", file="shared.jpg", media_type="image"
    )
    key = f"pending_media_{ws.pk}"
    pick_path = reverse("composer:attach_pending_media", args=[ws.pk])
    save_path = reverse("composer:autosave", args=[ws.pk])
    fields = {"media_asset_id": str(asset.pk)}
    if stage in {"after", "stale"}:
        first = client.post(save_path, {"caption": "Base text"})
        assert first.status_code == 200
        post = ws.posts.get()
        if stage == "after":
            fields["_autosave_post_id"] = str(post.pk)
    picked = client.post(pick_path, fields)
    assert picked.status_code == 200
    if stage == "after":
        assert post.media_attachments.filter(media_asset=asset).exists() and key not in client.session
    if stage == "unavailable":
        original = str(asset.pk)
        asset.delete()
        assert client.post(save_path, {"caption": "Base text", "pending_media_ids": original}).status_code == 400
        assert client.session[key] == [original] and not ws.posts.exists()
        return
    if stage == "stale":
        resp = client.post(
            reverse("composer:save_post_edit", args=[ws.pk, post.pk]),
            {
                "selected_accounts": str(bound.pk),
                "caption": "Base text",
                "action": "add_to_queue",
                "pending_media_ids": str(asset.pk),
            },
        )
        assert resp.status_code == 400 and not bound.platform_posts.exists() and client.session[key]
        return
    if stage == "autosave":
        first = client.post(save_path, {"caption": "Base text", "pending_media_ids": str(asset.pk)})
        assert first.status_code == 200
        post = ws.posts.get()
        assert post.media_attachments.get().media_asset_id == asset.pk
    if stage in {"after", "autosave"}:
        resp = client.post(
            reverse("composer:save_post_edit", args=[ws.pk, post.pk]),
            {"selected_accounts": str(bound.pk), "caption": "Base text", "action": "add_to_queue"},
        )
    else:
        resp = compose(
            client, bound, "save_draft" if stage == "draft" else "add_to_queue", pending_media_ids=str(asset.pk)
        )
    assert resp.status_code == 302 and key not in client.session
    pp = bound.platform_posts.get()
    assert pp.post.media_attachments.get().media_asset_id == asset.pk
    assert pp.status == ("draft" if stage == "draft" else "scheduled")


def test_caption_roundtrip_and_picker_targets(client, bound):
    pp = approved(bound)
    pp.platform_specific_caption = "Signed <&> text"
    pp.save()
    page = client.get(reverse("composer:compose_edit", args=[bound.workspace_id, pp.post_id])).content.decode()
    node = re.search(r'<script id="composer-channel-captions" type="application/json">(.*?)</script>', page)
    assert node and json.loads(node[1]) == {str(bound.pk): pp.platform_specific_caption}
    assert compose(client, bound, "schedule", pp).status_code == 302
    pp.refresh_from_db()
    assert pp.status == "scheduled" and pp.effective_caption == "Signed <&> text"
    pending(client, bound)
    picker = client.get(reverse("composer:media_picker", args=[bound.workspace_id])).content.decode()
    assert 'hx-include="[name=_autosave_post_id]"' in picker


def test_preview_accounts_for_channel_media(client, bound):
    (asset,) = pending(client, bound)
    response = client.post(
        reverse("composer:preview", args=[bound.workspace_id]),
        {"caption": "a" * 1025, "selected_accounts": str(bound.pk), "pending_media_ids": str(asset.pk)},
    )
    row = response.context["previews"][0]
    assert row["char_limit"] == 1024 and row["is_over_limit"]
