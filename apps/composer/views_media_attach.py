"""Composer post media attach, upload, and removal endpoints."""

import contextlib
import uuid

from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest, PermissionDenied, ValidationError
from django.db import models, transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_POST

from apps.media_library.models import MediaAsset
from apps.media_library.validators import ALLOWED_MIME_TYPES, sniff_mime
from apps.members.decorators import membership_permissions, require_permission, require_post_edit
from apps.tiktok_inbox import page as inbox_page

from . import editor_sheet, telegram_guard
from .models import Post, PostMedia
from .services import media_change_blocker, post_media_types
from .views_guards import _get_account_scope, _revert_approved_to_review
from .views_helpers import _get_workspace, _is_valid_uuid


def _check_media_edit(request, workspace, post, *, allow_replacement=False):
    require_post_edit(request, post)
    editor_sheet.claim(request, workspace, post.pk)
    # Only the first explicit pick on one's own unsigned, still text-only
    # autosave has an unambiguous destination without a signed document.
    state = post.editor_state or {}
    first_pick = (
        not editor_sheet.native(request)
        and request.POST.get("_autosave_post_id") == str(post.pk)
        and request.POST.get("media_asset_id")
        and post.author_id == request.user.pk
        and state.get("revision")
        and state.get("writer") is None
        and "media" not in state
        and not state.get("captions")
        and not post.platform_posts.exists()
        and not post.media_attachments.exists()
    )
    # Older upload and photo-import dialogs send a standalone request with
    # no HTMX headers or form fields. Never attach an unversioned selection
    # to an active schedule. This check runs before storage and under lock.
    if (
        not editor_sheet.native(request)
        and (request.FILES or request.content_type == "application/json" or request.POST.get("media_asset_id"))
        and editor_sheet.delivery_state(post)
    ):
        raise PermissionDenied("The schedule changed. Reload before editing attachments.")
    if not first_pick and editor_sheet.stale(request, post) is not None:
        raise PermissionDenied("The draft changed. Reload before editing attachments.")
    expected = (post.editor_state or {}).get("media")
    if expected is not None and expected != editor_sheet.media_ids(post):
        # Only the explicitly confirmed library pick on the page that showed
        # this exact loss may repair it. Removal, import and autosave cannot.
        recovery = getattr(request, "composer_recovery", "")
        if not (
            allow_replacement
            and recovery
            and request.POST.getlist("replace_missing_media") == ["1"]
            and recovery == editor_sheet.recovery_state(post)
        ):
            raise PermissionDenied("Attachments have changed. Reopen the draft and check its media.")
        request.replacing_missing_media = True
    document_edit = bool(
        editor_sheet.native(request)
        or _get_account_scope(request)
        or request.headers.get("HX-Current-URL")
        or request.FILES
        or request.content_type == "application/json"
    )
    whole_sheet = editor_sheet.edits_full_set(request, post)
    if telegram_guard.shared_media_locked(
        post, document_edit=document_edit and not whole_sheet, whole_sheet=whole_sheet
    ):
        # Keep legacy whole-post validation distinct from an authorization
        # failure. Permissions and stale-document checks have already run.
        if not document_edit and not post.platform_posts.filter(social_account__platform="telegram").exists():
            raise BadRequest("Another account is under review or scheduled.")
        raise telegram_guard.ProtectedMedia


@contextlib.contextmanager
def _media_edit(request, workspace, post_id, *, allow_replacement=False):
    """Serialize saved-post attachment changes with the calendar's locked review."""
    with transaction.atomic():
        post = get_object_or_404(Post.objects.select_for_update(), pk=post_id, workspace=workspace)
        _check_media_edit(request, workspace, post, allow_replacement=allow_replacement)
        yield post


def _record_media_change(request, post):
    # The shared attachment set is part of every account's reviewed content.
    # Advance the existing parent edit clock, not one clock per checkbox.
    editor_sheet.mark_writer(request, post)
    editor_sheet.remember(post, editor_sheet.media_ids(post))
    post.save(update_fields=["updated_at", "editor_state"])
    _revert_approved_to_review(post)


def _append_post_media(request, post, assets):
    """Append missing assets in order. The caller holds the parent lock."""
    existing = {pm.media_asset_id: pm for pm in post.media_attachments.filter(media_asset__in=assets)}
    last = post.media_attachments.aggregate(last=models.Max("position"))["last"] or 0
    new = []
    for asset in assets:
        if asset.pk not in existing:
            pm = PostMedia(post=post, media_asset=asset, position=last + len(new) + 1)
            existing[asset.pk] = pm
            new.append(pm)
    if new:
        PostMedia.objects.bulk_create(new)
        _record_media_change(request, post)
    return [existing[asset.pk] for asset in assets]


