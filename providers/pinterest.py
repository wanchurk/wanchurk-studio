"""Pinterest API v5 provider."""

from __future__ import annotations

import base64
import io
import logging
import os
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from typing import BinaryIO
from urllib.parse import urlencode

from PIL import Image

from .base import SocialProvider
from .exceptions import OAuthError, PublishError
from .types import (
    AccountProfile,
    AuthType,
    MediaType,
    OAuthTokens,
    PostMetrics,
    PostType,
    PublishContent,
    PublishResult,
    RateLimitConfig,
)

logger = logging.getLogger(__name__)

AUTH_URL = "https://www.pinterest.com/oauth/"
API_BASE = os.environ.get("PINTEREST_API_BASE", "https://api.pinterest.com/v5")
TOKEN_URL = f"{API_BASE}/oauth/token"


_VIDEO_DIAGNOSTIC_LIMIT = 8192
_VIDEO_DEMUXERS = {
    "video/mp4": "mov",
    "video/quicktime": "mov",
    "video/webm": "matroska",
    "video/x-msvideo": "avi",
}


def _invalid_video(diagnostic: bytes) -> bool:
    """Only explicit input errors are permanent. Exit codes alone are ambiguous."""
    diagnostic = diagnostic.lower()
    if b"exceeds max_streams" in diagnostic or b"exceeds specified max pixel count" in diagnostic:
        return True  # FFmpeg can also report ENOMEM for a configured policy limit.
    # A full prefix can hide a trailing I/O or decoder failure. Without an
    # explicit policy violation, keep the rejection retryable in that case.
    if len(diagnostic) >= _VIDEO_DIAGNOSTIC_LIMIT:
        return False
    # Tool failures can be followed by generic invalid-input or empty-output
    # messages. Empty output on its own doesn't identify the cause either.
    if any(
        reason in diagnostic
        for reason in (
            b"cannot allocate memory",
            b"input/output error",
            b"resource temporarily unavailable",
            b"no space left on device",
            b"disk quota exceeded",
            b"file too large",
            b"permission denied",
            b"too many open files",
            b"error opening decoder",
            b"error opening encoder",
            b"decoder not found",
            b"encoder not found",
            b"unknown decoder",
            b"unknown encoder",
        )
    ):
        return False
    return any(
        reason in diagnostic
        for reason in (
            b"matches no streams",
            b"invalid data found when processing input",
            b"moov atom not found",
            b"no jpeg data found",
        )
    )


def _check_video_track(video: BinaryIO, demuxer: str) -> None:
    """Decode one non-attached frame; never upload the decoded representation."""
    # Seekable stdin supports a trailing moov. A single gray pixel gives a
    # measurable output even when the first frame is completely black.
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-abort_on", "empty_output"]
    command += ["-max_alloc", "67108864", "-threads", "1", "-protocol_whitelist", "file"]
    command += ["-probesize", "4194304", "-analyzeduration", "3000000", "-max_streams", "32"]
    command += ["-filter_threads", "1", "-max_pixels", "33554432", "-err_detect", "explode"]
    command += ["-f", demuxer, "-i", "/dev/fd/0", "-map", "0:V:0", "-frames:v", "1"]
    command += ["-vf", "scale=1:1:flags=neighbor,format=gray", "-c:v", "rawvideo"]
    command += ["-threads:v", "1", "-f", "rawvideo", "pipe:1"]
    video.seek(0)
    # Retain a bounded diagnostic prefix without blocking a noisy decoder or
    # exposing its output in exceptions. Unknown failures remain retryable.
    reader, writer = os.pipe()
    try:
        try:
            os.set_blocking(writer, False)
            result = subprocess.run(command, stdin=video, stdout=subprocess.PIPE, stderr=writer, timeout=8, check=False)
        finally:
            os.close(writer)
        if result.returncode > 0 and _invalid_video(os.read(reader, _VIDEO_DIAGNOSTIC_LIMIT)):
            raise ValueError
        if result.returncode or len(result.stdout) != 1:
            raise subprocess.SubprocessError
    finally:
        os.close(reader)
    video.seek(0)


