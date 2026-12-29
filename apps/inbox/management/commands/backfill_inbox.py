"""Management command to backfill historical inbox messages."""

import json
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.inbox.tasks import InboxSyncEngine, _related_post_key, resolve_related_posts, youtube_message_kwargs
from apps.social_accounts.models import SocialAccount
from providers import get_provider
from providers.instagram_poll import InstagramRead


def _instagram_history(provider, account, since, until):
    """Use a bounded, private walk. Never borrow a scheduled poll's progress."""
    active = {"dm", "comment"}
    cursors: dict[str, dict] = {}
    visited: set[str] = set()
    original = provider.credentials
    provider.credentials = dict(original)
    provider.credentials.pop("instagram_dm_poll_state", None)
    try:
        for _ in range(10):
            report = InstagramRead(since={"dm": since, "comment": since}, historical=True, only=active, cursors=cursors)
            batch = provider.get_messages(access_token=account.oauth_access_token, since=since, poll=report)
            # Filter by each message's own timestamp, not the media or the
            # conversation timestamp, even if the upstream ignores `since`.
            # The history job must not claim an item that arrived during
            # pagination. The regular poll owns the inclusive live boundary.
            yield [msg for msg in batch if since <= msg.timestamp < until]
            following: dict[str, dict] = {}
            for key in active:
                if key not in report.results:
                    raise CommandError("Instagram history incomplete")
                outcome = report.results[key][1]
                cursor = report.next_pages.get(key)
                if outcome == "success" and not cursor:
                    continue
                if outcome != "partial" or not cursor:
                    raise CommandError("Instagram history incomplete")
                signature = json.dumps([key, cursor], sort_keys=True)
                if signature in visited:
                    raise CommandError("Instagram history did not advance")
                visited.add(signature)
                following[key] = cursor
            if not following:
                return
            if "dm" in following:
                provider.credentials["instagram_dm_poll_state"] = following["dm"]
            active = set(following)
            cursors = following
        raise CommandError("Instagram history incomplete")
    finally:
        provider.credentials = original


class Command(BaseCommand):
    help = "Backfill historical inbox messages for connected accounts."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=7,
            help="Number of days to backfill (default: 7).",
        )
        parser.add_argument(
            "--platform",
            type=str,
            default=None,
            help="Only backfill a specific platform (e.g., youtube, linkedin, tiktok).",
        )
        parser.add_argument(
            "--account-id",
            type=str,
            default=None,
            help="Only backfill a specific account by UUID.",
        )

    def handle(self, *args, **options):
        days = options["days"]
        platform_filter = options["platform"]
        account_id = options["account_id"]
        until = timezone.now()
        since = until - timedelta(days=days)
        engine = InboxSyncEngine()

        accounts = SocialAccount.objects.filter(
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        ).select_related("workspace")

        if platform_filter:
            accounts = accounts.filter(platform=platform_filter)
        if account_id:
            accounts = accounts.filter(id=account_id)

        self.stdout.write(f"Backfilling {days} days of messages for {accounts.count()} account(s)...")

        from apps.publisher.engine import _resolve_publish_credentials

        incomplete = False
        other_errors = False
        for account in accounts:
            instagram = account.platform in {"instagram", "instagram_login"}
            try:
                credentials = _resolve_publish_credentials(account)
                if instagram:
                    credentials = dict(credentials)
                    credentials.pop("instagram_dm_poll_state", None)
                provider = get_provider(account.platform, credentials)
                if account.platform == "threads":
                    from apps.inbox.threads import store

                    cursor = ""
                    visited = set()
                    keys = set()
                    for _ in range(12):
                        batch = provider.get_messages(
                            access_token=account.oauth_access_token, since=since, page_token=cursor
                        )
                        window = [m for m in batch if since <= m.timestamp < until]
                        from providers.threads_inbox import ThreadsBatch

                        filtered = ThreadsBatch()
                        filtered.extend(window)
                        filtered.answered = {
                            item for item in batch.answered if item[1] in {m.platform_message_id for m in window} | keys
                        }
                        store(engine, account, filtered, history=True)
                        keys.update(m.platform_message_id for m in window)
                        cursor = batch.next_page_token
                        if not cursor:
                            break
                        if cursor in visited:
                            raise CommandError("Repeated Threads page")
                        visited.add(cursor)
                    else:
                        raise CommandError("Threads import incomplete")
                    self.stdout.write(f"  threads: {len(keys)} messages")
                    continue
                # Explicit history seeding is the one caller that must not
                # stop early: the routine poll's cutoff and its 5-page cap exist
                # to protect a daily budget across hundreds of automatic polls,
                # and applying them to a deliberate one-off would silently seed
                # a fraction of the requested window. Providers without a deep
                # walk ignore the flag.
                count = 0
                page_token = None
                base_kwargs = (
                    youtube_message_kwargs(account, since=since, deep=True, skip_stored_replies=False)
                    if account.platform == "youtube"
                    else {"since": since}
                )
                history = _instagram_history(provider, account, since, until) if instagram else None
                while True:
                    if history is not None:
                        messages = next(history, None)
                        if messages is None:
                            break
                    else:
                        kwargs = dict(base_kwargs)
                        if page_token:
                            kwargs["page_token"] = page_token
                        messages = provider.get_messages(access_token=account.oauth_access_token, **kwargs)
                    related_posts = resolve_related_posts(account, messages)
                    for msg in messages:
                        # Backfill is explicit history seeding — never notify.
                        engine._upsert_message(
                            account,
                            msg,
                            notify=False,
                            related_post_id=related_posts.get(_related_post_key(msg.extra)),
                        )
                        count += 1
                    if history is not None:
                        continue
                    page_token = getattr(messages, "next_page_token", None)
                    if not page_token:
                        break
                self.stdout.write(self.style.SUCCESS(f"  {account.platform}/{account.account_name}: {count} messages"))
            except Exception as exc:
                if isinstance(exc, NotImplementedError) and not instagram and account.platform != "threads":
                    self.stdout.write(f"  {account.platform}/{account.account_name}: skipped (not supported)")
                    continue
                if instagram or account.platform == "threads":
                    incomplete = True
                else:
                    # Preserve the existing nonfatal exit for other providers.
                    other_errors = True
                self.stderr.write(f"  {account.platform}: incomplete ({type(exc).__name__})")

        if incomplete:
            raise CommandError("Backfill incomplete. Check platform access and retry.")
        if other_errors:
            self.stderr.write("Some accounts were not imported.")
            return
        self.stdout.write(self.style.SUCCESS("Backfill complete."))
