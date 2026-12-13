"""Human operations screens. No customer creation, payment collection or payout actions."""

import re
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core import signing
from django.core.exceptions import BadRequest, PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Exists, OuterRef, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from apps.accounts.models import User
from apps.member_finance import services
from apps.member_finance.models import Receipt, ReferralRate
from apps.member_finance.source import HEADER, MAX_BYTES
from apps.platform_ops.access import allowed as permitted
from apps.referrals.models import Referral
from apps.ui_zh.language import is_chinese
from apps.ui_zh.middleware import lookup

from .forms import RateForm
from .review import file_totals, issue_review, validate_review


def operations_only(permission="view_operations"):
    def wrapper(view):
        @never_cache
        @login_required
        @wraps(view)
        def protected(request, *args, **kwargs):
            if not permitted(request.user, "view_operations") or not permitted(request.user, permission):
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return protected

    return wrapper


def _financial_totals(referrer=None):
    return services.finance_summary(referrer=referrer, include_referred_firsts=True)


def _receipt_rows():
    return (
        Receipt.objects.select_related("member")
        .only("paid_at", "transaction_id", "member__email", "kind", "amount", "currency")
        .order_by("-paid_at", "transaction_id")
    )


def _registration_rows():
    return (
        Referral.objects.select_related("member", "referrer")
        .only("created_at", "referrer_subject_id", "referrer_closed_at", "member__email", "referrer__email")
        .order_by("-created_at", "pk")
    )


def _current_rate():
    return (
        ReferralRate.objects.filter(effective_at__lte=timezone.now()).order_by("-effective_at").only("percent").first()
    )


@operations_only()
@require_GET
def finance(request):
    kind, currency = request.GET.get("kind", ""), request.GET.get("currency", "")
    if (kind and kind not in Receipt.Kind.values) or (currency and currency not in Receipt.Currency.values):
        raise BadRequest("Unknown receipt filter.")
    entries = _receipt_rows()
    if kind:
        entries = entries.filter(kind=kind)
    if currency:
        entries = entries.filter(currency=currency)
    # Render-time translation deliberately skips option text.
    kinds = Receipt.Kind.choices
    if is_chinese(request):
        kinds = [(value, lookup(label)) for value, label in kinds]
    return render(
        request,
        "member_portal/finance.html",
        {
            "totals": _financial_totals(),
            "receipts": Paginator(entries, 20).get_page(request.GET.get("page")),
            "kinds": kinds,
            "currencies": Receipt.Currency.values,
            "selected_kind": kind,
            "selected_currency": currency,
            "can_import": permitted(request.user, "import_verified_receipts"),
        },
    )


@operations_only()
@require_GET
def referrals(request):
    people = Paginator(_registration_rows(), 20).get_page(request.GET.get("page"))
    # Use the immutable attribution, not today's email or a payment belonging to an unrelated signup.
    paid_registrations = set(
        Receipt.objects.filter(
            counts_as_conversion=True, referral_record_id__in=[person.pk for person in people]
        ).values_list("referral_record_id", flat=True)
    )
    balances = [row for row in _financial_totals() if row["referred_firsts"]]
    return render(
        request,
        "member_portal/referrals.html",
        {
            "people": people,
            "paid_registrations": paid_registrations,
            "balances": balances,
            "conversions": sum(row["referred_firsts"] for row in balances),
            "current_rate": _current_rate(),
            "can_set_rate": permitted(request.user, "manage_referral_rate"),
        },
    )


@operations_only()
@require_GET
def dashboard(request, referrer_id=None):
    from django.http import Http404

    promoter = None
    registrations = _registration_rows()
    entries = _receipt_rows()
    if referrer_id is not None:
        registrations = registrations.filter(referrer_subject_id=referrer_id)
        entries = entries.filter(referrer_subject_id=referrer_id)
        promoters = User.objects.only("email").filter(
            Exists(Referral.objects.filter(referrer_subject_id=OuterRef("pk")))
            | Exists(Receipt.objects.filter(referrer_subject_id=OuterRef("pk")))
        )
        try:
            promoter = get_object_or_404(promoters, pk=referrer_id)
        except Http404:
            # A closed subject has no directory entry; its registration or receipt is the evidence.
            if not registrations.exists() and not entries.exists():
                raise
    people = Paginator(registrations, 20).get_page(request.GET.get("people"))
    receipts = Paginator(entries, 20).get_page(request.GET.get("receipts"))
    return render(
        request,
        "member_portal/dashboard.html",
        {
            "promoter": promoter,
            "promoter_id": referrer_id,
            "people": people,
            "receipts": receipts,
            "totals": _financial_totals(referrer_id),
            "current_rate": _current_rate(),
            "can_import": permitted(request.user, "import_verified_receipts"),
            "can_set_rate": permitted(request.user, "manage_referral_rate"),
        },
    )


