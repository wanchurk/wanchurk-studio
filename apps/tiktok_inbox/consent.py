"""Positive per-account grant evidence, recorded with the normal OAuth write."""

import json
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.debug import sensitive_variables

from apps.credentials.models import derive_is_configured, resolve_platform_credentials
from apps.social_accounts.models import PlatformVisibility, SocialAccount

from .models import UploadFence, UploadGrant


def scoped(org_id):
    return bool(
        settings.STUDIO_TIKTOK_INBOX_ENABLED
        and settings.STUDIO_TIKTOK_INBOX_ORGANIZATION_ID
        and str(org_id) == settings.STUDIO_TIKTOK_INBOX_ORGANIZATION_ID
        and settings.ENCRYPTION_KEY_SALT
        and not settings.DEBUG
        and not settings.SENTRY_DSN
    )


def available(org_id):
    return scoped(org_id) and not PlatformVisibility.objects.filter(platform="tiktok", is_visible=False).exists()


def seal(kind, *fields):
    return salted_hmac(
        "studio.tiktok.inbox." + kind, json.dumps(fields, default=str, separators=(",", ":")), algorithm="sha256"
    ).hexdigest()


def identity(account, key):
    return seal("channel", account.workspace.organization_id, account.workspace_id, key, account.account_platform_id)


def _proof(account, key, token):
    return seal("grant", identity(account, key), account.pk, token)


def _permits_upload(tokens):
    scopes = {v.strip() for v in tokens.scope.split(",")} if isinstance(tokens.scope, str) else set()
    return "video.upload" in scopes and type(tokens.expires_in) is int and 0 < tokens.expires_in <= 31536000


def credential_key(org_id, client, bearer):
    # Scope downgrades describe the credential, not just the linking workspace.
    return seal("credential", org_id, client, bearer)


def _subject(tokens):
    raw = tokens.raw_response if isinstance(tokens.raw_response, dict) else {}
    return raw.get("open_id")


def _checkpoint(fence, workspace_id, tokens):
    return seal(
        "exchange", fence.credential, fence.revision, workspace_id, _subject(tokens), tokens.scope, tokens.expires_in
    )


def _clear(grants):
    grants.update(receipt="", credential="", generation=uuid.uuid4(), expires_at=None)


@transaction.atomic
def invalidate(credential):
    """Serialize with exchanges before clearing grants, even while the feature is disabled."""
    if not credential:
        return
    # A fence precedes every receipt and outstanding profile lookup. Advance it
    # even when there are no surviving grants, but never create unrelated rows.
    UploadFence.objects.filter(pk=credential).update(revision=uuid.uuid4(), observed_at=timezone.now())
    _clear(UploadGrant.objects.filter(credential=credential))


# A durable claim must precede the only outbound attempt. Never expire or
# automatically retry an attempt for which the remote outcome was lost.
_SENDING = "sending"
_CONFIRMED = "confirmed"
_APPLIED = "applied"


@transaction.atomic(durable=True)
def _reserve_revoke(credential, account, token, *, generation):
    # Take the same lock order as a callback: account, fence, grant.
    current = SocialAccount.objects.select_for_update().filter(pk=account.pk, workspace_id=account.workspace_id).first()
    if not current or current.revocation_token != token:
        return "stale"
    org_id = account.workspace.organization_id
    fences = UploadFence.objects.select_for_update()
    if scoped(org_id):
        fence, _ = fences.get_or_create(pk=credential)
    else:
        fence = fences.filter(pk=credential).first()
        if fence is None:
            return None  # This client has never had inbox consent or an outstanding exchange.
    # A reconnect can commit while we wait for the account, even with the
    # same bearer. Check before resuming cleanup or claiming a remote call.
    grant = UploadGrant.objects.select_for_update().filter(account_id=account.pk).first()
    if grant and grant.credential == credential and grant.generation != generation:
        return "stale"
    if fence.revocation:
        return fence.revocation
    if grant is None:
        grant = UploadGrant.objects.create(account_id=account.pk)
    if grant.disconnect_key == credential:
        return "local_only"  # Includes unconfirmed results; leave peers alone.
    grant.disconnect_key = credential
    grant.save(update_fields=["disconnect_key"])
    fence.revocation = _SENDING
    fence.save(update_fields=["revocation"])
    return ""


@transaction.atomic(durable=True)
def _store_outcome(credential, confirmed):
    return UploadFence.objects.filter(pk=credential, revocation=_SENDING).update(
        revocation=_CONFIRMED if confirmed else ""
    )


@transaction.atomic(durable=True)
def _apply_revoke(credential):
    fence = UploadFence.objects.select_for_update().get(pk=credential)
    if fence.revocation == _CONFIRMED:
        invalidate(credential)
        fence.revocation = _APPLIED
        fence.save(update_fields=["revocation"])
    return fence.revocation == _APPLIED