def _snapshot_video(source: BinaryIO, video: BinaryIO) -> int:
    """Copy an exact, bounded stream before registration; never trust stale media_types."""
    from django.conf import settings

    from apps.media_library.validators import sniff_mime

    info = os.fstat(source.fileno())
    size = info.st_size
    if not stat.S_ISREG(info.st_mode) or not 0 < size <= settings.MEDIA_LIBRARY_MAX_VIDEO_SIZE:
        raise ValueError
    # Read directly: sniff_mime intentionally maps some I/O errors to unknown.
    source.seek(0)
    head = source.read(32)
    if len(head) != min(32, size):
        raise OSError
    demuxer = _VIDEO_DEMUXERS.get(sniff_mime(io.BytesIO(head)))
    if not demuxer:
        raise ValueError
    if video.write(head) != len(head):
        raise OSError
    remaining = size - len(head)
    while remaining:
        chunk = source.read(min(remaining, 1024 * 1024))
        if not chunk or video.write(chunk) != len(chunk):
            raise OSError
        remaining -= len(chunk)
    if source.read(1) != b"" or os.fstat(source.fileno()).st_mtime_ns != info.st_mtime_ns:
        raise OSError
    _check_video_track(video, demuxer)
    return size


@contextmanager
def _primary_video(content: PublishContent) -> Iterator[tuple[BinaryIO, int]]:
    """Keep the private file used for the track check through upload."""

    with ExitStack() as files:
        try:
            path = os.fspath(content.media_files[0])
            with ExitStack() as inputs:
                try:
                    source = inputs.enter_context(
                        open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK))
                    )
                except (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError):
                    # Only catch missing or inaccessible input here, not a missing decoder or scratch directory.
                    raise ValueError from None
                video = files.enter_context(tempfile.TemporaryFile(mode="w+b"))
                size = _snapshot_video(source, video)
        except (IndexError, TypeError, ValueError, OSError, subprocess.SubprocessError, MemoryError) as error:
            # A failed seek may leave buffered bytes. Close the snapshot now
            # so a second flush failure cannot replace the preflight verdict.
            with suppress(OSError, MemoryError):
                files.close()
            if isinstance(error, (IndexError, TypeError, ValueError)):
                raise PublishError("Choose a readable primary video.", platform="Pinterest", retryable=False) from None
            raise PublishError(
                "Video verification is temporarily unavailable.", platform="Pinterest", retryable=True
            ) from None
        yield video, size


def _video_cover(path: str) -> dict[str, str]:
    """Encode only the staged, reviewed file. Never send a path or a signed URL."""
    from apps.media_library.services import ImageTooLargeError, open_image

    limit = 20 * 1024 * 1024
    try:
        with open(path, "rb") as stream:
            raw = stream.read(limit + 1)
        if not raw or len(raw) > limit:
            raise ValueError
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG")) as image:
            if image.format not in ("JPEG", "PNG"):
                raise ValueError
            mime = "image/jpeg" if image.format == "JPEG" else "image/png"
            image.verify()
        # A JPEG header may be intact even when the upload ended mid-frame.
        # Decode the same bytes before staging the video; never re-encode the cover.
        # Apply the library's full-resolution pixel budget before decoding.
        with open_image(io.BytesIO(raw)) as decoded:
            decoded.load()
    except (OSError, ValueError, TypeError, SyntaxError, Image.DecompressionBombError, ImageTooLargeError):
        raise PublishError("Choose a valid JPEG or PNG video cover.", platform="Pinterest", retryable=False) from None
    return {"cover_image_content_type": mime, "cover_image_data": base64.b64encode(raw).decode("ascii")}


