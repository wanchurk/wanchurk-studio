"""Synthetic merchant state and request identity; no platform, network client or worker."""

from uuid import uuid4

import pytest

from apps.members.models import WorkspaceMembership
from apps.shopify_blog.models import SandboxBlogTarget, SandboxDraft
from apps.workspaces.models import Workspace

ARTICLE = {"title": "Same origin", "body": "Tea & linen"}
pytestmark = pytest.mark.django_db(transaction=True)


def shop_url(ws, shop):
    return f"/workspace/{ws.pk}/integrations/shopify-blog/sandbox/{shop}/"


@pytest.fixture
def workspace(org_owner, organization, settings, client):
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = True
    ws = Workspace.objects.create(name="Local editorial", organization=organization)
    WorkspaceMembership.objects.create(user=org_owner, workspace=ws, workspace_role="owner")
    client.force_login(org_owner)
    return ws


def test_versioned_submission_never_falls_back_to_unmanaged_creation(workspace, client):
    target = SandboxBlogTarget.objects.create(
        workspace=workspace, shop="linen", blog_id=17, protected_fixture=True, bound=True
    )
    url = shop_url(workspace, target.shop) + "17/drafts/"
    r = client.post(url, ARTICLE, HTTP_X_SANDBOX_REVISION=f"{uuid4()}:1", HTTP_X_SANDBOX_REQUEST_ID=str(uuid4()))
    assert r.status_code == 404
    assert not SandboxDraft.objects.exists()
    assert client.post(url, ARTICLE).status_code == 201  # The original local-only fixture is still usable.


def setup_shop(ws, principal, label="linen", *, behavior="ack", blog=17):
    from apps.shopify_blog.models import SandboxMerchant

    m = SandboxMerchant.objects.create(
        organization_id=ws.organization_id, workspace=ws, principal=principal, shop=label, fixture_outcome=behavior
    )
    t = SandboxBlogTarget.objects.create(
        workspace=ws, shop=label, blog_id=blog, protected_fixture=True, merchant_timezone="UTC"
    )
    return m, t, shop_url(ws, label)


@pytest.fixture
def store(workspace, org_owner):
    return setup_shop(workspace, org_owner)


@pytest.fixture
def sim(monkeypatch):
    from unittest.mock import Mock

    from apps.shopify_blog import lifecycle

    book = Mock(wraps=lifecycle.ProcessSimulator())
    monkeypatch.setattr(lifecycle, "simulator", book)
    return book


def rev(stamp):
    return {"HTTP_X_SANDBOX_REVISION": stamp}


def current(c, u):
    r = c.get(u + "session/")
    assert r.status_code == 200 and "no-store" in r["Cache-Control"]
    return r.json()


def change(c, u, stamp, action):
    return c.post(u + f"session/{action}/", **rev(stamp))


def activate(c, u, blog=17):
    prior = current(c, u)
    assert not prior["authorized"]
    r = change(c, u, prior["revision"], "authorize")
    assert r.status_code == 200
    state = r.json()
    assert state["authorized"] and state["generation"] == prior["generation"] + 1
    assert c.post(u + f"{blog}/bind/", **rev(state["revision"])).status_code == 200
    return state["revision"]


def submit(c, u, stamp, key, *, body=None, blog=17):
    return c.post(
        u + f"{blog}/drafts/", ARTICLE if body is None else body, HTTP_X_SANDBOX_REQUEST_ID=str(key), **rev(stamp)
    )


def query(c, u, stamp, handle, blog=17):
    return c.post(u + f"{blog}/requests/{handle}/reconcile/", **rev(stamp))


