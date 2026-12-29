"""Shared, read-only delivery periods and safe failure descriptions."""

import json
import re
from datetime import datetime, time, timedelta

from django.db.models import Q
from django.utils import timezone

from apps.composer.models import PlatformPost
from apps.publisher.models import PublishLog
from apps.social_accounts.error_messages import (
    PUBLISH_CONFIRM_TIMEOUT_MESSAGE,
    PUBLISH_INTERRUPTED_MESSAGE,
    PUBLISH_UNCONFIRMED_MESSAGE,
    YOUTUBE_UPLOAD_UNKNOWN,
)


def history_period(request):
    value = request.GET.get("period")
    return value if value in ("today", "week") else "all"


def history_filter(period, zone):
    if period == "all":
        return Q()
    day = timezone.localdate(timezone=zone)
    first = day - timedelta(days=6 if period == "week" else 0)
    start = datetime.combine(first, time.min, zone)
    stop = datetime.combine(day + timedelta(days=1), time.min, zone)
    return Q(status="published", published_at__gte=start, published_at__lt=stop) | Q(
        status="failed", updated_at__gte=start, updated_at__lt=stop
    )


def _platform_code(payload: str) -> str | None:
    """Read only direct error fields. None means the object ended too early.

    A provider may cut the body in the middle of a number. raw_decode alone
    accepts its prefix, so require a following separator. Decode each earlier
    value as JSON to skip quoted messages, nested fields and escaped quotes.
    """
    if not payload.lstrip().startswith("{"):
        return ""
    decoder = json.JSONDecoder()
    rest = payload.lstrip()[1:].lstrip()
    nested = False
    code = ""
    try:
        while rest and not rest.startswith("}"):
            key, stop = decoder.raw_decode(rest)
            rest = rest[stop:].lstrip()
            if not isinstance(key, str) or not rest.startswith(":"):
                return None
            rest = rest[1:].lstrip()
            if key == "error" and not nested and rest.startswith("{"):
                nested = True
                code = ""
                rest = rest[1:].lstrip()
                continue
            value, stop = decoder.raw_decode(rest)
            rest = rest[stop:].lstrip()
            if not rest.startswith((",", "}")):
                return None
            if key == "code":
                code = str(value)
                if nested:
                    return code
            if rest.startswith("}"):
                break
            rest = rest[1:].lstrip()
    except (ValueError, RecursionError):
        return code or None
    return code if rest.startswith("}") else code or None


def failure_reason(log, summary):
    # Processing past our cutoff is not an explicit rejection. The platform
    # may still finish, regardless of the original upload status or wording.
    from providers.telegram import UNCERTAIN

    if (log and log.error_message == YOUTUBE_UPLOAD_UNKNOWN) or summary in (
        PUBLISH_CONFIRM_TIMEOUT_MESSAGE,
        PUBLISH_INTERRUPTED_MESSAGE,
        PUBLISH_UNCONFIRMED_MESSAGE,
        UNCERTAIN,
        YOUTUBE_UPLOAD_UNKNOWN,
    ):
        return "uncertain"
    text = (log.error_message if log else "") or summary or ""
    # Exceptions from the provider store the HTTP status only in str(exc).
    # A timeout must win even over a code embedded in a gateway response.
    if (log and log.status_code in (408, 504)) or re.search(r"\bAPI error\s+(?:408|504)\s*:", text, re.I):
        return "uncertain"
    # A successful async upload logs str(result.extra), not an error JSON
    # document. The confirmation sweep updates the target without another log.
    # Its terminal message takes precedence over that earlier upload receipt.
    if log and not log.error_message and log.status_code is not None and 200 <= log.status_code < 300:
        if not text.strip():
            return "uncertain"
        if text.startswith("TikTok could not process the video (") and text.endswith(")."):
            return "rejected"
        code = ""
    else:
        code = _platform_code(log.response_body or "") if log else ""
    prefix, brace, embedded = text.partition("{")
    if code == "" and brace:
        code = _platform_code(brace + embedded)
    if code is None:
        return "uncertain"
    if not code and not brace:
        match = re.search(r"(?:\bcode\s*[:=]?\s*|#)(190|368)\b", prefix, re.I)
        if match:
            code = match.group(1)
    if code == "190":
        return "authorization"
    if code == "368":
        return "rejected"
    # A local asset fetch can fail before there is a platform request. Do
    # not treat a gateway response or an upload/confirmation as a fetch.
    if not (log and log.status_code) and re.fullmatch(
        r"(?:[\w .-]+:\s*)?(?:media|image|video) download (?:timed out|timeout)[.!]?", text.strip(), re.I
    ):
        return "media"
    if re.search(r"tim(?:e|ed)[ -]?out|超时", text, re.I):
        return "uncertain"
    return "other"


def failure_details(rows):
    """Use one query for both the visible warning and the calendar retry gate."""
    failed = [row for row in rows if row.status == "failed"]
    if not failed:
        return {}
    # One record per target, irrespective of retry count. Never expose raw logs.
    logs = (
        PublishLog.objects.filter(platform_post_id__in=[item.pk for item in failed])
        .order_by("platform_post_id", "-created_at", "-attempt_number", "-pk")
        .distinct("platform_post_id")
    )
    latest = {log.platform_post_id: log for log in logs}
    details = {}
    for target in failed:
        log = latest.get(target.pk)
        details[target.pk] = (failure_reason(log, target.publish_error or ""), log.created_at if log else None)
    return details


def requires_platform_check(rows):
    return any(reason == "uncertain" for reason, _ in failure_details(rows).values())


def failure_groups(rows, workspace):
    failed = [row for row in rows if row.status == "failed"]
    if not failed:
        return []
    details = failure_details(failed)
    published = set(
        PlatformPost.objects.filter(
            post_id__in={item.post_id for item in failed},
            post__workspace=workspace,
            social_account__workspace=workspace,
            status="published",
        ).values_list("post_id", flat=True)
    )
    grouped: dict = {}
    for item in failed:
        reason, attempted = details[item.pk]
        item.requires_platform_check = reason == "uncertain"
        group = grouped.setdefault(
            item.post_id, {"post": item.post, "partial": item.post_id in published, "targets": []}
        )
        group["targets"].append(
            {
                "account": item.social_account,
                "reason": reason,
                "attempted": attempted,
            }
        )
    return list(grouped.values())
