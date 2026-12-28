"""Only the current account and the exact displayed video may enter this queue."""

import base64
import hashlib
import io
import subprocess
import tempfile
import uuid
from dataclasses import dataclass

from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils.crypto import constant_time_compare
from django.views.decorators.debug import sensitive_variables

from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.media_library.validators import sniff_mime
from apps.social_accounts.discord import access
from apps.social_accounts.models import SocialAccount
from providers.tiktok import MAX_SINGLE_CHUNK_SIZE

from . import page
from .consent import available, checked_grant, scoped, seal
from .models import OriginalUpload, Transfer

PERMISSIONS = ("create_posts", "publish_directly", "upload_media")
SALT = "tt-inbox-preview-v1"


class SelectionError(Exception):
    pass


def editor_proof(request, account, channel, generation, original):
    return seal(
        "editor",
        request.session.session_key,
        request.user.pk,
        account.workspace_id,
        account.pk,
        channel,
        generation,
        original,
        account.account_name,
        account.account_handle,
    )


def version(asset):
    # The current pointer is installed *before* the trim completes. Include the
    # version row itself so a stale tile cannot authorize a newer render.
    cut = asset.current_version
    return seal(
        "asset",
        asset.organization_id,
        asset.workspace_id,
        asset.pk,
        asset.current_version_id,
        (cut.media_asset_id, cut.version_number, cut.file.name, cut.file_size, cut.duration, cut.thumbnail.name)
        if cut
        else None,
        asset.duration,
        asset.thumbnail.name,
        asset.file.name,
        asset.file_size,
        asset.mime_type,
        asset.filename,
    )


def upload_digest(workspace, upload):
    # Capture the selected bytes before storage can move a temporary upload.
    if not scoped(workspace.organization_id) or not 0 < upload.size <= MAX_SINGLE_CHUNK_SIZE:
        return None
    digest = hashlib.sha256()
    try:
        for chunk in upload.chunks():
            digest.update(chunk)
    finally:
        upload.seek(0)
    return digest.hexdigest()


def _original_card(request, asset, tab):
    # Only the asynchronous metadata (duration, thumbnail) is not known yet.
    # This marker never authorizes an edit, a different file or another page.
    return seal(
        "original-card",
        request.session.session_key,
        request.user.pk,
        request.workspace.pk,
        tab,
        asset.organization_id,
        asset.workspace_id,
        asset.pk,
        asset.file.name,
        asset.file_size,
        asset.mime_type,
        asset.filename,
    )


def _uploaded_digest(asset):
    return OriginalUpload.objects.filter(asset_id=asset.pk).values_list("digest", flat=True).first()


def attached_proof(request, asset, tab):
    # A reopened draft gets a new, page-bound proof of the original selection.
    # Never infer the upload digest by hashing a possibly replaced file on GET.
    if (
        asset.source == "upload"
        and not asset.current_version_id
        and asset.processing_status in (MediaAsset.ProcessingStatus.PENDING, MediaAsset.ProcessingStatus.PROCESSING)
    ):
        digest = _uploaded_digest(asset)
        if digest:
            source = _original_card(request, asset, tab)
            return source + "." + seal("original-bytes", source, digest)
    return seal("card", request.session.session_key, request.user.pk, request.workspace.pk, tab, version(asset))


def target(ws_id, org_id, user_id, account_id):
    ws = access(ws_id, org_id, user_id, *PERMISSIONS)
    if not (available(org_id) and ws.approval_workflow_mode in ("none", "optional")):
        raise PermissionDenied
    account = SocialAccount.objects.select_for_update().filter(workspace=ws, pk=account_id, platform="tiktok").first()
    if not account:
        raise PermissionDenied
    account.workspace = ws
    channel, grant = checked_grant(account, locked=True)
    return ws, account, channel, grant


