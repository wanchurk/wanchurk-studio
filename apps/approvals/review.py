"""The exact eligible bundle behind a Publishing Approvals control."""

import json
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID

from django.db import transaction
from django.utils.crypto import constant_time_compare, salted_hmac

from apps.composer.models import PlatformPost, Post
from apps.social_accounts.models import SocialAccount

PENDING = frozenset({"pending_review", "pending_client"})
CLIENT_PENDING = frozenset({"pending_client"})
INTERNAL_PENDING = frozenset({"pending_review"})
HELD = frozenset({"on_hold"})


class ReviewChangedError(Exception):
    """The submitted control no longer describes its entire eligible bundle."""


@dataclass(frozen=True)
class ReviewedBundle:
    post: Post
    children: tuple[PlatformPost, ...]


def review_covers(post, children):
    from apps.media_library.services import cover_assets

    return {pp.pk: cover_assets(post.workspace, pp.platform_extra) for pp in children if pp.platform_extra}


def _version(post, children, reviewer_id, *, covers=None):
    # Bind filter inputs as well as row identities: changing the tag, date, author,
    # destination or review stage must not turn a previously visible choice into
    # a decision about a different scope. QuerySet.update need not advance clocks.
    if covers is None:
        covers = review_covers(post, children)
    state = (
        reviewer_id,
        post.workspace_id,
        post.pk,
        post.author_id,
        post.category_id,
        post.tags,
        post.scheduled_at,
        post.proposed_publish_at,
        post.title,
        post.caption,
        post.first_comment,
        post.updated_at,
        # A stable library ID is not a stable file. Bind the ordered versions
        # the reviewer saw, including the original file on unversioned assets.
        [
            (
                link.pk,
                link.position,
                link.alt_text,
                link.platform_overrides,
                link.media_asset_id,
                link.media_asset.current_version_id,
                link.media_asset.file.name,
                link.media_asset.processing_status,
            )
            for link in sorted(post.media_attachments.all(), key=lambda row: (row.position, row.pk))
        ],
        sorted(
            (
                pp.pk,
                pp.status,
                pp.scheduled_at,
                pp.updated_at,
                pp.social_account_id,
                pp.social_account.workspace_id,
                pp.social_account.platform,
                pp.social_account.account_platform_id,
                pp.platform_specific_title,
                pp.platform_specific_caption,
                pp.platform_specific_first_comment,
                pp.platform_specific_media,
                pp.platform_extra,
                sorted(
                    (
                        field,
                        (item.pk, item.current_version_id, item.file.name, item.processing_status) if item else None,
                    )
                    for field, item in covers.get(pp.pk, {}).items()
                ),
            )
            for pp in children
        ),
    )
    return salted_hmac(
        "approvals.reviewed-bundle", json.dumps(state, default=str, sort_keys=True), algorithm="sha256"
    ).hexdigest()


def decision_stages(workspace, *, is_client):
    if is_client:
        return CLIENT_PENDING
    if workspace.approval_workflow_mode == "required_internal_and_client":
        return INTERNAL_PENDING
    return PENDING


def prepare_review_control(post, reviewer_id, *, is_client=False, workspace=None):
    """Only issue a proof when *every* eligible child is inside the rendered filter."""
    children = post.platform_posts.all()  # prefetched with in_approval_scope
    stages = decision_stages(workspace or post.workspace, is_client=is_client)
    pending = [pp for pp in children if pp.status in stages]
    held = [pp for pp in children if pp.status in HELD]
    post.is_actionable = bool(pending) and all(pp.in_approval_scope for pp in pending)
    post.is_resumable = (
        bool(held)
        and not is_client
        and not post.is_actionable
        and post.status == "on_hold"
        and all(pp.in_approval_scope for pp in held)
    )
    if post.is_actionable or post.is_resumable:
        rows = pending if post.is_actionable else held
        if stages == INTERNAL_PENDING:
            post.review_row_ids = {pp.pk for pp in rows}
        post.review_covers = review_covers(post, rows)
        if any(None in group.values() for group in post.review_covers.values()):
            post.is_actionable = post.is_resumable = False
            return
        post.review_version = _version(post, rows, reviewer_id, covers=post.review_covers)


def client_review_rows(post):
    """Match the client control, never an internal-only review or a draft."""
    rows = list(post.platform_posts.all())
    for status in ("pending_client", "on_hold", "approved"):
        group = [pp for pp in rows if pp.status == status]
        if group:
            return group
    return []


def client_review_proof(post, reviewer_id):
    group = client_review_rows(post)
    post.review_covers = review_covers(post, group)
    if any(None in current.values() for current in post.review_covers.values()):
        return ""
    return _version(post, group, reviewer_id, covers=post.review_covers) if group else ""


def _expected(post_ids, proofs):
    expected = {}
    try:
        for proof in proofs:
            post_id, version = proof.split(":")
            if str(UUID(post_id)) != post_id or post_id in expected or not version:
                raise ReviewChangedError
            expected[post_id] = version
    except ValueError as exc:
        raise ReviewChangedError from exc
    if not expected or len(post_ids) != len(expected) or set(post_ids) != expected.keys():
        raise ReviewChangedError
    return expected


@contextmanager
def locked_bundles(workspace, reviewer_id, post_ids, proofs, *, states=PENDING):
    """Validate the whole selection before yielding any targets, holding locks through the decisions."""
    expected = _expected(post_ids, proofs)
    with transaction.atomic():
        # Parent FOR UPDATE (not NO KEY UPDATE) serializes membership changes via
        # the child FK. Lock even nonpending children: any one could become pending.
        posts = list(Post.objects.filter(workspace=workspace, pk__in=expected).order_by("pk").select_for_update())
        if len(posts) != len(expected):
            raise ReviewChangedError
        children = PlatformPost.objects.filter(post_id__in=expected).order_by("pk").select_for_update()
        targets = [pp for pp in children if pp.status in states]
        accounts = {
            acct.pk: acct
            for acct in SocialAccount.objects.filter(
                pk__in={pp.social_account_id for pp in targets}, workspace=workspace
            )
            .only("id", "workspace_id", "platform", "account_platform_id")
            .order_by("pk")
            .select_for_update(no_key=True)
        }
        grouped = defaultdict(list)
        for pp in targets:
            if pp.social_account_id not in accounts:
                raise ReviewChangedError
            pp.social_account = accounts[pp.social_account_id]
            grouped[pp.post_id].append(pp)
        bundles = []
        for post in posts:
            group = tuple(grouped[post.pk])
            covers = review_covers(post, group)
            if (
                not group
                or any(None in current.values() for current in covers.values())
                or not constant_time_compare(expected[str(post.pk)], _version(post, group, reviewer_id, covers=covers))
            ):
                raise ReviewChangedError
            bundles.append(ReviewedBundle(post, group))
        yield bundles
