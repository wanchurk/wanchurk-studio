"""Enforce choices before the first network call, including background jobs."""

from unittest.mock import patch

import pytest

from providers.exceptions import PublishError
from providers.types import PostType, PublishContent
from providers.youtube import YouTubeProvider


class WireBoundaryError(Exception):
    pass


def capture(
    *, title="Exact title", description="copy", visibility="private", audience=False, short=False, confirmed=True
):
    extra = {"privacy_status": visibility, "self_declared_made_for_kids": audience}
    if confirmed:
        extra["youtube_notice_acknowledged"] = True
    if visibility is None:
        del extra["privacy_status"]
    if audience is None:
        del extra["self_declared_made_for_kids"]
    provider = YouTubeProvider({})
    content = PublishContent(
        post_type=PostType.SHORT if short else PostType.VIDEO,
        title=title,
        description=description,
        text="Unrelated caption",
        extra=extra,
        media_files=["local.mp4"],
    )
    with patch.object(provider, "_request", side_effect=WireBoundaryError) as send:
        try:
            provider.publish_post("unused", content)
        except PublishError as exc:
            assert not exc.retryable
            send.assert_not_called()
            return None
        except WireBoundaryError:
            return send.call_args.kwargs["json"]
    raise AssertionError("Expected upload metadata or non-retryable rejection")


@pytest.mark.parametrize(
    "options",
    [
        {"visibility": None},
        {"visibility": "friends"},
        {"visibility": ""},
        {"audience": None},
        {"audience": "false"},
        {"audience": 0},
        {"title": ""},
        {"title": "   "},
        {"title": "t" * 101},
        {"title": "a<b"},
        {"description": "字" * 1667},
        {"description": "abc>def"},
        {"confirmed": False},
    ],
)
def test_unsafe_upload_does_not_start(options):
    assert capture(**options) is None


@pytest.mark.parametrize("visibility", ["public", "private", "unlisted"])
@pytest.mark.parametrize("audience", [False, True])
def test_explicit_short_fields_are_unchanged(visibility, audience):
    metadata = capture(short=True, title="Keep it short", description="", visibility=visibility, audience=audience)
    assert metadata["snippet"]["title"] == "Keep it short"
    assert metadata["snippet"]["description"] == ""
    assert metadata["status"] == {"privacyStatus": visibility, "selfDeclaredMadeForKids": audience}


def test_exact_boundaries_pass():
    meta = capture(title="t" * 100, description="字" * 1666 + "ok")
    assert meta["snippet"]["title"] == "t" * 100 and meta["snippet"]["description"] == "字" * 1666 + "ok"


def test_upload_missing_video_receipt_is_not_automatically_retried(tmp_path):
    from unittest.mock import Mock

    asset = tmp_path / "sample.mp4"
    asset.write_bytes(b"test-only")
    provider = YouTubeProvider({})
    content = PublishContent(
        post_type=PostType.VIDEO,
        title="Title",
        description="Body",
        text="Body",
        media_files=[str(asset)],
        extra={"privacy_status": "private", "self_declared_made_for_kids": False, "youtube_notice_acknowledged": True},
    )
    init = Mock(headers={"Location": "https://example.invalid/resume"})
    response = Mock()
    response.json.return_value = {}
    with patch.object(provider, "_request", side_effect=[init, response]) as wire, pytest.raises(PublishError) as exc:
        provider.publish_post("unused", content)
    assert not exc.value.retryable and wire.call_count == 2


def test_first_comment_missing_receipt_is_not_confirmed():
    provider = YouTubeProvider({})
    with patch.object(provider, "_request") as send, pytest.raises(PublishError) as exc:
        send.return_value.json.return_value = {}
        provider.publish_comment("unused", "sample", "offline")
    assert not exc.value.retryable and send.call_count == 1


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"not-json",
        b"null",
        b"[]",
        b"{}",
        b'{"id":" "}',
        b'{"id":{ "unsafe":true }}',
        b'{"id":"ok","status":{"uploadStatus":"rejected"}}',
    ],
)
def test_ambiguous_response_is_not_retryable_or_bulk_publishable(payload, tmp_path):
    from types import SimpleNamespace

    import httpx

    from apps.calendar.delivery_history import failure_reason
    from apps.social_accounts.error_messages import friendly_publish_error

    asset = tmp_path / "clip.mp4"
    asset.write_bytes(b"fixture")
    content = PublishContent(
        post_type=PostType.VIDEO,
        title="Title",
        description="Caption",
        text="Caption",
        media_files=[str(asset)],
        extra={"privacy_status": "private", "self_declared_made_for_kids": False, "youtube_notice_acknowledged": True},
    )
    provider = YouTubeProvider({})
    init = httpx.Response(200, headers={"Location": "https://example.invalid/resume"})
    with (
        patch.object(provider, "_request", side_effect=[init, httpx.Response(200, content=payload)]) as send,
        pytest.raises(PublishError) as err,
    ):
        provider.publish_post("unused", content)
    assert send.call_count == 2 and not err.value.retryable
    log = SimpleNamespace(error_message=str(err.value), status_code=None, response_body="")
    assert failure_reason(log, friendly_publish_error(err.value)) == "uncertain"


@pytest.mark.parametrize("failure", ["timeout", "server"])
def test_uncertain_put_is_not_replayed(failure, tmp_path):
    import httpx

    from apps.calendar.delivery_history import failure_reason
    from apps.social_accounts.error_messages import friendly_publish_error
    from providers.exceptions import APIError

    asset = tmp_path / "clip.mp4"
    asset.write_bytes(b"fixture")
    content = PublishContent(
        post_type=PostType.VIDEO,
        title="Title",
        description="",
        text="",
        media_files=[str(asset)],
        extra={"privacy_status": "private", "self_declared_made_for_kids": False, "youtube_notice_acknowledged": True},
    )
    provider = YouTubeProvider({})
    init = httpx.Response(200, headers={"Location": "https://example.invalid/resume"})
    cause = (
        httpx.ReadTimeout("timeout")
        if failure == "timeout"
        else APIError("server", platform="youtube", status_code=503)
    )
    with patch.object(provider, "_request", side_effect=[init, cause]) as send, pytest.raises(PublishError) as err:
        provider.publish_post("unused", content)
    assert send.call_count == 2 and not err.value.retryable
    assert failure_reason(None, friendly_publish_error(err.value)) == "uncertain"
