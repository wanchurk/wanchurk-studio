"""The local operator's receipt import API. No gateway, payout or task dispatch."""

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.member_finance.history import attribute_charges, check_chronology, check_refunds
from apps.member_finance.models import Receipt, ReferralRate
from apps.member_finance.reporting import finance_summary as finance_summary
from apps.member_finance.source import Entry, LedgerError, parse
from apps.platform_ops.access import IMPORT_VERIFIED_RECEIPTS, MANAGE_REFERRAL_RATE, VIEW_OPERATIONS, allowed


class DirectoryReconciliationError(LedgerError):
    """The statement contains an address outside the clerk's observable business records."""

    def __init__(self):
        super().__init__(
            "Have an operator with both receipt import and directory access review this file. Nothing was recorded."
        )


@dataclass(frozen=True)
class ImportResult:
    created: int
    duplicates: int
    identity_digest: str


def _lock_writers() -> None:
    # Operator batches are bounded and infrequent. One transaction-scoped writer
    # lock covers global source-ID collisions between *different* members and later
    # rate edits. Ordinary reads/preview don't take it and do not wait for it.
    with connection.cursor() as cursor:
        cursor.execute("LOCK TABLE member_finance_receipt IN SHARE ROW EXCLUSIVE MODE")


def _accounts(
    entries: list[Entry], originals: set[UUID], *, lock: bool, business_only: bool = False
) -> tuple[dict[str, UUID], dict[UUID, datetime]]:
    # Match both sides with PostgreSQL's same case mapping, not Python casefold.
    # NO KEY UPDATE serializes member history in a stable order, while allowing
    # harmless concurrent foreign-key references to a member (e.g. audit actor).
    sql = """
        SELECT src.email, u.id, u.created_at FROM accounts_user AS u
        JOIN (
            SELECT email, NULL::uuid AS id FROM unnest(%s::text[]) AS requested(email)
            UNION ALL SELECT NULL, id FROM unnest(%s::uuid[]) AS originals(id)
        ) AS src ON u.id = src.id OR UPPER(u.email) = UPPER(src.email)
    """
    if business_only:
        # Restrict each requested address to the clerk's existing business records. If a visible
        # address is ambiguous, still return all its matches for the uniqueness check below.
        sql += """
            WHERE src.email IS NULL OR EXISTS (
                SELECT 1 FROM accounts_user visible WHERE UPPER(visible.email) = UPPER(src.email) AND (
                    EXISTS (SELECT 1 FROM member_finance_receipt r WHERE r.member_id = visible.id) OR
                    EXISTS (SELECT 1 FROM referrals_referral f WHERE f.member_id = visible.id OR f.referrer_id = visible.id)
                )
            )
        """
    sql += " ORDER BY u.id"
    if lock:
        sql += " FOR NO KEY UPDATE OF u"
    matches: dict[str, list[UUID]] = defaultdict(list)
    registered_at: dict[UUID, datetime] = {}
    with connection.cursor() as cursor:
        cursor.execute(sql, [sorted({entry.email for entry in entries if entry.email}), sorted(originals)])
        for email, member_id, created_at in cursor.fetchall():
            if email is not None:
                matches[email].append(member_id)
                registered_at[member_id] = created_at
    if business_only and any(entry.email and not matches[entry.email] for entry in entries):
        # Do not distinguish a private direct signup from an unregistered address.
        raise DirectoryReconciliationError()
    for entry in entries:
        if not entry.email:
            continue
        if not matches[entry.email]:
            raise entry.error("unknown member_email.")
        if len(matches[entry.email]) != 1:
            raise entry.error("ambiguous member_email; correct the account records before importing.")
    return {email: ids[0] for email, ids in matches.items()}, registered_at


def _check_actor(actor, permission: str | None = None) -> User:
    if not isinstance(actor, User) or actor._state.adding or actor.pk is None:
        raise LedgerError("An existing audit actor is required.")
    current = (
        User.objects.select_for_update(no_key=True)
        .only("is_active", "is_staff", "is_superuser", "tos_accepted_at")
        .filter(pk=actor.pk)
        .first()
    )
    if current is None:
        raise LedgerError("An existing audit actor is required.")
    if permission and (
        not current.tos_accepted_at or not allowed(current, VIEW_OPERATIONS) or not allowed(current, permission)
    ):
        raise PermissionDenied
    return current


def _identity(receipt: Receipt) -> tuple:
    return (
        receipt.member_subject_id,
        receipt.kind,
        receipt.amount,
        receipt.currency,
        receipt.paid_at,
        receipt.original_transaction_id,
    )


def _identity_digest(bindings: set[tuple[str, UUID]]) -> str:
    # IDs contain no NULs, UUIDs are fixed-width; repeated rows and new/duplicate
    # counts have no bearing on the mapping the operator actually reviewed.
    digest = hashlib.sha256(b"member-finance/source-subject/v1\x00")
    for tx, member in sorted(bindings):
        digest.update(tx.encode("ascii") + b"\x00" + member.bytes)
    return digest.hexdigest()