@sensitive_variables()
def disconnect_upload(credential, account, provider, token, *, generation):
    """Return whether local disconnect can finish, not a claim of remote success."""
    state = _reserve_revoke(credential, account, token, generation=generation)
    if state == _CONFIRMED:
        # Previous receipt cleanup rolled back. Only replay the local write.
        return _apply_revoke(credential)
    if state:
        return state in (_APPLIED, "local_only")
    # No row lock or transaction across HTTP. Only literal confirmation counts.
    try:
        confirmed = provider.revoke_token(token) is True
    except Exception:
        confirmed = False
    if state is None:
        return True
    try:
        changed = _store_outcome(credential, confirmed)
    except DatabaseError:
        # Retry only a local acknowledgement while its proof is still in
        # memory. A lasting outage leaves the original claim quarantined.
        if not confirmed:
            raise
        changed = _store_outcome(credential, confirmed)
    if not confirmed:
        return bool(changed)
    # An ambiguous commit may have persisted the acknowledgement already.
    return _apply_revoke(credential)


@sensitive_variables()
@transaction.atomic
def fence_exchange(workspace_id, org_id, client, tokens):
    """Serialize observations before profile I/O, including when no grant exists yet.

    No token is stored here, retrieved from another account or used in SQL.
    Another workspace can invalidate the same credential but cannot grant it.
    """
    if not client or not tokens.access_token:
        return None
    key = credential_key(org_id, client, tokens.access_token)
    if not scoped(org_id) and not UploadFence.objects.filter(pk=key).exists():
        return None
    fence, _ = UploadFence.objects.update_or_create(
        credential=key, defaults={"revision": uuid.uuid4(), "observed_at": timezone.now}
    )
    if fence.revocation:
        if fence.revocation != _APPLIED:
            # The enclosing atomic block rolls back the provisional revision.
            raise PermissionDenied
        # Only a fresh exchange, never a stale checkpoint, starts a new epoch.
        fence.revocation = ""
        fence.save(update_fields=["revocation"])
    matching = UploadGrant.objects.filter(credential=key).exclude(receipt="")
    subject = _subject(tokens)
    if _permits_upload(tokens) and isinstance(subject, str) and subject:
        deadline = fence.observed_at + timedelta(seconds=tokens.expires_in)
        # Even if profile lookup fails, this observation can only shorten a grant.
        matching.filter(account__account_platform_id=subject, expires_at__gt=deadline).update(expires_at=deadline)
        matching = matching.exclude(account__account_platform_id=subject)
    _clear(matching)
    return _checkpoint(fence, workspace_id, tokens)


@sensitive_variables()
def record(account, consent, *, rotation=False, previous_token=None):
    """Called under the account write transaction. Keep the fence locked until commit."""
    org_id = account.workspace.organization_id
    key = ""
    fence = None
    if consent:
        client, tokens, checkpoint = consent
        if checkpoint:
            key = credential_key(org_id, client, tokens.access_token)
            fence = UploadFence.objects.select_for_update().filter(pk=key).first()
            if (
                not fence
                or fence.revocation
                or not constant_time_compare(checkpoint, _checkpoint(fence, account.workspace_id, tokens))
            ):
                # The enclosing transaction must roll back the stale profile as well.
                raise PermissionDenied
    existing = UploadGrant.objects.select_for_update().filter(account=account).first()
    if not existing and not scoped(org_id):
        return
    grant = existing or UploadGrant(account=account)
    keep = False
    proof = ""
    until = None
    if consent and fence and scoped(org_id):
        client, tokens, _ = consent
        if (
            isinstance(client, str)
            and client
            and _permits_upload(tokens)
            and account.oauth_access_token
            and tokens.access_token == account.oauth_access_token
            and _subject(tokens) == account.account_platform_id
            and account.account_platform_id
        ):
            # Profile latency is not additional lifetime for an access token.
            until = fence.observed_at + timedelta(seconds=tokens.expires_in)
            proof = _proof(account, client, tokens.access_token)
            grant.disconnect_key = ""  # A fresh verified exchange starts a new connection.
            keep = bool(
                rotation
                and existing
                and previous_token
                and constant_time_compare(grant.receipt, _proof(account, client, previous_token))
            )
    grant.credential = key if proof else ""
    grant.receipt = proof
    grant.expires_at = until
    if not keep:
        grant.generation = uuid.uuid4()
    grant.save()


@sensitive_variables()
def checked_grant(account, *, locked=False):
    credentials = resolve_platform_credentials("tiktok", account.workspace.organization_id)
    if not (
        account.platform == "tiktok"
        and account.connection_status == "connected"
        and account.account_platform_id
        and derive_is_configured("tiktok", credentials)
        and account.oauth_access_token
        and account.token_expires_at
        and account.token_expires_at > timezone.now()
        and isinstance(account.missing_scopes, list)
        and "video.upload" not in account.missing_scopes
    ):
        raise PermissionDenied
    rows = UploadGrant.objects.filter(account_id=account.pk, expires_at__gt=timezone.now())
    grant = (rows.select_for_update() if locked else rows).first()
    key = credentials["client_key"]
    if (
        not grant
        or UploadFence.objects.filter(pk=grant.credential).exclude(revocation="").exists()
        or not constant_time_compare(
            grant.credential, credential_key(account.workspace.organization_id, key, account.oauth_access_token)
        )
        or not constant_time_compare(grant.receipt, _proof(account, key, account.oauth_access_token))
    ):
        raise PermissionDenied
    return identity(account, key), grant


def check(account, *, locked=False):
    channel, grant = checked_grant(account, locked=locked)
    return channel, grant.generation
