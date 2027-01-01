"""Composer media picker, video streaming/filmstrip, and channel metadata endpoints."""

import base64
import contextlib
import logging
import os
import re
import tempfile

from django.contrib.auth.decorators import login_required
from django.core.cache import caches
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_POST

import providers
from apps.credentials import models as credential_models
from apps.media_library import services as media_services
from apps.media_library import storage as ml_storage
from apps.media_library.models import MediaAsset
from apps.members.decorators import require_permission
from apps.social_accounts.models import SocialAccount

from . import editor_sheet, telegram_guard
from .models import Post
from .views_helpers import _get_workspace, _is_valid_uuid
from .views_media_attach import _store_composer_upload, _UploadRejectedError

logger = logging.getLogger(__name__)

_RANGE_HEADER_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

# Response chunk size for streamed media. Matches _RangeFileIterator's default
# so the local and object-storage paths behave alike.
_STREAM_CHUNK_SIZE = 64 * 1024

# Frame-picker filmstrips are derived from immutable bytes, so this only bounds
# how long a cache entry squats on memory, not how stale it can get.
FILMSTRIP_CACHE_SECONDS = 60 * 60


def _shared_media_asset(workspace, asset_id):
    return get_object_or_404(
        MediaAsset.objects.for_workspace_with_shared(
            workspace_id=workspace.id,
            organization_id=workspace.organization_id,
        ),
        pk=asset_id,
    )


def _fresh_provider_token(workspace, account_id, platform):
    account = get_object_or_404(SocialAccount, id=account_id, workspace=workspace, platform=platform)
    credentials = credential_models.resolve_platform_credentials(platform, workspace.organization_id)
    provider = providers.get_provider(platform, credentials)
    if account.token_expires_at and account.is_token_expiring_soon:
        try:
            return provider, account.refresh_oauth_token(provider, enqueue_backfill=False)
        except Exception:
            return None, None
    return provider, account.oauth_access_token


@login_required
@require_GET
def media_picker(request, workspace_id, post_id=None):
    """Modal picker for selecting media from the library."""
    workspace = _get_workspace(request, workspace_id)
    post = get_object_or_404(Post, id=post_id, workspace=workspace) if post_id else None
    assets = MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id).order_by(
        "-created_at"
    )[:50]
    return render(
        request,
        "composer/partials/media_picker.html",
        {"assets": assets, "workspace": workspace, "post": post},
    )


@login_required
@require_GET
def thumbnail_picker(request, workspace_id):
    """Browsing is read-only. The selection POST retains just the chosen image."""
    workspace = _get_workspace(request, workspace_id)
    assets = (
        MediaAsset.objects.for_workspace(workspace.id)
        .filter(media_type=MediaAsset.MediaType.IMAGE)
        .order_by("-created_at")[:50]
    )
    return render(
        request,
        "composer/partials/thumbnail_picker.html",
        {"assets": assets, "workspace": workspace},
    )


@login_required
@require_permission("create_posts")
@require_POST
def thumbnail_upload(request, workspace_id):
    """Resolve an existing library image or upload a new thumbnail."""
    workspace = _get_workspace(request, workspace_id)
    uploaded_file = request.FILES.get("file")
    if "pick_image_id" in request.POST:
        ids = request.POST.getlist("pick_image_id")
        if request.FILES or len(ids) != 1 or not _is_valid_uuid(ids[0]):
            return JsonResponse({"error": "Invalid image selection"}, status=400)
        with transaction.atomic():
            asset = get_object_or_404(
                MediaAsset.objects.for_workspace(workspace.pk).select_for_update(),
                pk=ids[0],
                media_type=MediaAsset.MediaType.IMAGE,
            )
            if not editor_sheet.usable([asset]):
                return telegram_guard.missing_media(request, channel=False)
            editor_sheet.retain_uploads(request, workspace, [asset.pk])
    else:
        if not uploaded_file:
            return JsonResponse({"error": "No file provided"}, status=400)
        try:
            asset = _store_composer_upload(request, workspace, uploaded_file, images_only=True)
        except _UploadRejectedError as exc:
            return JsonResponse({"error": str(exc)}, status=exc.status)

    url = asset.thumbnail.url if asset.thumbnail else (asset.file.url if asset.file else "")
    return JsonResponse({"asset_id": str(asset.id), "url": url, "filename": asset.filename})


