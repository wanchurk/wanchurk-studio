"""Bounded, fail-closed grammar for offline verified-receipt files."""

import csv
import io
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from apps.member_finance.models import Receipt

HEADER = ("transaction_id", "member_email", "kind", "amount", "currency", "paid_at", "original_transaction_id")
# Exported rows cannot silently become ordinary email-based rows if their
# header is replaced: the member reference is not a deliverable address.
BOUND_HEADER = (HEADER[0], "member_reference", *HEADER[2:])
MAX_BYTES = 256 * 1024
MAX_ROWS = 500
SOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,127}")
AMOUNT = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,2})?")
TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


class LedgerError(ValueError):
    """The supplied data cannot be accepted as verified ledger history."""


@dataclass(frozen=True)
class Entry:
    row: int
    tx: str
    email: str
    kind: str
    amount: Decimal
    currency: str
    paid_at: datetime
    original: str
    subject_proof: str = ""

    def proof_for(self, subject: UUID) -> str:
        values = [
            str(subject),
            self.tx,
            self.email,
            self.kind,
            str(self.amount),
            self.currency,
            self.paid_at.isoformat(),
            self.original,
        ]
        return salted_hmac(
            "member-finance.bound-row.v1", json.dumps(values, separators=(",", ":")), algorithm="sha256"
        ).hexdigest()

    def check_subject(self, subject: UUID) -> None:
        if self.subject_proof and not constant_time_compare(self.subject_proof, self.proof_for(subject)):
            raise LedgerError("The reviewed transaction-to-member mapping changed. Preview the file again.")

    def error(self, message: str) -> LedgerError:
        return LedgerError(f"Row {self.row} ({self.tx}): {message}")


def _entry(fields: list[str], row: int, now: datetime, *, bound: bool = False) -> Entry:
    if len(fields) != len(HEADER):
        raise LedgerError(f"Row {row}: expected {len(HEADER)} columns.")
    tx, email, kind, amount, currency, instant, original = fields
    proof = ""
    if bound:
        email, _, proof = email.rpartition("|")
        if not email or not re.fullmatch(r"[0-9a-f]{64}", proof):
            raise LedgerError("The reviewed transaction-to-member mapping changed. Preview the file again.")
    if not SOURCE_ID.fullmatch(tx):
        raise LedgerError(f"Row {row}: invalid transaction_id (1–128 ASCII identifier characters).")
    if len(email) > 254 or any(not char.isprintable() for char in email):
        raise LedgerError(f"Row {row}: invalid member_email.")
    if email or kind != Receipt.Kind.REFUND:
        try:
            validate_email(email)
        except ValidationError as exc:
            raise LedgerError(f"Row {row}: invalid member_email.") from exc
    if kind not in Receipt.Kind.values:
        raise LedgerError(f"Row {row}: kind must be first_payment, renewal or refund.")
    if currency not in Receipt.Currency.values:
        raise LedgerError(f"Row {row}: supported currency codes are USD and CNY.")
    if not AMOUNT.fullmatch(amount) or Decimal(amount) <= 0:
        raise LedgerError(f"Row {row}: amount must be positive, with at most 12 whole and 2 fractional digits.")
    try:
        if not TIMESTAMP.fullmatch(instant):
            raise ValueError
        paid_at = datetime.fromisoformat(instant).astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise LedgerError(f"Row {row}: paid_at must be an ISO timestamp with an explicit UTC offset.") from exc
    if paid_at > now:
        raise LedgerError(f"Row {row}: paid_at is in the future.")
    if kind == Receipt.Kind.REFUND:
        if not SOURCE_ID.fullmatch(original) or original == tx:
            raise LedgerError(f"Row {row}: a refund needs a different, valid original_transaction_id.")
    elif original:
        raise LedgerError(f"Row {row}: original_transaction_id must be empty for payments.")
    return Entry(row, tx, email, kind, Decimal(amount), currency, paid_at, original, proof)


def bound_fields(fields: tuple[str, ...], subject: UUID) -> tuple[str, ...]:
    """Protect identity before the first preview; this does not authorize import."""
    entry = _entry(list(fields), 2, timezone.now())
    reference = f"{entry.email}|{entry.proof_for(subject)}"
    return (entry.tx, reference, *fields[2:])


def parse(payload: bytes) -> list[Entry]:
    if not isinstance(payload, bytes) or not payload or len(payload) > MAX_BYTES:
        raise LedgerError(f"Expected a nonempty UTF-8 CSV of at most {MAX_BYTES} bytes.")
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise LedgerError("CSV is not valid UTF-8.") from exc
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    entries: list[Entry] = []
    now = timezone.now()
    try:
        header = tuple(next(reader, ()))
        if header not in (HEADER, BOUND_HEADER):
            raise LedgerError("Row 1: expected this exact CSV header: " + ",".join(HEADER))
        for fields in reader:
            if len(entries) >= MAX_ROWS:
                raise LedgerError(f"Row {reader.line_num}: at most {MAX_ROWS} data rows are allowed.")
            entries.append(_entry(fields, reader.line_num, now, bound=header == BOUND_HEADER))
    except csv.Error as exc:
        raise LedgerError(f"Row {reader.line_num}: invalid CSV syntax.") from exc
    if not entries:
        raise LedgerError("CSV must contain at least one data row.")
    return entries