def test_grant_revoke_regrant_never_mix_two_merchant_logins(store, workspace, client, org_owner, sim, record_property):
    from django.test import Client
    from django.utils import timezone

    from apps.accounts.models import User
    from apps.members.models import OrgMembership
    from apps.shopify_blog.models import SandboxDraftRequest

    ma, _, a = store
    ub = User.objects.create_user(email="merchant-b@example.test", tos_accepted_at=timezone.now())
    OrgMembership.objects.create(organization=workspace.organization, user=ub, org_role="owner")
    WorkspaceMembership.objects.create(workspace=workspace, user=ub, workspace_role="owner")
    mb, _, b = setup_shop(workspace, ub, "cotton")
    cb = Client()
    cb.force_login(ub)
    assert client.get(b + "session/").status_code == cb.get(a + "session/").status_code == 404
    ra = activate(client, a)
    assert current(cb, b) == {"mode": "synthetic", "authorized": False, "generation": 0, "revision": mb.revision}
    rb = activate(cb, b)
    common_key = uuid4()
    ad = submit(client, a, ra, common_key)
    bd = submit(cb, b, rb, common_key)
    assert ad.status_code == bd.status_code == 201 and ad.json()["id"] != bd.json()["id"]
    assert (
        submit(client, b, rb, common_key).status_code
        == query(client, b, rb, bd.json()["request_id"]).status_code
        == 404
    )
    assert change(cb, a, ra, "revoke").status_code == 404
    detached = change(client, a, ra, "revoke")
    assert detached.status_code == 200 and not detached.json()["authorized"]
    assert current(cb, b)["revision"] == rb and submit(cb, b, rb, common_key).json() == bd.json()
    new_a = activate(client, a)
    assert new_a != ra and change(client, a, ra, "revoke").status_code == 409
    assert current(cb, b)["revision"] == rb
    assert query(client, a, new_a, ad.json()["request_id"]).status_code == 404
    assert query(cb, b, rb, ad.json()["request_id"]).status_code == 404
    assert change(cb, b, rb, "revoke").status_code == 200
    new_b = activate(cb, b)
    assert current(client, a)["revision"] == new_a and change(cb, b, rb, "revoke").status_code == 409
    fresh = submit(client, a, new_a, common_key)  # A terminal old key + an explicit new revision is a *new* intent.
    assert fresh.status_code == 201 and fresh.json()["id"] != ad.json()["id"]
    assert submit(cb, b, new_b, uuid4()).status_code == 201
    ma.refresh_from_db()
    mb.refresh_from_db()
    assert ma.generation == mb.generation == 3 and ma.active and mb.active
    assert SandboxDraftRequest.objects.count() == SandboxDraft.objects.count() == sim.execute.call_count == 4
    assert sim.lookup.call_count == 0
    record_property("interleaved_shop_generations", "3,3")
    record_property("cross_store_effects", 0)


@pytest.mark.parametrize("context", ["same_workspace_other_shop", "different_organization_same_shop", "sibling_blog"])
def test_scope_checks_use_more_than_the_login_and_blog_number(store, workspace, client, org_owner, sim, context):
    from apps.members.models import OrgMembership
    from apps.organizations.models import Organization

    _, _, a = store
    ra = activate(client, a)
    key = uuid4()
    ad = submit(client, a, ra, key)
    assert ad.status_code == 201
    if context == "sibling_blog":
        SandboxBlogTarget.objects.create(workspace=workspace, shop="linen", blog_id=18, protected_fixture=True)
        assert client.post(a + "18/bind/", **rev(ra)).status_code == 200
        assert query(client, a, ra, ad.json()["request_id"], blog=18).status_code == 404
        assert submit(client, a, ra, key, blog=18).status_code == 409
        assert submit(client, a, ra, uuid4(), blog=18).status_code == 201
    else:
        ws2 = workspace
        label = "cotton"
        if context == "different_organization_same_shop":
            org2 = Organization.objects.create(name="Other test tenant")
            ws2 = Workspace.objects.create(organization=org2, name=workspace.name)
            OrgMembership.objects.create(user=org_owner, organization=org2, org_role="owner")
            WorkspaceMembership.objects.create(user=org_owner, workspace=ws2, workspace_role="owner")
            label = "linen"
        _, _, b = setup_shop(ws2, org_owner, label)
        rb = activate(client, b)
        assert current(client, a)["generation"] == current(client, b)["generation"] and ra != rb
        assert change(client, b, ra, "revoke").status_code == submit(client, b, ra, key).status_code == 409
        assert query(client, b, rb, ad.json()["request_id"]).status_code == 404
        bd = submit(client, b, rb, key)
        assert bd.status_code == 201 and bd.json()["id"] != ad.json()["id"]
        assert query(client, a, ra, bd.json()["request_id"]).status_code == 404
    assert SandboxDraft.objects.count() == sim.execute.call_count == 2 and not sim.lookup.called


