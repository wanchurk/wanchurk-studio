"""Only staged, readable primary video and bounded covers may reach transport."""

import base64
import functools
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PIL import Image, ImageFile

from providers.exceptions import PublishError
from providers.pinterest import PinterestProvider
from providers.types import PublishContent


@functools.cache
def sample_mp4() -> bytes:
    """Generate a minimal single-frame MP4 accepted by the real ffmpeg video check."""
    with tempfile.NamedTemporaryFile(suffix=".mp4") as out:
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=16x16:d=0.04",
                "-frames:v",
                "1",
                "-c:v",
                "mpeg4",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                out.name,
            ],
            check=True,
        )
        return Path(out.name).read_bytes()


def assert_refused(content, tmp_path):
    provider = PinterestProvider()
    with (
        patch.object(provider, "_request", side_effect=AssertionError("media transport started")) as request,
        pytest.raises(PublishError) as exc,
    ):
        provider.publish_post("", content)
    request.assert_not_called()
    assert exc.value.retryable is False
    assert str(tmp_path) not in str(exc.value)


@pytest.mark.parametrize(
    "case",
    ["absent", "missing", "blank", "directory", "empty", "unreadable", "wrong-first", "image", "url-only"],
)
def test_primary_video_required_before_registration(tmp_path, case):
    main = tmp_path / "primary.mp4"
    content = PublishContent(extra={"board_id": "2"}, media_types=["video"], media_files=[str(main)])
    if case == "absent":
        content.media_files = []
    elif case == "blank":
        content.media_files = [""]
    elif case == "directory":
        main.mkdir()
    elif case == "empty":
        main.touch()
    elif case == "unreadable":
        main.write_bytes(sample_mp4())
        with patch("builtins.open", side_effect=PermissionError(str(main))):
            assert_refused(content, tmp_path)
        return
    elif case == "wrong-first":
        later = tmp_path / "later.mp4"
        later.write_bytes(sample_mp4())
        content.media_files.append(str(later))
        content.media_types.append("video")
    elif case == "image":
        Image.new("RGB", (3, 2)).save(main, "PNG")
    elif case == "url-only":
        content.media_types = []
        content.media_urls = ["offline://asset/clip.mp4"]
        content.media_files = []
    assert_refused(content, tmp_path)


@pytest.mark.parametrize("case", ["no-media", "image-url", "local-image", "unknown-file"])
def test_legacy_video_flag_is_not_a_primary_video(tmp_path, case):
    cover = tmp_path / "cover.png"
    Image.new("RGB", (3, 2)).save(cover)
    content = PublishContent(extra={"board_id": "2", "is_video": True, "cover_image_file": str(cover)})
    if case != "no-media":
        content.media_urls = ["offline://asset/photo.jpg"]
    if case == "local-image":
        content.media_files = [str(cover)]
    if case == "unknown-file":
        path = tmp_path / "not-video.mp4"
        path.write_bytes(b"not a video")
        content.media_files = [str(path)]
    assert_refused(content, tmp_path)


@pytest.mark.parametrize("fmt", ["JPEG", "PNG"])
def test_over_budget_cover_rejected_before_pixel_decode(tmp_path, settings, fmt):
    video = tmp_path / "main.mp4"
    video.write_bytes(sample_mp4())
    cover = tmp_path / "cover"
    Image.new("RGB", (8, 6)).save(cover, fmt)
    settings.MEDIA_LIBRARY_MAX_IMAGE_PIXELS = 47
    content = PublishContent(
        media_types=["video"], media_files=[str(video)], extra={"board_id": "2", "cover_image_file": str(cover)}
    )
    with patch.object(ImageFile.ImageFile, "load", side_effect=AssertionError("over-budget decode")) as decode:
        assert_refused(content, tmp_path)
    decode.assert_not_called()


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", None])
def test_streams_checked_video_and_exact_cover_at_limit(tmp_path, settings, fmt):
    clip = sample_mp4()
    path = tmp_path / "primary.bin"
    path.write_bytes(clip)
    content = PublishContent(media_types=["video"], media_files=[str(path)], extra={"board_id": "2", "is_video": False})
    expected = {"source_type": "video_id", "media_id": "7"}
    if fmt:
        settings.MEDIA_LIBRARY_MAX_IMAGE_PIXELS = 48
        cover = tmp_path / "cover"
        Image.new("RGB", (8, 6), "navy").save(cover, fmt)
        content.extra["cover_image_file"] = str(cover)
        expected.update(
            cover_image_content_type="image/" + fmt.lower(),
            cover_image_data=base64.b64encode(cover.read_bytes()).decode(),
        )
    else:
        content.media_types = []
        content.extra["is_video"] = True
    calls = []

    def record(method, endpoint, **kwargs):
        calls.append(method)
        if endpoint.endswith("/media"):
            # A later re-open or getsize(path) would now use a different file.
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"different")
            replacement.replace(path)
            return SimpleNamespace(json=lambda: {"media_id": "7", "upload_url": "offline://put"})
        if endpoint == "offline://put":
            assert kwargs["data"].read() == clip
            assert kwargs["headers"]["Content-Length"] == str(len(clip))
            return None
        assert endpoint.endswith("/pins") and kwargs["json"]["media_source"] == expected
        return SimpleNamespace(json=lambda: {"id": "8"})

    provider = PinterestProvider()
    with patch.object(provider, "_request", side_effect=record):
        assert provider.publish_post("", content).platform_post_id == "8"
    assert calls == ["POST", "PUT", "POST"]


def test_measured_image_stays_an_image_despite_stale_hint():
    url = "offline://asset/photo.mp4"
    provider = PinterestProvider()
    content = PublishContent(media_urls=[url], media_types=["image"], extra={"board_id": "2", "is_video": True})
    request = Mock(return_value=SimpleNamespace(json=lambda: {"id": "9"}))
    with patch.object(provider, "_request", request):
        provider.publish_post("", content)
    request.assert_called_once()
    assert request.call_args.args[1].endswith("/pins")
    assert request.call_args.kwargs["json"]["media_source"] == {"source_type": "image_url", "url": url}
