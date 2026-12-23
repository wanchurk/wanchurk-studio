"""Private local drafts and a single-scheduler, fail-closed WordPress outbox."""

import base64
import html
import json
import uuid
from datetime import timedelta
from io import BytesIO
from zoneinfo import ZoneInfoNotFoundError

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods
from django_ratelimit.decorators import ratelimit
from PIL import Image, ImageOps

from apps.media_library.quotas import StorageQuotaExceededError, enforce_storage_quota
from apps.members.decorators import require_permission
from apps.ui_zh.language import is_chinese
from providers import wordpress as api

from .discord import access, digest
from .discord_delivery import can_post, schedule
from .error_messages import RECONNECT_MESSAGE
from .models import SocialAccount
from .models import WordPressArticle as Article
from .wordpress import available, cancel_pending, enabled, identity, locked, lookup, page

SALT = "wordpress-article-v1"
WRITABLE = {"local", "synced", "cancelled", "failed"}
LABELS = {
    "local": ("本地草稿", "Local draft"),
    "synced": ("已同步至 WordPress 草稿", "Synced to WordPress drafts"),
    "scheduled": ("等待执行", "Queued"),
    "sending": ("发送中", "Sending"),
    "published": ("已发布", "Published"),
    "cancelled": ("已取消，保留草稿", "Cancelled · draft retained"),
    "unknown": (
        "结果不明，请先在站点核对，系统不会重发。",
        "Outcome unknown. Check the site. This will not be retried.",
    ),
    "failed": ("未完成", "Not completed"),
}
REASONS = {
    "auth": ("应用密码无效，请重新连接。", "Reconnect with a valid application password."),
    "permission": ("账号权限、授权或审批条件已变化。", "Permissions, connection or approval requirements changed."),
    "conflict": ("远端文章已变更，请在 WordPress 中核对。", "The remote article has changed. Check WordPress."),
    "site": ("无法验证站点，请核对连接。", "Site verification failed. Check your connection."),
    "limited": ("站点限流，请稍后再操作。", "Site rate limit reached. Try later."),
}


class RevisionError(Exception):
    pass


def mime(blob):
    return "image/png" if bytes(blob).startswith(b"\x89PNG") else "image/jpeg"


def preview(blob):
    return "data:" + mime(blob) + ";base64," + base64.b64encode(bytes(blob)).decode() if blob else ""


def image(file):
    if not 0 < file.size <= 4_000_000:
        raise ValueError
    with Image.open(file, formats=["JPEG", "PNG"]) as pic:
        if pic.width * pic.height > 12_000_000 or getattr(pic, "n_frames", 1) != 1:
            raise ValueError
        out = BytesIO()
        fmt = pic.format
        ready = ImageOps.exif_transpose(pic).convert("RGBA" if fmt == "PNG" else "RGB")
        ready.info.clear()
        ready.save(out, format=fmt, quality=92)
        if out.tell() > 4_000_000:
            raise ValueError
        return out.getvalue()


def tasks(ws, account, user):
    # Article drafts are personal. Account managers can revoke the whole grant.
    return Article.objects.filter(account=account, workspace=ws, organization_id=ws.organization_id, actor=user)


def state(request, account_id, article_id):
    ws = locked(request, "create_posts")
    account, grant = lookup(ws, account_id)
    item = (
        get_object_or_404(tasks(ws, account, request.user).select_for_update(), pk=article_id) if article_id else None
    )
    scope = identity(
        request, ws, account_id, grant.generation, article_id, item.revision if item else 0, ws.effective_timezone
    )
    return ws, account, grant, item, scope


def connected(account, grant):
    return bool(account.connection_status == "connected" and grant.authorization)


