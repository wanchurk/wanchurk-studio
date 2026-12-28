"""In-process Shopify Blog simulator. The only operation it can accept is a private draft."""

import hashlib
import json

from django.conf import settings
from django.db import transaction

from .models import SandboxBlogTarget, SandboxDraft, SandboxDraftRequest, SandboxMerchant


class DraftRejectedError(ValueError):
    """The local fixture did not accept this envelope; nothing was recorded."""


def fingerprint(article):
    return hashlib.sha256(
        json.dumps(article, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()


@transaction.atomic
def receive_hidden_draft(target, author, article, *, claim=None):
    # Recheck the address at the receiving end, not just on the calling form.
    # Never infer a store from a bare blog ID: two stores may use the same number.
    if not settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED:
        raise DraftRejectedError
    # A local bind is not merchant consent. Even an old unversioned caller cannot write an enrolled shop.
    merchant = (
        SandboxMerchant.objects.select_for_update().filter(workspace_id=target.workspace_id, shop=target.shop).first()
    )
    if merchant is not None:
        if claim is None or not merchant.active or merchant.principal_id != author.pk:
            raise DraftRejectedError
    elif claim is not None:
        raise DraftRejectedError
    receiver = (
        SandboxBlogTarget.objects.select_for_update()
        .filter(
            pk=target.pk,
            workspace_id=target.workspace_id,
            shop=target.shop,
            blog_id=target.blog_id,
            protected_fixture=True,
            bound=True,
            **({"workspace__organization_id": merchant.organization_id} if merchant is not None else {}),
        )
        .first()
    )
    if (
        receiver is None
        or set(article) != {"blogId", "author", "title", "body", "isPublished"}
        or article["blogId"] != f"gid://shopify/Blog/{receiver.blog_id}"
        or article["isPublished"] is not False
    ):
        raise DraftRejectedError
    if claim is not None:
        # Every simulated outcome, including no receipt, consumes the durable permit exactly once.
        taken = SandboxDraftRequest.objects.filter(
            pk=claim.pk,
            target=receiver,
            author=author,
            merchant=merchant,
            generation=merchant.generation,
            payload_sha256=fingerprint(article),
            attempted=False,
            confirmed_draft_id__isnull=True,
        ).update(attempted=True)
        if taken != 1:
            raise DraftRejectedError
        if merchant.fixture_outcome == SandboxMerchant.Outcome.NO_RECEIPT:
            return None
    return SandboxDraft.objects.create(target=receiver, author=author, article_input=article, origin_request=claim)