@pytest.mark.parametrize("first_query", ["submit_again", "explicit_lookup"])
def test_lost_ack_queries_once_without_reexecuting(store, client, sim, first_query, record_property):
    from apps.shopify_blog.models import SandboxDraftRequest

    m, t, a = store
    m.fixture_outcome = "lost_ack"
    m.save(update_fields=["fixture_outcome"])
    stamp = activate(client, a)
    key = uuid4()
    initial = submit(client, a, stamp, key)
    assert initial.status_code == 202
    unknown = initial.json()
    assert set(unknown) == {"mode", "state", "request_id"} and unknown["state"] == "outcome_unknown"
    op = SandboxDraftRequest.objects.get()
    draft = SandboxDraft.objects.get()
    assert op.attempted and not op.confirmed_draft_id and draft.origin_request_id == op.pk and draft.target_id == t.pk
    assert draft.article_input["isPublished"] is False and "publishDate" not in draft.article_input
    assert sim.execute.call_count == 1 and sim.lookup.call_count == 0
    assert (
        submit(client, a, stamp, key, body={**ARTICLE, "body": "different"}).status_code == 409
        and not sim.lookup.called
    )
    found = (
        submit(client, a, stamp, key)
        if first_query == "submit_again"
        else query(client, a, stamp, unknown["request_id"])
    )
    assert (
        found.status_code == 200
        and found.json()["request_id"] == unknown["request_id"]
        and found.json()["id"] == str(draft.pk)
    )
    for r in (submit(client, a, stamp, key), query(client, a, stamp, unknown["request_id"])):
        assert r.status_code == 200 and r.json() == found.json()
    op.refresh_from_db()
    assert op.confirmed_draft_id == draft.pk and SandboxDraft.objects.count() == 1
    assert sim.execute.call_count == sim.lookup.call_count == 1
    record_property("first_response", 202)
    record_property("confirmed_response", 200)
    record_property("execute_calls", sim.execute.call_count)
    record_property("lookup_calls", sim.lookup.call_count)


@pytest.mark.parametrize("reason", ["no_receipt", "book_replaced", "receipt_evicted"])
def test_unknown_without_local_evidence_stays_unknown(store, client, sim, monkeypatch, reason, record_property):
    from unittest.mock import Mock

    from apps.shopify_blog import lifecycle
    from apps.shopify_blog.models import SandboxDraftRequest

    m, _, a = store
    m.fixture_outcome = "no_receipt" if reason == "no_receipt" else "lost_ack"
    m.save(update_fields=["fixture_outcome"])
    book = Mock(wraps=lifecycle.ProcessSimulator(capacity=1))
    monkeypatch.setattr(lifecycle, "simulator", book)
    stamp = activate(client, a)
    key = uuid4()
    res = submit(client, a, stamp, key)
    assert res.status_code == 202
    proof = res.json()
    assert "id" not in proof
    if reason == "receipt_evicted":
        assert submit(client, a, stamp, uuid4()).status_code == 202
    if reason == "book_replaced":
        book = Mock(wraps=lifecycle.ProcessSimulator())
        monkeypatch.setattr(lifecycle, "simulator", book)
    count0 = book.execute.call_count
    drafts0 = SandboxDraft.objects.count()
    m.fixture_outcome = "ack"
    m.save(update_fields=["fixture_outcome"])
    for r in [
        submit(client, a, stamp, key),
        query(client, a, stamp, proof["request_id"]),
        submit(client, a, stamp, key),
    ]:
        assert r.status_code == 202 and r.json() == proof
    assert book.execute.call_count == count0 and book.lookup.call_count == 3 and SandboxDraft.objects.count() == drafts0
    assert not SandboxDraftRequest.objects.get(pk=proof["request_id"]).confirmed_draft_id
    record_property("reconciliation_lookups", book.lookup.call_count)
    record_property("additional_execute_calls", book.execute.call_count - count0)
    record_property("new_drafts_during_retries", SandboxDraft.objects.count() - drafts0)


def test_old_unknown_cannot_be_reissued_or_queried_on_new_consent(store, client, sim):
    m, _, a = store
    m.fixture_outcome = "lost_ack"
    m.save(update_fields=["fixture_outcome"])
    generation1 = activate(client, a)
    key = uuid4()
    old = submit(client, a, generation1, key)
    assert old.status_code == 202
    inactive = change(client, a, generation1, "revoke").json()["revision"]
    for stamp in [generation1, inactive]:
        assert (
            submit(client, a, stamp, key).status_code == 409
            and query(client, a, stamp, old.json()["request_id"]).status_code == 409
        )
    generation3 = activate(client, a)
    assert (
        submit(client, a, generation1, key).status_code == 409
        and query(client, a, generation3, old.json()["request_id"]).status_code == 404
    )
    blocked = submit(client, a, generation3, key)
    assert blocked.status_code == 409 and blocked.json()["error"] == "unresolved_prior_request"
    assert sim.execute.call_count == 1 and sim.lookup.call_count == 0 and SandboxDraft.objects.count() == 1
    fresh = submit(client, a, generation3, uuid4())
    assert fresh.status_code == 202 and fresh.json()["request_id"] != old.json()["request_id"]
    assert (
        query(client, a, generation3, fresh.json()["request_id"]).status_code == 200
        and SandboxDraft.objects.count() == 2
    )