@login_required
@require_permission("create_posts")
@require_POST
@telegram_guard.explain_media_lock
def attach_media(request, workspace_id, post_id):
    """Attach a media asset to a post."""
    workspace = _get_workspace(request, workspace_id)
    with _media_edit(request, workspace, post_id, allow_replacement=True) as post:
        nonce, bound = inbox_page.sheet(request, workspace)
        if nonce:
            if bound != str(post.pk):
                raise PermissionDenied
            inbox_page.editable(post, request)
        media_asset_id = request.POST.get("media_asset_id")
        if not media_asset_id:
            return JsonResponse({"error": "media_asset_id required"}, status=400)
        asset = get_object_or_404(
            MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id).select_for_update(),
            id=media_asset_id,
        )
        if getattr(request, "replacing_missing_media", False):
            retained = [
                link.media_asset for link in post.media_attachments.select_for_update().select_related("media_asset")
            ]
            if (
                asset in retained
                or not editor_sheet.usable([*retained, asset])
                or request.composer_recovery != editor_sheet.recovery_state(post)
            ):
                return telegram_guard.missing_media(request)
        editor_sheet.retain_uploads(request, workspace, [asset.pk])
        if post.media_attachments.filter(media_asset=asset).exists():
            return HttpResponse(status=204 if editor_sheet.native(request) or request.htmx else 200)
        attachments = _append_post_media(request, post, [asset])

    response = render(
        request,
        "composer/partials/media_list.html",
        {
            "media_attachments": attachments,
            "post": post,
            "workspace": workspace,
        },
    )
    response["HX-Trigger-After-Swap"] = (
        "previewUpdate, mediaReplaced" if getattr(request, "replacing_missing_media", False) else "previewUpdate"
    )
    return response


@login_required
@require_permission("create_posts")
@require_POST
def attach_pending_media(request, workspace_id):
    """Attach a library media asset as pending (before post is saved)."""
    workspace = _get_workspace(request, workspace_id)
    nonce, bound = inbox_page.sheet(request, workspace)
    saved = request.POST.get("_autosave_post_id", "").strip()
    if saved and not _is_valid_uuid(saved):
        raise Http404
    if nonce and bound and saved and saved != bound:
        raise PermissionDenied
    if bound:
        return attach_media(request, workspace_id, uuid.UUID(bound))
    if saved:
        return attach_media(request, workspace_id, uuid.UUID(saved))
    media_asset_id = request.POST.get("media_asset_id")

    if not media_asset_id:
        return JsonResponse({"error": "media_asset_id required"}, status=400)

    from apps.media_library.models import MediaAsset

    with transaction.atomic():
        asset = get_object_or_404(
            MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id).select_for_update(),
            id=media_asset_id,
        )
        editor_sheet.retain_uploads(request, workspace, [asset.pk])

    asset_id_str = str(asset.id)
    if asset_id_str in request.POST.getlist("pending_media_ids"):
        return HttpResponse(status=204)
    if nonce:
        tt_key = f"pending_media_{workspace.id}_{nonce}"
        tt_pending = list(request.session.get(tt_key, []))
        if asset_id_str not in tt_pending:
            tt_pending.append(asset_id_str)
            request.session[tt_key] = tt_pending
    session_key = f"pending_media_{workspace.id}"
    pending = request.session.get(session_key, [])
    legacy_repeat = not editor_sheet.native(request) and not nonce and asset_id_str in pending
    if not editor_sheet.native(request) and not nonce and not legacy_repeat:
        pending.append(asset_id_str)
        request.session[session_key] = pending

    response = render(
        request,
        "composer/partials/media_list_pending.html",
        {
            "pending_assets": [asset],
            "legacy_repeat": legacy_repeat,
            "workspace": workspace,
        },
    )
    # The preview reads this tab's actual fields. Ask only after the new
    # thumbnail has been inserted, not while the previous form is visible.
    response["HX-Trigger-After-Swap"] = "previewUpdate"
    return response


