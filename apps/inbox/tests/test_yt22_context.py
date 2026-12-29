from unittest.mock import Mock, patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.api.schemas import InboxMessageResponse
from apps.inbox.models import InboxMessage, InboxReply
from apps.inbox.reply_policy import reply_eligibility
from apps.inbox.services import reply_failure_reason, send_reply_now
from apps.inbox.tasks import InboxSyncEngine, youtube_message_kwargs
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from providers.exceptions import APIError, MessagingError
from providers.types import InboxMessage as Incoming
from providers.types import ReplyResult
from providers.youtube import YouTubeProvider

pytestmark = pytest.mark.django_db


@pytest.fixture
def channel(inbox_workspace, org_owner, user):
    WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role="owner")
    return SocialAccount.objects.create(
        workspace=inbox_workspace,
        platform="youtube",
        account_platform_id="UCdemo",
        account_name="Sender Demo",
        connection_status="connected",
        oauth_access_token="local-only",
    )


def incoming():
    return Incoming(
        platform_message_id="root",
        sender_id="viewer",
        sender_name="Reader",
        text="good!",
        timestamp=timezone.now(),
        extra={"video_id": "v123", "comment_id": "root"},
    )


def stored(channel):
    msg = incoming()
    return InboxMessage.objects.create(
        workspace=channel.workspace,
        social_account=channel,
        message_type="comment",
        platform_message_id="root",
        received_at=msg.timestamp,
        api_refreshed_at=msg.timestamp,
        sender_name=msg.sender_name,
        body=msg.text,
        extra={
            **msg.extra,
            "video_title": "Owner <video>",
            "video_channel_title": "Original uploader",
            "video_channel_id": "UCdemo",
        },
    )


def test_titles_batched_for_own_videos_only(channel):
    provider = YouTubeProvider({})
    top = {
        "id": "root",
        "snippet": {"videoId": "v123", "publishedAt": timezone.now().isoformat(), "textDisplay": "original"},
    }
    page = Mock()
    page.json.return_value = {
        "items": [
            {
                "snippet": {"topLevelComment": top, "totalReplyCount": 1},
                "replies": {"comments": [{"id": "child", "snippet": {**top["snippet"], "parentId": "root"}}]},
            }
        ]
    }
    videos = Mock()
    videos.json.return_value = {
        "items": [
            {"id": "v123", "snippet": {"channelId": "UCdemo", "channelTitle": "Uploader", "title": "Only one title"}}
        ]
    }
    with patch.object(provider, "_request", side_effect=[page, videos]) as wire:
        batch = provider.get_messages("unused", **youtube_message_kwargs(channel, since=None))
        assert len(batch) == 2 and wire.call_count == 2
        assert wire.call_args.kwargs["params"]["id"] == "v123"
        assert all(
            x.extra["video_title"] == "Only one title" and x.extra["video_channel_title"] == "Uploader" for x in batch
        )
        assert provider.last_call_quota_units == 2


def test_no_youtube_sentiment_derivation(channel):
    with patch("apps.inbox.tasks.analyze_sentiment") as analyze:
        analyze.return_value = "positive"
        InboxSyncEngine()._upsert_message(channel, incoming(), notify=False)
        analyze.assert_not_called()
    msg = InboxMessage.objects.get(social_account=channel)
    assert InboxMessageResponse.from_message(msg).sentiment == ""


def test_reply_view_names_video_uploader_and_sender(channel, client, user):
    msg = stored(channel)
    client.force_login(user)
    url = reverse("inbox:message_detail", kwargs={"workspace_id": channel.workspace_id, "message_id": msg.pk})
    html = client.get(url, HTTP_HX_REQUEST="true").content.decode()
    assert "Owner &lt;video&gt;" in html and "Original uploader" in html
    assert "Reply publicly as" in html and "Sender Demo" in html and "good!" in html
    assert "badge-sentiment-" not in html


@pytest.mark.parametrize(
    "missing", [{"video_title": ""}, {"video_channel_id": "another"}, {"is_deleted": True}, {"comment_id": "other"}]
)
def test_reply_requires_current_context(channel, missing):
    msg = stored(channel)
    msg.extra.update(missing)
    msg.save(update_fields=["extra"])
    assert not reply_eligibility(msg)["can_send"]
    draft = InboxReply.objects.create(inbox_message=msg, body="not sent")
    with patch("apps.inbox.services.get_provider") as factory, pytest.raises(MessagingError):
        send_reply_now(draft)
    factory.return_value.reply_to_comment.assert_not_called()
    assert not InboxReply.objects.filter(pk=draft.pk, status="sent").exists()