@transaction.atomic
def submit(request, account_id, article_id):
    ws, account, grant, item, scope = state(request, account_id, article_id)
    data = request.POST
    if len(data.getlist("ticket")) != 1:
        raise RevisionError
    try:
        nonce, prior = signing.loads(data["ticket"], salt=SALT, max_age=7200)
    except (signing.BadSignature, ValueError, TypeError) as exc:
        raise RevisionError from exc
    if prior != scope or (not item and Article.objects.filter(pk=nonce).exists()):
        raise RevisionError
    if (
        set(data)
        - {
            "ticket",
            "csrfmiddlewaretoken",
            "action",
            "title",
            "excerpt",
            "body",
            "confirm",
            "when",
            "remove_cover",
            "remove_inline",
        }
        or set(request.FILES) - {"cover", "inline"}
        or any(len(v) != 1 for _, v in [*data.lists(), *request.FILES.lists()])
    ):
        raise ValueError
    action = data.get("action")
    if action == "cancel":
        if not item or item.status != "scheduled":
            raise RevisionError
        item.status = "cancelled"
        item.revision += 1
        item.save()
        return item
    if not connected(account, grant) or (item and item.status not in WRITABLE):
        raise RevisionError
    if action not in ("save", "sync", "now", "schedule"):
        raise ValueError
    if action != "save":
        if data.get("confirm") != "yes":
            raise ValueError
        access(ws.pk, ws.organization_id, request.user.pk, "publish_directly")
        access(ws.pk, ws.organization_id, grant.connected_by_id, "manage_social_accounts")
        if not can_post(ws):
            raise PermissionDenied
    if not item:
        item = Article(id=nonce, account=account, workspace=ws, organization_id=ws.organization_id, actor=request.user)
    else:
        item.revision += 1
    item.title = data.get("title", "").strip()
    item.excerpt = data.get("excerpt", "").strip()
    item.body = data.get("body", "").replace("\r\n", "\n")
    if (
        not item.title
        or len(item.title) > 240
        or len(item.excerpt) > 1000
        or len(item.body) > 50000
        or "\x00" in item.title + item.excerpt + item.body
        or (action != "save" and not item.body.strip())
    ):
        raise ValueError
    for key in ("cover", "inline"):
        remove = data.get("remove_" + key)
        if remove or key in request.FILES:
            access(ws.pk, ws.organization_id, request.user.pk, "upload_media")
            if remove and (remove != "yes" or key in request.FILES):
                raise ValueError
            setattr(item, key, b"" if remove else image(request.FILES[key]))
            item.media.pop(key, None)
    size = len(item.inline) + len(item.cover)
    if size and action != "save":
        access(ws.pk, ws.organization_id, request.user.pk, "upload_media")
    if size > item.size:
        enforce_storage_quota(ws.organization, size - item.size)
    item.size = size
    item.generation = grant.generation
    item.error = ""
    item.intent = action
    item.due = None if action == "save" else timezone.now() if action == "sync" else schedule(data, ws)
    item.status = "local" if action == "save" else "scheduled"
    item.save()
    return item


