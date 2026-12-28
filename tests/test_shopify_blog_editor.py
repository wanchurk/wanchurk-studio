"""Local-only Shopify sandbox editorial metadata and merchant-clock scheduling."""

import hashlib
from datetime import UTC, datetime
from io import BytesIO
from uuid import uuid4

import pytest
from django.core.files.base import ContentFile
from PIL import Image

from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.shopify_blog.models import SandboxBlogTarget, SandboxDraft
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db
SEO = {"seo_title": "春茶 <2029> & linen", "seo_description": "First line\n第二行 — & herbs"}
WHEN = "2030-06-16T09:15"


def base(ws, shop, blog):
    return f"/workspace/{ws.pk}/integrations/shopify-blog/sandbox/{shop}/{blog}/"


@pytest.fixture
def desk(organization, org_owner, client, settings, tmp_path):
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = True
    settings.MEDIA_ROOT = tmp_path
    ws = Workspace.objects.create(organization=organization, name="Editorial", timezone="Pacific/Honolulu")
    WorkspaceMembership.objects.create(workspace=ws, user=org_owner, workspace_role="owner")
    target = SandboxBlogTarget.objects.create(workspace=ws, shop="tea", blog_id=17, protected_fixture=True)
    client.force_login(org_owner)
    url = base(ws, target.shop, target.blog_id)
    assert client.post(url + "bind/").status_code == 200
    created = client.post(url + "drafts/", {"title": "Original", "body": "Original & body"})
    assert created.status_code == 201
    draft = SandboxDraft.objects.get(pk=created.json()["id"])
    return ws, target, draft, url + f"drafts/{draft.pk}/"


def make_cover(ws, *, organization=None, kind="image", status="completed"):
    stream = BytesIO()
    Image.new("RGB", (12, 8), (25, 116, 68)).save(stream, format="PNG")
    data = stream.getvalue()
    asset = MediaAsset.objects.create(
        workspace=ws,
        organization=organization or ws.organization,
        filename="cover.png",
        mime_type="image/png",
        media_type=kind,
        processing_status=status,
        file_size=len(data),
        width=12,
        height=8,
        file=ContentFile(data, name="cover.png"),
    )
    return asset, hashlib.sha256(data).hexdigest()


def test_edit_and_readback(desk, client, record_property):
    ws, _, draft, url = desk
    article = draft.article_input.copy()
    asset, checksum = make_cover(ws)
    response = client.post(url + "edit/", {**SEO, "cover_asset_id": str(asset.pk)})
    assert response.status_code == 200
    persisted = client.get(url)
    assert persisted.status_code == 200 and "no-store" in persisted["Cache-Control"]
    editor = persisted.json()["editor"]
    assert editor == {**SEO, "cover_asset_id": str(asset.pk), "cover_sha256": checksum, "cover_status": "verified"}
    draft.refresh_from_db()
    assert (draft.seo_title, draft.seo_description, draft.cover_asset_id) == (*SEO.values(), asset.pk)
    assert draft.article_input == persisted.json()["article"] == article and article["isPublished"] is False
    assert "publishDate" not in article and "image" not in article
    assert client.post(url + "edit/", {"seo_title": ""}).status_code == 200
    updated = client.get(url).json()["editor"]
    assert updated == {**editor, "seo_title": ""}  # Omitted fields are preserved.
    assert client.post(url + "edit/", {"cover_asset_id": ""}).status_code == 200
    cleared = client.get(url).json()["editor"]
    assert cleared["cover_status"] == "none" and cleared["cover_asset_id"] is None and cleared["cover_sha256"] is None
    assert cleared["seo_description"] == SEO["seo_description"]
    record_property("edit_http", response.status_code)
    record_property("verified_cover_sha256", checksum)
    record_property("draft_remains_hidden", str(not draft.article_input["isPublished"]).lower())


def test_unconfigured_shop_has_no_schedule(desk, client):
    _, _, _, url = desk
    response = client.post(url + "schedule/", {"local_time": WHEN})
    assert response.status_code == 400
    assert response.json()["error"] == "merchant_timezone_unavailable"


@pytest.fixture
def clock(monkeypatch):
    from types import SimpleNamespace

    from apps.shopify_blog import editor

    instant = [datetime(2029, 1, 1, tzinfo=UTC)]
    monkeypatch.setattr(editor, "timezone", SimpleNamespace(now=lambda: instant[0]))
    return instant


