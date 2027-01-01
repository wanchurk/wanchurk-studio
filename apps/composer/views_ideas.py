"""Create landing page and Ideas Kanban board endpoints."""

import contextlib
import json
import uuid

from django.contrib.auth.decorators import login_required
from django.db import models, transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.common.validators import parse_and_truncate_tag_string
from apps.media_library.models import MediaAsset
from apps.media_library.validators import get_accepted_file_types
from apps.members.decorators import require_permission
from apps.social_accounts.models import SocialAccount

from .builtin_templates import CATEGORIES, get_all_templates, get_featured_templates
from .idea_groups import ensure_idea_groups
from .models import Feed, Idea, IdeaGroup, IdeaMedia, PlatformPost, Post, PostMedia, Tag
from .views_catalog_csv import _sync_tags_to_model
from .views_helpers import _get_workspace
from .views_media_attach import _store_composer_upload, _UploadRejectedError


def _wants_json_response(request):
    return "application/json" in request.headers.get("Accept", "").lower()


def _idea_error(request, message, status=400):
    if _wants_json_response(request):
        return JsonResponse({"error": message}, status=status)
    return HttpResponse(message, status=status)


def _idea_mutation_response(request, payload):
    if _wants_json_response(request):
        return JsonResponse(payload)
    return HttpResponse(status=204, headers={"HX-Trigger": "ideaChanged"})


def _load_idea_with_media(workspace, idea_id):
    return get_object_or_404(
        Idea.objects.for_workspace(workspace.id)
        .select_related("media_asset")
        .prefetch_related("media_attachments__media_asset"),
        id=idea_id,
    )


def _idea_columns(workspace, tag=None):
    """Build Kanban columns from IdeaGroup for a workspace, optionally filtered by tag."""
    groups = ensure_idea_groups(workspace.id)
    ideas_qs = (
        Idea.objects.for_workspace(workspace.id)
        .select_related("author", "media_asset")
        .prefetch_related("media_attachments__media_asset")
        .order_by("position", "-created_at")
    )
    if tag:
        ideas_qs = ideas_qs.filter(tags__contains=[tag])

    grouped_ideas = {str(grp.id): [] for grp in groups}
    for idea in ideas_qs:
        _prepare_idea_for_kanban(idea)
        group_key = str(idea.group_id) if idea.group_id else ""
        if group_key in grouped_ideas:
            grouped_ideas[group_key].append(idea)

    columns = [
        {"id": str(grp.id), "key": str(grp.id), "label": grp.name, "ideas": grouped_ideas.get(str(grp.id), [])}
        for grp in groups
    ]
    all_tags = list(Tag.objects.for_workspace(workspace.id).values_list("name", flat=True))
    return columns, all_tags


