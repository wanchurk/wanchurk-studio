from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from background_task.models import Task
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.analytics.models import YouTubePeriodReport
from apps.composer.models import PlatformPost, Post
from apps.inbox.models import InboxMessage, InboxReply
from apps.members.models import WorkspaceMembership
from apps.notifications.models import Notification
from apps.social_accounts.models import SocialAccount, YouTubeRevocation
from apps.social_accounts.youtube_compliance import check_connection, retry_youtube_revocations
from apps.workspaces.models import Workspace
from providers.exceptions import APIError
from providers.youtube import YouTubeProvider

pytestmark = pytest.mark.django_db


@pytest.fixture
def sample(organization, user, org_owner):
    ws = Workspace.objects.create(organization=organization, name="First channel")
    WorkspaceMembership.objects.create(workspace=ws, user=user, workspace_role="owner")
    yt = SocialAccount.objects.create(
        workspace=ws,
        platform="youtube",
        account_platform_id="UCLocal",
        oauth_refresh_token="local-only",
        connection_status="connected",
    )
    other = SocialAccount.objects.create(
        workspace=ws, platform="youtube", account_platform_id="UCNeighbor", connection_status="connected"
    )
    return yt, other


def job(target):
    return Task.objects.create(
        task_params='[["' + str(target.pk) + '"], {}]',
        task_name="apps.publisher.engine._post_first_comment_task",
        run_at=timezone.now(),
    )


def test_delete_by_owner_cleans_jobs_and_copies_retries_only_once(
    sample, user, client, django_capture_on_commit_callbacks
):
    yt, other = sample
    client.force_login(user)
    post = Post.objects.create(workspace=yt.workspace, author=user, caption="Keep my original")
    pp = PlatformPost.objects.create(post=post, social_account=yt, platform_post_id="first-video")
    sibling = PlatformPost.objects.create(post=post, social_account=other, platform_post_id="second-video")
    job(pp)
    keep = job(sibling)
    msg = InboxMessage.objects.create(
        workspace=yt.workspace,
        social_account=yt,
        platform_message_id="original",
        received_at=timezone.now(),
        body="sample",
    )
    InboxReply.objects.create(inbox_message=msg, author=user, body="draft", status="draft")
    Notification.objects.create(
        user=user,
        title="Copy",
        event_type="new_inbox_message",
        data={"message_id": str(msg.pk), "workspace_id": str(yt.workspace_id)},
    )
    YouTubePeriodReport.objects.create(
        social_account=yt, start_date=timezone.now().date(), end_date=timezone.now().date(), metrics={"views": 0}
    )
    url = reverse("social_accounts:disconnect", kwargs={"workspace_id": yt.workspace_id, "account_id": yt.pk})
    with patch.object(YouTubeProvider, "revoke_token", side_effect=[False, True]) as revoke:
        with django_capture_on_commit_callbacks(execute=True):
            res = client.post(url)
        assert res.status_code in (302, 204)
        assert not SocialAccount.objects.filter(pk=yt.pk).exists()
        assert not InboxMessage.objects.filter(pk=msg.pk).exists()
        assert not InboxReply.objects.filter(inbox_message_id=msg.pk).exists()
        assert not Notification.objects.filter(data__message_id=str(msg.pk)).exists()
        assert not YouTubePeriodReport.objects.filter(social_account=yt).exists()
        assert Post.objects.filter(pk=post.pk, caption="Keep my original").exists()
        assert PlatformPost.objects.filter(pk=sibling.pk).exists() and Task.objects.filter(pk=keep.pk).exists()
        assert not Task.objects.filter(task_params__contains=str(pp.pk)).exists()
        retry = YouTubeRevocation.objects.get()
        assert retry.attempts == 1 and retry.expires_at <= timezone.now() + timedelta(days=7)
        YouTubeRevocation.objects.filter(pk=retry.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=2))
        retry_youtube_revocations.now()
        retry_youtube_revocations.now()
        assert not YouTubeRevocation.objects.exists() and revoke.call_count == 2


def test_permission_check_preserves_grant_and_explains_recovery(sample):
    yt, _ = sample
    provider = YouTubeProvider({})
    exc = APIError(
        "hidden",
        status_code=403,
        platform="YouTube",
        raw_response={"error": {"errors": [{"reason": "insufficientPermissions"}]}},
    )
    with patch.object(provider, "get_profile", side_effect=exc):
        check_connection(yt, provider=provider, enforce=False)
    yt.refresh_from_db()
    assert "permission" in yt.last_error.lower() and "hidden" not in yt.last_error
    assert yt.connection_status == "connected" and yt.oauth_refresh_token == "local-only"