def set_zone(target, name):
    target.merchant_timezone = name
    target.save(update_fields=["merchant_timezone"])


def plan(client, url, when=WHEN):
    response = client.post(url + "schedule/", {"local_time": when})
    assert response.status_code == 201
    assert response.json()["state"] == "hidden_draft" and response.json()["mode"] == "synthetic"
    return response.json()["local_schedule"]


def cancel(client, url, handle, data=None):
    return client.post(url + f"schedule/{handle}/cancel/", data or {})


def create_at(client, ws, shop, blog, *, zone="America/New_York"):
    target = SandboxBlogTarget.objects.create(
        workspace=ws, shop=shop, blog_id=blog, protected_fixture=True, merchant_timezone=zone
    )
    path = base(ws, shop, blog)
    assert client.post(path + "bind/").status_code == 200
    created = client.post(path + "drafts/", {"title": "Original", "body": "Original & body"})
    assert created.status_code == 201
    return target, path + f"drafts/{created.json()['id']}/"


@pytest.mark.parametrize(
    "problem",
    [
        "other_workspace",
        "other_org",
        "shared",
        "pending",
        "failed",
        "video",
        "missing_file",
        "declared_mime_mismatch",
        "not_found",
        "external_url",
    ],
)
def test_rejected_cover_does_not_partially_edit_the_draft(desk, client, problem):
    ws, _, draft, url = desk
    original, _ = make_cover(ws)
    assert client.post(url + "edit/", {**SEO, "cover_asset_id": str(original.pk)}).status_code == 200
    previous = client.get(url).json()
    asset, _ = make_cover(ws)
    if problem == "other_workspace":
        asset.workspace = Workspace.objects.create(organization=ws.organization, name=ws.name)
    elif problem == "other_org":
        asset.organization = Organization.objects.create(name="Different fixture organization")
    elif problem == "shared":
        asset.workspace = None
    elif problem in ("pending", "failed"):
        asset.processing_status = problem
    elif problem == "video":
        asset.media_type = "video"
    elif problem == "missing_file":
        asset.file = "fixture-missing.png"
    elif problem == "declared_mime_mismatch":
        asset.mime_type = "image/jpeg"
    asset.save()
    ref = {"not_found": str(uuid4()), "external_url": "https://example.invalid/cover.png"}.get(problem, str(asset.pk))
    r = client.post(url + "edit/", {"seo_title": "must not persist", "cover_asset_id": ref})
    assert r.status_code == 400
    assert client.get(url).json() == previous
    draft.refresh_from_db()
    assert draft.cover_asset_id == original.pk and draft.seo_title == SEO["seo_title"]


@pytest.mark.parametrize("change", ["moved", "replaced", "remote_backend"])
def test_stale_cover_is_not_exposed_or_scheduled(desk, client, clock, change, settings):
    from pathlib import Path

    ws, target, _, url = desk
    set_zone(target, "America/New_York")
    asset, _ = make_cover(ws)
    path = Path(asset.file.path)

    def flat_png(color):
        buf = BytesIO()
        Image.new("RGB", (12, 8), color).save(buf, format="PNG", compress_level=0)
        return buf.getvalue()

    before, after = flat_png("red"), flat_png("blue")
    assert len(before) == len(after) and before != after
    path.write_bytes(before)
    asset.file_size = len(before)
    asset.save(update_fields=["file_size"])
    assert client.post(url + "edit/", {"cover_asset_id": str(asset.pk)}).status_code == 200
    if change == "replaced":
        path.write_bytes(after)
    elif change == "moved":
        asset.workspace = Workspace.objects.create(organization=ws.organization, name="New owner")
        asset.save(update_fields=["workspace"])
    else:
        settings.STORAGE_BACKEND = "s3"  # Configuration refusal only; no S3 client is invoked.
    data = client.get(url).json()
    assert data["editor"]["cover_status"] == "unavailable"
    assert data["editor"]["cover_asset_id"] is None and data["editor"]["cover_sha256"] is None
    assert client.post(url + "schedule/", {"local_time": WHEN}).status_code == 409
    assert client.get(url).json()["local_schedule"] is None
    assert client.post(url + "edit/", {"cover_asset_id": ""}).status_code == 200
    assert plan(client, url)["timezone"] == "America/New_York"