def material(ws, user_id, account_id, asset_id, post_id):
    if post_id:
        from apps.members.models import WorkspaceMembership

        post = Post.objects.select_for_update().filter(workspace=ws, pk=post_id).first()
        if not post or (
            post.author_id != user_id
            and not WorkspaceMembership.objects.get(user_id=user_id, workspace=ws).effective_permissions.get(
                "edit_others_posts"
            )
        ):
            raise PermissionDenied
        child = PlatformPost.objects.select_for_update().filter(post=post, social_account_id=account_id).first()
        if child and (
            child.status != "draft"
            or child.scheduled_at
            or child.platform_specific_media is not None
            or child.platform_post_id
            or child.published_at
        ):
            raise SelectionError
        if not child and (post.scheduled_at or post.platform_posts.exclude(status="draft").exists()):
            raise SelectionError
        rows = list(
            PostMedia.objects.select_for_update().filter(post=post).values_list("media_asset_id", "platform_overrides")
        )
        if len(rows) != 1 or rows[0][0] != asset_id or rows[0][1]:
            raise SelectionError
    asset = (
        MediaAsset.objects.select_for_update()
        .filter(Q(workspace=ws) | Q(workspace__isnull=True), pk=asset_id, organization_id=ws.organization_id)
        .first()
    )
    if (
        not asset
        or not asset.file
        or not asset.is_video
        or asset.mime_type not in ("video/mp4", "video/quicktime")
        or asset.processing_status != MediaAsset.ProcessingStatus.COMPLETED
    ):
        raise SelectionError
    if asset.current_version_id:
        cut = asset.versions.select_for_update().filter(pk=asset.current_version_id).first()
        if not cut or not cut.file or not cut.file.name.lower().endswith(".mp4"):
            raise SelectionError
        asset.current_version = cut
        # A pending edit initially points at the source. A restore may reuse a
        # file, but only a completed render of this very asset is eligible.
        rendered = cut
        if cut.file.name == asset.file.name:
            rendered = (
                asset.versions.select_for_update()
                .filter(
                    version_number__lt=cut.version_number,
                    file=cut.file.name,
                    file_size=cut.file_size,
                    duration__gt=0,
                    duration=asset.duration,
                    thumbnail=asset.thumbnail.name,
                )
                .order_by("-version_number")
                .first()
            )
            if not rendered or not cut.change_description.startswith("Restored from version "):
                raise SelectionError
        if (
            not rendered.duration
            or rendered.duration <= 0
            or rendered.duration != asset.duration
            or rendered.thumbnail.name != asset.thumbnail.name
            or not 0 < cut.file_size <= MAX_SINGLE_CHUNK_SIZE
        ):
            raise SelectionError
    elif asset.versions.exists() or not 0 < asset.file_size <= MAX_SINGLE_CHUNK_SIZE:
        raise SelectionError
    return asset