@login_required
@require_permission("create_posts")
@require_http_methods(["GET", "POST"])
@ratelimit(key="user", rate="30/m", method="POST", block=True)
def editor(request, workspace_id, account_id, article_id=None):
    zh = is_chinese(request)
    error = ""
    code = 200
    if request.method == "POST":
        try:
            article = submit(request, account_id, article_id)
            return page(redirect("social_accounts:wp_article", workspace_id, account_id, article.pk))
        except RevisionError:
            return page(
                HttpResponse(
                    "该版本已处理或已变更，请刷新后核对。"
                    if zh
                    else "Already processed or changed. Reload and check the article.",
                    status=409,
                )
            )
        except StorageQuotaExceededError:
            error = "存储空间不足。" if zh else "Not enough storage."
            code = 413
        except (
            ValueError,
            ValidationError,
            OSError,
            Image.DecompressionBombError,
            ZoneInfoNotFoundError,
            OverflowError,
        ):
            error = (
                "未提交。检查标题、正文、图片、确认项与未来时间。避开夏令时跳过或重复的时段，重新选图。"
                if zh
                else "Not submitted. Check title, body, images, confirmation and future time. Avoid missing or repeated daylight-saving times. Reselect images."
            )
            code = 400
    with transaction.atomic():
        ws, account, grant, item, scope = state(request, account_id, article_id)
    perms = request.workspace_membership.effective_permissions
    history = Paginator(
        tasks(ws, account, request.user)
        .only("id", "title", "status", "error", "due", "remote_id", "remote_status")
        .order_by("-changed", "-pk"),
        15,
    ).get_page(request.GET.get("page"))
    for row in [*list(history), item]:
        if row:
            row.label = LABELS[row.status][0 if zh else 1]
            row.reason = REASONS.get(row.error, REASONS["site"])[0 if zh else 1] if row.status == "failed" else ""
    return page(
        render(
            request,
            "social_accounts/wordpress.html",
            dict(
                workspace_id=ws.pk,
                account=account,
                zone=ws.effective_timezone,
                site=grant.site,
                author=grant.author_id,
                history=history,
                article=item,
                values=request.POST if code != 200 else item,
                cover=preview(item.cover) if item else "",
                inline=preview(item.inline) if item else "",
                # An error may race a different tab. Never pair rejected input with a newer revision.
                ticket=request.POST.get("ticket", "")
                if code != 200
                else signing.dumps([str(uuid.uuid4()), scope], salt=SALT),
                editable=connected(account, grant) and (not item or item.status in WRITABLE),
                publish=can_post(ws) and perms.get("publish_directly"),
                upload=perms.get("upload_media"),
                error=error,
            ),
            status=code,
        )
    )


def claim(pk, revision):
    with transaction.atomic(durable=True):
        return (
            Article.objects.filter(pk=pk, revision=revision, status="scheduled", due__lte=timezone.now()).update(
                status="sending", changed=timezone.now()
            )
            == 1
        )


def validate(job):
    required = ["create_posts", "publish_directly"] + (["upload_media"] if job.size else [])
    ws = access(job.workspace_id, job.organization_id, job.actor_id, *required)
    account, grant = lookup(ws, job.account_id)
    access(ws.pk, ws.organization_id, grant.connected_by_id, "manage_social_accounts")
    if not available() or not can_post(ws) or grant.generation != job.generation or not connected(account, grant):
        raise PermissionDenied
    return grant


def text(value):
    # Plain text only. Do not execute WordPress shortcodes or auto-embeds.
    return html.escape(value, quote=False).replace("[", "&#91;").replace("]", "&#93;").replace(":", "&#58;")


def article_data(job, status):
    markup = "".join("<p>" + text(line) + "</p>" for line in job.body.split("\n"))
    if job.inline:
        src = job.media["inline"]["source"]
        markup += '<figure><img src="' + html.escape(src) + '" alt=""></figure>'
    return dict(
        title=text(job.title),
        excerpt=text(job.excerpt),
        content=markup,
        status=status,
        featured_media=job.media.get("cover", {}).get("id", 0),
    )


def receipt_text_matches(item, submitted, result):
    for key in ("title", "excerpt", "content"):
        raw = result[key]["raw"]
        if not isinstance(raw, str):
            return False
        if raw == submitted[key]:
            continue
        if key != "content" or not item.inline:
            return False
        # WordPress may put alt before src. Only allow that exact change to our generated image.
        src = html.escape(item.media["inline"]["source"])
        original = f'<figure><img src="{src}" alt=""></figure>'
        reordered = f'<figure><img alt="" src="{src}"></figure>'
        if not submitted[key].endswith(original) or raw != submitted[key].removesuffix(original) + reordered:
            return False
    return True


def fingerprint(value):
    return digest(
        json.dumps(
            [value[k] for k in ("id", "author", "status", "modified_gmt", "featured_media", "type")]
            + [value[k]["raw"] for k in ("title", "content", "excerpt")],
            sort_keys=True,
        )
    )


def matches(data, author, expected, status):
    return (
        api.identifier(data.get("id")) == expected
        and api.identifier(data.get("author")) == author
        and data.get("type") == "post"
        and data.get("status") == status
    )


