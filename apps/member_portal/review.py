"""Stateless confirmation binds an already-inspected file to the current operator."""

import hashlib
from decimal import Decimal
from uuid import UUID

from django.core import signing

from apps.member_finance.source import parse

SALT = "member_portal.verified_receipt_review.v1"
REVIEW_SECONDS = 15 * 60


def _fingerprint(actor_id: UUID | str, raw: bytes) -> list[str]:
    return [str(actor_id), hashlib.sha256(raw).hexdigest()]


def issue_review(actor_id: UUID | str, raw: bytes, identity_digest: str) -> str:
    # Hashes bind both file bytes and resolved accounts without putting member data in HTML.
    return signing.dumps([_fingerprint(actor_id, raw), identity_digest], salt=SALT)


def validate_review(ticket: str, actor_id: UUID | str, raw: bytes) -> str:
    reviewed = signing.loads(ticket, salt=SALT, max_age=REVIEW_SECONDS)
    if (
        not isinstance(reviewed, list)
        or len(reviewed) != 2
        or not isinstance(reviewed[1], str)
        or reviewed[0] != _fingerprint(actor_id, raw)
    ):
        raise signing.BadSignature("The operator or the reviewed file changed.")
    return reviewed[1]


def file_totals(raw: bytes) -> list[dict[str, str | Decimal]]:
    """Display-only reconciliation of a file already accepted by the ledger validator."""
    totals: dict[str, dict[str, Decimal]] = {}
    for entry in parse(raw):
        group = totals.setdefault(entry.currency, {k: Decimal(0) for k in ("first_payment", "renewal", "refund")})
        group[entry.kind] += entry.amount
    return [{"currency": unit, **totals[unit]} for unit in sorted(totals)]