@sensitive_variables()
def contents(asset, *, inspect=False):
    try:
        source = asset.current_version or asset
        with source.file.open("rb") as fp:
            body = fp.read(source.file_size + 1)
        mime = sniff_mime(io.BytesIO(body))
        # The trim operation always produces an MP4, even when the source was MOV.
        if len(body) != source.file_size or mime != ("video/mp4" if asset.current_version_id else asset.mime_type):
            raise SelectionError
        poster = ""
        if inspect:
            # Only the supplied ISO media can be opened. Forbid external tracks, URLs and playlist demuxers.
            with tempfile.TemporaryDirectory() as directory:
                path = directory + "/input.mov"
                with open(path, "xb") as dest:
                    dest.write(body)
                result = subprocess.run(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-v",
                        "error",
                        "-protocol_whitelist",
                        "file",
                        "-enable_drefs",
                        "0",
                        "-threads",
                        "1",
                        "-f",
                        "mov",
                        "-i",
                        path,
                        "-map",
                        "0:V:0",
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale=160:192:force_original_aspect_ratio=decrease:force_divisible_by=2",
                        "-c:v",
                        "mjpeg",
                        "-f",
                        "image2pipe",
                        "pipe:1",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
                frame = result.stdout
                if (
                    result.returncode
                    or not frame.startswith(b"\xff\xd8")
                    or not frame.endswith(b"\xff\xd9")
                    or len(frame) > 262144
                ):
                    raise SelectionError
                poster = "data:image/jpeg;base64," + base64.b64encode(frame).decode("ascii")
        return body, hashlib.sha256(body).hexdigest(), mime, poster
    except Exception:
        pass
    raise SelectionError


@dataclass(frozen=True)
class Selection:
    workspace_id: uuid.UUID
    organization_id: uuid.UUID
    actor_id: uuid.UUID
    account_id: uuid.UUID
    asset_id: uuid.UUID
    post_id: uuid.UUID | None
    channel: str
    generation: uuid.UUID
    version: str
    content_hash: str

    def digest(self, request):
        return seal(
            "send", request.session.session_key, request.POST["proof"], request.POST.get("binding", ""), self.__dict__
        )

    def key(self):
        # Reopening the composer, reimporting the same bytes, or reconnecting must not authorize a retry.
        return seal("deduplicate", self.channel, self.content_hash)


def _uuid(text):
    try:
        result = uuid.UUID(text)
    except (AttributeError, ValueError, TypeError):
        raise SelectionError from None
    if str(result) != text:
        raise SelectionError
    return result


@sensitive_variables()
def selection(request, account_id, confirm):
    fields = {"proof", "asset", "version", "post"}
    if confirm:
        fields.update(("ticket", "confirm"))
    data = request.POST
    if "binding" in data:
        fields.add("binding")
    if request.content_type != "application/x-www-form-urlencoded" and request.content_type != "multipart/form-data":
        raise SelectionError
    if (
        request.GET
        or request.FILES
        or set(data) - {"csrfmiddlewaretoken"} != fields
        or any(len(v) != 1 for k, v in data.lists())
    ):
        raise SelectionError
    asset_id = _uuid(data["asset"])
    post_id = _uuid(data["post"]) if data["post"] else None
    ws, a, ch, grant = target(request.workspace.pk, request.workspace.organization_id, request.user.pk, account_id)
    gen = grant.generation
    try:
        original = signing.loads(data["proof"], salt="tt-inbox-editor", max_age=3600)
        tab = original[2]
        if original[0]:
            if original[0] != data["post"] or tab != original[0] or "binding" in data:
                raise PermissionDenied
        elif post_id:
            if page.decode(request, ws, data.get("binding", "")) != (tab, str(post_id)):
                raise PermissionDenied
        elif "binding" in data or request.session.get(f"pending_media_{ws.pk}_{tab}") != [str(asset_id)]:
            raise SelectionError
        if not constant_time_compare(original[1], editor_proof(request, a, ch, gen, original[0])):
            raise PermissionDenied
    except (signing.BadSignature, TypeError, IndexError):
        raise PermissionDenied from None
    asset = material(ws, request.user.pk, account_id, asset_id, post_id)
    card, uploaded, expected = data["version"].partition(".")
    if uploaded:
        if (
            asset.current_version_id
            or asset.source != "upload"
            or not constant_time_compare(card, _original_card(request, asset, tab))
        ):
            raise SelectionError
    elif not constant_time_compare(card, attached_proof(request, asset, tab)):
        raise SelectionError
    body, digest, mime, poster = contents(asset, inspect=not confirm)
    if uploaded:
        if not constant_time_compare(expected, seal("original-bytes", card, digest)):
            raise SelectionError
    elif not asset.current_version_id and asset.source == "upload":
        # On a later, fully processed reopen the normal card pins metadata.
        # Also reject same-size replacements of a recorded composer upload.
        original_digest = _uploaded_digest(asset)
        if original_digest is not None and not constant_time_compare(original_digest, digest):
            raise SelectionError
    # Preview, confirmation and the queue always lock the full processed version.
    return Selection(
        ws.pk, ws.organization_id, request.user.pk, a.pk, asset.pk, post_id, ch, gen, version(asset), digest
    ), dict(
        filename=asset.filename,
        size=len(body),
        mime=mime,
        poster=poster,
        revision=asset.current_version.version_number if asset.current_version_id else None,
    )


@transaction.atomic
def prepare(request, account_id):
    chosen, preview = selection(request, account_id, False)
    ticket = signing.dumps([str(uuid.uuid4()), chosen.digest(request)], salt=SALT)
    return dict(ticket=ticket, **preview)


@transaction.atomic
def enqueue(request, account_id):
    if request.POST.get("confirm") != "inbox":
        raise SelectionError
    chosen, _ = selection(request, account_id, True)
    try:
        nonce, digest = signing.loads(request.POST["ticket"], salt=SALT, max_age=300)
    except (signing.BadSignature, ValueError):
        raise SelectionError from None
    if not constant_time_compare(digest, chosen.digest(request)):
        raise SelectionError
    key = chosen.key()
    if Transfer.objects.filter(Q(nonce=nonce) | Q(hold_key=key)).exists():
        return None
    return Transfer.objects.create(**chosen.__dict__, nonce=nonce, hold_key=key)