@pytest.mark.parametrize(
    ("wall", "utc", "local"),
    [
        ("2030-01-16T09:15", "2030-01-16T14:15+00:00", "2030-01-16T09:15-05:00"),
        (WHEN, "2030-06-16T13:15+00:00", "2030-06-16T09:15-04:00"),
        ("2030-11-03T01:30-04:00", "2030-11-03T05:30+00:00", "2030-11-03T01:30-04:00"),
        ("2030-11-03T01:30-05:00", "2030-11-03T06:30+00:00", "2030-11-03T01:30-05:00"),
    ],
)
def test_merchant_wall_time_is_stored_as_the_right_instant(desk, client, clock, wall, utc, local, record_property):
    from apps.shopify_blog.models import SandboxSchedule

    _, target, draft, url = desk
    set_zone(target, "America/New_York")
    booking = plan(client, url, wall)
    assert booking == {"id": booking["id"], "timezone": "America/New_York", "utc": utc, "local_time": local}
    stored = SandboxSchedule.objects.get(draft=draft)
    assert stored.due_utc == datetime.fromisoformat(utc) and str(stored.pk) == booking["id"]
    set_zone(target, "Asia/Kathmandu")  # Rendering an old booking cannot reinterpret it in today's shop setting.
    assert client.get(url).json()["local_schedule"] == booking
    record_property("local_with_offset", local)
    record_property("stored_utc", stored.due_utc.isoformat(timespec="minutes"))


@pytest.mark.parametrize(
    ("when", "error"),
    [
        ("2030-03-10T02:30", "nonexistent_time_or_wrong_offset"),
        ("2030-03-10T02:30-05:00", "nonexistent_time_or_wrong_offset"),
        ("2030-11-03T01:30", "ambiguous_time_needs_offset"),
        ("2030-06-16T09:15+00:00", "nonexistent_time_or_wrong_offset"),
        ("2028-12-31T19:00", "schedule_must_be_future"),
        ("2028-12-31T18:59", "schedule_must_be_future"),
        ("2030-02-30T09:00", "invalid_local_time"),
        ("not a date", "invalid_local_time"),
    ],
)
def test_invalid_or_unresolved_time_writes_nothing(desk, client, clock, when, error):
    from apps.shopify_blog.models import SandboxSchedule

    _, target, _, url = desk
    set_zone(target, "America/New_York")
    r = client.post(url + "schedule/", {"local_time": when})
    assert r.status_code == 400 and r.json()["error"] == error
    assert not SandboxSchedule.objects.exists()


def test_schedule_and_cancel_only_the_named_current_booking(desk, client, clock):
    from apps.shopify_blog.models import SandboxSchedule

    ws, target, draft, url = desk
    set_zone(target, "America/New_York")
    _, sibling = create_at(client, ws, target.shop, 18)
    _, other = create_at(client, ws, "other-tea", target.blog_id, zone="Asia/Kathmandu")
    first, second, third = [plan(client, u) for u in (url, sibling, other)]
    assert first["utc"] == second["utc"] != third["utc"] and third["local_time"].endswith("+05:45")
    assert client.post(url + "schedule/", {"local_time": WHEN}).status_code == 409
    assert cancel(client, sibling, first["id"]).status_code == 409
    assert cancel(client, other, first["id"]).status_code == 409
    assert cancel(client, url, first["id"]).status_code == 200
    assert cancel(client, url, first["id"]).status_code == 409
    assert client.get(url).json()["local_schedule"] is None
    replacement = plan(client, url)
    assert replacement["id"] != first["id"]
    assert cancel(client, url, first["id"]).status_code == 409
    for u, expected in [(url, replacement), (sibling, second), (other, third)]:
        assert client.get(u).json()["local_schedule"] == expected
    assert SandboxSchedule.objects.filter(draft=draft).count() == 1
    assert SandboxDraft.objects.count() == 3