@operations_only()
@permission_required("accounts.view_user", raise_exception=True)
@require_GET
def users(request):
    query = request.GET.get("q", "").strip()
    if len(query) > 255 or "\x00" in query:
        raise BadRequest("Invalid directory search.")
    directory = User.objects.values("email", "name", "is_staff", "is_superuser", "is_active", "created_at")
    if query:
        directory = directory.filter(Q(email__icontains=query) | Q(name__icontains=query))
    return render(
        request,
        "member_portal/users.html",
        {
            "accounts": Paginator(directory.order_by("-created_at", "pk"), 30).get_page(request.GET.get("page")),
            "q": query,
        },
    )


@operations_only()
@require_GET
def administrators(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    staff = User.objects.filter(is_staff=True).select_related("operator_entitlement").order_by("-created_at", "pk")
    return render(
        request,
        "member_portal/administrators.html",
        {
            "staff_page": Paginator(staff, 30).get_page(request.GET.get("page")),
        },
    )


@operations_only("import_verified_receipts")
@require_GET
def csv_template(request):
    # Headers only: sample payments can never accidentally enter a live ledger.
    response = HttpResponse(",".join(HEADER) + "\r\n", content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="verified-membership-receipts.csv"'
    return response


@operations_only("import_verified_receipts")
@require_http_methods(["GET", "POST"])
def import_receipts(request):
    business_only = not request.user.has_perm("accounts.view_user")
    context: dict = {"business_only": business_only}
    if request.method == "POST":
        try:
            f = request.FILES.get("file")
            if not f or f.size is None or f.size > MAX_BYTES:
                raise services.LedgerError("Choose a CSV file within the upload limit.")
            raw = f.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise services.LedgerError("Choose a CSV file within the upload limit.")
            mode = request.POST.get("mode")
            if mode == "preview":
                try:
                    review = services.preview_import(raw, business_only=business_only)
                except services.DirectoryReconciliationError:
                    # This is a preview of the supplied file only, not an account match or a booking authority.
                    context["needs_directory"] = True
                    context["ticket"] = ""
                else:
                    context["ticket"] = issue_review(request.user.pk, raw, review.identity_digest)
                    if not business_only:
                        context["review"] = review
                context["file_review"] = business_only
                context["file_totals"] = file_totals(raw)
                context["file_name"] = f.name
            elif mode == "confirm":
                if request.POST.get("verified") != "on":
                    raise services.LedgerError("Confirm that finance verified these transactions.")
                identity = validate_review(request.POST.get("ticket", ""), request.user.pk, raw)
                result = services.apply_import(
                    raw, actor=request.user, expected_identity_digest=identity, console_write=True
                )
                messages.success(request, f"New entries: {result.created} · Already recorded: {result.duplicates}")
                return redirect("member_ops:dashboard")
            else:
                raise services.LedgerError("Preview the file before importing it.")
        except signing.BadSignature:
            context["error"] = "This review expired or does not match the selected file. Preview the file again."
        except services.LedgerError as exc:
            message = str(exc)
            row = re.fullmatch(r"Row (\d+)(?: \(([^)]+)\))?: (.*)", message)
            if row:
                context.update(error_row=row[1], error_tx=row[2], error=row[3])
            else:
                context["error"] = message
        if "error" in context and is_chinese(request):
            # Look up the message before HTML escaping changes apostrophes. Row and ID are data.
            context["error"] = lookup(context["error"])
    return render(request, "member_portal/import.html", context, status=400 if "error" in context else 200)


@operations_only("manage_referral_rate")
@require_http_methods(["GET", "POST"])
def rate(request):
    form = RateForm(
        request.POST if request.method == "POST" else None,
        initial={"effective_at": timezone.now().strftime("%Y-%m-%dT%H:%M")},
    )
    if request.method == "POST" and form.is_valid():
        try:
            services.set_rate(
                form.cleaned_data["percent"], form.cleaned_data["effective_at"], actor=request.user, console_write=True
            )
        except services.LedgerError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Referral rate saved.")
            return redirect("member_ops:dashboard")
    history = ReferralRate.objects.order_by("-effective_at")
    return render(
        request,
        "member_portal/rate.html",
        {
            "form": form,
            "history": Paginator(history, 20).get_page(request.GET.get("page")),
        },
        status=400 if form.is_bound else 200,
    )