def test_confirmed_reply_uses_root_and_refuses_empty_receipt(channel):
    msg = stored(channel)
    draft = InboxReply.objects.create(inbox_message=msg, body="local only")
    assert reply_eligibility(msg)["can_send"]
    with patch("apps.inbox.services.get_provider") as factory:
        factory.return_value.reply_to_comment.return_value = ReplyResult(platform_message_id="")
        with pytest.raises(MessagingError):
            send_reply_now(draft)
        draft.refresh_from_db()
        assert draft.status != "sent"
        factory.return_value.reply_to_comment.return_value = ReplyResult(platform_message_id="receipt")
        send_reply_now(draft)
        draft.refresh_from_db()
        assert draft.status == "sent" and draft.platform_reply_id == "receipt"
        assert factory.return_value.reply_to_comment.call_args.kwargs["comment_id"] == "root"


def test_missing_permission_feedback_in_inbox():
    issue = reply_failure_reason(APIError("secret details", platform="YouTube", status_code=403))
    assert "permission" in issue.lower() and "secret details" not in issue


def test_recheck_cannot_reuse_old_metadata(channel):
    from datetime import timedelta

    from apps.social_accounts.youtube_compliance import check_connection
    from providers.types import AccountProfile, PostMetrics

    msg = stored(channel)
    msg.api_refreshed_at = timezone.now() - timedelta(days=26)
    msg.save(update_fields=["api_refreshed_at"])
    assert not reply_eligibility(msg)["can_send"]
    provider = Mock(credentials={})
    provider.get_profile.return_value = AccountProfile(platform_id="UCdemo", name="Updated sender")
    provider.get_post_metrics_batch.return_value = {"v123": PostMetrics()}
    provider.get_comments_by_id.return_value = {"root": {"videoId": "v123", "textDisplay": "updated body"}}
    provider.get_video_contexts.return_value = {
        "v123": {"video_title": "Updated", "video_channel_id": "UCdemo", "video_channel_title": "Updated sender"}
    }
    check_connection(channel, provider=provider)
    msg.refresh_from_db()
    assert msg.extra["video_title"] == "Updated" and msg.body == "updated body" and reply_eligibility(msg)["can_send"]
    InboxSyncEngine()._upsert_message(channel, incoming(), notify=False)
    msg.refresh_from_db()
    assert "video_title" not in msg.extra and not reply_eligibility(msg)["can_send"]


def test_inbox_api_displays_attribution(channel):
    msg = stored(channel)
    public = InboxMessageResponse.from_message(msg).model_dump()
    assert public.get("youtube_video_title") == "Owner <video>"
    assert public.get("youtube_uploader") == "Original uploader"
    assert public.get("youtube_reply_as") == "Sender Demo"
    assert public["sentiment"] == ""


def test_unknown_delivery_not_recorded_as_sent(channel):
    msg = stored(channel)
    draft = InboxReply.objects.create(inbox_message=msg, body="hold")
    with (
        patch("apps.inbox.services._dispatch_to_platform", side_effect=NotImplementedError),
        pytest.raises(MessagingError),
    ):
        send_reply_now(draft)
    draft.refresh_from_db()
    assert draft.status == "failed" and not draft.platform_reply_id


def test_child_cannot_accidentally_target_the_wrong_parent(channel):
    msg = stored(channel)
    msg.extra["parent_id"] = "different-root"
    assert not reply_eligibility(msg)["can_send"]


def test_youtube_comments_unscored_in_filters(channel, client, user):
    msg = stored(channel)
    client.force_login(user)
    url = reverse("inbox:change_sentiment", kwargs={"workspace_id": channel.workspace_id, "message_id": msg.pk})
    assert client.post(url, {"sentiment": "positive"}).status_code == 400
    feed = reverse("inbox:feed", kwargs={"workspace_id": channel.workspace_id})
    assert "good!" not in client.get(feed, {"sentiment": "neutral"}).content.decode()


def test_authenticated_video_websub_does_not_create_viewer_comments(channel, settings, rf):
    import hmac

    from apps.inbox.webhooks import youtube_webhook

    settings.YOUTUBE_WEBHOOK_SECRET = "offline-test-only"
    atom = b'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015"><entry><id>yt:video:v123</id><yt:videoId>v123</yt:videoId><yt:channelId>UCdemo</yt:channelId><title>Great new video</title></entry></feed>'
    signature = "sha1=" + hmac.digest(settings.YOUTUBE_WEBHOOK_SECRET.encode(), atom, "sha1").hex()
    req = rf.post("/test/", data=atom, content_type="application/atom+xml", HTTP_X_HUB_SIGNATURE=signature)
    with (
        patch("apps.inbox.webhooks.analyze_sentiment") as score,
        patch.object(InboxSyncEngine, "_notify_new_message") as notice,
    ):
        assert youtube_webhook(req).status_code == 200
        score.assert_not_called()
        notice.assert_not_called()
    assert not InboxMessage.objects.filter(social_account=channel).exists()
    bad = rf.post("/test/", data=atom, content_type="application/atom+xml", HTTP_X_HUB_SIGNATURE="missing")
    assert youtube_webhook(bad).status_code == 403