def test_audit_reports_enforcement_and_pending_revocations_without_writes(sample, settings):
    import json

    settings.YOUTUBE_COMPLIANCE_ENFORCEMENT = False
    yt, _ = sample
    before = list(SocialAccount.objects.filter(pk=yt.pk).values())
    output = StringIO()
    call_command("youtube_compliance_report", stdout=output)
    report = json.loads(output.getvalue())
    assert report["dry_run"] and report.get("enforcement_enabled") is False
    assert report["pending_revocations"] == 0 and report["past_due_revocations"] == 0
    assert not any(s in output.getvalue() for s in ("UCLocal", "local-only", str(yt.pk)))
    assert list(SocialAccount.objects.filter(pk=yt.pk).values()) == before


def test_recurring_tasks_really_execute_and_requeue_only_in_sandbox(sample, settings):
    from unittest.mock import Mock

    from background_task.models import CompletedTask
    from background_task.tasks import tasks

    from apps.social_accounts.apps import SocialAccountsConfig
    from providers.types import AccountProfile

    yt, other = sample
    settings.YOUTUBE_COMPLIANCE_ENFORCEMENT = True
    settings.BACKGROUND_TASK_RUN_ASYNC = False
    SocialAccountsConfig._register_youtube_tasks(None)
    jobs = Task.objects.filter(queue="youtube-compliance")
    assert sorted(jobs.values_list("repeat", flat=True)) == [3600, 86400]
    now = timezone.now()
    before = set(jobs.values_list("pk", flat=True))
    jobs.update(run_at=now - timedelta(seconds=2))
    stale = InboxMessage.objects.create(
        workspace=yt.workspace,
        social_account=yt,
        received_at=now,
        api_refreshed_at=now - timedelta(days=30),
        platform_message_id="expired",
        extra={"video_id": "removed"},
    )
    valid = InboxMessage.objects.create(
        workspace=other.workspace,
        social_account=other,
        received_at=now,
        api_refreshed_at=now,
        platform_message_id="kept",
    )
    YouTubeRevocation.objects.create(
        token="offline-retry", expires_at=now + timedelta(days=1), next_attempt_at=now - timedelta(seconds=1)
    )

    def fake_provider(acct):
        provider = Mock(credentials={})
        provider.get_profile.return_value = AccountProfile(platform_id=acct.account_platform_id, name="Target")
        provider.get_post_metrics_batch.return_value = {}
        provider.get_comments_by_id.return_value = {}
        return provider

    with (
        patch("apps.analytics.tasks._resolve_provider", side_effect=fake_provider),
        patch.object(YouTubeProvider, "revoke_token", return_value=True) as revoke,
    ):
        assert tasks.run_next_task(queue="youtube-compliance")
        assert tasks.run_next_task(queue="youtube-compliance")
        assert not tasks.run_next_task(queue="youtube-compliance")
        revoke.assert_called_once()
    assert not YouTubeRevocation.objects.exists() and not InboxMessage.objects.filter(pk=stale.pk).exists()
    assert InboxMessage.objects.filter(pk=valid.pk).exists()
    assert not set(jobs.values_list("pk", flat=True)) & before
    assert sorted(jobs.filter(run_at__gt=now).values_list("repeat", flat=True)) == [3600, 86400]
    assert CompletedTask.objects.filter(queue="youtube-compliance", failed_at__isnull=True).count() == 2


def test_purge_never_deletes_unrelated_task_containing_identifier_in_prose(sample):
    import json

    from apps.social_accounts.youtube_compliance import invalidate_pending_jobs

    yt, _ = sample
    safe = Task.objects.create(
        task_name="other.report",
        task_params=json.dumps([["an unrelated note: " + str(yt.pk)], {}]),
        run_at=timezone.now(),
    )
    invalidate_pending_jobs(yt)
    assert Task.objects.filter(pk=safe.pk).exists()