def _iter_and_close(body, chunk_size=_STREAM_CHUNK_SIZE):
    """Yield an object-storage body's chunks, closing it however iteration ends.

    botocore's ``StreamingBody.iter_chunks`` is a bare ``while True: yield``
    with no ``try/finally``, and Django only registers *this* generator's
    ``close`` on the response — so closing the response unwinds the generator
    without ever calling ``StreamingBody.close()``, and the underlying urllib3
    connection is never returned to the pool. A seeking ``<video>`` aborts range
    requests constantly, which is exactly how a pool of 10 runs dry.
    """
    try:
        yield from body.iter_chunks(chunk_size)
    finally:
        with contextlib.suppress(Exception):
            body.close()


class _RangeFileIterator:
    """Iterate a bounded byte window of an already-positioned file handle."""

    def __init__(self, file_handle, remaining, chunk_size=64 * 1024):
        self.file_handle = file_handle
        self.remaining = remaining
        self.chunk_size = chunk_size

    def __iter__(self):
        return self

    def __next__(self):
        if self.remaining <= 0:
            raise StopIteration
        data = self.file_handle.read(min(self.chunk_size, self.remaining))
        if not data:
            raise StopIteration
        self.remaining -= len(data)
        return data

    def close(self):
        if hasattr(self.file_handle, "close"):
            self.file_handle.close()


@login_required
@require_GET
def media_stream(request, workspace_id, asset_id):
    """Stream a media asset through the app's own origin, with Range support.

    The composer's frame picker draws video frames onto a canvas, which the
    browser only allows for same-origin (or CORS-approved) media. Object
    storage like S3/R2 serves signed URLs from another origin, usually
    without CORS headers, so the raw file URL would taint the canvas.

    Byte-range requests matter here: without them the browser can't seek a
    <video> beyond what it has buffered (the scrubber and filmstrip clicks
    silently do nothing) and has to download the whole file up front.
    """
    workspace = _get_workspace(request, workspace_id)
    asset = _shared_media_asset(workspace, asset_id)
    if not asset.file:
        raise Http404

    # On object storage, ask for exactly the window the browser asked for.
    remote = ml_storage.is_s3_backend()

    # The DB row can outlive the stored object; map backend errors to 404.
    try:
        size = asset.file.size
        file_handle = None if remote else asset.file.open("rb")
    except Exception:  # noqa: BLE001 - storage backends raise varied errors (OSError, botocore ClientError)
        raise Http404 from None

    content_type = asset.mime_type or "application/octet-stream"
    range_match = _RANGE_HEADER_RE.match(request.headers.get("Range", ""))

    try:
        if range_match and size:
            start_str, end_str = range_match.groups()
            if not start_str:
                length = min(int(end_str or 0), size)
                start = size - length
                end = size - 1
            else:
                start = int(start_str)
                end = min(int(end_str), size - 1) if end_str else size - 1
            if start >= size or start > end:
                if file_handle is not None:
                    file_handle.close()
                response = HttpResponse(status=416)
                response["Content-Range"] = f"bytes */{size}"
                return response
            if remote:
                body = ml_storage.open_object_range(asset.file.name, start, end)
                response = StreamingHttpResponse(_iter_and_close(body), status=206, content_type=content_type)
            else:
                file_handle.seek(start)
                response = StreamingHttpResponse(
                    _RangeFileIterator(file_handle, end - start + 1), status=206, content_type=content_type
                )
            response["Content-Length"] = str(end - start + 1)
            response["Content-Range"] = f"bytes {start}-{end}/{size}"
        elif remote:
            body = ml_storage.open_object_range(asset.file.name)
            response = StreamingHttpResponse(_iter_and_close(body), content_type=content_type)
            response["Content-Length"] = str(size)
        else:
            response = FileResponse(file_handle, content_type=content_type)
    except FileNotFoundError:
        if file_handle is not None:
            file_handle.close()
        raise Http404 from None
    except Exception:
        if file_handle is not None:
            file_handle.close()
        logger.exception("media_stream failed for asset %s", asset.pk)
        raise

    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = "private, max-age=3600"
    return response


