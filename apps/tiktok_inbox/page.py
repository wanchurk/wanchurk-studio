"""Per-editor proof for the transition from a blank form to its own draft.

There is no extra save on inbox preview/confirmation. Only the composer can
issue a continuation, after it has actually created the draft. The ID alone
is never sufficient to attach something to it from a stale library modal.
"""

import uuid

from django.core import signing
from django.core.exceptions import PermissionDenied
from django.utils.crypto import constant_time_compare

from .consent import seal

SALT = "tt08-editor-page-v1"
FIELD = "_tt08_page"


def _signature(request, workspace, nonce, post):
    return seal(
        "sheet", request.session.session_key, request.user.pk, workspace.organization_id, workspace.pk, nonce, post
    )


def issue(request, workspace, nonce=None, post=""):
    nonce = nonce or uuid.uuid4().hex
    return signing.dumps([nonce, post, _signature(request, workspace, nonce, post)], salt=SALT)


def decode(request, workspace, value):
    try:
        # An attachment namespace is not a grant. It follows this login session,
        # so a long-lived tab cannot lose unrelated autosaves or ordinary posts.
        # The separate inbox proof and confirmation still expire in 1h and 5m.
        nonce, post, sig = signing.loads(value, salt=SALT)
    except (signing.BadSignature, ValueError, TypeError):
        raise PermissionDenied from None
    if (
        not request.is_secure()
        or not request.session.session_key
        or not constant_time_compare(sig, _signature(request, workspace, nonce, post))
    ):
        raise PermissionDenied
    return nonce, post


def sheet(request, workspace):
    # An Unsplash import has JSON content. Only the opaque page marker is
    # carried as a header there. No marker is ever added to URLs.
    values = request.POST.getlist(FIELD)
    if "X-Studio-Page" in request.headers:
        values.append(request.headers["X-Studio-Page"])
    if not values:
        return "", ""
    if len(values) != 1:
        raise PermissionDenied
    return decode(request, workspace, values[0])


def pending_key(request, workspace):
    nonce, _ = sheet(request, workspace)
    key = f"pending_media_{workspace.id}"
    return f"{key}_{nonce}" if nonce else key


def continuation(request, workspace, post):
    nonce, previous = sheet(request, workspace)
    if not nonce:
        return {}
    if previous or post.workspace_id != workspace.pk or post.author_id != request.user.pk:
        raise PermissionDenied
    return {"inboxPage": issue(request, workspace, nonce, str(post.pk))}


def validate_form(request, workspace, post_id):
    nonce, owner = sheet(request, workspace)
    if nonce and (owner != str(post_id or "") or request.POST.get("_autosave_post_id", owner) != owner):
        raise PermissionDenied


def editable(post, request):
    # Never let a previously opened picker change another account's
    # approved, pending or scheduled contents after the first autosave.
    if (
        post.author_id != request.user.pk
        or post.scheduled_at
        or post.published_at
        or any(
            p.status != "draft" or p.scheduled_at or p.published_at or p.platform_post_id
            for p in post.platform_posts.select_for_update().all()
        )
    ):
        raise PermissionDenied
