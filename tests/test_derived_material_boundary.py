"""Edits are not restorable before their final file and metadata are committed."""

import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image

from apps.media_library import services, tasks
from apps.media_library.models import MediaAsset
from tests import test_editor_material_scope as qa
from tests.test_pinterest_media_preflight import sample_mp4

pytestmark = pytest.mark.django_db
ws = qa.ws
page = qa.page
local_media = qa.local_media


def original(page, user, kind="image", mode="RGB"):
    data = io.BytesIO()
    Image.new(mode, (12, 7), "blue").save(data, "PNG")
    filename, content, mime = (
        ("frame.png", data.getvalue(), "image/png") if kind == "image" else ("base.mp4", sample_mp4(), "video/mp4")
    )
    return MediaAsset.objects.create(
        workspace=page.workspace,
        uploaded_by=user,
        filename=filename,
        media_type=kind,
        mime_type=mime,
        file=SimpleUploadedFile(filename, content, mime),
        width=12,
        height=7,
        duration=34 if kind == "video" else 0,
        processing_status="completed",
    )


@pytest.mark.parametrize("kind", ["image", "video"])
@pytest.mark.parametrize("check", ["response", "listing"])
def test_only_processed_variant_is_restorable(client, page, user, kind, check):
    asset = original(page, user, kind)
    url = reverse("media_library:asset_edit", args=[page.workspace_id, asset.pk])
    args = [page.workspace_id, asset.pk]
    submit = {"rotate": "90"} if kind == "image" else {"trim_start": "3", "trim_end": "12"}
    with patch(
        "apps.media_library.views.process_image_edit"
        if kind == "image"
        else "apps.media_library.views.process_video_trim"
    ) as queued:
        assert client.post(url, submit).status_code == 302
        assert queued.call_count == 1
    variant = asset.versions.get()
    before = MediaAsset.objects.filter(pk=asset.pk).values().get()
    target = reverse("media_library:version_restore", args=[*args, variant.pk])
    if check == "listing":
        response = client.get(reverse("media_library:version_list", args=args))
        assert response.status_code == 200 and target not in response.content.decode()
    else:
        response = client.post(target, HTTP_HX_REQUEST="true")
        assert response.status_code == 409 and response.json()["error"]
    assert asset.versions.count() == 1 and MediaAsset.objects.filter(pk=asset.pk).values().get() == before


@pytest.mark.parametrize("mode,expected,extension", [("RGB", "image/jpeg", "jpg"), ("RGBA", "image/png", "png")])
def test_restored_image_matches_bytes_and_thumbnail_type(page, user, mode, expected, extension):
    asset = original(page, user, mode=mode)
    variant = services.create_version(asset, asset.file, "Rotate", user, activate=False)
    tasks.process_image_edit.now(str(variant.pk), {"rotate": 90})
    variant.refresh_from_db()
    asset.refresh_from_db()
    assert variant.file.name != asset.file.name and asset.filename == "frame.png"
    restored = services.restore_version(asset, variant, user)
    asset.refresh_from_db()
    with asset.file.open("rb") as f, Image.open(f) as img:
        assert Image.MIME[img.format] == expected and img.size == (7, 12)
    assert (asset.mime_type, asset.filename, asset.file_extension) == (expected, "frame." + extension, extension)
    assert variant.file.name.endswith("." + extension) and restored.file.name == asset.file.name


@pytest.mark.parametrize("duration", [6.25, None])
def test_trim_consumes_extractor_result_not_request_length(page, user, duration):
    import json

    asset = original(page, user, "video")
    variant = services.create_version(asset, asset.file, "Trim", user, activate=False)
    details = {
        "streams": [{"codec_type": "video", "width": 60, "height": 40}],
        "format": {} if duration is None else {"duration": str(duration)},
    }
    with (
        patch(
            "apps.media_library.tasks.trim_video",
            side_effect=lambda _, target, *args: Path(target).write_bytes(b"trim output"),
        ),
        patch("apps.media_library.tasks.generate_video_thumbnail", return_value=None),
        patch(
            "apps.media_library.services.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(details)),
        ) as probe,
    ):
        tasks.process_video_trim.now(str(variant.pk), 3, 12)
        assert probe.call_count == 1 and probe.call_args.args[0][0] == "ffprobe"
    variant.refresh_from_db()
    assert (variant.duration, variant.width, variant.height) == (duration, 60, 40)
    asset.refresh_from_db()
    assert asset.duration_seconds == 34
    restored = services.restore_version(asset, variant, user)
    asset.refresh_from_db()
    assert restored.duration == duration and asset.duration_seconds == duration


