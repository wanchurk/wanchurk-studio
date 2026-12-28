"""Bind the editor to one draft. Never use another tab's pending library picks."""

from hashlib import sha256
from uuid import UUID, uuid4

from django.core import signing
from django.core.exceptions import SuspiciousOperation
from django.db import connection
from django.http import JsonResponse

from apps.media_library.models import MediaAsset
from apps.social_accounts.models import SocialAccount
from apps.tiktok_inbox import page as inbox_page
from apps.ui_zh.language import is_chinese

from . import telegram_guard as guard
from .models import Post


def _signer(request, workspace):
    return signing.Signer(salt=f"composer.sheet:{workspace.pk}:{request.user.pk}")


def delivery_state(post):
    """Bind a page to its actual schedule, including calendar and API changes."""
    if not post or post._state.adding:
        return ""
    rows = [
        [str(pk), str(account), state, when.isoformat() if when else None]
        for pk, account, state, when in post.platform_posts.filter(status__in=("scheduled", "publishing"))
        .order_by("pk")
        .values_list("pk", "social_account_id", "status", "scheduled_at")
    ]
    return sha256(repr(rows).encode()).hexdigest() if rows else ""


def recovery_state(post):
    """A reopened, draft-only page can replace lost media, never accept an empty set."""
    if not post or post._state.adding:
        return ""
    expected = (post.editor_state or {}).get("media")
    if not expected:
        return ""
    actual = media_ids(post)
    if not set(actual) < set(expected) or post.platform_posts.exclude(status="draft").exists():
        return ""
    return sha256(repr((expected, actual)).encode()).hexdigest()


def issue(request, workspace, post, *, recovery="", targets=()):

    # The document, not just the post, is the unit of optimistic concurrency.
    # A later GET remembers the last writer; another open tab cannot undo an
    # explicit blank (or any later edit) during its next untouched autosave.
    version = (post.editor_state or {}).get("revision", "") if post else ""
    return _signer(request, workspace).sign_object(
        [
            str(post.pk if post else uuid4()),
            uuid4().hex,
            version,
            delivery_state(post),
            recovery,
            sorted(str(pk) for pk in targets),
        ]
    )


def stale(request, post, *, continuing_text=False):
    if not native(request):
        nonce, owner = inbox_page.sheet(request, post.workspace)
        if nonce and owner == str(post.pk) and not tracks_channel(post, ()):
            return None
        # Only the original text-autosave endpoint can resume an unsigned draft.
        # An empty attachment list alone is not enough after a library cascade.
        state = post.editor_state or {}
        if (
            continuing_text
            and post.author_id == request.user.pk
            and request.POST.get("_autosave_post_id") == str(post.pk)
            and set(request.POST)
            <= {
                "_autosave_post_id",
                "caption",
                "title",
                "tags",
                "first_comment",
                "internal_notes",
                "csrfmiddlewaretoken",
            }
            and state.get("revision")
            and state.get("writer") is None
            and "media" not in state
            and not state.get("captions")
            and not post.media_attachments.exists()
            and not post.platform_posts.exists()
        ):
            return None
        # Pages rendered before the upgrade carry no saved attachment snapshot.
        if request.headers.get("HX-Current-URL") or "_autosave_post_id" in request.POST:
            return guard.missing_media(request)
        return None
    state = post.editor_state or {}
    if (
        state.get("revision", "") == request.composer_previous or state.get("writer") == request.composer_writer
    ) and request.composer_delivery == delivery_state(post):
        return None
    text = (
        "草稿已在其他页面更新，请复制未保存的文字，刷新后再编辑。"
        if is_chinese(request)
        else "This draft changed in another tab. Copy your edits and reload."
    )
    return JsonResponse({"errors": {"telegram": text}}, status=409)


def edits_full_set(request, post):
    """All rows had to be displayed on this unscoped sheet and still selected."""
    issued = getattr(request, "composer_targets", None)
    if not issued or request.POST.get("account_scope"):
        return False
    visible = sorted(request.headers.get("X-Composer-Targets", "").split(","))
    return (
        visible == issued == sorted(str(pk) for pk in post.platform_posts.values_list("social_account_id", flat=True))
    )