def _attach_assets_for_composer(request, workspace, assets, post=None):
    """Save uploads on the addressed draft, or record pending picks until first save."""
    nonce, bound = inbox_page.sheet(request, workspace)
    ids = [str(asset.pk) for asset in assets]
    if post is None:
        if nonce:
            tt_key = f"pending_media_{workspace.id}_{nonce}"
            request.session[tt_key] = [*request.session.get(tt_key, []), *ids]
        if not editor_sheet.native(request):
            fresh_key = f"composer_uploads_{workspace.pk}"
            request.session[fresh_key] = [*request.session.get(fresh_key, []), *ids]
            if not nonce:
                session_key = f"pending_media_{workspace.id}"
                request.session[session_key] = [*request.session.get(session_key, []), *ids]
        return []

    with _media_edit(request, workspace, post.pk) as locked_post:
        if nonce:
            if bound != str(locked_post.pk):
                raise PermissionDenied
            inbox_page.editable(locked_post, request)
        # A picker can outlive the first autosave. Promote only IDs actually
        # submitted by this form (or bound _tt08_page session), in visible order.
        pending_ids = editor_sheet.pending(request, workspace)
        picks = telegram_guard.staged_assets(workspace, pending_ids) if pending_ids else []
        if picks is None:
            raise PermissionDenied("An attachment is unavailable. Reopen the draft.")
        attached = _append_post_media(request, locked_post, [*picks, *assets])
        if pending_ids:
            editor_sheet.consume(request, workspace, pending_ids)
        return attached if request.POST.getlist("pending_media_ids") else attached[len(picks) :]


