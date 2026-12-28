"""At-most-once writes. Recovery never reconstructs an upload URL or runs the direct publisher."""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from providers import tiktok_inbox as api

from .consent import invalidate
from .models import Transfer
from .selection import SelectionError, contents, material, target, version

logger = logging.getLogger(__name__)
S = Transfer.State
LEASE = timedelta(minutes=3)


def _reason(exc, *, credential=None):
    if credential and isinstance(exc, api.CredentialDeniedError):
        # A stale transfer CAS must not discard an independent denial.
        invalidate(credential)
    if isinstance(exc, api.InboxError) and exc.reason in ("authorization", "limited", "destination", "rejected"):
        return exc.reason
    if isinstance(exc, (PermissionDenied, SelectionError)):
        return "blocked"
    return "unknown"


def _lock(job, *, video):
    ws, acct, channel, grant = target(job.workspace_id, job.organization_id, job.actor_id, job.account_id)
    if job.channel != channel or job.generation != grant.generation:
        raise PermissionDenied
    # Snapshot the verified key alongside this exact bearer, not the account
    # or app configuration that happens to exist when the response arrives.
    auth = acct.oauth_access_token, grant.credential
    if not video:
        return auth, None
    asset = material(ws, job.actor_id, acct.pk, job.asset_id, job.post_id)
    if version(asset) != job.version:
        raise SelectionError
    body, digest, mime, _ = contents(asset)
    if digest != job.content_hash:
        raise SelectionError
    return auth, (body, mime)


def _save(job, state, *, delay=None, reason=""):
    job.state = state
    job.reason = reason
    job.next_at = None if delay is None else timezone.now() + delay
    job.revision += 1
    job.save()


@transaction.atomic(durable=True)
def _claim(pk):
    now = timezone.now()
    job = Transfer.objects.select_for_update(skip_locked=True).filter(pk=pk, next_at__lte=now).first()
    if not job or job.state in (S.COMPLETED, S.FAILED, S.BLOCKED):
        return None
    initial = job.state == S.QUEUED and not job.started_at and not job.put_at and not job.publish_id
    if not initial and not job.publish_id:
        _save(job, S.UNKNOWN, reason="no_handle")
        return None
    try:
        auth, clip = _lock(job, video=initial)
    except (PermissionDenied, SelectionError):
        if initial:
            job.hold_key = None
            _save(job, S.BLOCKED, reason="blocked")
        else:
            _save(
                job,
                S.INBOX if job.delivered_at else S.AUTHORIZATION,
                reason="authorization",
                delay=timedelta(hours=1) if now - job.created_at < timedelta(days=3) else None,
            )
        return None
    peers = Transfer.objects.filter(channel=job.channel).exclude(pk=pk)
    if initial:
        # Serialize budget reservations under the workspace lock. No upload when approval went stale.
        if now - job.created_at > timedelta(minutes=15):
            job.hold_key = None
            _save(job, S.BLOCKED, reason="expired")
            return None
        if peers.filter(started_at__gte=now - timedelta(minutes=1)).count() >= 6:
            _save(job, S.QUEUED, delay=timedelta(seconds=60), reason="limited")
            return None
        job.started_at = now
        _save(job, S.INITIALIZING, delay=LEASE)
        return job, auth, len(clip[0])
    if peers.filter(inspected_at__gte=now - timedelta(minutes=1)).count() >= 28:
        _save(job, job.state, delay=timedelta(minutes=1), reason="limited")
        return None
    job.inspected_at = now
    job.polls += 1
    _save(job, job.state, delay=LEASE)
    return job, auth, None


@transaction.atomic(durable=True)
def _remember(job, handle):
    row = Transfer.objects.select_for_update().filter(pk=job.pk, revision=job.revision, state=S.INITIALIZING).first()
    if not row:
        return None
    row.publish_id = handle
    _save(row, S.UPLOADING, delay=LEASE)
    return row


@transaction.atomic(durable=True)
def _before_put(job):
    row = (
        Transfer.objects.select_for_update()
        .filter(pk=job.pk, revision=job.revision, state=S.UPLOADING, put_at__isnull=True)
        .first()
    )
    if not row:
        return None
    try:
        _, clip = _lock(row, video=True)
        if not row.started_at or timezone.now() - row.started_at > LEASE:
            raise SelectionError
    except (PermissionDenied, SelectionError):
        _save(row, S.BLOCKED, reason="blocked")
        return None
    row.put_at = timezone.now()
    _save(row, S.UPLOADING, delay=LEASE)
    return row, clip


@transaction.atomic(durable=True)
def _finish(job, state, reason=""):
    row = Transfer.objects.select_for_update().filter(pk=job.pk, revision=job.revision).first()
    if not row:
        return
    if not row.publish_id:
        # A definitive pre-upload refusal can be retried only with a new explicit approval.
        if reason in ("limited", "authorization", "rejected"):
            row.hold_key = None
        _save(row, state, reason=reason)
        return
    if state in (S.COMPLETED, S.FAILED) or (not reason and state in (S.AUTHORIZATION, S.LIMITED)):
        _save(row, state, reason=reason)
        return
    now = timezone.now()
    if state == S.INBOX:
        row.delivered_at = row.delivered_at or now
    if row.delivered_at:
        state = S.INBOX
    if state == S.INBOX:
        delay = timedelta(hours=6 if row.polls > 6 else 1)
    elif state == S.AUTHORIZATION:
        delay = timedelta(hours=1)
    elif state == S.LIMITED:
        delay = timedelta(minutes=5)
    else:
        delay = timedelta(seconds=min(1800, 15 * 2 ** min(7, row.polls)))
    if now - row.created_at >= timedelta(days=7):
        if state == S.PROCESSING:
            state = S.UNKNOWN
        _save(row, state, reason=reason or "window_ended")
    else:
        _save(row, state, reason=reason, delay=delay)


@sensitive_variables()
def process(pk):
    claimed = _claim(pk)
    if not claimed:
        return
    job, (token, credential), size = claimed
    if size is not None:
        try:
            handle, url = api.initialize(token, size)
        except Exception as exc:
            reason = _reason(exc, credential=credential)
            _finish(
                job,
                {"limited": S.LIMITED, "authorization": S.AUTHORIZATION, "rejected": S.FAILED}.get(reason, S.UNKNOWN),
                reason,
            )
            return
        saved = _remember(job, handle)
        if not saved:
            return
        send = _before_put(saved)
        if not send:
            return
        job, clip = send
        try:
            api.upload(url, *clip)
        except Exception as exc:
            reason = _reason(exc)
            _finish(job, S.LIMITED if reason == "limited" else S.UNKNOWN, reason)
        else:
            _finish(job, S.PROCESSING)
        return
    try:
        state = api.status(token, job.publish_id)
    except Exception as exc:
        reason = _reason(exc, credential=credential)
        _finish(job, {"limited": S.LIMITED, "authorization": S.AUTHORIZATION}.get(reason, S.UNKNOWN), reason)
    else:
        _finish(job, state)


def run_due():
    from .consent import scoped

    org = settings.STUDIO_TIKTOK_INBOX_ORGANIZATION_ID
    if not scoped(org):
        return
    ids = list(
        Transfer.objects.filter(organization_id=org, next_at__lte=timezone.now())
        .order_by("next_at")
        .values_list("pk", flat=True)[:4]
    )
    for pk in ids:
        try:
            process(pk)
        except Exception:
            # A durable reservation survives worker death. Never propagate remote text into task logs.
            logger.error("TikTok inbox reconciliation interrupted; no automatic resubmission.")