def test_original_endpoints_cannot_bypass_with_missing_stamp_and_survive_revocation(store, org_owner, client, sim):
    from datetime import timedelta

    from django.utils import timezone

    from apps.shopify_blog.models import SandboxSchedule
    from apps.shopify_blog.transport import DraftRejectedError, receive_hidden_draft

    _, t, a = store
    assert client.post(a + "17/bind/").status_code == 409 and client.post(a + "17/drafts/", ARTICLE).status_code == 409
    active = activate(client, a)
    g = submit(client, a, active, uuid4())
    assert g.status_code == 201
    draft = SandboxDraft.objects.get()
    url = a + f"17/drafts/{draft.pk}/"
    assert client.get(url, **rev(active)).status_code == 200
    assert client.post(url + "edit/", {"seo_title": "retained"}, **rev(active)).status_code == 200
    when = (timezone.now() + timedelta(days=4)).strftime("%Y-%m-%dT%H:%M")
    plan = client.post(url + "schedule/", {"local_time": when}, **rev(active))
    assert plan.status_code == 201
    cancel = url + f"schedule/{plan.json()['local_schedule']['id']}/cancel/"
    off = change(client, a, active, "revoke").json()["revision"]
    for stamp in (None, active, off):
        hdr = rev(stamp) if stamp else {}
        assert (
            client.get(url, **hdr).status_code == 409
            and client.post(a + "17/drafts/", ARTICLE, **hdr).status_code == 409
        )
        assert (
            client.post(a + "17/bind/", **hdr).status_code == 409
            and client.post(url + "edit/", {"seo_title": "not saved"}, **hdr).status_code == 409
        )
        assert (
            client.post(url + "schedule/", {"local_time": when}, **hdr).status_code == 409
            and client.post(cancel, **hdr).status_code == 409
        )
    t.refresh_from_db()
    with pytest.raises(DraftRejectedError):
        receive_hidden_draft(t, org_owner, draft.article_input)
    new = activate(client, a)
    assert client.post(cancel, **rev(active)).status_code == 409
    info = client.get(url, **rev(new)).json()
    assert info["editor"]["seo_title"] == "retained" and info["local_schedule"] == plan.json()["local_schedule"]
    assert client.post(cancel, **rev(new)).status_code == 200 and not SandboxSchedule.objects.exists()
    assert SandboxDraft.objects.count() == 1 and sim.execute.call_count == 1


def test_real_csrf_form_controls_and_default_off(store, client, org_owner, settings, sim):
    from django.test import Client

    m, _, a = store
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(org_owner)
    first = strict.get(a + "session/", secure=True)
    assert first.status_code == 200
    good = {"HTTP_X_CSRFTOKEN": strict.cookies["csrftoken"].value, "HTTP_ORIGIN": "https://testserver"}
    start = first.json()["revision"]
    assert strict.post(a + "session/authorize/", secure=True, **rev(start)).status_code == 403
    assert (
        strict.post(
            a + "session/authorize/", {"fixture_outcome": "lost_ack"}, secure=True, **rev(start), **good
        ).status_code
        == 400
    )
    grant = strict.post(a + "session/authorize/", secure=True, **rev(start), **good)
    assert grant.status_code == 200
    cur = grant.json()["revision"]
    assert strict.post(a + "17/bind/", secure=True, **rev(cur), **good).status_code == 200
    assert strict.post(a + "17/drafts/", ARTICLE, secure=True, **rev(cur), **good).status_code == 400
    key = uuid4()
    r = strict.post(a + "17/drafts/", ARTICLE, secure=True, **rev(cur), **good, HTTP_X_SANDBOX_REQUEST_ID=str(key))
    assert r.status_code == 201
    handle = r.json()["request_id"]
    assert query(strict, a, cur, handle).status_code == 403
    assert strict.post(a + f"17/requests/{handle}/reconcile/", secure=True, **rev(cur), **good).status_code == 200
    settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED = False
    assert client.get(a + "session/").status_code == 404
    assert change(client, a, cur, "authorize").status_code == change(client, a, cur, "revoke").status_code == 404
    assert submit(client, a, cur, key).status_code == query(client, a, cur, handle).status_code == 404
    m.refresh_from_db()
    assert m.active and m.generation == 1 and sim.execute.call_count == 1 and not sim.lookup.called