def mark_writer(request, post):
    post.editor_state = {
        **(post.editor_state or {}),
        "revision": uuid4().hex,
        "writer": getattr(request, "composer_writer", None),
    }


def native(request):
    return "composer_sheet" in request.POST or "X-Composer-Sheet" in request.headers


def claim(request, workspace, post_id):
    if not native(request):
        nonce, _ = inbox_page.sheet(request, workspace)
        if nonce:
            return None
        if (
            not post_id
            and not request.POST.getlist("pending_media_ids")
            and request.session.get(f"pending_media_{workspace.pk}")
        ):
            return guard.missing_media(request)
        return None
    key = request.POST.get("composer_sheet", request.headers.get("X-Composer-Sheet", ""))
    try:
        (
            pk,
            request.composer_writer,
            request.composer_previous,
            request.composer_delivery,
            request.composer_recovery,
            request.composer_targets,
        ) = _signer(request, workspace).unsign_object(key)
        ident = UUID(pk)
    except (signing.BadSignature, ValueError) as exc:
        raise SuspiciousOperation("Invalid composer sheet") from exc
    known = request.POST.get("_autosave_post_id", "").strip()
    if (post_id and str(ident) != str(post_id)) or (known and known != str(ident)):
        raise SuspiciousOperation("Draft identity mismatch")
    if not post_id:
        # Two overlapping first writes cannot both create a post. A stale first
        # action must not be silently converted to a write against the new row.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [ident.int & ((1 << 63) - 1)])
        if known or Post.objects.filter(pk=ident).exists():
            msg = (
                "草稿已保存，请重新打开后再提交。"
                if is_chinese(request)
                else "Draft already saved. Reopen it before submitting."
            )
            return JsonResponse({"errors": {"draft": msg}}, status=409)
        request.composer_new_id = ident
    return None


def keys(data, name, *, unique=False):
    ids = data.getlist(name)
    try:
        result = [str(UUID(x)) for x in ids]
    except ValueError as exc:
        raise SuspiciousOperation("Invalid attachment") from exc
    if unique:
        return list(dict.fromkeys(result))
    if len(result) != len(set(result)):
        raise SuspiciousOperation("Duplicate attachment")
    return result


def pending(request, workspace):
    # Pre-upgrade HTML can append the same UUID twice. Keep its first visible position.
    picked = keys(request.POST, "pending_media_ids", unique=not native(request))
    if native(request):
        return picked
    session_ids = request.session.get(f"pending_media_{workspace.pk}", [])
    if picked:
        if not set(picked).issubset(session_ids):
            raise SuspiciousOperation("Unknown attachment")
        return picked
    nonce, owner = inbox_page.sheet(request, workspace)
    if nonce and not owner:
        return list(request.session.get(f"pending_media_{workspace.pk}_{nonce}", []))
    # Already-open pre-upgrade pages have no signed sheet. A session is a
    # membership check for explicitly posted IDs, never an attachment source.
    return []


def retain_uploads(request, workspace, ids):
    """Retire the original tab's discard right without attaching to another post."""
    if not ids:
        return
    keys = {str(key) for key in ids}
    MediaAsset.objects.filter(workspace_id=workspace.pk, pk__in=keys, discard_on_composer_cancel=True).update(
        discard_on_composer_cancel=False
    )
    fresh_key = f"composer_uploads_{workspace.pk}"
    fresh = request.session.get(fresh_key, [])
    if keys.intersection(fresh):
        request.session[fresh_key] = [key for key in fresh if key not in keys]


def consume(request, workspace, ids):
    retain_uploads(request, workspace, ids)
    nonce, _ = inbox_page.sheet(request, workspace)
    if nonce:
        tt_key = f"pending_media_{workspace.pk}_{nonce}"
        tt_rest = [i for i in request.session.get(tt_key, []) if i not in ids]
        if tt_rest:
            request.session[tt_key] = tt_rest
        else:
            request.session.pop(tt_key, None)
    if native(request):
        return
    key = f"pending_media_{workspace.pk}"
    rest = [i for i in request.session.get(key, []) if i not in ids]
    if rest:
        request.session[key] = rest
    else:
        request.session.pop(key, None)


