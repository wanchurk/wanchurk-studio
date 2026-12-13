"""Validate an entire proposed batch against existing immutable history; never write."""

from decimal import Decimal

from django.db.models import Min, OuterRef, Q, Subquery, Sum

from apps.accounts.models import User
from apps.member_finance.models import Receipt
from apps.member_finance.source import Entry
from apps.referrals.models import Referral


def _bind(row: Receipt, link: Referral) -> None:
    row.referrer_subject_id = link.referrer_subject_id
    row.referral_record_id = link.pk
    row.referred_at = link.created_at


def _resolve_undated_closures(new: dict[str, Receipt], sources: dict[str, Entry], member_ids: set) -> None:
    # Legacy closures have no exact cutoff. An attributed *charge* on this
    # registration proves the promoter was still there at its payment time.
    # A refund only inherits the original booking and cannot extend that window.
    witness = Receipt.objects.filter(
        member_subject_id=OuterRef("member_id"),
        referrer_subject_id=OuterRef("referrer_subject_id"),
        referral_record_id=OuterRef("pk"),
        referred_at=OuterRef("created_at"),
        kind__in=(Receipt.Kind.FIRST_PAYMENT, Receipt.Kind.RENEWAL),
    ).order_by("-paid_at")
    legacy = Referral.objects.filter(
        member_id__in=member_ids,
        member__operator_entitlement__isnull=True,
        referrer__isnull=True,
        referrer_closed_at__isnull=True,
    ).annotate(proven_through=Subquery(witness.values("paid_at")[:1]))
    links = {link.member_id: link for link in legacy}
    for tx, row in new.items():
        link = links.get(row.member_subject_id)
        if link is None or row.kind == Receipt.Kind.REFUND or row.paid_at <= link.created_at:
            continue
        if link.referrer_closure_observed_at is not None and row.paid_at >= link.referrer_closure_observed_at:
            # Definitely after closure, even though the exact cutoff was lost.
            continue
        if link.proven_through is not None and row.paid_at <= link.proven_through:
            _bind(row, link)
        elif row.kind == Receipt.Kind.FIRST_PAYMENT:
            raise sources[tx].error(
                "historical referral evidence is incomplete; manually reconcile the original promoter and closure time "
                "before importing."
            )


def check_chronology(new: dict[str, Receipt], sources: dict[str, Entry]) -> None:
    member_ids = {row.member_subject_id for row in new.values() if row.kind != Receipt.Kind.REFUND}
    if not member_ids:
        return
    history = Receipt.objects.filter(member_subject_id__in=member_ids)
    first = dict(history.filter(kind=Receipt.Kind.FIRST_PAYMENT).values_list("member_subject_id", "paid_at"))
    earliest = dict(
        history.filter(kind=Receipt.Kind.RENEWAL)
        .values("member_subject_id")
        .annotate(at=Min("paid_at"))
        .values_list("member_subject_id", "at")
    )
    for tx, row in new.items():
        member = row.member_subject_id
        if row.kind == Receipt.Kind.FIRST_PAYMENT:
            if member in first:
                raise sources[tx].error("member already has a first payment, including fully refunded payments.")
            if member in earliest and row.paid_at >= earliest[member]:
                raise sources[tx].error("first payment must strictly precede all known renewals, in any currency.")
            first[member] = row.paid_at
        elif row.kind == Receipt.Kind.RENEWAL:
            if member in first and row.paid_at <= first[member]:
                raise sources[tx].error("renewal must be later than the member's first payment.")
            earliest[member] = min(earliest.get(member, row.paid_at), row.paid_at)
    _resolve_undated_closures(new, sources, member_ids)


def check_refunds(new: dict[str, Receipt], known: dict[str, Receipt], sources: dict[str, Entry]) -> None:
    refunds = [row for row in new.values() if row.kind == Receipt.Kind.REFUND]
    if not refunds:
        return
    originals = {sources[row.transaction_id].original for row in refunds}
    used = dict(
        Receipt.objects.filter(original_transaction_id__in=originals)
        .values("original_transaction__transaction_id")
        .annotate(total=Sum("amount"))
        .values_list("original_transaction__transaction_id", "total")
    )
    for row in refunds:
        source = sources[row.transaction_id]
        key = source.original
        charge = new.get(key) or known.get(key)
        if charge is None or charge.kind == Receipt.Kind.REFUND:
            raise source.error("original_transaction_id must identify a verified first payment or renewal.")
        if row.member_subject_id != charge.member_subject_id or row.currency != charge.currency:
            raise source.error("refund must match the original member and currency.")
        if row.paid_at < charge.paid_at:
            raise source.error("refund cannot predate the original payment.")
        used[key] = used.get(key, Decimal(0)) + row.amount
        if used[key] > charge.amount:
            raise source.error("cumulative refunds exceed the original payment.")
        # Refunds inherit the original booking, not today's role or attribution.
        row.referrer_subject_id = charge.referrer_subject_id
        row.referral_record_id = charge.referral_record_id
        row.referred_at = charge.referred_at


def attribute_charges(new: dict[str, Receipt]) -> None:
    charges = [row for row in new.values() if row.kind != Receipt.Kind.REFUND]
    if not charges:
        return
    members = {row.member_subject_id for row in charges}
    # Sponsorship belongs to the payer, not to their referrer or workspace.
    # Staff permission is not by itself a complimentary billing entitlement.
    regular = set(User.objects.filter(pk__in=members, operator_entitlement__isnull=True).values_list("pk", flat=True))
    # Undated legacy closures were resolved against immutable receipts in check_chronology.
    known_window = Referral.objects.filter(
        Q(referrer__isnull=False) | Q(referrer_closed_at__isnull=False), member_id__in=regular
    )
    links = {link.member_id: link for link in known_window}
    for row in charges:
        row.counts_as_conversion = row.member_subject_id in regular and row.kind == Receipt.Kind.FIRST_PAYMENT
        link = links.get(row.member_subject_id)
        if link is None or row.paid_at <= link.created_at or link.referrer_subject_id in (None, row.member_subject_id):
            continue
        if link.referrer_closed_at is not None and row.paid_at >= link.referrer_closed_at:
            continue
        _bind(row, link)
