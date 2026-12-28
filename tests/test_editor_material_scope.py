"""Ordinary and channel editors must agree on the approved files and visible rows."""

from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.urls import reverse

from apps.calendar.test_bulk_media_revision import png
from apps.composer.models import PlatformPost, Post
from apps.media_library.models import MediaAsset
from apps.social_accounts.models import SocialAccount
from tests import test_draft_review_surfaces as fixtures
from tests.test_telegram_editor import photo, sheet

pytestmark = pytest.mark.django_db
ws = fixtures.ws
page = fixtures.page
local_media = fixtures.local_media


def ordinary_pair(page, user, status="draft", other="draft"):
    post = Post.objects.create(workspace=page.workspace, author=user, caption="Shared parent")
    first = PlatformPost.objects.create(post=post, social_account=page, status=status)
    sibling = SocialAccount.objects.create(
        workspace=page.workspace, platform="instagram", account_name="Secondary", account_platform_id="secondary"
    )
    second = PlatformPost.objects.create(post=post, social_account=sibling, status=other)
    return post, first, second


def test_old_picker_unselect_keeps_existing_library_original(client, page, user):
    image = photo(page, "owned")
    image.uploaded_by = user
    image.save(update_fields=["uploaded_by"])
    file = image.file.name
    args = [page.workspace_id]
    assert (
        client.post(reverse("composer:attach_pending_media", args=args), {"media_asset_id": str(image.pk)}).status_code
        == 200
    )
    result = client.post(
        reverse("composer:remove_pending_media", args=[*args, image.pk]),
        {},
        HTTP_HX_REQUEST="true",
        HTTP_HX_TARGET="media-list",
    )
    assert result.status_code == 200 and result["HX-Retarget"] == "closest .media-thumb"
    assert MediaAsset.objects.filter(pk=image.pk, file=file).exists() and image.file.storage.exists(file)
    assert str(image.pk) not in client.session.get(f"pending_media_{page.workspace_id}", [])


