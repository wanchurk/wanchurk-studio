"""Instagram progress is independent of the shared scheduler throttle."""

from django.db import transaction
from django.db.models import F

from apps.social_accounts.models import SocialAccount
from providers.instagram_poll import InstagramRead

from .models import InstagramPoll


def read_window(account):
    rows = list(InstagramPoll.objects.filter(social_account=account))
    return InstagramRead(
        since={row.channel: row.last_success_at for row in rows},
        initialized={row.channel for row in rows if row.history_complete},
        history_start={
            row.channel: row.initial_interrupted_at
            for row in rows
            if not row.history_complete and row.initial_interrupted_at is not None
        },
        cursors={row.channel: row.continuation for row in rows if row.continuation},
    )


@transaction.atomic
def record_read(account, report, *, failed):
    if not report.results:
        return
    # No locks span a provider read or a notification. Ignore late responses.
    if (
        not SocialAccount.objects.select_for_update()
        .filter(
            pk=account.pk,
            workspace_id=account.workspace_id,
            platform=account.platform,
            account_platform_id=account.account_platform_id,
        )
        .exists()
    ):
        return
    for channel, (started, outcome) in sorted(report.results.items()):
        if outcome == "unavailable":
            continue
        if channel in failed:
            outcome = "import_failed"
        values: dict[str, object] = {"last_attempt_at": started, "outcome": outcome}
        if outcome == "success":
            # The safe lower bound is the start of a successful read. Do not
            # infer this clock from message timestamps or the other stream.
            values["last_success_at"] = started
            values["consecutive_failures"] = 0
        row, created = InstagramPoll.objects.get_or_create(social_account=account, channel=channel, defaults=values)
        if not created and row.last_attempt_at >= started:
            continue
        received = row.received_any or (channel not in failed and bool(report.batches.get(channel)))
        if received:
            values["received_any"] = True
        if outcome == "success":
            values.update(
                history_complete=received,
                initial_interrupted_at=None if received else row.initial_interrupted_at,
                last_success_at=row.sweep_started_at or started,
                continuation={},
                sweep_started_at=None,
            )
        elif channel not in failed and channel in report.next_pages:
            # Only store progress after importing this stream's complete returned
            # batch. A failed write or a failed first request must retry it.
            cursor = report.next_pages[channel]
            if cursor is not None:
                if not (channel == "dm" and account.platform == "instagram"):
                    values["continuation"] = cursor
                values["sweep_started_at"] = (row.sweep_started_at or started) if cursor else None
        if not row.history_complete and outcome != "success":
            values["sweep_started_at"] = row.sweep_started_at or started
            # A resumed tail only covers the pages the first attempt missed.
            # Keep the notification boundary across even successful empty reads
            # until the first import with inbound data has completed.
            if row.initial_interrupted_at is None:
                values["initial_interrupted_at"] = row.sweep_started_at or started
        if outcome in {"timeout", "error", "import_failed"}:
            values["failures"] = F("failures") + 1
            values["consecutive_failures"] = F("consecutive_failures") + 1
        if (
            channel == "dm"
            and account.platform == "instagram"
            and channel not in failed
            and report.dm_cursor is not None
            and outcome in {"success", "partial", "timeout"}
        ):
            # Commit the cursor under the same identity and attempt guards
            # as its stream. None means leave the prior cursor untouched.
            account.instagram_dm_poll_state = report.dm_cursor
            SocialAccount.objects.filter(pk=account.pk).update(instagram_dm_poll_state=report.dm_cursor)
        InstagramPoll.objects.filter(pk=row.pk).update(**values)
