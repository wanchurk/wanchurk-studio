"""A reviewed publish selection describes the media the editor actually saved."""

import json
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from queue import Queue
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.calendar.test_bulk_actions import BulkActionBase, _make_user
from apps.calendar.test_publish_selection import Markup
from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.social_accounts.models import SocialAccount


def png():
    data = BytesIO()
    Image.new("RGB", (2, 2), "green").save(data, "PNG")
    return data.getvalue()


def reviewed(client, workspace, **filters):
    response = client.get(
        reverse("calendar:calendar", args=[workspace.pk]), {"mode": "list", "tab": "drafts", **filters}
    )
    assert response.status_code == 200
    return {
        key: row["data-bulk-version"]
        for key, row in Markup(response).rows().items()
        if row["data-bulk-publishable"] == "yes"
    }


def confirm(client, workspace, versions):
    return client.post(
        reverse("calendar:bulk_platform_action", args=[workspace.pk]),
        {"action": "publish", "platform_post_ids": list(versions), "expected_versions": json.dumps(versions)},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )


class MediaReviewTests(BulkActionBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.edit = Client()
        self.edit.force_login(self.editor)
        self.facebook = SocialAccount.objects.create(
            workspace=self.workspace, platform="facebook", account_name="Design desk", account_platform_id="desk"
        )
        self.row = self._pp("draft", account=self.facebook)

    def asset(self, name="illustration.png"):
        return MediaAsset.objects.create(
            organization=self.org,
            workspace=self.workspace,
            file=ContentFile(png(), name=name),
            filename=name,
            media_type=MediaAsset.MediaType.IMAGE,
        )

    def test_removing_optional_media_requires_fresh_review(self):
        attachment = PostMedia.objects.create(post=self.row.post, media_asset=self.asset())
        before = reviewed(self.client, self.workspace)
        self.assertEqual(set(before), {str(self.row.pk)})

        remove = reverse("composer:remove_media", args=[self.workspace.pk, self.row.post_id, attachment.pk])
        self.assertEqual(self.edit.post(remove).status_code, 200)
        self.assertFalse(self.row.post.media_attachments.exists())
        self.assertEqual(confirm(self.client, self.workspace, before).status_code, 409)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "draft")
        self.assertIsNone(self.row.scheduled_at)
        self.assertIsNone(self.row.post.scheduled_at)

        fresh = reviewed(self.client, self.workspace)
        self.assertEqual(set(fresh), set(before))  # Facebook can publish just the caption.
        self.assertNotEqual(fresh, before)
        self.assertEqual(confirm(self.client, self.workspace, fresh).json()["count"], 1)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "scheduled")
        self.assertIsNotNone(self.row.scheduled_at)

    def test_library_attach_invalidates_siblings_but_not_a_different_post(self):
        sibling = self._pp("draft", post=self.row.post)
        other = self._pp("draft", account=self.other_account)
        before = reviewed(self.client, self.workspace)
        asset = self.asset()
        url = reverse("composer:attach_media", args=[self.workspace.pk, self.row.post_id])
        self.assertEqual(self.edit.post(url, {"media_asset_id": asset.pk}).status_code, 200)
        self.assertEqual(self.row.post.media_attachments.get().media_asset_id, asset.pk)
        self.assertEqual(confirm(self.client, self.workspace, before).status_code, 409)
        for row in (self.row, sibling, other):
            row.refresh_from_db()
            self.assertEqual((row.status, row.scheduled_at), ("draft", None))
        after = reviewed(self.client, self.workspace)
        self.assertEqual({key for key in before if after[key] != before[key]}, {str(self.row.pk), str(sibling.pk)})

    def test_duplicate_attach_and_missing_remove_do_not_invalidate_or_revoke_approval(self):
        approved = self._pp("approved", post=self.row.post)
        asset = self.asset()
        existing = PostMedia.objects.create(post=self.row.post, media_asset=asset, position=3)
        before = reviewed(self.client, self.workspace)
        attach = reverse("composer:attach_media", args=[self.workspace.pk, self.row.post_id])
        remove = reverse("composer:remove_media", args=[self.workspace.pk, self.row.post_id, uuid4()])
        self.assertEqual(self.edit.post(attach, {"media_asset_id": asset.pk}).status_code, 200)
        self.assertEqual(self.edit.post(remove).status_code, 200)
        self.assertEqual(reviewed(self.client, self.workspace), before)
        approved.refresh_from_db()
        self.assertEqual(approved.status, "approved")
        only = self.row.post.media_attachments.get()
        self.assertEqual((only.pk, only.position), (existing.pk, 3))

    def test_upload_promotes_session_picks_before_the_new_file_and_invalidates_review(self):
        pending = self.asset("pending.png")
        before = reviewed(self.client, self.workspace)
        pick = reverse("composer:attach_pending_media", args=[self.workspace.pk])
        response = self.edit.post(pick, {"media_asset_id": pending.pk})
        self.assertEqual(response.status_code, 200)
        # Promote only the pending thumbnail explicitly carried by this page.
        self.assertContains(response, f'name="pending_media_ids" value="{pending.pk}"')
        self.assertEqual(reviewed(self.client, self.workspace), before)

        upload = reverse("composer:upload_media_post", args=[self.workspace.pk, self.row.post_id])
        with patch("apps.media_library.tasks.process_media_asset"):
            response = self.edit.post(
                upload,
                {"file": SimpleUploadedFile("uploaded.png", png(), "image/png"), "pending_media_ids": str(pending.pk)},
            )
        self.assertEqual(response.status_code, 200)
        attachments = self.row.post.media_attachments.select_related("media_asset")
        self.assertEqual([a.media_asset.filename for a in attachments], ["pending.png", "uploaded.png"])
        self.assertNotIn(f"pending_media_{self.workspace.pk}", self.edit.session)
        self.assertEqual(confirm(self.client, self.workspace, before).status_code, 409)

    @override_settings(UNSPLASH_ACCESS_KEY="offline-fixture")
    def test_imported_photos_invalidate_the_selection_without_network(self):
        before = reviewed(self.client, self.workspace)
        photos = [{"id": i, "download_location": f"https://api.unsplash.com/photos/{i}/download"} for i in ("a", "b")]

        def fixture(request):
            if request.url.host == "api.unsplash.com":
                return httpx.Response(200, json={"url": "https://images.unsplash.com/fixture"})
            assert request.url.host == "images.unsplash.com"
            return httpx.Response(200, content=png(), headers={"Content-Type": "image/png"})

        offline = httpx.Client(transport=httpx.MockTransport(fixture))
        url = reverse("composer:unsplash_import_post", args=[self.workspace.pk, self.row.post_id])
        with patch("apps.composer.views.httpx.Client", return_value=offline):
            response = self.edit.post(url, {"photos": photos}, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["failed"], 0)
        self.assertEqual(self.row.post.media_attachments.count(), 2)
        self.assertEqual(confirm(self.client, self.workspace, before).status_code, 409)

    def test_carousel_order_change_with_the_same_two_assets_requires_review(self):
        a, b = self.asset("first.png"), self.asset("second.png")
        first = PostMedia.objects.create(post=self.row.post, media_asset=a, position=1)
        PostMedia.objects.create(post=self.row.post, media_asset=b, position=2)
        before = reviewed(self.client, self.workspace)
        # The saved-post composer appends; removing and picking the first again
        # changes the order sent to the publisher without changing asset membership.
        args = [self.workspace.pk, self.row.post_id]
        self.assertEqual(self.edit.post(reverse("composer:remove_media", args=[*args, first.pk])).status_code, 200)
        self.assertEqual(
            self.edit.post(reverse("composer:attach_media", args=args), {"media_asset_id": a.pk}).status_code, 200
        )
        self.assertEqual(list(self.row.post.media_attachments.values_list("media_asset_id", flat=True)), [b.pk, a.pk])
        self.assertEqual(confirm(self.client, self.workspace, before).status_code, 409)

    def test_pinterest_cover_and_alt_text_require_fresh_review_on_save(self):
        account = SocialAccount.objects.create(
            workspace=self.workspace, platform="pinterest", account_name="Pin desk", account_platform_id="pin-desk"
        )
        pin = self._pp("draft", account=account)
        video = MediaAsset.objects.create(
            organization=self.org,
            workspace=self.workspace,
            media_type="video",
            filename="clip.mp4",
            file=ContentFile(b"synthetic video", name="clip.mp4"),
        )
        PostMedia.objects.create(post=pin.post, media_asset=video)
        cover = str(self.asset("cover.png").pk)
        pin.platform_extra = {"board_id": "desk", "alt_text": "old", "cover_image_asset_id": cover}
        pin.save()
        url = reverse("composer:save_post_edit", args=[self.workspace.pk, pin.post_id])
        for alt, cover_id in (("new", cover), ("new", str(self.asset("new-cover.png").pk))):
            before = {str(pin.pk): reviewed(self.client, self.workspace)[str(pin.pk)]}
            data = {
                "action": "save_draft",
                "caption": pin.post.caption,
                "selected_accounts": account.pk,
                f"pin_board_id_{account.pk}": "desk",
                f"pin_alt_text_{account.pk}": alt,
                f"pin_cover_image_asset_id_{account.pk}": cover_id,
            }
            self.assertEqual(self.edit.post(url, data).status_code, 302)
            pin.refresh_from_db()
            self.assertEqual(
                (pin.platform_extra["alt_text"], pin.platform_extra["cover_image_asset_id"]), (alt, cover_id)
            )
            self.assertEqual(confirm(self.client, self.workspace, before).status_code, 409)
            self.assertEqual((pin.status, pin.scheduled_at), ("draft", None))

    def test_blocked_and_unauthorized_edits_preserve_media_and_review(self):
        pin = SocialAccount.objects.create(
            workspace=self.workspace, platform="pinterest", account_name="Pin desk", account_platform_id="pin-desk"
        )
        self._pp("scheduled", account=pin, post=self.row.post)
        only = PostMedia.objects.create(post=self.row.post, media_asset=self.asset())
        before = reviewed(self.client, self.workspace)
        url = reverse("composer:remove_media", args=[self.workspace.pk, self.row.post_id, only.pk])
        self.assertEqual(self.edit.post(url).status_code, 400)
        self.edit.force_login(self.contributor)
        self.assertEqual(self.edit.post(url).status_code, 403)
        self.assertEqual(self.row.post.media_attachments.get().pk, only.pk)
        self.assertEqual(reviewed(self.client, self.workspace), before)

    def test_failed_edit_rolls_back_attachment_clock_and_approval(self):
        approved = self._pp("approved", post=self.row.post)
        first = PostMedia.objects.create(post=self.row.post, media_asset=self.asset())
        before = reviewed(self.client, self.workspace)

        def fail_after_approval_write(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if sql.startswith('UPDATE "composer_platform_post"'):
                raise RuntimeError("injected write failure")
            return result

        args = [self.workspace.pk, self.row.post_id]
        for url, data in (
            (reverse("composer:remove_media", args=[*args, first.pk]), {}),
            (reverse("composer:attach_media", args=args), {"media_asset_id": self.asset("next.png").pk}),
        ):
            with (
                self.assertRaisesMessage(RuntimeError, "injected write failure"),
                connection.execute_wrapper(fail_after_approval_write),
            ):
                self.edit.post(url, data)
            self.assertEqual(self.row.post.media_attachments.get().pk, first.pk)
            self.assertEqual(reviewed(self.client, self.workspace), before)
            approved.refresh_from_db()
            self.assertEqual(approved.status, "approved")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("initial_status", ["draft", "approved"])
def test_confirm_waits_for_an_uncommitted_media_edit(user, initial_status):
    if connection.vendor != "postgresql":
        pytest.skip("Requires independent PostgreSQL row locks")
    workspace = WorkspaceMembership.objects.get(user=user).workspace
    editor = _make_user("media-editor@example.com")
    OrgMembership.objects.create(user=editor, organization=workspace.organization, org_role="member")
    WorkspaceMembership.objects.create(user=editor, workspace=workspace, workspace_role="editor")
    account = SocialAccount.objects.create(
        workspace=workspace, platform="facebook", account_name="Desk", account_platform_id="desk"
    )
    post = Post.objects.create(workspace=workspace, author=user, caption="Draft with optional art")
    when = timezone.now()
    row = PlatformPost.objects.create(post=post, social_account=account, status=initial_status, scheduled_at=when)
    asset = MediaAsset.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        media_type="image",
        filename="art.png",
        file=ContentFile(png(), name="art.png"),
    )
    artwork = PostMedia.objects.create(post=post, media_asset=asset)
    edit, reviewer = Client(), Client()
    edit.force_login(editor)
    reviewer.force_login(user)
    filters = {"mode": "calendar", "view": "day", "date": when.date(), "tz": "UTC"}
    before = reviewed(reviewer, workspace, **filters)
    assert set(before) == {str(row.pk)}
    release, editor_pid, reviewer_pid = Event(), Queue(), Queue()

    def backend_pid():
        with connection.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            return cur.fetchone()[0]

    def pause_edit(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if sql.startswith('DELETE FROM "composer_post_media"'):
            editor_pid.put(backend_pid())
            assert release.wait(15), "The test did not release the edit"
        return result

    def observe_review(execute, sql, params, many, context):
        if "FOR UPDATE" in sql:
            reviewer_pid.put(backend_pid())
        return execute(sql, params, many, context)

    def request_in_thread(hook, action):
        try:
            with connection.execute_wrapper(hook):
                return action().status_code
        finally:
            connections.close_all()

    remove = reverse("composer:remove_media", args=[workspace.pk, post.pk, artwork.pk])
    with ThreadPoolExecutor(max_workers=2) as pool:
        edit_request = pool.submit(request_in_thread, pause_edit, lambda: edit.post(remove))
        try:
            writer = editor_pid.get(timeout=10)
            # A real second connection still sees the complete pre-edit state.
            assert PostMedia.objects.filter(pk=artwork.pk).exists()
            assert reviewed(reviewer, workspace, **filters) == before
            review_request = pool.submit(
                request_in_thread, observe_review, lambda: confirm(reviewer, workspace, before)
            )
            reader = reviewer_pid.get(timeout=10)
            deadline = monotonic() + 5
            with connection.cursor() as cur:
                while True:
                    cur.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [writer, reader])
                    if cur.fetchone()[0]:
                        break
                    assert monotonic() < deadline, "Confirm did not wait for the attachment transaction"
                    sleep(0.01)
        finally:
            release.set()
        assert edit_request.result(timeout=10) == 200
        assert review_request.result(timeout=10) == 409
    row.refresh_from_db()
    assert (row.status, row.scheduled_at) == ("pending_review" if initial_status == "approved" else "draft", when)
    assert not PostMedia.objects.filter(pk=artwork.pk).exists()
