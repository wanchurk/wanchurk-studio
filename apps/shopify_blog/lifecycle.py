"""Local merchant revisions, request reservations and a bounded, process-local receipt book."""

import os
from collections import OrderedDict
from functools import wraps
from threading import Lock
from uuid import UUID

from django.db import transaction
from django.http import Http404, JsonResponse

from .models import SandboxBlogTarget, SandboxDraft, SandboxDraftRequest, SandboxMerchant
from .transport import fingerprint, receive_hidden_draft

REVISION = "X-Sandbox-Revision"
REQUEST_ID = "X-Sandbox-Request-Id"


def refused(reason, status=409):
    return JsonResponse({"mode": "synthetic", "error": reason}, status=status)


def guard(view, *, session_control):
    @wraps(view)
    def scoped(request, workspace, **kwargs):
        if "shop" not in kwargs:
            return view(request, workspace, **kwargs)
        # Grant changes and every managed write take the same shop row first. No worker, callback or remote lock.
        with transaction.atomic():
            rows = SandboxMerchant.objects.filter(workspace=workspace, shop=kwargs["shop"])
            merchant = (rows.select_for_update() if request.method == "POST" else rows).first()
            revision = request.headers.get(REVISION)
            if merchant is None:
                # Strictly preserve *unversioned*, unenrolled first/second-batch fixtures, not a fallback for retries.
                if session_control or revision is not None or REQUEST_ID in request.headers:
                    raise Http404
            else:
                if merchant.organization_id != workspace.organization_id or merchant.principal_id != request.user.pk:
                    raise Http404
                if not session_control:
                    if revision != merchant.revision:
                        return refused("stale_merchant_revision")
                    if not merchant.active:
                        return refused("merchant_not_authorized")
            request.sandbox_merchant = merchant
            return view(request, workspace, **kwargs)

    return scoped


def session_data(merchant):
    return {
        "mode": "synthetic",
        "authorized": merchant.active,
        "generation": merchant.generation,
        "revision": merchant.revision,
    }


def transition(request, merchant, *, active):
    if request.headers.get(REVISION) != merchant.revision:
        return refused("stale_merchant_revision")
    if merchant.active == active:
        return refused("no_state_transition")
    if (
        active
        and not SandboxBlogTarget.objects.filter(
            workspace_id=merchant.workspace_id, shop=merchant.shop, protected_fixture=True
        ).exists()
    ):
        raise Http404
    # Revoke remains possible if the last blog lost its protection or binding. Never delete drafts or reset the counter.
    merchant.generation += 1
    merchant.active = active
    merchant.save(update_fields=["active", "generation"])
    return JsonResponse(session_data(merchant))


class ProcessSimulator:
    """Only missing acknowledgements need memory. A miss (including restart/eviction) is never permission to execute."""

    def __init__(self, capacity=256):
        self.capacity = capacity
        self._start_empty()

    def _start_empty(self):
        self.receipts = OrderedDict()
        self.lock = Lock()

    def _key(self, op):
        return (op.merchant_id, op.generation, op.target_id, op.author_id, op.pk)

    def execute(self, op, merchant, target, author, article):
        # Faults are provisioned by the fixture, never selected by an HTTP parameter.
        behavior = merchant.fixture_outcome
        if behavior not in SandboxMerchant.Outcome.values:
            raise ValueError("unknown simulator fixture mode")
        draft = receive_hidden_draft(target, author, article, claim=op)
        if draft is None:
            return None
        if behavior == SandboxMerchant.Outcome.ACK:
            return draft.pk
        key, draft_id = self._key(op), draft.pk

        def remember():
            with self.lock:
                self.receipts[key] = draft_id
                if len(self.receipts) > self.capacity:
                    self.receipts.popitem(last=False)

        # No memory-only receipt for a rolled-back draft. No notification or network work is scheduled.
        transaction.on_commit(remember)
        return None

    def lookup(self, op):
        with self.lock:
            return self.receipts.get(self._key(op))


simulator = ProcessSimulator()
# A host that forks must not inherit receipts (or a lock held by a vanished thread). This starts no process.
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=simulator._start_empty)


def answer(op, reference, *, created=False):
    doc = {"mode": "synthetic", "request_id": str(op.pk)}
    if reference is None:
        return JsonResponse({**doc, "state": "outcome_unknown"}, status=202)
    if not op.confirmed_draft_id:
        # Validate only the exact receipt named by the simulator. Never look up an outcome by title, count or origin.
        draft = SandboxDraft.objects.filter(
            pk=reference, target_id=op.target_id, author_id=op.author_id, origin_request_id=op.pk
        ).first()
        if draft is None or fingerprint(draft.article_input) != op.payload_sha256:
            return JsonResponse({**doc, "state": "outcome_unknown"}, status=202)
        op.confirmed_draft_id = reference
        op.save(update_fields=["confirmed_draft_id"])
    return JsonResponse({**doc, "state": "hidden_draft", "id": str(reference)}, status=201 if created else 200)


def inquiry(op):
    if op.confirmed_draft_id:
        return answer(op, op.confirmed_draft_id)
    return answer(op, simulator.lookup(op))


@transaction.atomic
def submit(request, target, article):
    merchant = request.sandbox_merchant
    raw = request.headers.get(REQUEST_ID, "")
    try:
        key = UUID(raw)
    except ValueError:
        return refused("request_id_required", 400)
    if str(key) != raw:
        return refused("invalid_request_id", 400)
    digest = fingerprint(article)
    # The surrounding transaction holds the merchant row throughout reserve, simulate and acknowledge.
    rows = SandboxDraftRequest.objects.filter(merchant=merchant, client_key=key)
    op = rows.filter(generation=merchant.generation).first()
    if op is not None:
        if op.target_id != target.pk or op.author_id != request.user.pk or op.payload_sha256 != digest:
            return refused("request_id_conflict")
        return inquiry(op)
    if rows.filter(confirmed_draft_id__isnull=True).exists():
        # Do not turn an unresolved old operation into a new submission by swapping its revision.
        return refused("unresolved_prior_request")
    op = SandboxDraftRequest.objects.create(
        merchant=merchant,
        generation=merchant.generation,
        client_key=key,
        target=target,
        author=request.user,
        payload_sha256=digest,
    )
    return answer(op, simulator.execute(op, merchant, target, request.user, article), created=True)