def test_new_actions_respect_author_workspace_target_and_flag(desk, org_owner, client, clock, settings):
    from apps.accounts.models import User
    from apps.shopify_blog.models import SandboxSchedule

    ws, target, draft, url = desk
    set_zone(target, "America/New_York")
    booking = plan(client, url)
    second_org = Organization.objects.create(name="Other tenant")
    other_ws = Workspace.objects.create(organization=second_org, name=ws.name)
    OrgMembership.objects.create(user=org_owner, organization=second_org, org_role="owner")
    WorkspaceMembership.objects.create(user=org_owner, workspace=other_ws, workspace_role="owner")
    _, valid_other = create_at(client, other_ws, target.shop, target.blog_id)
    other_booking = plan(client, valid_other)

    def refused(u, status):
        assert client.post(u + "edit/", {"seo_title": "unwritten"}).status_code == status
        assert client.post(u + "schedule/", {"local_time": WHEN}).status_code == status
        assert cancel(client, u, booking["id"]).status_code == status

    for w, shop, blog in [(other_ws, target.shop, target.blog_id), (ws, "wrong-shop", 17), (ws, target.shop, 18)]:
        refused(base(w, shop, blog) + f"drafts/{draft.pk}/", 404)
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = False
    refused(url, 404)
    assert client.get(url).status_code == 404
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = True
    for field in ("bound", "protected_fixture"):
        SandboxBlogTarget.objects.filter(pk=target.pk).update(**{field: False})
        refused(url, 404)
        SandboxBlogTarget.objects.filter(pk=target.pk).update(**{field: True})
    ws.is_archived = True
    ws.save(update_fields=["is_archived"])
    refused(url, 404)
    ws.is_archived = False
    ws.save(update_fields=["is_archived"])
    editor = User.objects.create_user(email="writer@example.test", tos_accepted_at=clock[0])
    OrgMembership.objects.create(organization=ws.organization, user=editor, org_role="member")
    membership = WorkspaceMembership.objects.create(workspace=ws, user=editor, workspace_role="editor")
    client.force_login(editor)
    own = client.post(base(ws, target.shop, target.blog_id) + "drafts/", {"title": "Other", "body": "Mine"})
    assert own.status_code == 201
    own_url = base(ws, target.shop, target.blog_id) + f"drafts/{own.json()['id']}/"
    assert client.post(own_url + "edit/", SEO).status_code == 200
    mine = plan(client, own_url)
    refused(url, 404)
    membership.workspace_role = "viewer"
    membership.save(update_fields=["workspace_role"])
    refused(own_url, 403)
    assert cancel(client, own_url, mine["id"]).status_code == 403
    client.force_login(org_owner)
    assert (
        client.get(url).json()["local_schedule"] == booking
        and client.get(valid_other).json()["local_schedule"] == other_booking
    )
    draft.refresh_from_db()
    assert not draft.seo_title and SandboxSchedule.objects.count() == 3


def test_form_shape_and_csrf_leave_stored_state_intact(desk, client, org_owner, clock):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.test import Client

    _, target, _, url = desk
    set_zone(target, "America/New_York")
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(org_owner)
    assert strict.post(url + "edit/", SEO).status_code == 403
    assert strict.post(url + "schedule/", {"local_time": WHEN}).status_code == 403
    for payload in [
        {},
        {"seo_title": "x" * 256},
        {"seo_description": "x" * 1025},
        {"seo_title": ["one", "two"]},
        {"cover_url": "https://example.invalid/cover.png"},
        {"cover_asset_id": "", "file": SimpleUploadedFile("note.txt", b"fixture")},
        {"isPublished": True},
        {"title": "not an article edit"},
    ]:
        assert client.post(url + "edit/", payload).status_code == 400
    for payload in [{"local_time": WHEN, "timezone": "UTC"}, {"local_time": [WHEN, WHEN]}, {"publishDate": WHEN}]:
        assert client.post(url + "schedule/", payload).status_code == 400
    set_zone(target, "Not/Configured")
    r = client.post(url + "schedule/", {"local_time": WHEN})
    assert r.status_code == 400 and r.json()["error"] == "merchant_timezone_unavailable"
    set_zone(target, "UTC")
    booking = plan(client, url)
    assert cancel(strict, url, booking["id"]).status_code == 403
    assert cancel(client, url, booking["id"], {"shop": "other"}).status_code == 400
    assert client.get(url + "edit/").status_code == 405
    assert client.get(url + "schedule/").status_code == 405
    assert client.get(url + f"schedule/{booking['id']}/cancel/").status_code == 405
    final = client.get(url).json()
    assert (
        final["local_schedule"] == booking
        and final["editor"]["cover_status"] == "none"
        and not final["editor"]["seo_title"]
    )