@transaction.atomic(durable=True)
@sensitive_variables()
def step(job):
    # Each remote write has a separate commit. After interruption an orphaned
    # claim is quarantined, never converted back into a runnable article.
    grant = validate(job)
    item = Article.objects.select_for_update().get(pk=job.pk)
    if item.status != "sending" or item.revision != job.revision or item.generation != job.generation:
        raise PermissionDenied
    site, auth = grant.site, grant.authorization
    # Each call performs at most one write. Check the draft before every upload and article write.
    if item.remote_id:
        path = "posts/" + str(item.remote_id)
        original = api.call(site, path + api.CHECK, auth)
        if (
            not matches(original, grant.author_id, item.remote_id, "draft")
            or fingerprint(original) != item.remote_fingerprint
        ):
            raise api.WordPressError("conflict")
    else:
        path = "posts"
    for key in ("cover", "inline"):
        blob = getattr(item, key)
        if blob and key not in item.media:
            result = api.call(site, "media", auth, image=(bytes(blob), mime(blob)))
            if result.get("media_type") != "image" or api.identifier(result.get("author")) != grant.author_id:
                raise api.WordPressError("unknown")
            item.media[key] = dict(id=api.identifier(result["id"]), source=api.media_url(site, result["source_url"]))
            item.save(update_fields=["media", "changed"])
            return False
    status = "draft" if item.intent == "sync" or not item.remote_id else "publish"
    submitted = article_data(item, status)
    result = api.call(site, path, auth, post=submitted)
    remote = api.identifier(result["id"])
    if not matches(result, grant.author_id, item.remote_id or remote, status):
        raise api.WordPressError("unknown")
    item.remote_id = remote
    item.remote_status = status
    # Keep a validated remote identifier even if the rest of the receipt is incomplete.
    try:
        # A later GET can repeat the same wrong draft. Check the actual write first.
        complete = (
            type(result["featured_media"]) is int
            and result["featured_media"] == submitted["featured_media"]
            and isinstance(result["modified_gmt"], str)
            and bool(result["modified_gmt"])
            and receipt_text_matches(item, submitted, result)
        )
        if complete:
            item.remote_fingerprint = fingerprint(result)
    except (KeyError, TypeError, ValueError):
        complete = False
    if not complete:
        item.status = "unknown"
        item.save(update_fields=["remote_id", "remote_status", "status", "changed"])
        return True
    done = status == "publish" or item.intent == "sync"
    if done:
        item.status = "published" if status == "publish" else "synced"
    item.save(update_fields=["remote_id", "remote_status", "remote_fingerprint", "status", "changed"])
    return done


@transaction.atomic(durable=True)
def fail(job, reason):
    if reason == "auth":
        account = (
            SocialAccount.objects.select_for_update()
            .filter(pk=job.account_id, workspace_id=job.workspace_id, platform="wordpress")
            .first()
        )
        if account and account.wordpressgrant.generation == job.generation:
            SocialAccount.objects.filter(pk=account.pk).update(connection_status="error", last_error=RECONNECT_MESSAGE)
            cancel_pending(account)
    Article.objects.filter(pk=job.pk, status="sending", revision=job.revision).update(
        status="unknown" if reason in ("unknown", "invalid") else "failed", error=reason, changed=timezone.now()
    )


@sensitive_variables()
def run_due():
    if not enabled():
        return
    now = timezone.now()
    Article.objects.filter(status="sending", changed__lt=now - timedelta(minutes=10)).update(
        status="unknown", changed=now
    )
    job = Article.objects.filter(status="scheduled", due__lte=now).order_by("due", "pk").first()
    if not job or not claim(job.pk, job.revision):
        return
    try:
        with transaction.atomic():
            grant = validate(job)
        author, credential = api.identify(grant.site, grant.authorization)
        if author != grant.author_id or credential != str(grant.credential_id):
            raise PermissionDenied
        for _ in range(4):
            if step(job):
                return
        raise api.WordPressError("unknown")
    except (PermissionDenied, Http404):
        fail(job, "permission")
    except api.WordPressError as exc:
        fail(job, exc.code)
    except Exception:
        fail(job, "unknown")
