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
HELD = frozenset({"on_hold"})


class ReviewChangedError(Exception):
    """The submitted control no longer describes its entire eligible bundle."""


@dataclass(frozen=True)
class ReviewedBundle:
    post: Post
    children: tuple[PlatformPost, ...]


def _version(post, children, reviewer_id):
    # Bind filter inputs as well as row identities: changing the tag, date, author,
    # destination or review stage must not turn a previously visible choice into
    # a decision about a different scope. QuerySet.update need not advance clocks.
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
            )
            for pp in children
        ),
    )
    return salted_hmac(
        "approvals.reviewed-bundle", json.dumps(state, default=str, sort_keys=True), algorithm="sha256"
    ).hexdigest()


def prepare_review_control(post, reviewer_id):
    """Only issue a proof when *every* eligible child is inside the rendered filter."""
    children = post.platform_posts.all()  # prefetched with in_approval_scope
    pending = [pp for pp in children if pp.status in PENDING]
    held = [pp for pp in children if pp.status in HELD]
    post.is_actionable = bool(pending) and all(pp.in_approval_scope for pp in pending)
    post.is_resumable = not post.is_actionable and post.status == "on_hold" and all(pp.in_approval_scope for pp in held)
    if post.is_actionable or post.is_resumable:
        post.review_version = _version(post, pending if post.is_actionable else held, reviewer_id)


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
            if not group or not constant_time_compare(expected[str(post.pk)], _version(post, group, reviewer_id)):
                raise ReviewChangedError
            bundles.append(ReviewedBundle(post, group))
        yield bundles