def _import(
    entries: list[Entry],
    actor: User | None,
    *,
    apply: bool,
    expected_identity_digest: str | None = None,
    business_only: bool = False,
    console_write: bool = False,
) -> ImportResult:
    if apply:
        _lock_writers()
        if console_write:
            current = _check_actor(actor, IMPORT_VERIFIED_RECEIPTS)
            business_only = not current.has_perm("accounts.view_user")
        elif actor is not None:
            _check_actor(actor)
    keys = {entry.tx for entry in entries} | {entry.original for entry in entries if entry.original}
    known = Receipt.objects.in_bulk(keys, field_name="transaction_id")
    originals = {
        old.member_id
        for entry in entries
        if not entry.email and (old := known.get(entry.original)) is not None and old.member_id is not None
    }
    accounts, registered_at = _accounts(entries, originals, lock=apply, business_only=business_only)
    # A blank refund points to the original subject, never to an email tombstone.
    charges = {entry.tx: accounts[entry.email] for entry in entries if entry.kind != Receipt.Kind.REFUND}
    new: dict[str, Receipt] = {}
    sources: dict[str, Entry] = {}
    bindings: set[tuple[str, UUID]] = set()
    duplicates = 0
    for entry in entries:
        live: UUID | None
        if entry.email:
            subject = live = accounts[entry.email]
        elif (old := known.get(entry.original)) is not None and old.kind != Receipt.Kind.REFUND:
            subject, live = old.member_subject_id, old.member_id
        elif entry.original in charges:
            subject = live = charges[entry.original]
        else:
            raise entry.error("a refund without member_email must identify its verified original payment.")
        entry.check_subject(subject)
        bindings.add((entry.tx, subject))
        row = Receipt(
            transaction_id=entry.tx,
            member_id=live,
            member_subject_id=subject,
            kind=entry.kind,
            amount=entry.amount,
            currency=entry.currency,
            paid_at=entry.paid_at,
            original_transaction_id=entry.original or None,
            imported_by=actor,
            imported_by_subject_id=actor.pk if actor is not None else None,
        )
        previous = known.get(entry.tx) or new.get(entry.tx)
        if previous is not None:
            if _identity(previous) != _identity(row):
                raise entry.error("transaction_id conflicts with different source data.")
            duplicates += 1
        else:
            if entry.kind != Receipt.Kind.REFUND and entry.paid_at < registered_at[subject]:
                raise entry.error(
                    "payment predates this account's registration; reconcile the original member before importing."
                )
            new[entry.tx] = row
            sources[entry.tx] = entry
    digest = _identity_digest(bindings)
    if expected_identity_digest is not None and expected_identity_digest != digest:
        raise LedgerError("The reviewed transaction-to-member mapping changed. Preview the file again.")
    check_chronology(new, sources)
    attribute_charges(new)
    check_refunds(new, known, sources)
    if apply:
        Receipt.objects.bulk_create(list(new.values()))
    return ImportResult(len(new), duplicates, digest)


def preview_import(payload: bytes, *, business_only: bool = False) -> ImportResult:
    return _import(parse(payload), None, apply=False, business_only=business_only)


def apply_import(
    payload: bytes, actor: User | None, *, expected_identity_digest: str | None = None, console_write: bool = False
) -> ImportResult:
    entries = parse(payload)
    with transaction.atomic():
        return _import(
            entries, actor, apply=True, expected_identity_digest=expected_identity_digest, console_write=console_write
        )


def _percent(value) -> Decimal:
    if (
        isinstance(value, str)
        and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", value)
        or type(value) is int
        and 0 <= value <= 100
    ):
        value = Decimal(value)
    if (
        not isinstance(value, Decimal)
        or not value.is_finite()
        or value.as_tuple().exponent not in (0, -1, -2)
        or not 0 <= value <= 100
    ):
        raise LedgerError("Rate must be a decimal percentage from 0 to 100 with at most two fractional digits.")
    return value.quantize(Decimal("0.01"))


def set_rate(percent, effective_at: datetime, actor: User, *, console_write: bool = False) -> ReferralRate:
    value = _percent(percent)
    try:
        if not isinstance(effective_at, datetime) or timezone.is_naive(effective_at):
            raise ValueError
        when = effective_at.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise LedgerError("Rate effective_at requires an explicit UTC offset.") from exc
    if when > timezone.now():
        raise LedgerError("Rate effective_at cannot be in the future.")
    try:
        with transaction.atomic():
            _lock_writers()
            _check_actor(actor, MANAGE_REFERRAL_RATE if console_write else None)
            return ReferralRate.objects.create(percent=value, effective_at=when, actor=actor, actor_subject_id=actor.pk)
    except IntegrityError as exc:
        # The database also enforces the interval rule on writes outside this API.
        name = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
        if name == "finance_rate_instant":
            raise LedgerError("A rate version already exists at this effective time.") from exc
        if name == "finance_no_rerate":
            raise LedgerError("This rate would rewrite the version of an already accrued first payment.") from exc
        raise