class _UploadRejectedError(Exception):
    """A composer upload failed validation; ``status`` is the HTTP code to answer with."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _store_composer_upload(request, workspace, uploaded_file, *, images_only=False, discard_on_cancel=False):
    """Store a composer or idea upload through the media library's own validation.

    ``create_asset`` sniffs the real type from the bytes, renames the stored
    file to the extension those bytes justify, and enforces the storage quota.
    Building the ``MediaAsset`` by hand trusted the client's Content-Type and
    kept the uploader's filename, so "probe.html" claimed as image/jpeg landed
    in the public media tree as text/html.

    Raises ``PermissionDenied`` without ``upload_media`` (the media library's
    own upload route requires it) and ``_UploadRejectedError`` for a file that fails
    validation.
    """
    from apps.media_library.quotas import StorageQuotaExceededError
    from apps.media_library.services import create_asset
    from apps.media_library.tasks import process_media_asset

    if not membership_permissions(request).get("upload_media", False):
        raise PermissionDenied("Permission denied: upload_media")

    if images_only and sniff_mime(uploaded_file) not in ALLOWED_MIME_TYPES["image"]:
        raise _UploadRejectedError("Only image files are allowed")

    try:
        asset = create_asset(
            organization=workspace.organization,
            workspace=workspace,
            uploaded_file=uploaded_file,
            uploaded_by=request.user,
            source="upload",
            discard_on_composer_cancel=discard_on_cancel,
        )
    except ValidationError as exc:
        raise _UploadRejectedError(" ".join(exc.messages)) from exc
    except StorageQuotaExceededError as exc:
        raise _UploadRejectedError("Storage quota exceeded.", status=413) from exc

    process_media_asset(str(asset.id))
    return asset


@login_required
@require_permission("create_posts")
@require_POST
@telegram_guard.explain_media_lock
def upload_media(request, workspace_id, post_id=None):
    """Upload a file directly from the composer and optionally attach to a post."""
    workspace = _get_workspace(request, workspace_id)
    uploaded_file = request.FILES.get("file")

    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)

    # Authorise the post before anything is stored, so a refused attach can't
    # leave an orphaned asset behind.
    post = None
    if post_id:
        # Validate under the same lock order as attachment writes. Do not
        # hold database locks over media storage or remote image fetches.
        with _media_edit(request, workspace, post_id) as current:
            post = current

    from apps.tiktok_inbox.models import OriginalUpload
    from apps.tiktok_inbox.selection import upload_digest

    digest = upload_digest(workspace, uploaded_file) if membership_permissions(request).get("upload_media") else None
    try:
        asset = _store_composer_upload(
            request, workspace, uploaded_file, discard_on_cancel=post is None and not editor_sheet.native(request)
        )
    except _UploadRejectedError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)

    # Record the selected bytes before attaching the asset to any editor page.
    if digest and asset.is_video:
        OriginalUpload.objects.create(asset=asset, digest=digest)
    attachments = _attach_assets_for_composer(request, workspace, [asset], post)
    if post is not None:
        response = render(
            request,
            "composer/partials/media_list.html",
            {
                "media_attachments": attachments,
                "post": post,
                "workspace": workspace,
            },
        )
    else:
        response = render(
            request,
            "composer/partials/media_list_pending.html",
            {
                "pending_assets": [asset],
                "workspace": workspace,
            },
        )

    if post is not None and request.POST.getlist("pending_media_ids"):
        response["X-Promoted-Picks"] = "1"
    response["X-Uploaded-Asset-Id"] = str(asset.id)
    response["X-Uploaded-Asset-Url"] = asset.file.url
    return response


@login_required
@require_permission("create_posts")
@require_POST
@telegram_guard.explain_media_lock
def remove_media(request, workspace_id, post_id, media_id):
    """Remove a media attachment from a post."""
    workspace = _get_workspace(request, workspace_id)
    with transaction.atomic():
        post = get_object_or_404(Post.objects.select_for_update(), pk=post_id, workspace=workspace)
        # Report the specific required-media reason before the more general
        # sibling lock. Authorize before inspecting any attachment or target.
        require_post_edit(request, post)
        attachment = PostMedia.objects.filter(id=media_id, post=post).first()
        if attachment is not None:
            # A scheduled video-only channel or pin must keep its required media.
            reason = media_change_blocker(post, media_types_after=post_media_types(post, excluding=attachment))
            if reason:
                return HttpResponse(reason, status=400, content_type="text/plain")
            _check_media_edit(request, workspace, post)
            if (
                not editor_sheet.native(request)
                and editor_sheet.delivery_state(post)
                and not post.media_attachments.exclude(pk=attachment.pk).exists()
            ):
                raise PermissionDenied("Reload the scheduled post before removing its last attachment.")
            attachment.delete()
            _record_media_change(request, post)

    response = render(
        request,
        "composer/partials/media_list.html",
        {
            "media_attachments": post.media_attachments.select_related("media_asset").all(),
            "post": post,
            "workspace": workspace,
        },
    )
    response["HX-Trigger"] = "previewUpdate"
    return response


def _asset_in_use(asset):
    """Whether any post or idea still references ``asset``."""
    from apps.media_library.services import in_composer_use

    return in_composer_use(asset)


@login_required
@require_permission("create_posts")
@require_POST
def remove_pending_media(request, workspace_id, asset_id):
    """Remove a pending media asset (before post is saved)."""
    workspace = _get_workspace(request, workspace_id)

    from apps.media_library.models import MediaAsset
    from apps.media_library.services import delete_asset

    _, bound = inbox_page.sheet(request, workspace)
    if bound:
        # The pending thumb survived its first autosave. Detach its row only;
        # never route this through deletion of an unreferenced library asset.
        with _media_edit(request, workspace, uuid.UUID(bound)) as draft:
            inbox_page.editable(draft, request)
            link = get_object_or_404(PostMedia, post=draft, media_asset_id=asset_id)
            return remove_media(request, workspace_id, draft.pk, link.pk)
    nonce, _ = inbox_page.sheet(request, workspace)
    asset_id_str = str(asset_id)
    if nonce:
        tt_key = f"pending_media_{workspace.id}_{nonce}"
        tt_pending = [i for i in request.session.get(tt_key, []) if i != asset_id_str]
        if tt_pending:
            request.session[tt_key] = tt_pending
        else:
            request.session.pop(tt_key, None)
    if editor_sheet.native(request):
        # Each unsaved tab owns its list. Removing one pick never deletes a library file.
        return HttpResponse("", headers={"HX-Trigger-After-Swap": "previewUpdate"})
    session_key = inbox_page.pending_key(request, workspace)
    pending = request.session.get(session_key, [])
    was_tt_pending = bool(nonce)
    was_pending = was_tt_pending or (asset_id_str in pending)
    if asset_id_str in pending:
        pending.remove(asset_id_str)
        request.session[session_key] = pending

    # Delete the stored file only for this user's own fresh upload that nothing
    # uses yet. The id comes from the request, and a library asset picked as
    # pending (attach_pending_media) belongs to the library: deleting it by id
    # let any contributor destroy a teammate's asset, along with its
    # attachments on every draft, approved and published post.
    fresh_key = f"composer_uploads_{workspace.pk}"
    fresh = request.session.get(fresh_key, [])
    asset = None
    if was_pending and asset_id_str in fresh:
        request.session[fresh_key] = [key for key in fresh if key != asset_id_str]
        asset = MediaAsset.objects.filter(id=asset_id, workspace=workspace, uploaded_by=request.user).first()
    if asset and asset.discard_on_composer_cancel and not asset.versions.exists() and not _asset_in_use(asset):
        with contextlib.suppress(Exception):
            delete_asset(asset, pending_only=True)

    # A pre-upgrade button targeted its entire list. Retarget only its own
    # thumbnail; a shared session cannot reconstruct the order of this tab.
    return HttpResponse(
        "",
        headers={
            "HX-Retarget": "closest .media-thumb",
            "HX-Reswap": "outerHTML",
            "HX-Trigger-After-Swap": "previewUpdate",
        },
    )