def test_due_time_is_inert_and_cancel_preserves_article_and_editor(desk, client, clock, record_property):
    from background_task.models import Task
    from django.db import connection

    from apps.approvals.models import ApprovalAction
    from apps.calendar.models import QueueEntry
    from apps.composer.models import PlatformPost, Post
    from apps.publisher.models import PublishLog
    from apps.shopify_blog.models import SandboxSchedule

    ws, target, draft, url = desk
    set_zone(target, "America/New_York")
    cover, _ = make_cover(ws)
    models = [Post, PlatformPost, QueueEntry, PublishLog, ApprovalAction, Task]
    counts = {m._meta.db_table: m.objects.count() for m in models}
    writes = []

    def observe(execute, sql, params, many, context):
        if sql.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.extend(name for name in counts if '"' + name + '"' in sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observe):
        assert client.post(url + "edit/", {**SEO, "cover_asset_id": str(cover.pk)}).status_code == 200
        original = client.get(url).json()
        booking = plan(client, url)
        clock[0] = datetime(2030, 7, 1, tzinfo=UTC)  # No scheduler/worker is started by this feature.
        past_due = client.get(url).json()
        assert past_due["local_schedule"] == booking and past_due["state"] == "hidden_draft"
        assert past_due["article"] == original["article"] and past_due["article"]["isPublished"] is False
        assert "publishDate" not in past_due["article"]
        cancelled = cancel(client, url, booking["id"])
        assert cancelled.status_code == 200 and cancelled.json()["local_schedule"] is None
        assert client.get(url).json() == original
    assert not writes
    assert {m._meta.db_table: m.objects.count() for m in models} == counts
    assert (
        SandboxDraft.objects.filter(pk=draft.pk).exists() and not SandboxSchedule.objects.filter(draft=draft).exists()
    )
    record_property("cancel_http", cancelled.status_code)
    record_property("observed_publisher_queue_approval_task_writes", len(writes))
    record_property("article_unchanged_after_due_and_cancel", "true")


def test_one_trusted_clock_per_workspace_shop(desk, client, clock):
    from apps.shopify_blog.models import SandboxSchedule

    ws, target, _, url = desk
    set_zone(target, "America/New_York")
    sibling, sibling_url = create_at(client, ws, target.shop, 18, zone="Asia/Kathmandu")
    # Two verified rows disagree about this merchant. Don't silently treat its blogs as two time zones.
    for u in (url, sibling_url):
        response = client.post(u + "schedule/", {"local_time": WHEN})
        assert response.status_code == 400
        assert response.json()["error"] == "merchant_timezone_unavailable"
    assert not SandboxSchedule.objects.exists()
    set_zone(sibling, "")  # The other verified blog provides the sole merchant clock for this shop.
    assert plan(client, sibling_url)["timezone"] == "America/New_York"


def test_strict_csrf_jpeg_reference_schedule_and_cancel(desk, org_owner, clock):
    from django.test import Client

    ws, target, _, url = desk
    set_zone(target, "Asia/Kathmandu")
    client = Client(enforce_csrf_checks=True)
    client.force_login(org_owner)
    assert client.get(url.split(target.shop + "/", 1)[0], secure=True).status_code == 200
    headers = {"HTTP_X_CSRFTOKEN": client.cookies["csrftoken"].value, "HTTP_ORIGIN": "https://testserver"}
    buf = BytesIO()
    Image.new("RGB", (9, 6), "blue").save(buf, "JPEG")
    img = buf.getvalue()
    asset = MediaAsset.objects.create(
        workspace=ws,
        organization=ws.organization,
        filename="fixture.jpg",
        mime_type="image/jpeg",
        media_type="image",
        processing_status="completed",
        file_size=len(img),
        width=9,
        height=6,
        file=ContentFile(img, name="fixture.jpg"),
    )
    assert client.post(url + "edit/", {"cover_asset_id": str(asset.pk)}, secure=True, **headers).status_code == 200
    assert client.get(url, secure=True).json()["editor"]["cover_sha256"] == hashlib.sha256(img).hexdigest()
    response = client.post(url + "schedule/", {"local_time": WHEN}, secure=True, **headers)
    assert response.status_code == 201
    booking = response.json()["local_schedule"]
    assert booking["utc"] == "2030-06-16T03:30+00:00"
    cancelled = client.post(url + f"schedule/{booking['id']}/cancel/", secure=True, **headers)
    assert cancelled.status_code == 200 and client.get(url, secure=True).json()["local_schedule"] is None