def media_ids(post):
    return sorted(str(i) for i in post.media_attachments.values_list("media_asset_id", flat=True))


def remember(post, ids, *, passive=False):
    state = {**(post.editor_state or {}), "media": sorted(ids)}
    if passive:
        # Remember the exact set without promoting a legacy attachment to
        # an explicitly selected upload on a no-op autosave.
        state["legacy_baseline"] = True
    else:
        state.pop("legacy_baseline", None)
    post.editor_state = state


def tracks_channel(post, selected):
    if post.platform_posts.filter(social_account__platform="telegram").exists():
        return True
    return SocialAccount.objects.filter(workspace=post.workspace, platform="telegram", pk__in=selected).exists()


def matches_intent(post, assets):
    actual = sorted(str(a.pk) for a in assets)
    return (post.editor_state or {}).get("media", actual) == actual


def saved_media_match(request, post, assets):
    actual = sorted(str(a.pk) for a in assets)
    if not matches_intent(post, assets):
        return False
    if request.POST.getlist("pending_media_ids"):
        return False
    return (
        not (native(request) or "attached_media_ids" in request.POST)
        or sorted(keys(request.POST, "attached_media_ids")) == actual
    )


def usable(assets):
    for asset in assets:
        if not asset.file or asset.processing_status != MediaAsset.ProcessingStatus.COMPLETED:
            return False
        try:
            if not asset.file.storage.exists(asset.file.name):
                return False
        except Exception:
            # Do not include storage errors (which can contain signed URLs).
            return False
    return True


def autosave_captions(request, post, selected, scope):
    """Save draft-only text; a picker autosave never creates or drops deliveries."""
    channels = SocialAccount.objects.filter(workspace=post.workspace, pk__in=selected)
    if scope:
        channels = channels.filter(pk=scope)
    previous = (post.editor_state or {}).get("captions", {})
    saved = dict(previous)
    if native(request) and not scope and "selected_accounts" in request.POST:
        saved = {k: v for k, v in previous.items() if k in selected}
    updates = []
    for channel in channels:
        key = str(channel.pk)
        if f"override_caption_{key}" not in request.POST and f"caption_mode_{key}" not in request.POST:
            continue
        if channel.platform != "telegram" and f"caption_mode_{key}" not in request.POST:
            continue  # Pre-upgrade ordinary panels did not specify override intent.
        value = guard.channel_caption(request.POST, key, trim=channel.platform == "telegram")
        child = (
            None
            if post._state.adding
            else post.platform_posts.select_for_update().filter(social_account=channel).first()
        )
        if child:
            if child.platform_specific_caption != value:
                if child.status != "draft":
                    return None
                child.platform_specific_caption = value
                updates.append(child)
        elif native(request) and (channel.platform == "telegram" or value is not None):
            saved[key] = value
        else:
            saved.pop(key, None)
    if saved != previous:
        post.editor_state = {**(post.editor_state or {}), "captions": saved}
    return updates


def submission_assets(request, post, workspace):
    """Lock one attachment set for validation, approval and insertion, in that order."""
    if post._state.adding:
        if request.POST.getlist("attached_media_ids"):
            return None
        ids = pending(request, workspace)
        assets = guard.staged_assets(workspace, ids) if ids else []
        if assets is None:
            return None
    else:
        assets = [row.media_asset for row in post.media_attachments.select_for_update().select_related("media_asset")]
        if not saved_media_match(request, post, assets):
            return None
        ids = [str(asset.pk) for asset in assets]
    # The form resubmits the existing set. Only an attachment operation
    # should promote a legacy snapshot to an explicit media selection.
    state = post.editor_state or {}
    passive = not post._state.adding and ("media" not in state or bool(state.get("legacy_baseline")))
    remember(post, ids, passive=passive)
    return assets