class PinterestProvider(SocialProvider):
    """Pinterest API v5 provider using OAuth 2.0."""

    def __init__(self, credentials: dict | None = None):
        creds = dict(credentials or {})
        # Normalize: accept app_id/app_secret as aliases for client_id/client_secret
        if "app_id" in creds and "client_id" not in creds:
            creds["client_id"] = creds.pop("app_id")
        if "app_secret" in creds and "client_secret" not in creds:
            creds["client_secret"] = creds.pop("app_secret")
        super().__init__(creds)

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------

    @property
    def platform_name(self) -> str:
        return "Pinterest"

    @property
    def auth_type(self) -> AuthType:
        return AuthType.OAUTH2

    @property
    def max_caption_length(self) -> int:
        return 500

    @property
    def supported_post_types(self) -> list[PostType]:
        return [PostType.PIN]

    @property
    def supported_media_types(self) -> list[MediaType]:
        return [MediaType.JPEG, MediaType.PNG, MediaType.GIF, MediaType.MP4]

    @property
    def required_scopes(self) -> list[str]:
        # ``POST /pins`` needs boards:write as well as pins:write — it writes
        # to the board. Without it every pin failed with a 401 ("Missing:
        # ['boards:write']") on an account that otherwise looked healthy.
        return ["user_accounts:read", "boards:read", "boards:write", "pins:read", "pins:write"]

    @property
    def rate_limits(self) -> RateLimitConfig:
        return RateLimitConfig(
            requests_per_hour=1000,
            requests_per_day=24000,
            publish_per_day=25,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _basic_auth_header(self) -> dict[str, str]:
        """Build HTTP Basic auth header for token endpoints."""
        client_id = self.credentials["client_id"]
        client_secret = self.credentials["client_secret"]
        encoded = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        return {"Authorization": f"Basic {encoded}"}

    # ------------------------------------------------------------------
    # OAuth
    # ------------------------------------------------------------------

    def get_auth_url(self, redirect_uri: str, state: str, code_verifier: str | None = None) -> str:
        params = {
            "client_id": self.credentials["client_id"],
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": ",".join(self.required_scopes),
            "response_type": "code",
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    def exchange_code(self, code: str, redirect_uri: str, code_verifier: str | None = None) -> OAuthTokens:
        resp = self._request(
            "POST",
            TOKEN_URL,
            headers=self._basic_auth_header(),
            data={
                "code": code,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        body = resp.json()
        if "access_token" not in body:
            raise OAuthError(
                f"Pinterest token exchange failed: {body}",
                platform=self.platform_name,
                raw_response=body,
            )
        return OAuthTokens(
            access_token=body["access_token"],
            refresh_token=body.get("refresh_token"),
            expires_in=body.get("expires_in"),
            scope=body.get("scope"),
            raw_response=body,
        )

    def refresh_token(self, refresh_token: str) -> OAuthTokens:
        resp = self._request(
            "POST",
            TOKEN_URL,
            headers=self._basic_auth_header(),
            data={
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        body = resp.json()
        if "access_token" not in body:
            raise OAuthError(
                f"Pinterest token refresh failed: {body}",
                platform=self.platform_name,
                raw_response=body,
            )
        return OAuthTokens(
            access_token=body["access_token"],
            refresh_token=body.get("refresh_token", refresh_token),
            expires_in=body.get("expires_in"),
            scope=body.get("scope"),
            raw_response=body,
        )

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------

    def get_profile(self, access_token: str) -> AccountProfile:
        resp = self._request(
            "GET",
            f"{API_BASE}/user_account",
            access_token=access_token,
        )
        body = resp.json()
        return AccountProfile(
            platform_id=body.get("id", ""),
            name=body.get("business_name") or body.get("username", ""),
            handle=body.get("username"),
            avatar_url=body.get("profile_image"),
            follower_count=body.get("follower_count", 0),
            extra=body,
        )

    # ------------------------------------------------------------------
    # Publishing
    # ------------------------------------------------------------------

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        board_id = content.extra.get("board_id")
        if not board_id:
            raise PublishError(
                "board_id is required in content.extra for Pinterest pins",
                platform=self.platform_name,
                retryable=False,
            )

        payload: dict = {
            "board_id": board_id,
            "description": (content.description or content.text or "")[: self.max_caption_length],
        }

        if content.title:
            payload["title"] = content.title[:100]

        if content.link_url:
            payload["link"] = content.link_url

        alt_text = content.extra.get("alt_text")
        if alt_text:
            payload["alt_text"] = alt_text[:500]

        # Determine media source
        # The editor stores a separate image ID, not an is_video flag. The
        # engine's measured primary type takes precedence over a legacy hint.
        is_video = content.is_video() if content.media_types else content.extra.get("is_video", content.is_video())
        if is_video:
            return self._publish_video_pin(access_token, content, payload)
        if content.extra.get("cover_image_file"):
            raise PublishError("A video cover needs a primary video.", platform=self.platform_name, retryable=False)

        # Image pin
        if content.media_urls:
            payload["media_source"] = {
                "source_type": "image_url",
                "url": content.media_urls[0],
            }
        elif content.media_files:
            raise PublishError(
                "Pinterest image file upload not supported via this provider; "
                "use media_urls with a hosted image URL instead",
                platform=self.platform_name,
                retryable=False,
            )
        else:
            raise PublishError(
                "No media provided for Pinterest pin",
                platform=self.platform_name,
                retryable=False,
            )

        resp = self._request(
            "POST",
            f"{API_BASE}/pins",
            access_token=access_token,
            json=payload,
        )
        body = resp.json()
        pin_id = body.get("id", "")
        return PublishResult(
            platform_post_id=pin_id,
            url=f"https://www.pinterest.com/pin/{pin_id}/" if pin_id else None,
            extra=body,
        )

    def _publish_video_pin(
        self,
        access_token: str,
        content: PublishContent,
        payload: dict,
    ) -> PublishResult:
        """Upload a video pin via the media endpoint."""
        cover_file = content.extra.get("cover_image_file")
        cover = _video_cover(cover_file) if cover_file else {}
        with _primary_video(content) as (video, size):
            # Step 1: Register only after both local inputs passed preflight.
            media_resp = self._request(
                "POST",
                f"{API_BASE}/media",
                access_token=access_token,
                json={"media_type": "video"},
            )
            media_body = media_resp.json()
            media_id = media_body.get("media_id", "")
            upload_url = media_body.get("upload_url")

            if upload_url:
                # Step 2: Stream from the checked descriptor, not a reopened path.
                self._request(
                    "PUT",
                    upload_url,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": str(size),
                    },
                    data=video,
                    timeout=120.0,
                )

        # Step 3: Create pin referencing media_id
        payload["media_source"] = {
            "source_type": "video_id",
            "media_id": media_id,
            **cover,
        }
        resp = self._request(
            "POST",
            f"{API_BASE}/pins",
            access_token=access_token,
            json=payload,
        )
        body = resp.json()
        pin_id = body.get("id", "")
        return PublishResult(
            platform_post_id=pin_id,
            url=f"https://www.pinterest.com/pin/{pin_id}/" if pin_id else None,
            extra=body,
        )

    # ------------------------------------------------------------------
    # Boards
    # ------------------------------------------------------------------

    def get_boards(self, access_token: str) -> list[dict]:
        """Fetch all boards for the authenticated account."""
        resp = self._request(
            "GET",
            f"{API_BASE}/boards",
            access_token=access_token,
        )
        body = resp.json()
        return body.get("items", [])

    # ------------------------------------------------------------------
    # Analytics
    # ------------------------------------------------------------------

    def get_post_metrics(self, access_token: str, post_id: str) -> PostMetrics:
        resp = self._request(
            "GET",
            f"{API_BASE}/pins/{post_id}/analytics",
            access_token=access_token,
            params={
                "metric_types": "IMPRESSION,PIN_CLICK,SAVE,OUTBOUND_CLICK",
                "start_date": "2020-01-01",
                "end_date": "2099-12-31",
            },
        )
        body = resp.json()
        # Pinterest returns metrics as aggregated daily data
        all_data = body.get("all", {})
        return PostMetrics(
            impressions=all_data.get("IMPRESSION", 0),
            clicks=all_data.get("PIN_CLICK", 0),
            saves=all_data.get("SAVE", 0),
            extra={
                "outbound_clicks": all_data.get("OUTBOUND_CLICK", 0),
                "raw": body,
            },
        )

    # ------------------------------------------------------------------
    # Token management
    # ------------------------------------------------------------------

    def revoke_token(self, access_token: str) -> bool:
        # Pinterest does not support token revocation; tokens expire naturally.
        return False