def _parse_media_asset_ids(raw_ids):
    """Parse ordered media ids from CSV, preserving order and removing duplicates."""
    ordered = []
    seen = set()
    for token in (raw_ids or "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            normalized = str(uuid.UUID(token))
        except (ValueError, TypeError, AttributeError):
            continue
        if normalized not in seen:
            seen.add(normalized)
            ordered.append(normalized)
    return ordered


def _build_idea_media_payload(idea):
    """Build ordered media payload and attachment list for Kanban rendering."""
    attachments = [att for att in idea.media_attachments.all() if att.media_asset_id and att.media_asset]
    media_payload = [
        {
            "asset_id": str(att.media_asset.id),
            "url": att.media_asset.file.url if att.media_asset.file else "",
            "filename": att.media_asset.filename,
            "media_type": att.media_asset.media_type,
            "position": att.position,
        }
        for att in attachments
    ]
    # Legacy fallback for ideas that only have the old single media pointer.
    if not media_payload and idea.media_asset_id and idea.media_asset:
        media_payload.append(
            {
                "asset_id": str(idea.media_asset_id),
                "url": idea.media_asset.file.url if idea.media_asset.file else "",
                "filename": idea.media_asset.filename,
                "media_type": idea.media_asset.media_type,
                "position": 0,
            }
        )
    return media_payload, attachments


def _prepare_idea_for_kanban(idea):
    media_payload, attachments = _build_idea_media_payload(idea)
    idea.media_payload_json = json.dumps(media_payload)
    idea.tags_payload_json = json.dumps(idea.tags or [])
    idea.media_count = len(media_payload)
    idea.cover_media = attachments[0].media_asset if attachments else idea.media_asset
    return idea


def _render_idea_card_fragment(request, idea):
    _prepare_idea_for_kanban(idea)
    return render_to_string(
        "composer/partials/idea_card.html",
        {"idea": idea, "group_id": str(idea.group_id) if idea.group_id else ""},
        request=request,
    )


def _render_kanban_column_fragment(request, group):
    return render_to_string(
        "composer/partials/kanban_column.html",
        {"col": {"id": str(group.id), "key": str(group.id), "label": group.name, "ideas": []}},
        request=request,
    )


def _normalize_media_asset_ids(raw_ids="", extra_ids=None):
    chunks = []
    if isinstance(raw_ids, str):
        chunks.append(raw_ids)
    elif raw_ids:
        chunks.extend(str(item) for item in raw_ids)
    if extra_ids:
        chunks.extend(str(item) for item in extra_ids)
    return _parse_media_asset_ids(",".join(chunks))


def _extract_idea_media_upload(request, workspace):
    """Parse ordered media_asset_ids plus an optional multipart upload."""
    has_multi = "media_asset_ids" in request.POST
    ids = _normalize_media_asset_ids(request.POST.get("media_asset_ids", ""))
    uploaded_file = request.FILES.get("media") or request.FILES.get("file")
    uploaded_asset = None
    if uploaded_file:
        uploaded_asset = _store_composer_upload(request, workspace, uploaded_file)
        ids.append(str(uploaded_asset.id))
    return has_multi, _normalize_media_asset_ids(ids), uploaded_asset


def _sync_idea_media_attachments(idea, workspace, ordered_asset_ids):
    """Synchronize IdeaMedia rows to match ordered ids and keep cover pointer aligned."""
    normalized_ids = _normalize_media_asset_ids(ordered_asset_ids)
    if normalized_ids:
        valid_assets = {
            str(aid)
            for aid in MediaAsset.objects.filter(workspace=workspace, id__in=normalized_ids).values_list(
                "id", flat=True
            )
        }
        ordered_ids = [aid for aid in normalized_ids if aid in valid_assets]
    else:
        ordered_ids = []

    existing_attachments = list(idea.media_attachments.all())
    existing = {str(att.media_asset_id): att for att in existing_attachments}
    ids_to_keep = set(ordered_ids)
    ids_to_delete = [att.id for att in existing_attachments if str(att.media_asset_id) not in ids_to_keep]
    if ids_to_delete:
        IdeaMedia.objects.filter(id__in=ids_to_delete).delete()

    to_create = []
    to_update = []
    now = timezone.now()
    for position, asset_id in enumerate(ordered_ids):
        attachment = existing.get(asset_id)
        if attachment:
            if attachment.position != position:
                attachment.position = position
                attachment.updated_at = now
                to_update.append(attachment)
            continue
        to_create.append(IdeaMedia(idea=idea, media_asset_id=asset_id, position=position))

    if to_create:
        IdeaMedia.objects.bulk_create(to_create)
    if to_update:
        IdeaMedia.objects.bulk_update(to_update, ["position", "updated_at"])

    cover_id = ordered_ids[0] if ordered_ids else None
    current_cover_id = str(idea.media_asset_id) if idea.media_asset_id else None
    if current_cover_id != cover_id:
        idea.media_asset_id = cover_id
        idea.save(update_fields=["media_asset", "updated_at"])


@login_required
@require_permission("create_posts")
def create_landing(request, workspace_id):
    """Render the Create landing page with Ideas Kanban board."""
    workspace = _get_workspace(request, workspace_id)
    tag = request.GET.get("tag")
    columns, all_tags = _idea_columns(workspace, tag)
    context = {
        "workspace": workspace,
        "tab": request.GET.get("tab", "ideas"),
        "columns": columns,
        "all_tags": all_tags,
        "active_tag": tag,
        "featured_templates": get_featured_templates(),
        "builtin_templates": get_all_templates(),
        "template_categories": CATEGORIES,
        "feeds": Feed.objects.for_workspace(workspace.id),
        "media_input_accept": get_accepted_file_types("image", "video"),
    }
    return render(request, "composer/create_landing.html", context)


@login_required
@require_permission("create_posts")
@require_POST
def idea_upload_media(request, workspace_id):
    """Upload media for Idea modals and return an asset id for reliable save binding."""
    workspace = _get_workspace(request, workspace_id)
    uploaded_file = request.FILES.get("file") or request.FILES.get("media")
    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)

    try:
        asset = _store_composer_upload(request, workspace, uploaded_file)
    except _UploadRejectedError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    return JsonResponse(
        {
            "asset_id": str(asset.id),
            "filename": asset.filename,
            "url": asset.file.url if asset.file else "",
            "size": asset.file_size,
            "media_type": asset.media_type,
        }
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_create(request, workspace_id):
    """Create a new idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    title = request.POST.get("title", "").strip()
    description = request.POST.get("description", "").strip()
    tags = parse_and_truncate_tag_string(request.POST.get("tags", ""))
    if not title:
        return HttpResponse("Title is required.", status=400)

    group_id = request.POST.get("group")
    if group_id:
        group = IdeaGroup.objects.filter(id=group_id, workspace=workspace).first()
    else:
        group = IdeaGroup.objects.for_workspace(workspace.id).order_by("position").first()

    try:
        has_multi_media_payload, media_asset_ids, uploaded_asset = _extract_idea_media_upload(request, workspace)
    except _UploadRejectedError as exc:
        return HttpResponse(str(exc), status=exc.status)

    media_asset_id = request.POST.get("media_asset_id", "").strip()
    if not uploaded_asset and not media_asset_ids and media_asset_id:
        legacy_asset = MediaAsset.objects.filter(id=media_asset_id, workspace=workspace).first()
        if legacy_asset:
            media_asset_ids = [str(legacy_asset.id)]

    with transaction.atomic():
        idea = Idea.objects.create(
            workspace=workspace,
            author=request.user,
            title=title,
            description=description,
            tags=tags,
            group=group,
            status=Idea.Status.UNASSIGNED,
            media_asset_id=media_asset_ids[0] if media_asset_ids else None,
        )
        if has_multi_media_payload or media_asset_ids:
            _sync_idea_media_attachments(idea, workspace, media_asset_ids)

    _sync_tags_to_model(workspace, tags)
    return _idea_card_response(request, workspace, idea.id)


def _idea_card_response(request, workspace, idea_id, *, previous_group_id=None):
    if not _wants_json_response(request):
        return HttpResponse(status=204, headers={"HX-Trigger": "ideaChanged"})
    idea = _load_idea_with_media(workspace, idea_id)
    payload = {
        "ok": True,
        "idea_id": str(idea.id),
        "group_id": str(idea.group_id) if idea.group_id else "",
        "tags": idea.tags or [],
        "card_html": _render_idea_card_fragment(request, idea),
    }
    if previous_group_id is not None:
        payload["previous_group_id"] = previous_group_id
    return JsonResponse(payload)


@login_required
@require_permission("create_posts")
@require_POST
def idea_edit(request, workspace_id, idea_id):
    """Edit an existing idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    previous_group_id = str(idea.group_id) if idea.group_id else ""

    idea.title = request.POST.get("title", idea.title).strip()
    idea.description = request.POST.get("description", idea.description).strip()
    idea.tags = parse_and_truncate_tag_string(request.POST.get("tags", ""))

    group_id = request.POST.get("group", "").strip()
    if group_id:
        group = IdeaGroup.objects.filter(id=group_id, workspace=workspace).first()
        if group:
            idea.group = group

    try:
        has_multi_media_payload, media_asset_ids, uploaded_asset = _extract_idea_media_upload(request, workspace)
    except _UploadRejectedError as exc:
        return HttpResponse(str(exc), status=exc.status)

    with transaction.atomic():
        idea.save(update_fields=["title", "description", "tags", "group", "updated_at"])
        if has_multi_media_payload:
            _sync_idea_media_attachments(idea, workspace, media_asset_ids)
        else:
            media_asset_id = request.POST.get("media_asset_id", "").strip()
            remove_media = request.POST.get("remove_media") == "true"
            if uploaded_asset:
                _sync_idea_media_attachments(idea, workspace, [str(uploaded_asset.id)])
            elif media_asset_id:
                asset = MediaAsset.objects.filter(id=media_asset_id, workspace=workspace).first()
                if asset:
                    _sync_idea_media_attachments(idea, workspace, [str(asset.id)])
            elif remove_media:
                _sync_idea_media_attachments(idea, workspace, [])

    _sync_tags_to_model(workspace, idea.tags)
    return _idea_card_response(request, workspace, idea.id, previous_group_id=previous_group_id)


@login_required
@require_permission("create_posts")
@require_POST
def idea_create_post(request, workspace_id, idea_id):
    """Create a new draft post from an idea and return composer redirect metadata."""
    workspace = _get_workspace(request, workspace_id)
    idea = _load_idea_with_media(workspace, idea_id)

    tags = [t.strip() for t in idea.tags if isinstance(t, str) and t.strip()] if isinstance(idea.tags, list) else []
    ordered_media_asset_ids = _normalize_media_asset_ids(
        [att.media_asset_id for att in idea.media_attachments.all() if att.media_asset_id]
    )
    if not ordered_media_asset_ids and idea.media_asset_id:
        ordered_media_asset_ids = [str(idea.media_asset_id)]

    connected_accounts = list(
        SocialAccount.objects.for_workspace(workspace.id)
        .exclude(platform__in=("discord", "x", "wordpress"))
        .filter(connection_status=SocialAccount.ConnectionStatus.CONNECTED)
        .order_by("platform", "account_name", "id")
    )

    with transaction.atomic():
        post = Post.objects.create(
            workspace=workspace,
            author=request.user,
            title=idea.title or "",
            caption=idea.description or "",
            tags=tags,
        )
        if ordered_media_asset_ids:
            PostMedia.objects.bulk_create(
                [
                    PostMedia(post=post, media_asset_id=aid, position=idx)
                    for idx, aid in enumerate(ordered_media_asset_ids)
                ]
            )
        if connected_accounts:
            PlatformPost.objects.bulk_create(
                [PlatformPost(post=post, social_account=account) for account in connected_accounts]
            )
        idea.post = post
        idea.save(update_fields=["post", "updated_at"])

    compose_url = reverse("composer:compose_edit", kwargs={"workspace_id": workspace.id, "post_id": post.id})
    return JsonResponse({"ok": True, "post_id": str(post.id), "compose_url": compose_url})


@login_required
@require_permission("create_posts")
@require_POST
def idea_delete(request, workspace_id, idea_id):
    """Delete an idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    group_id = str(idea.group_id) if idea.group_id else ""
    idea.delete()
    return _idea_mutation_response(request, {"ok": True, "idea_id": str(idea_id), "group_id": group_id})


@login_required
@require_permission("create_posts")
@require_POST
def idea_move(request, workspace_id, idea_id):
    """Move an idea to a new column/position via HTMX (drag-and-drop)."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    new_group_id = request.POST.get("group")
    new_position = request.POST.get("position")

    if new_group_id:
        group = IdeaGroup.objects.filter(id=new_group_id, workspace=workspace).first()
        if group:
            idea.group = group
    else:
        new_status = request.POST.get("status")
        if new_status and new_status in dict(Idea.Status.choices):
            idea.status = new_status
    if new_position is not None:
        with contextlib.suppress(ValueError, TypeError):
            idea.position = int(new_position)
    idea.save()
    return HttpResponse(status=204)


@login_required
@require_permission("create_posts")
@require_GET
def idea_board(request, workspace_id):
    """Return the Kanban board partial for HTMX refresh."""
    workspace = _get_workspace(request, workspace_id)
    tag = request.GET.get("tag")
    columns, all_tags = _idea_columns(workspace, tag)
    return render(
        request,
        "composer/partials/kanban_board.html",
        {"workspace": workspace, "columns": columns, "all_tags": all_tags, "active_tag": tag},
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_create(request, workspace_id):
    """Create a new Kanban column via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    name = request.POST.get("name", "").strip()
    if not name:
        return _idea_error(request, "Name is required.")

    max_pos = IdeaGroup.objects.for_workspace(workspace.id).aggregate(models.Max("position"))["position__max"] or 0
    group = IdeaGroup.objects.create(workspace=workspace, name=name, position=max_pos + 1)
    return _idea_mutation_response(
        request,
        {
            "ok": True,
            "group_id": str(group.id),
            "group_name": group.name,
            "column_html": _render_kanban_column_fragment(request, group),
        },
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_delete(request, workspace_id, group_id):
    """Delete an empty Kanban column via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    group = get_object_or_404(IdeaGroup, id=group_id, workspace=workspace)
    if group.ideas.exists():
        return _idea_error(request, "Column must be empty before deleting.")

    deleted_group_id = str(group.id)
    group.delete()
    return _idea_mutation_response(request, {"ok": True, "group_id": deleted_group_id})


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_reorder(request, workspace_id):
    """Reorder Kanban columns. Expects JSON body: {"order": ["uuid1", "uuid2", ...]}."""
    workspace = _get_workspace(request, workspace_id)
    try:
        data = json.loads(request.body)
        order = data.get("order", [])
    except (json.JSONDecodeError, AttributeError):
        return HttpResponse("Invalid JSON.", status=400)

    if not order:
        return HttpResponse(status=204)

    groups = {str(g.id): g for g in IdeaGroup.objects.for_workspace(workspace.id)}
    for position, group_id in enumerate(order):
        group = groups.get(group_id)
        if group and group.position != position:
            group.position = position
            group.save(update_fields=["position"])
    return HttpResponse(status=204)