@login_required
@require_GET
def media_filmstrip(request, workspace_id, asset_id):
    """Return evenly-spaced thumbnail frames for the frame-picker filmstrip.

    Extracted server-side with ffmpeg, which seeks each frame via byte ranges
    instead of making the browser download (and decode) most of the video to
    build the strip client-side.
    """
    workspace = _get_workspace(request, workspace_id)
    asset = _shared_media_asset(workspace, asset_id)
    if asset.media_type != MediaAsset.MediaType.VIDEO or not asset.file:
        raise Http404

    filmstrip_cache = caches["filmstrip"]
    cache_key = f"composer:filmstrip:{asset.pk}"
    cached = filmstrip_cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=f".{asset.file_extension}", delete=False) as tmp:
            tmp_path = tmp.name
        ml_storage.download_to_path(asset.file, tmp_path)
    except Exception:  # noqa: BLE001 - storage backends raise varied errors when the object is gone
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise Http404 from None

    try:
        duration = asset.duration or media_services.extract_video_metadata(tmp_path).get("duration_seconds") or 0
        if not duration:
            return JsonResponse({"error": "Could not read video duration."}, status=502)

        count = 8
        timestamps = [round(duration * (i + 0.5) / count, 3) for i in range(count)]
        jpegs = media_services.extract_video_frames(tmp_path, timestamps, width=160)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)

    frames = [
        {"time": t, "dataUrl": "data:image/jpeg;base64," + base64.b64encode(jpg).decode()}
        for t, jpg in zip(timestamps, jpegs, strict=False)
        if jpg
    ]
    if not frames:
        return JsonResponse({"error": "Could not extract frames."}, status=502)
    payload = {"frames": frames, "duration": duration}
    filmstrip_cache.set(cache_key, payload, FILMSTRIP_CACHE_SECONDS)
    return JsonResponse(payload)


@login_required
@require_GET
def pinterest_boards(request, workspace_id, account_id):
    """Fetch Pinterest boards for board selection in the composer."""
    workspace = _get_workspace(request, workspace_id)
    provider, access_token = _fresh_provider_token(workspace, account_id, "pinterest")
    if provider is None:
        return JsonResponse({"error": "Token refresh failed"}, status=502)

    try:
        boards = provider.get_boards(access_token)
    except Exception:
        return JsonResponse({"error": "Failed to fetch boards"}, status=502)

    return JsonResponse({"boards": [{"id": b.get("id"), "name": b.get("name")} for b in boards]})


@login_required
@require_GET
def tiktok_creator_info(request, workspace_id, account_id):
    """Fetch TikTok creator info for the composer's TikTok settings panel.

    TikTok's integration guidelines require querying this fresh before each
    post: the allowed privacy levels depend on the app's audit status and the
    creator's account settings.
    """
    workspace = _get_workspace(request, workspace_id)

    def _unavailable(reason):
        return JsonResponse(
            {
                "available": False,
                "error": reason,
                "creator_nickname": "",
                "privacy_level_options": [],
                "comment_disabled": False,
                "duet_disabled": False,
                "stitch_disabled": False,
                "max_video_post_duration_sec": None,
            }
        )

    provider, access_token = _fresh_provider_token(workspace, account_id, "tiktok")
    if provider is None:
        return _unavailable("Token refresh failed")

    try:
        info = provider.query_creator_info(access_token)
    except Exception:
        return _unavailable("Failed to fetch creator info")

    return JsonResponse(
        {
            "available": True,
            "creator_nickname": info.get("creator_nickname", ""),
            "privacy_level_options": info.get("privacy_level_options") or [],
            "comment_disabled": bool(info.get("comment_disabled")),
            "duet_disabled": bool(info.get("duet_disabled")),
            "stitch_disabled": bool(info.get("stitch_disabled")),
            "max_video_post_duration_sec": info.get("max_video_post_duration_sec"),
        }
    )
