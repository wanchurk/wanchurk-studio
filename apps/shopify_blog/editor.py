"""Local editorial fields and calendar arithmetic. None are Shopify wire parameters."""

import hashlib
import re
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage
from django.utils import timezone
from PIL import Image

from apps.media_library.models import MediaAsset
from apps.workspaces.models import Workspace

from .models import SandboxBlogTarget, SandboxDraft

MAX_COVER_BYTES = 8 * 1024 * 1024
COVER_MIME = {"JPEG": "image/jpeg", "PNG": "image/png"}
LOCAL_MINUTE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?:[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?")


class EditorForm(forms.Form):
    seo_title = forms.CharField(required=False, strip=False, max_length=255)
    seo_description = forms.CharField(required=False, strip=False, max_length=1024)
    cover_asset_id = forms.UUIDField(required=False)


def form_keys(request, allowed):
    """Absent means retain, empty means clear; never pick one of several values."""
    keys = set(request.POST) - {"csrfmiddlewaretoken"}
    if (
        request.content_type not in ("application/x-www-form-urlencoded", "multipart/form-data")
        or request.FILES
        or not keys <= allowed
        or any(len(request.POST.getlist(k)) != 1 for k in request.POST)
    ):
        return None
    return keys


def verified_cover_digest(workspace: Workspace, asset_id: UUID, *, lock: bool = False) -> str | None:
    """Check a reference locally, not a URL or upload. Do not even open a remote storage backend."""
    if settings.STORAGE_BACKEND != "local" or not settings.MEDIA_ROOT:
        return None
    assets = MediaAsset.objects.filter(
        pk=asset_id,
        organization_id=workspace.organization_id,
        workspace_id=workspace.pk,
        media_type=MediaAsset.MediaType.IMAGE,
        processing_status=MediaAsset.ProcessingStatus.COMPLETED,
        mime_type__in=COVER_MIME.values(),
        file_size__gt=0,
        file_size__lte=MAX_COVER_BYTES,
    )
    asset = (assets.select_for_update() if lock else assets).first()
    if not asset or not asset.file or not isinstance(asset.file.storage, FileSystemStorage):
        return None
    try:
        root = Path(settings.MEDIA_ROOT).resolve(strict=True)
        path = Path(asset.file.path).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size != asset.file_size:
            return None
        with path.open("rb") as stream:
            data = stream.read(MAX_COVER_BYTES + 1)
        if len(data) != asset.file_size:
            return None
        with Image.open(BytesIO(data), formats=tuple(COVER_MIME)) as img:
            if (
                COVER_MIME.get(img.format or "") != asset.mime_type
                or img.size != (asset.width, asset.height)
                or img.width * img.height > 16_000_000
            ):
                return None
            img.verify()
        with Image.open(BytesIO(data), formats=tuple(COVER_MIME)) as img:
            img.load()
    except (OSError, ValueError, SyntaxError, RuntimeError, SuspiciousFileOperation, Image.DecompressionBombError):
        return None
    return hashlib.sha256(data).hexdigest()


def cover_state(draft: SandboxDraft, workspace: Workspace, *, lock: bool = False) -> str:
    if draft.cover_asset_id is None:
        return "none"
    digest = verified_cover_digest(workspace, draft.cover_asset_id, lock=lock)
    return "verified" if digest and digest == draft.cover_sha256 else "unavailable"


class ScheduleInputError(ValueError):
    pass


def merchant_zone(target: SandboxBlogTarget) -> str:
    # Blog IDs are not clocks. Only one non-empty, trusted zone may describe this tenant's shop.
    zones = list(
        SandboxBlogTarget.objects.filter(
            workspace_id=target.workspace_id, shop=target.shop, bound=True, protected_fixture=True
        )
        .exclude(merchant_timezone="")
        .order_by()
        .values_list("merchant_timezone", flat=True)
        .distinct()[:2]
    )
    if len(zones) != 1:
        raise ScheduleInputError("merchant_timezone_unavailable")
    return zones[0]


def merchant_due(value: str, zone_name: str) -> datetime:
    try:
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ScheduleInputError("merchant_timezone_unavailable") from exc
    if not LOCAL_MINUTE.fullmatch(value):
        raise ScheduleInputError("invalid_local_time")
    try:
        submitted = datetime.fromisoformat(value)
        wall = submitted.replace(tzinfo=None)
        offset = submitted.utcoffset()
        instants = set()
        for fold in (0, 1):
            utc = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            local = utc.astimezone(zone)
            if local.replace(tzinfo=None) == wall and (offset is None or offset == local.utcoffset()):
                instants.add(utc)
    except (ValueError, OverflowError) as exc:
        raise ScheduleInputError("invalid_local_time") from exc
    if not instants:
        raise ScheduleInputError("nonexistent_time_or_wrong_offset")
    if len(instants) != 1:
        raise ScheduleInputError("ambiguous_time_needs_offset")
    due = instants.pop()
    if due <= timezone.now():
        raise ScheduleInputError("schedule_must_be_future")
    return due


def schedule_payload(plan):
    if plan is None:
        return None
    return {
        "id": str(plan.pk),
        "timezone": plan.timezone_name,
        "utc": plan.due_utc.astimezone(UTC).isoformat(timespec="minutes"),
        "local_time": plan.due_utc.astimezone(ZoneInfo(plan.timezone_name)).isoformat(timespec="minutes"),
    }