def test_lost_ack_not_in_process_book_before_database_commit(store, client, sim):
    from django.db import transaction

    from apps.shopify_blog.models import SandboxDraftRequest

    m, _, a = store
    m.fixture_outcome = "lost_ack"
    m.save(update_fields=["fixture_outcome"])
    stamp = activate(client, a)
    key = uuid4()
    with transaction.atomic():
        r = submit(client, a, stamp, key)
        assert r.status_code == 202
        op = SandboxDraftRequest.objects.get()
        assert sim.lookup(op) is None
        transaction.set_rollback(True)
    assert not SandboxDraftRequest.objects.exists() and not SandboxDraft.objects.exists() and sim.lookup(op) is None
    assert query(client, a, stamp, r.json()["request_id"]).status_code == 404


def test_receiver_permit_cannot_be_reused_after_no_receipt(store, client, org_owner, sim):
    from apps.shopify_blog.models import SandboxDraftRequest
    from apps.shopify_blog.transport import DraftRejectedError, receive_hidden_draft

    m, t, a = store
    m.fixture_outcome = "no_receipt"
    m.save(update_fields=["fixture_outcome"])
    stamp = activate(client, a)
    assert submit(client, a, stamp, uuid4()).status_code == 202
    op = SandboxDraftRequest.objects.get()
    assert op.attempted
    m.fixture_outcome = "ack"
    m.save(update_fields=["fixture_outcome"])
    article = {
        "blogId": "gid://shopify/Blog/17",
        "author": {"name": "Studio sandbox"},
        "isPublished": False,
        "title": ARTICLE["title"],
        "body": "Tea &amp; linen",
    }
    with pytest.raises(DraftRejectedError):
        receive_hidden_draft(t, org_owner, article, claim=op)
    assert not SandboxDraft.objects.exists() and sim.execute.call_count == 1


def test_neither_protected_target_nor_authority_is_inferred(store, org_owner, client, sim):
    m, t, a = store
    initial = current(client, a)["revision"]
    t.protected_fixture = False
    t.save(update_fields=["protected_fixture"])
    assert change(client, a, initial, "authorize").status_code == 404
    t.protected_fixture = True
    t.save(update_fields=["protected_fixture"])
    r = change(client, a, initial, "authorize")
    assert r.status_code == 200
    stamp = r.json()["revision"]
    assert (
        change(client, a, stamp, "authorize").status_code == 409
        and change(client, a, initial, "revoke").status_code == 409
    )
    assert submit(client, a, stamp, uuid4()).status_code == 404
    assert client.post(a + "17/bind/", **rev(stamp)).status_code == 200
    m.fixture_outcome = "lost_ack"
    m.save(update_fields=["fixture_outcome"])
    unknown = submit(client, a, stamp, uuid4())
    assert unknown.status_code == 202
    t.protected_fixture = False
    t.save(update_fields=["protected_fixture"])
    assert query(client, a, stamp, unknown.json()["request_id"]).status_code == 404 and not sim.lookup.called
    assert (
        change(client, a, stamp, "revoke").status_code == 200
    )  # Revocation works even without a remaining protected target.
    assert not current(client, a)["authorized"]