@pytest.mark.parametrize(
    ("memory", "stored", "permitted"),
    [
        ("scheduled", "publishing", False),
        ("publishing", "scheduled", False),
        ("publishing", "publishing", True),
    ],
)
def test_current_and_saved_claim_must_agree(client, organization, org_owner, user, tmp_path, memory, stored, permitted):
    from unittest.mock import Mock

    from apps.composer.tests.test_yt22_editor import data, media22, pending22, timing22
    from apps.publisher.engine import PublishEngine
    from providers.exceptions import PublishError
    from providers.types import PublishResult

    user.tos_accepted_at = timezone.now()
    user.save(update_fields=["tos_accepted_at"])
    ws = Workspace.objects.create(organization=organization, name="Claim agreement room")
    WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role="owner")
    account = SocialAccount.objects.create(
        workspace=ws,
        platform="youtube",
        account_platform_id="UCClaimAgree",
        account_name="Claim Channel",
        connection_status="connected",
    )
    client.force_login(user)
    url = reverse("composer:save_post", kwargs={"workspace_id": ws.pk})

    clip = media22(account)
    pending22(client, account, clip)
    form = data(account, "schedule") | timing22()
    form["yt_privacy_status_" + str(account.pk)] = "private"
    assert client.post(url, form).status_code in (200, 204, 302)

    pp = PlatformPost.objects.get(social_account=account)
    assert pp.status == "scheduled" and pp.platform_extra["youtube_reviewed_material"]
    pp.status = stored
    pp.save(update_fields=["status"])
    pp.status = memory
    assert PlatformPost.objects.get(pk=pp.pk).status == stored and pp.status == memory

    cache = Mock()
    media = tmp_path / "fixture.mp4"
    media.write_bytes(b"local test fixture")
    cache.path_for.return_value = str(media)
    provider = YouTubeProvider({})
    with (
        patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "synthetic")),
        patch.object(provider, "publish_post", return_value=PublishResult(platform_post_id="fake")) as send,
    ):
        if permitted:
            assert PublishEngine()._dispatch_to_provider(pp, media_cache=cache)["success"]
            send.assert_called_once()
        else:
            with pytest.raises(PublishError) as error:
                PublishEngine()._dispatch_to_provider(pp, media_cache=cache)
            assert not error.value.retryable
            send.assert_not_called()
    assert PlatformPost.objects.get(pk=pp.pk).status == stored


def test_disclosed_deadline_has_working_mechanism_with_permitted_settings(client, organization, settings):
    import json

    from apps.social_accounts.tests.test_youtube_compliance import comment, provider_for, video
    from apps.social_accounts.youtube_compliance import enforce_youtube_retention

    assert settings.YOUTUBE_COMPLIANCE_ENFORCEMENT is False
    rendered = client.get(reverse("legal:privacy"))
    assert rendered.status_code == 200
    visible = " ".join(rendered.content.decode().split())
    assert "We refresh or remove stored API content within 30 calendar days" in visible

    ws = Workspace.objects.create(organization=organization, name="Retention deadline room")
    channel = SocialAccount.objects.create(
        workspace=ws,
        platform="youtube",
        account_platform_id="UCDeadline30",
        account_name="Deadline Channel",
        oauth_access_token="fictional-access",
        oauth_refresh_token="fictional-refresh",
    )
    now = timezone.now()
    video(channel)
    old = comment(channel, refreshed=now - timedelta(days=31), identifier="stale")
    keep = comment(channel, refreshed=now - timedelta(days=1), identifier="current")

    def preview():
        output = StringIO()
        call_command("youtube_compliance_report", stdout=output)
        report = json.loads(output.getvalue())
        assert report["dry_run"] and report["enforcement_enabled"] is False
        return report["comments_due_for_deletion"]

    assert preview() == 1
    initial = old.api_refreshed_at
    with patch("apps.analytics.tasks._resolve_provider", return_value=provider_for(channel)) as resolve_provider:
        enforce_youtube_retention.now()
        resolve_provider.assert_not_called()

    provider = provider_for(channel)
    check_connection(channel, provider=provider, enforce=settings.YOUTUBE_COMPLIANCE_ENFORCEMENT, now=now)
    assert InboxMessage.objects.filter(pk=keep.pk).exists()
    remaining = InboxMessage.objects.filter(pk=old.pk, api_refreshed_at=initial).count()
    due = preview()
    assert (remaining, due) == (0, 0)


def test_disclosed_deadline_refreshes_live_comment_under_permitted_settings(organization, settings):
    from apps.social_accounts.tests.test_youtube_compliance import comment, provider_for, video

    assert settings.YOUTUBE_COMPLIANCE_ENFORCEMENT is False
    ws = Workspace.objects.create(organization=organization, name="Retention refresh room")
    channel = SocialAccount.objects.create(
        workspace=ws,
        platform="youtube",
        account_platform_id="UCRefresh30",
        account_name="Refresh Channel",
        oauth_access_token="fictional-access",
        oauth_refresh_token="fictional-refresh",
    )
    now = timezone.now()
    video(channel)
    old = comment(channel, refreshed=now - timedelta(days=31), identifier="live-31d")
    provider = provider_for(channel)
    provider.get_comments_by_id.return_value = {
        "live-31d": {"textDisplay": "Updated text", "authorDisplayName": "Author", "videoId": "old-video"}
    }
    provider.get_video_contexts.return_value = {}

    check_connection(channel, provider=provider, enforce=settings.YOUTUBE_COMPLIANCE_ENFORCEMENT, now=now)
    old.refresh_from_db()
    assert old.api_refreshed_at == now
    assert old.body == "Updated text"