@pytest.mark.parametrize("kind", ["image", "video"])
def test_poster_generation_never_exposes_a_half_committed_file(page, user, kind):
    asset = original(page, user, kind)
    v = services.create_version(asset, asset.file, "Prepare", user, activate=False)
    readback = []

    def inspect_poster(*_):
        persisted = asset.versions.get(pk=v.pk)
        readback.append(persisted.file.name == asset.file.name)
        return None

    if kind == "image":
        with patch("apps.media_library.tasks.generate_image_thumbnail", side_effect=inspect_poster):
            tasks.process_image_edit.now(str(v.pk), {"rotate": 90})
    else:
        with (
            patch(
                "apps.media_library.tasks.trim_video",
                side_effect=lambda _, target, *args: Path(target).write_bytes(b"output"),
            ),
            patch(
                "apps.media_library.tasks.extract_video_metadata",
                return_value={"duration_seconds": 3.4, "width": 12, "height": 7},
            ),
            patch("apps.media_library.tasks.generate_video_thumbnail", side_effect=inspect_poster),
        ):
            tasks.process_video_trim.now(str(v.pk), 4, 8)
    assert readback == [True]
    v.refresh_from_db()
    assert v.file.name != asset.file.name


def test_materialized_legacy_cover_type_follows_bytes_not_a_stale_suffix(page, user):
    asset = original(page, user)
    current = asset.versions.create(
        version_number=1, file=SimpleUploadedFile("legacy.jpg", qa.png(), "image/jpeg"), width=2, height=2
    )
    asset.filename = "before.jpg"
    asset.mime_type = "image/jpeg"
    asset.save()
    services.restore_version(asset, current, user)
    asset.refresh_from_db()
    assert asset.filename == "before.png" and asset.mime_type == "image/png"


class OutboundRecordedError(Exception):
    """A synthetic recording boundary; no client or network exists."""


def capture_material(row):
    from functools import partial

    from apps.publisher.engine import PublishEngine
    from providers.pinterest import PinterestProvider
    from providers.types import PostType
    from providers.youtube import YouTubeProvider

    platform = row.social_account.platform
    seen = {"paths": [], "requests": []}

    def request(verb, endpoint, **opts):
        seen["requests"].append(verb)
        if endpoint.endswith("/media"):
            return SimpleNamespace(json=lambda: {"media_id": "718", "upload_url": "offline://clip"})
        if endpoint.endswith("/videos"):
            return SimpleNamespace(headers={"Location": "offline://clip"})
        if verb == "PUT" and endpoint == "offline://clip":
            seen["video"] = opts["data"].read()
            return SimpleNamespace(json=lambda: {"id": "local-video"})
        if endpoint.endswith("/pins"):
            seen["pin"] = opts["json"]
            raise OutboundRecordedError
        if endpoint.endswith("/thumbnails/set"):
            seen["declared"] = opts["headers"]["Content-Type"]
            seen["youtube"] = opts["data"]
            return None
        raise AssertionError("unexpected transport")

    sink = SimpleNamespace(
        platform_name=platform,
        needs_local_media=True,
        publish_is_async=False,
        _request=request,
        max_caption_length=500,
        supported_post_types=[PostType.PIN if platform == "pinterest" else PostType.VIDEO],
    )
    if platform == "pinterest":
        sink._publish_video_pin = partial(PinterestProvider._publish_video_pin, sink)

    def capture(_, content):
        for key in ("cover_image_file", "thumbnail_file"):
            if key in content.extra:
                path = Path(content.extra[key])
                seen["paths"].append(path)
                seen["suffix"] = path.suffix
        fn = PinterestProvider.publish_post if platform == "pinterest" else YouTubeProvider.publish_post
        fn(sink, "", content)
        raise OutboundRecordedError

    sink.publish_post = capture
    with (
        patch("apps.publisher.engine._provider_and_access_token", return_value=(sink, "")),
        pytest.raises(OutboundRecordedError),
    ):
        PublishEngine()._dispatch_to_provider(row)
    assert all(not p.exists() for p in seen["paths"])
    return seen