def test_member_roles_and_archiving_still_block_the_merchant(store, workspace, client, org_owner, sim):
    from django.utils import timezone

    from apps.accounts.models import User
    from apps.members.models import OrgMembership

    m, t, a = store
    writer = User.objects.create_user(email="local-editor@example.test", tos_accepted_at=timezone.now())
    mem = WorkspaceMembership.objects.create(workspace=workspace, user=writer, workspace_role="editor")
    client.force_login(writer)
    m.principal = writer
    m.save(update_fields=["principal"])
    assert client.get(a + "session/").status_code == 403
    OrgMembership.objects.create(organization=workspace.organization, user=writer, org_role="member")
    zero = current(client, a)["revision"]
    assert change(client, a, zero, "authorize").status_code == 403
    mem.workspace_role = "owner"
    mem.save(update_fields=["workspace_role"])
    stamp = activate(client, a)
    mem.workspace_role = "viewer"
    mem.save(update_fields=["workspace_role"])
    assert (
        submit(client, a, stamp, uuid4()).status_code == 403 and change(client, a, stamp, "revoke").status_code == 403
    )
    mem.workspace_role = "owner"
    mem.save(update_fields=["workspace_role"])
    workspace.is_archived = True
    workspace.save(update_fields=["is_archived"])
    assert (
        submit(client, a, stamp, uuid4()).status_code == 404 and change(client, a, stamp, "revoke").status_code == 404
    )
    assert not sim.execute.called and not SandboxDraft.objects.exists()


def test_submit_lookup_revoke_no_publisher_or_queue_writes(store, client, sim, record_property):
    from background_task.models import Task
    from django.db import connection

    from apps.approvals.models import ApprovalAction
    from apps.calendar.models import QueueEntry
    from apps.composer.models import PlatformPost, Post
    from apps.publisher.models import PublishLog
    from apps.social_accounts.models import SocialAccount

    m, _, a = store
    m.fixture_outcome = "lost_ack"
    m.save(update_fields=["fixture_outcome"])
    watched = [Post, PlatformPost, QueueEntry, PublishLog, ApprovalAction, Task, SocialAccount]
    before = {model: model.objects.count() for model in watched}
    writes = []

    def observe(execute, sql, params, many, context):
        if sql.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.extend(model._meta.db_table for model in watched if '"' + model._meta.db_table + '"' in sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observe):
        stamp = activate(client, a)
        key = uuid4()
        initial = submit(client, a, stamp, key)
        assert initial.status_code == 202
        assert query(client, a, stamp, initial.json()["request_id"]).status_code == 200
        assert (
            submit(client, a, stamp, key).status_code == 200 and change(client, a, stamp, "revoke").status_code == 200
        )
    assert not writes and {model: model.objects.count() for model in watched} == before
    record_property("publish_queue_approval_task_account_write_statements", len(writes))
    record_property("simulator_execute_calls", sim.execute.call_count)
    record_property("simulator_queries", sim.lookup.call_count)


@pytest.mark.parametrize("order", ["two_submissions", "revoke_before_submit", "revoke_before_lookup"])
def test_concurrent_requests_fence_at_the_actual_merchant_row(store, client, sim, order, record_property):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import monotonic, sleep

    from django.db import connection, connections
    from django.test import Client

    from apps.shopify_blog.models import SandboxDraftRequest

    m, _, u = store
    if order == "revoke_before_lookup":
        m.fixture_outcome = "lost_ack"
        m.save(update_fields=["fixture_outcome"])
    stamp = activate(client, u)
    key = uuid4()
    handle = None
    if order == "revoke_before_lookup":
        lost = submit(client, u, stamp, key)
        assert lost.status_code == 202
        handle = lost.json()["request_id"]
    held, waiting, release = Event(), Event(), Event()
    backend = {}
    clients = [Client(), Client()]
    for c in clients:
        c.cookies.update(client.cookies)

    def worker(index):
        def gate(execute, sql, params, many, context):
            if index in backend or 'FROM "shopify_blog_sandboxmerchant"' not in sql or "FOR UPDATE" not in sql:
                return execute(sql, params, many, context)
            db = context["connection"].connection
            backend[index] = db.info.backend_pid
            if index == 0:
                value = execute(sql, params, many, context)
                held.set()
                assert release.wait(15)
                return value
            waiting.set()
            return execute(sql, params, many, context)

        try:
            with connections["default"].execute_wrapper(gate):
                if index == 0 and order.startswith("revoke_before_"):
                    r = change(clients[index], u, stamp, "revoke")
                elif index == 1 and order == "revoke_before_lookup":
                    r = query(clients[index], u, stamp, handle)
                else:
                    r = submit(clients[index], u, stamp, key)
                return r.status_code, r.json()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker, 0)
        try:
            assert held.wait(6)
            f2 = pool.submit(worker, 1)
            assert waiting.wait(6)
            observed = False
            until = monotonic() + 5
            with connection.cursor() as cursor:
                while monotonic() < until:
                    cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [backend[0], backend[1]])
                    if cursor.fetchone()[0]:
                        observed = True
                        break
                    sleep(0.02)
            assert observed and backend[0] != backend[1]
        finally:
            release.set()
        first = f1.result(timeout=10)
        second = f2.result(timeout=10)
    if order == "two_submissions":
        assert (first[0], second[0]) == (201, 200) and first[1] == second[1]
        assert sim.execute.call_count == SandboxDraftRequest.objects.count() == SandboxDraft.objects.count() == 1
    else:
        expected = 1 if order == "revoke_before_lookup" else 0
        assert (first[0], second[0]) == (200, 409) and second[1]["error"] == "stale_merchant_revision"
        assert sim.execute.call_count == SandboxDraftRequest.objects.count() == SandboxDraft.objects.count() == expected
    assert sim.lookup.call_count == 0
    record_property("pg_blocking_edge_seen", "true")
    record_property("first_http", first[0])
    record_property("waiting_http", second[0])
    record_property("sim_execute", sim.execute.call_count)
    record_property("sim_lookup", sim.lookup.call_count)


