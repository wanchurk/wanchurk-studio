"""Background tasks for the publishing engine."""

import logging

from background_task import background

logger = logging.getLogger(__name__)

# Both tasks are registered on these intervals by apps.publisher.apps.
PUBLISH_CYCLE_INTERVAL_SECONDS = 15
# The confirmation sweep only touches rows in ``publishing``, which is a handful
# at any moment, so a minute is frequent enough to feel immediate without
# polling TikTok harder than it wants.
PUBLISH_CONFIRM_INTERVAL_SECONDS = 60


@background(schedule=0)
def run_publish_cycle():
    """Poll for due posts and publish them.

    Registered as a recurring task (every 15s) so that
    ``python manage.py run_studio_worker`` handles publishing
    without needing a separate ``run_publisher`` process.
    """
    from apps.publisher.engine import PublishEngine

    engine = PublishEngine()
    published = engine.poll_and_publish()
    if published:
        logger.info("Publish cycle completed - %d post(s) published", published)

    from django.conf import settings

    if settings.STUDIO_WORDPRESS_ENABLED:
        from apps.social_accounts.wp_delivery import run_due as run_wp

        try:
            run_wp()
        except Exception:
            logger.error("WordPress processing interrupted. Check local article status.")
    if settings.STUDIO_X_ENABLED:
        from apps.social_accounts.x_delivery import run_due as run_x

        try:
            run_x()
        except Exception:
            logger.error("X processing interrupted. Check local delivery status.")

    if settings.STUDIO_TIKTOK_INBOX_ENABLED:
        from apps.tiktok_inbox.queue import run_due as run_tiktok_inbox

        try:
            run_tiktok_inbox()
        except Exception:
            logger.error("TikTok inbox check interrupted; submitted videos will not be resent.")

    if settings.STUDIO_DISCORD_ENABLED:
        from apps.social_accounts.discord_delivery import run_due

        try:
            run_due()
        except Exception:
            logger.error("Discord channel processing interrupted. Check channel delivery status.")


@background(schedule=0)
def confirm_pending_publishes():
    """Settle posts left in ``publishing``.

    Confirms asynchronous publishes against the platform (TikTok transcodes
    after accepting the upload) and fails rows whose worker died mid-publish —
    the only thing that ever gets those out of a status the UI shows as
    read-only. See ``PublishEngine.confirm_pending_publishes``.
    """
    from apps.publisher.engine import PublishEngine

    settled = PublishEngine().confirm_pending_publishes()
    if settled:
        logger.info("Publish confirmation sweep settled %d platform post(s)", settled)
