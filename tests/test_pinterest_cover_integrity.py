"""An interrupted cover must fail before the first upload request."""

import base64
import io
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from providers.exceptions import PublishError
from providers.pinterest import PinterestProvider, _video_cover
from providers.types import PublishContent


def cover_bytes(fmt):
    data = io.BytesIO()
    Image.new("RGB", (280, 180), "coral").save(data, fmt)
    return data.getvalue()


@pytest.mark.parametrize("fmt", ["JPEG", "PNG"])
def test_complete_cover_preserves_the_original_bytes(tmp_path, fmt):
    raw = cover_bytes(fmt)
    file = tmp_path / "chosen.image"
    file.write_bytes(raw)
    prepared = _video_cover(file)
    assert prepared["cover_image_content_type"] == "image/" + fmt.lower()
    assert base64.b64decode(prepared["cover_image_data"], validate=True) == raw


@pytest.mark.parametrize("fmt", ["JPEG", "PNG"])
def test_interrupted_cover_rejected_before_first_request(tmp_path, fmt):
    raw = cover_bytes(fmt)[:-30]
    # This is an interrupted image with a readable header, not a junk file.
    with Image.open(io.BytesIO(raw)) as picture:
        assert picture.format == fmt and picture.size == (280, 180)
        with pytest.raises(OSError):
            picture.load()
    file = tmp_path / "local-cover.image"
    file.write_bytes(raw)
    request = Mock(side_effect=AssertionError("transport attempted for an incomplete image"))
    sink = SimpleNamespace(platform_name="pinterest", max_caption_length=500, _request=request)
    sink._publish_video_pin = partial(PinterestProvider._publish_video_pin, sink)
    content = PublishContent(
        extra={"board_id": "2", "cover_image_file": str(file)},
        media_types=["video"],
        media_files=["offline.mp4"],
        media_urls=["offline://media"],
    )
    with pytest.raises(PublishError) as failure:
        PinterestProvider.publish_post(sink, "", content)
    assert not failure.value.retryable and str(file) not in str(failure.value)
    request.assert_not_called()