def test_workspace_move_does_not_transfer_existing_merchant_consent(store, workspace, client, org_owner, sim):
    from apps.members.models import OrgMembership
    from apps.organizations.models import Organization
    from apps.shopify_blog.models import SandboxDraftRequest

    merchant, _, u = store
    stamp = activate(client, u)
    key = uuid4()
    created = submit(client, u, stamp, key)
    assert created.status_code == 201
    new_org = Organization.objects.create(name="Second tenant with the same operator")
    OrgMembership.objects.create(user=org_owner, organization=new_org, org_role="owner")
    # Only the disposable fixture moves. The acting member is valid on BOTH sides.
    Workspace.objects.filter(pk=workspace.pk).update(organization=new_org)
    assert client.get(u + "session/").status_code == 404
    assert (
        submit(client, u, stamp, key).status_code
        == query(client, u, stamp, created.json()["request_id"]).status_code
        == 404
    )
    assert (
        client.post(u + "17/drafts/", ARTICLE).status_code == 404
        and change(client, u, stamp, "revoke").status_code == 404
    )
    assert client.get(u + f"17/drafts/{created.json()['id']}/", **rev(stamp)).status_code == 404
    merchant.refresh_from_db()
    assert merchant.generation == 1 and merchant.organization_id != new_org.pk and merchant.active
    assert (
        SandboxDraftRequest.objects.count() == SandboxDraft.objects.count() == sim.execute.call_count == 1
        and not sim.lookup.called
    )


def _cold_actor(data):
    import os
    from unittest.mock import patch

    from django.contrib.auth import get_user_model
    from django.db import connection
    from django.test import Client

    from apps.shopify_blog import lifecycle

    # A single-threaded test interpreter, before opening the test DB. The forked probe only inspects a synthetic marker.
    assert connection.connection is None
    book = lifecycle.simulator
    book.receipts[("fixture",)] = uuid4()
    pid = os.fork()
    if pid == 0:
        os._exit(0 if not book.receipts else 3)
    _, status = os.waitpid(pid, 0)
    fork_exit = os.waitstatus_to_exitcode(status)
    assert fork_exit == 0 and book.receipts.pop(("fixture",))
    with connection.cursor() as cursor:
        cursor.execute("select current_database(),current_setting('data_directory'),inet_server_addr() is null")
        assert list(cursor.fetchone()) == data["identity"]
    c = Client()
    c.force_login(get_user_model().objects.get(pk=data["actor"]))
    with patch.object(lifecycle, "simulator", wraps=lifecycle.simulator) as book:
        first = submit(c, data["url"], data["revision"], data["key"])
        second = query(c, data["url"], data["revision"], data["handle"])
        assert (
            first.json()
            == second.json()
            == {"mode": "synthetic", "state": "outcome_unknown", "request_id": data["handle"]}
        )
        return {
            "http": [first.status_code, second.status_code],
            "queries": book.lookup.call_count,
            "executions": book.execute.call_count,
            "forked_empty_book_exit": fork_exit,
            "drafts": SandboxDraft.objects.count(),
        }