def test_unsigned_picker_repeated_choice_does_not_block_save(client, page):
    image = photo(page, "repeat")
    args = [page.workspace_id]
    for _ in range(2):
        response = client.post(
            reverse("composer:attach_pending_media", args=args),
            {"media_asset_id": str(image.pk)},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code in {200, 204}
    chosen = [str(image.pk)] * 2
    result = client.post(
        reverse("composer:autosave", args=args), {"caption": "Legacy page", "pending_media_ids": chosen}
    )
    assert result.status_code == 200
    post = Post.objects.get(workspace=page.workspace, caption="Legacy page")
    assert list(post.media_attachments.values_list("media_asset_id", flat=True)) == [image.pk]


@pytest.mark.django_db(transaction=True)
def test_real_autocommit_upload_to_saved_draft(client, user, page):
    post, _, _ = ordinary_pair(page, user)
    signed = sheet(client, page, post)
    assert connection.get_autocommit()
    with patch("apps.media_library.tasks.process_media_asset"):
        response = client.post(
            reverse("composer:upload_media_post", args=[page.workspace_id, post.pk]),
            {"file": SimpleUploadedFile("new.png", png(), "image/png")},
            HTTP_X_COMPOSER_SHEET=signed,
        )
    assert response.status_code == 200
    assert post.media_attachments.get().media_asset.filename == "new.png"


def test_one_account_editor_must_review_the_visible_bundle(client, user, page):
    post, first, second = ordinary_pair(page, user, "pending_review", "pending_review")
    url = reverse("composer:compose_edit", args=[page.workspace_id, post.pk])
    doc = client.get(url, {"account": str(page.pk)})
    assert doc.status_code == 200
    html = doc.content.decode()
    approve = reverse("approvals:approve", args=[page.workspace_id, post.pk])
    assert f'hx-post="{approve}"' not in html
    assert "tab=approvals" in html, (
        doc.context["can_approve"],
        doc.context["channel_review_required"],
        doc.context["post"].status,
        page.workspace.approval_workflow_mode,
    )
    assert (
        list(post.platform_posts.filter(pk__in=[first.pk, second.pk]).values_list("status", flat=True))
        == ["pending_review"] * 2
    )


def test_legacy_unsigned_decision_does_not_expand_to_unseen_post(client, user, page):
    post, first, second = ordinary_pair(page, user, "pending_review", "pending_review")
    before = list(post.platform_posts.order_by("pk").values())
    response = client.post(reverse("approvals:approve", args=[page.workspace_id, post.pk]), {}, HTTP_HX_REQUEST="true")
    assert response.status_code == 409
    assert list(post.platform_posts.order_by("pk").values()) == before


@pytest.mark.parametrize("action", ["attach", "upload", "remove"])
@pytest.mark.parametrize("scoped", [True, False])
def test_full_editor_can_intentionally_change_shared_files_and_re_review(client, user, page, action, scoped):
    from apps.composer.models import PostMedia

    post, one, two = ordinary_pair(page, user, "approved", "draft")
    args = [page.workspace_id, post.pk]
    pm = PostMedia.objects.create(post=post, media_asset=photo(page), position=1)
    doc = client.get(
        reverse("composer:compose_edit", args=args), {"account": str(two.social_account_id)} if scoped else {}
    )
    assert doc.status_code == 200
    before = list(post.platform_posts.order_by("pk").values())
    if action == "attach":
        url = reverse("composer:attach_media", args=args)
        data = {"media_asset_id": str(photo(page, "another").pk)}
    elif action == "upload":
        url = reverse("composer:upload_media_post", args=args)
        data = {"file": SimpleUploadedFile("new.png", png(), "image/png")}
    else:
        url = reverse("composer:remove_media", args=[*args, pm.pk])
        data = {}
    ids = ",".join(str(x) for x in doc.context["selected_account_ids"])
    with patch("apps.media_library.tasks.process_media_asset"):
        response = client.post(
            url,
            data,
            HTTP_X_COMPOSER_SHEET=doc.context["composer_sheet"],
            HTTP_X_COMPOSER_TARGETS=ids,
            HTTP_HX_REQUEST="true",
        )
    if scoped:
        assert response.status_code in {400, 403, 409}
        assert post.media_attachments.get().pk == pm.pk and list(post.platform_posts.order_by("pk").values()) == before
        assert response.get("HX-Trigger") and "showToast" in response["HX-Trigger"]
    else:
        assert response.status_code == 200
        one.refresh_from_db()
        two.refresh_from_db()
        assert one.status == "pending_review" and two.status == "draft"
        assert post.media_attachments.count() == (0 if action == "remove" else 2)


@pytest.mark.parametrize("text", ["Private caption", ""])
def test_ordinary_override_reopen_preview_and_save(page, client, user, text):
    post, one, two = ordinary_pair(page, user, "approved", "draft")
    one.platform_specific_caption = text
    one.save(update_fields=["platform_specific_caption"])
    args = [page.workspace_id, post.pk]
    key = str(page.pk)
    form = client.get(reverse("composer:compose_edit", args=args), {"account": key})
    assert form.context["channel_captions"] == {key: text}
    fields = {
        "caption": post.caption,
        "account_scope": key,
        "selected_accounts": key,
        "action": "save_draft",
        "composer_sheet": form.context["composer_sheet"],
        f"caption_mode_{key}": "custom",
        f"override_caption_{key}": text,
    }
    response = client.post(reverse("composer:save_post_edit", args=args), fields, HTTP_HX_REQUEST="true")
    assert response.status_code in (200, 204)
    one.refresh_from_db()
    assert one.platform_specific_caption == text and one.status == "approved"
    preview = client.post(reverse("composer:preview", args=[page.workspace_id]), fields)
    assert preview.status_code == 200 and preview.context["previews"][0]["caption"] == text


@pytest.mark.parametrize("mode,text,expected", [("custom", "New", "New"), ("custom", "", ""), ("inherit", "Old", None)])
def test_effective_ordinary_change_returns_just_this_post_to_review(client, user, page, mode, text, expected):
    post, one, two = ordinary_pair(page, user, "approved", "approved")
    one.platform_specific_caption = "Old"
    one.save(update_fields=["platform_specific_caption"])
    args = [page.workspace_id, post.pk]
    key = str(page.pk)
    doc = client.get(reverse("composer:compose_edit", args=args), {"account": key})
    before = PlatformPost.objects.filter(pk=two.pk).values().get()
    response = client.post(
        reverse("composer:save_post_edit", args=args),
        {
            "action": "save_draft",
            "account_scope": key,
            "selected_accounts": key,
            "caption": post.caption,
            "composer_sheet": doc.context["composer_sheet"],
            f"caption_mode_{key}": mode,
            f"override_caption_{key}": text,
        },
        HTTP_HX_REQUEST="true",
    )
    one.refresh_from_db()
    assert (
        response.status_code in (200, 204)
        and one.platform_specific_caption == expected
        and one.status == "pending_review"
    )
    assert PlatformPost.objects.filter(pk=two.pk).values().get() == before


def test_idle_media_baseline_does_not_change_legacy_video_eligibility(client, user, page):
    from apps.composer.models import PostMedia
    from apps.composer.services import media_intent_error

    page.platform = "youtube"
    page.save(update_fields=["platform"])
    post, one, clip, pm = fixtures.existing(user, page, "scheduled")
    clip.media_type = "video"
    clip.processing_status = "completed"
    clip.save(update_fields=["media_type", "processing_status"])
    unused = MediaAsset.objects.create(workspace=page.workspace, media_type="image", filename="unused.jpg")
    link = PostMedia.objects.create(post=post, media_asset=unused, position=2)
    key = sheet(client, page, post)
    args = [post.workspace_id, post.pk]
    assert media_intent_error(post) == ""
    response = client.post(
        reverse("composer:autosave_edit", args=args),
        {"caption": post.caption, "composer_sheet": key, "attached_media_ids": [str(clip.pk), str(unused.pk)]},
    )
    assert response.status_code == 200
    post.refresh_from_db()
    assert media_intent_error(post) == ""
    assert sorted(post.editor_state["media"]) == sorted([str(clip.pk), str(unused.pk)])
    link.delete()
    assert media_intent_error(post)


@pytest.mark.parametrize(
    "stage", ["pending_review", "pending_client", "approved", "scheduled", "publishing", "on_hold", "failed"]
)
@pytest.mark.parametrize("operation", ["restore", "delete"])
def test_standalone_cover_not_replaceable_behind_a_delivery(page, user, stage, operation):
    from apps.media_library.models import MediaAssetVersion
    from apps.media_library.services import ProtectedAssetError, delete_asset, restore_version

    page.platform = "youtube"
    page.save(update_fields=["platform"])
    cover = photo(page, "cover")
    version = MediaAssetVersion.objects.create(
        media_asset=cover,
        version_number=1,
        file=SimpleUploadedFile("replaced.png", png(), "image/png"),
        width=2,
        height=2,
        created_by=user,
    )
    post = Post.objects.create(workspace=page.workspace, author=user, caption="Reviewed clip")
    pp = PlatformPost.objects.create(
        post=post, social_account=page, status=stage, platform_extra={"thumbnail_asset_id": str(cover.pk)}
    )
    name = cover.file.name
    with pytest.raises(ProtectedAssetError):
        if operation == "restore":
            restore_version(cover, version, user)
        else:
            delete_asset(cover)
    assert MediaAsset.objects.filter(
        pk=cover.pk, file=name, current_version=None
    ).exists() and cover.file.storage.exists(name)
    assert PlatformPost.objects.get(pk=pp.pk).status == stage


@pytest.mark.parametrize("portal", [True, False])
def test_separate_cover_visible_and_bound_to_its_actual_file(user, page, portal):
    from django.template.loader import render_to_string

    from apps.approvals.review import _version

    page.platform = "youtube"
    page.save(update_fields=["platform"])
    cover = photo(page, "visible-cover")
    post, pp, asset, _ = fixtures.existing(user, page, "pending_client" if portal else "pending_review")
    pp.platform_extra = {"thumbnail_asset_id": str(cover.pk)}
    pp.save(update_fields=["platform_extra"])
    post.client_pending = portal
    post.is_actionable = True
    proof = _version(post, [pp], user.pk)
    tpl = "client_portal/_client_card.html" if portal else "approvals/partials/_approval_row.html"
    html = render_to_string(tpl, dict(post=post, workspace=page.workspace, can_approve=True, display_timezone="UTC"))
    assert cover.file.url in html and asset.file.url in html
    cover.file = "synthetic/new-cover.jpg"
    cover.save(update_fields=["file"])
    assert _version(post, [pp], user.pk) != proof


@pytest.mark.parametrize("portal", [True, False])
def test_review_renders_actual_image_even_when_legacy_thumbnail_disagrees(user, page, portal):
    from django.template.loader import render_to_string

    post, pp, asset, _ = fixtures.existing(user, page, "pending_client" if portal else "pending_review")
    asset.thumbnail = SimpleUploadedFile("other.png", png(), "image/png")
    asset.save(update_fields=["thumbnail"])
    post.client_pending = portal
    post.is_actionable = True
    tpl = "client_portal/_client_card.html" if portal else "approvals/partials/_approval_row.html"
    html = render_to_string(tpl, dict(post=post, workspace=page.workspace, can_approve=True, display_timezone="UTC"))
    assert asset.file.url in html and asset.thumbnail.url not in html


def test_processing_an_image_revision_does_not_relabel_the_original(page, user):
    from apps.media_library.models import MediaAssetVersion
    from apps.media_library.tasks import process_image_edit

    image = MediaAsset.objects.create(
        workspace=page.workspace,
        uploaded_by=user,
        filename="original.png",
        media_type="image",
        file=SimpleUploadedFile("original.png", png(), "image/png"),
        thumbnail=SimpleUploadedFile("original-preview.png", png(), "image/png"),
        width=16,
        height=16,
    )
    variant = MediaAssetVersion.objects.create(media_asset=image, version_number=1, file=image.file, created_by=user)
    before = (image.file.name, image.thumbnail.name, image.width, image.height, image.current_version_id)
    process_image_edit.now(str(variant.pk), {"rotate": 90})
    image.refresh_from_db()
    variant.refresh_from_db()
    assert variant.file and variant.thumbnail and variant.file.name != image.file.name
    assert (image.file.name, image.thumbnail.name, image.width, image.height, image.current_version_id) == before


def test_unprotected_version_restore_updates_file_and_metadata_together(page, user):
    from apps.media_library.models import MediaAssetVersion
    from apps.media_library.services import restore_version

    image = photo(page, "original")
    variant = MediaAssetVersion.objects.create(
        media_asset=image,
        version_number=1,
        file=SimpleUploadedFile("edited.png", png(), "image/png"),
        thumbnail=SimpleUploadedFile("thumb.png", png(), "image/png"),
        width=32,
        height=48,
        created_by=user,
    )
    restored = restore_version(image, variant, user)
    image.refresh_from_db()
    restored.refresh_from_db()
    assert image.current_version_id == restored.pk
    assert (image.file.name, image.thumbnail.name, image.width, image.height) == (
        variant.file.name,
        variant.thumbnail.name,
        32,
        48,
    )
    assert (restored.file.name, restored.thumbnail.name, restored.width, restored.height) == (
        variant.file.name,
        variant.thumbnail.name,
        32,
        48,
    )


@pytest.mark.parametrize(
    "platform,field,formfield",
    [
        ("youtube", "thumbnail_asset_id", "yt_thumbnail_asset_id"),
        ("pinterest", "cover_image_asset_id", "pin_cover_image_asset_id"),
    ],
)
@pytest.mark.parametrize("state", ["approved", "scheduled", "pending_review"])
def test_changing_a_cover_requires_its_own_review(client, user, page, platform, field, formfield, state):
    page.platform = platform
    page.save(update_fields=["platform"])
    post, pp, video, _ = fixtures.existing(user, page, state)
    video.media_type = "video"
    video.save(update_fields=["media_type"])
    current, replacement = photo(page, "cover1"), photo(page, "cover2")
    pp.platform_extra = {field: str(current.pk), "board_id": "desk"}
    pp.save(update_fields=["platform_extra"])
    key = str(page.pk)
    data = {
        "selected_accounts": key,
        "caption": post.caption,
        "action": "save_draft",
        f"{formfield}_{key}": str(replacement.pk),
        f"pin_board_id_{key}": "desk",
        "composer_sheet": sheet(client, page, post),
        "attached_media_ids": str(video.pk),
    }
    result = client.post(
        reverse("composer:save_post_edit", args=[page.workspace_id, post.pk]), data, HTTP_HX_REQUEST="true"
    )
    pp.refresh_from_db()
    if state == "approved":
        assert (
            result.status_code in {200, 204}
            and pp.status == "pending_review"
            and pp.platform_extra[field] == str(replacement.pk)
        )
    else:
        assert result.status_code in {400, 409} and pp.status == state and pp.platform_extra[field] == str(current.pk)


def test_requested_image_revision_is_not_main_until_restored(client, page, user):
    from apps.media_library.services import create_version

    asset = MediaAsset.objects.create(
        workspace=page.workspace,
        organization=page.workspace.organization,
        uploaded_by=user,
        filename="original.png",
        media_type="image",
        file=SimpleUploadedFile("original.png", png(), "image/png"),
        width=2,
        height=2,
    )
    prior = create_version(asset, asset.file, "Current version", user)
    url = reverse("media_library:asset_edit", args=[page.workspace_id, asset.pk])
    with patch("apps.media_library.views.process_image_edit") as schedule_edit:
        result = client.post(url, {"rotate": "90"})
    assert result.status_code in {200, 302} and schedule_edit.call_count == 1
    asset.refresh_from_db()
    assert asset.current_version_id == prior.pk and asset.versions.count() == 2


@pytest.mark.parametrize("measured", [5.9, None])
def test_trim_uses_observed_duration_and_keeps_main_file_and_poster(page, user, measured):
    from pathlib import Path

    from django.core.files.base import ContentFile

    from apps.media_library.models import MediaAssetVersion
    from apps.media_library.tasks import process_video_trim

    clip = MediaAsset.objects.create(
        workspace=page.workspace,
        uploaded_by=user,
        filename="main.mp4",
        media_type="video",
        file=ContentFile(b"input", name="main.mp4"),
        thumbnail=ContentFile(png(), name="first.png"),
        duration=25,
    )
    revision = MediaAssetVersion.objects.create(media_asset=clip, file=clip.file, version_number=1, created_by=user)
    original = (clip.file.name, clip.thumbnail.name, clip.duration)
    with (
        patch(
            "apps.media_library.tasks.trim_video",
            side_effect=lambda _, target, *args: Path(target).write_bytes(b"local output"),
        ),
        patch("apps.media_library.tasks.generate_video_thumbnail", return_value=ContentFile(png(), name="second.png")),
        patch(
            "apps.media_library.tasks.extract_video_metadata",
            return_value={"duration_seconds": measured} if measured else {},
        ),
    ):
        process_video_trim.now(str(revision.pk), 2, 9)
    revision.refresh_from_db()
    clip.refresh_from_db()
    assert revision.file.name != clip.file.name and revision.thumbnail
    assert revision.duration == measured
    assert (clip.file.name, clip.thumbnail.name, clip.duration) == original


def test_cover_on_a_draft_is_not_a_disposable_temporary_upload(page, user):
    from apps.composer.views import _asset_in_use

    cover = photo(page, "selected")
    post, pp, _, _ = fixtures.existing(user, page, "draft")
    pp.platform_extra = {"thumbnail_asset_id": str(cover.pk)}
    pp.save(update_fields=["platform_extra"])
    assert _asset_in_use(cover)


@pytest.mark.parametrize("platform,field", [("youtube", "thumbnail_asset_id"), ("pinterest", "cover_image_asset_id")])
def test_missing_separate_image_stops_approval_and_scheduling(user, page, platform, field):
    from uuid import uuid4

    from apps.approvals.review import prepare_review_control
    from apps.composer.services import require_publishable

    page.platform = platform
    page.save(update_fields=["platform"])
    post, pp, video, _ = fixtures.existing(user, page, "pending_review")
    video.media_type = "video"
    video.file = SimpleUploadedFile("clip.mp4", b"movie", "video/mp4")
    video.save(update_fields=["media_type", "file"])
    pp.platform_extra = {field: str(uuid4()), "board_id": "desk"}
    pp.save(update_fields=["platform_extra"])
    pp.in_approval_scope = True
    post._prefetched_objects_cache = {"platform_posts": [pp]}
    prepare_review_control(post, user.pk)
    assert not post.is_actionable
    with pytest.raises(ValueError, match="cover"):
        require_publishable(pp, media_types={"video"})


def test_edit_result_uses_version_input_not_a_later_main_file(page, user):
    from apps.media_library.models import MediaAssetVersion
    from apps.media_library.services import apply_image_edits
    from apps.media_library.tasks import process_image_edit

    source = SimpleUploadedFile("prior.png", png(), "image/png")
    asset = photo(page, "separate")
    queued = MediaAssetVersion.objects.create(media_asset=asset, version_number=1, file=source, created_by=user)
    before = queued.file.name
    sources = []

    def record(f, ops):
        sources.append(f.name)
        return apply_image_edits(f, ops)

    with patch("apps.media_library.tasks.apply_image_edits", side_effect=record):
        process_image_edit.now(str(queued.pk), {"rotate": 90})
        assert sources == [before]


@pytest.mark.parametrize("order", ["remove-first", "attach-first"])
def test_ordinary_whole_post_can_finish_replacing_after_first_edit_returns_for_review(client, user, page, order):
    from apps.composer.models import PostMedia

    post, first, other = ordinary_pair(page, user, "approved", "draft")
    old = PostMedia.objects.create(post=post, position=1, media_asset=photo(page, "old"))
    replacement = photo(page, "replacement")
    args = [page.workspace_id, post.pk]
    doc = client.get(reverse("composer:compose_edit", args=args))
    headers = dict(
        HTTP_X_COMPOSER_SHEET=doc.context["composer_sheet"],
        HTTP_X_COMPOSER_TARGETS=",".join(map(str, doc.context["selected_account_ids"])),
        HTTP_HX_REQUEST="true",
    )
    stages = [
        (reverse("composer:remove_media", args=[*args, old.pk]), {}),
        (reverse("composer:attach_media", args=args), {"media_asset_id": str(replacement.pk)}),
    ]
    for uri, data in stages if order == "remove-first" else reversed(stages):
        response = client.post(uri, data, **headers)
        assert response.status_code in {200, 204}
        first.refresh_from_db()
        other.refresh_from_db()
        assert first.status == "pending_review" and other.status == "draft"
    assert post.media_attachments.get().media_asset_id == replacement.pk


def test_upgrade_old_picker_only_coalesces_a_duplicate_in_its_own_document(client, user, page):
    item = photo(page, "repeat-legacy")
    url = reverse("composer:attach_pending_media", args=[page.workspace_id])
    for _ in range(2):
        response = client.post(url, {"media_asset_id": str(item.pk)}, HTTP_HX_REQUEST="true")
        assert response.status_code == 200
    assert b'hx-swap-oob="delete:#media-list .media-thumb:has(' in response.content
    assert response.content.count(b'name="pending_media_ids"') == 1
    assert str(item.pk) in client.session[f"pending_media_{page.workspace_id}"]


def test_distinct_ordinary_original_exact_editor_text(client, user, page):
    source = "  Author spacing.  "
    post, one, other = ordinary_pair(page, user, "approved", "draft")
    one.platform_specific_caption = source
    one.save(update_fields=["platform_specific_caption"])
    key = str(page.pk)
    args = [page.workspace_id, post.pk]
    doc = client.get(reverse("composer:compose_edit", args=args), {"account": key})
    r = client.post(
        reverse("composer:save_post_edit", args=args),
        {
            "selected_accounts": key,
            "account_scope": key,
            "composer_sheet": doc.context["composer_sheet"],
            "action": "save_draft",
            "caption": post.caption,
            f"caption_mode_{key}": "custom",
            f"override_caption_{key}": source,
        },
        HTTP_HX_REQUEST="true",
    )
    one.refresh_from_db()
    assert r.status_code == 204 and one.status == "approved" and one.platform_specific_caption == source