@pytest.mark.parametrize("platform", ["youtube", "pinterest"])
@pytest.mark.parametrize("mode,mime,suffix", [("RGB", "image/jpeg", ".jpg"), ("RGBA", "image/png", ".png")])
def test_card_and_final_material_use_exact_restored_cover(page, user, platform, mode, mime, suffix):
    import base64

    from apps.approvals.review import _version
    from apps.approvals.templatetags.approval_extras import channel_review
    from apps.composer.models import PostMedia

    page.platform = platform
    page.save(update_fields=["platform"])
    cover = original(page, user, mode=mode)
    variant = services.create_version(cover, cover.file, "Rotate", user, activate=False)
    tasks.process_image_edit.now(str(variant.pk), {"rotate": 90})
    clip = original(page, user, "video")
    post = qa.Post.objects.create(workspace=page.workspace, author=user, title="Demo", caption="Demo")
    PostMedia.objects.create(post=post, media_asset=clip, position=0)
    field = "thumbnail_asset_id" if platform == "youtube" else "cover_image_asset_id"
    from apps.composer.services import youtube_settings_digest

    extra = {field: str(cover.pk), "board_id": "2"}
    if platform == "youtube":
        extra.update(
            privacy_status="private",
            self_declared_made_for_kids=False,
            youtube_notice_acknowledged=True,
        )
    row = qa.PlatformPost.objects.create(post=post, social_account=page, status="draft", platform_extra=extra)
    prior = _version(post, [row], user.pk)
    restored = services.restore_version(cover, variant, user)
    cover.refresh_from_db()
    assert _version(post, [row], user.pk) != prior
    row.status = "pending_review"
    row.save(update_fields=["status"])
    (card,) = channel_review(post)
    (shown,) = card["covers"]
    assert shown.pk == cover.pk and shown.current_version_id == restored.pk and shown.mime_type == mime
    with shown.file.open("rb") as image:
        expected = image.read()
    if platform == "youtube":
        row.platform_extra = {**row.platform_extra, "youtube_reviewed_material": youtube_settings_digest(row)}
        row.status = "publishing"
        row.save(update_fields=["platform_extra", "status"])
    captured = capture_material(row)
    assert captured["suffix"] == suffix and captured["video"] == sample_mp4()
    if platform == "youtube":
        assert captured["declared"] == mime and captured["youtube"] == expected
    else:
        media = captured["pin"]["media_source"]
        assert set(media) == {"source_type", "media_id", "cover_image_content_type", "cover_image_data"}
        assert media["source_type"] == "video_id" and media["media_id"] == "718"
        assert (
            media["cover_image_content_type"] == mime
            and base64.b64decode(media["cover_image_data"], validate=True) == expected
        )


def test_untrusted_metadata_cannot_supply_a_local_cover_path(page, user):
    from apps.composer.models import PostMedia

    page.platform = "pinterest"
    page.save(update_fields=["platform"])
    post = qa.Post.objects.create(workspace=page.workspace, author=user, caption="Image only")
    photo = original(page, user)
    PostMedia.objects.create(post=post, media_asset=photo, position=0)
    extras = {"cover_image_file": "not-a-local-file", "thumbnail_file": "not-a-thumb", "board_id": "2"}
    row = qa.PlatformPost.objects.create(post=post, social_account=page, status="draft", platform_extra=extras)
    captured = capture_material(row)
    assert not captured["paths"] and captured["requests"] == ["POST"]
    assert captured["pin"]["media_source"]["source_type"] == "image_url"


@pytest.mark.parametrize("kind", ["empty", "gif", "damaged", "no-video"])
def test_invalid_pin_cover_never_begins_upload(tmp_path, kind):
    from functools import partial
    from unittest.mock import Mock

    from providers.exceptions import PublishError
    from providers.pinterest import PinterestProvider
    from providers.types import PublishContent

    file = tmp_path / "local.jpg"
    file.write_bytes({"empty": b"", "gif": b"GIF89a", "damaged": b"\xff\xd8\xffoops", "no-video": qa.png()}[kind])
    req = Mock(side_effect=AssertionError("transport must not start"))
    stub = SimpleNamespace(platform_name="pinterest", max_caption_length=500, _request=req)
    stub._publish_video_pin = partial(PinterestProvider._publish_video_pin, stub)
    source = PublishContent(
        extra={"board_id": "2", "cover_image_file": str(file)},
        media_types=["image" if kind == "no-video" else "video"],
        media_urls=["offline://asset"],
        media_files=["offline.mp4"],
    )
    with pytest.raises(PublishError) as failure:
        PinterestProvider.publish_post(stub, "", source)
    assert not failure.value.retryable and str(file) not in str(failure.value)
    req.assert_not_called()