def test_fresh_python_process_queries_same_database_but_cannot_recover_another_process_receipt(
    store, client, org_owner, sim, record_property
):
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    from django.db import connection

    if os.environ.get("SB3_DISPOSABLE_UNIX_PG") != "1":
        pytest.skip("fresh-process probe requires explicit disposable Unix-socket PostgreSQL")
    cfg = connection.settings_dict
    assert cfg["NAME"].startswith("test_") and Path(cfg["HOST"]).is_absolute() and not cfg["PASSWORD"]
    with connection.cursor() as cursor:
        cursor.execute("select current_database(),current_setting('data_directory'),inet_server_addr() is null")
        identity = list(cursor.fetchone())
        assert identity[0] == cfg["NAME"] and identity[2] is True
    m, _, u = store
    m.fixture_outcome = "lost_ack"
    m.save(update_fields=["fixture_outcome"])
    stamp = activate(client, u)
    key = uuid4()
    result = submit(client, u, stamp, key)
    assert result.status_code == 202
    handle = result.json()["request_id"]
    info = {
        "paths": sys.path,
        "test_path": str(Path(__file__).resolve()),
        "identity": identity,
        "actor": str(org_owner.pk),
        "url": u,
        "revision": stamp,
        "key": str(key),
        "handle": handle,
    }
    boot = """import json,runpy,sys
x=json.load(sys.stdin);sys.path[:0]=x['paths']
from django.conf import settings
settings.DATABASES['default']['NAME']=x['identity'][0]
settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED=True
import django;django.setup()
fn=runpy.run_path(x['test_path'])['_cold_actor'];print(json.dumps(fn(x)))
"""
    child_env = {
        "PATH": os.defpath,
        "TMPDIR": os.environ["TMPDIR"],
        "HOME": os.environ["HOME"],
        "PYTHONDONTWRITEBYTECODE": "1",
        "DJANGO_SETTINGS_MODULE": "config.settings.test",
        "STORAGE_BACKEND": "local",
        "DB_HOST": cfg["HOST"],
        "DB_PORT": str(cfg["PORT"]),
        "DB_USER": cfg["USER"],
        "DB_PASSWORD": "",
        "PGCONNECT_TIMEOUT": "4",
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", boot],
        env=child_env,
        input=json.dumps(info),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr[-1000:]
    cold = json.loads(proc.stdout)
    assert cold == {"http": [202, 202], "queries": 2, "executions": 0, "drafts": 1, "forked_empty_book_exit": 0}
    assert query(client, u, stamp, handle).status_code == 200 and sim.execute.call_count == sim.lookup.call_count == 1
    record_property("fresh_interpreter_exit", proc.returncode)
    record_property("forked_empty_book_exit", cold["forked_empty_book_exit"])
    record_property("cold_lookup_count", cold["queries"])
    record_property("cold_execute_count", cold["executions"])
    record_property("warm_process_lookup_http", 200)


def test_two_unknowns_same_blog_key_and_content_never_reconcile_each_other(
    store, workspace, org_owner, client, sim, record_property
):
    from apps.shopify_blog.models import SandboxDraftRequest

    ma, _, a = store
    ma.fixture_outcome = "lost_ack"
    ma.save(update_fields=["fixture_outcome"])
    _, _, b = setup_shop(workspace, org_owner, "cotton", behavior="no_receipt")
    ra = activate(client, a)
    rb = activate(client, b)
    key = uuid4()
    first = submit(client, a, ra, key)
    other = submit(client, b, rb, key)
    assert first.status_code == other.status_code == 202
    ha, hb = (r.json()["request_id"] for r in (first, other))
    assert ha != hb
    assert query(client, b, rb, ha).status_code == query(client, a, ra, hb).status_code == 404
    assert sim.lookup.call_count == 0
    assert query(client, b, rb, hb).status_code == 202 and submit(client, b, rb, key).status_code == 202
    assert change(client, b, rb, "revoke").status_code == 200
    rb2 = activate(client, b)
    assert query(client, b, rb2, hb).status_code == 404 and submit(client, b, rb2, key).status_code == 409
    confirmed = query(client, a, ra, ha)
    assert confirmed.status_code == 200
    assert str(SandboxDraft.objects.get().pk) == confirmed.json()["id"]
    assert SandboxDraftRequest.objects.get(pk=hb).confirmed_draft_id is None
    assert sim.execute.call_count == 2 and sim.lookup.call_count == 3
    record_property("independent_initial_submissions", 2)
    record_property("cross_shop_queries_reaching_simulator", 0)
    record_property("committed_hidden_drafts", SandboxDraft.objects.count())
    record_property("second_shop_after_reauth_old_request_http", 404)
