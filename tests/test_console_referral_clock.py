"""Referral clocks affect attribution, never the signup or payment clocks."""

import os
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from django.contrib.sessions.serializers import JSONSerializer
from django.test import Client
from django.urls import reverse

from apps.accounts.models import User
from apps.member_finance.models import Receipt
from apps.referrals import attribution
from apps.referrals.models import Referral, ReferralCode

pytestmark = pytest.mark.django_db
START = datetime(2025, 1, 15, 12, tzinfo=UTC)
WINDOW_SECONDS = timedelta(days=30) // timedelta(seconds=1)
WINDOW_NS = WINDOW_SECONDS * 1_000_000_000


@pytest.fixture(autouse=True)
def _isolated_signup_cache(settings):
    settings.CACHES = {
        **settings.CACHES,
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": str(uuid4())},
    }


def _visit(client, link):
    visit = client.get(reverse("referrals:visit", args=[link.code]))
    assert visit.status_code == 302 and visit.url == reverse("account_signup")


def _signup_referrers(client):
    email = "clock-member@example.com"
    signup = client.post(reverse("account_signup"), {"email": email, "password1": "Local-only-referral-fixture!"})
    assert signup.status_code == 302
    member = User.objects.get(email=email)
    assert not member.is_staff and not member.is_superuser
    assert not Receipt.objects.filter(member=member).exists()  # Signing up is not a paid conversion.
    return list(Referral.objects.filter(member=member).values_list("referrer_id", flat=True))


@pytest.mark.skipif(
    not hasattr(time, "CLOCK_BOOTTIME")
    or not all(os.access(p, os.R_OK) for p in ("/proc/sys/kernel/random/boot_id", "/proc/self/timens_offsets")),
    reason="Requires Linux BOOTTIME and readable clock-domain metadata",
)
def test_signup_keeps_the_first_referrer_after_utc_steps_back(client, monkeypatch):
    promoter = User.objects.create_user(email="clock-promoter@example.com", is_staff=True)
    clock = START
    # Move only the referral UTC reading, not the session, allauth or the OS clock.
    monkeypatch.setattr(attribution, "now", lambda: clock)
    _visit(client, ReferralCode.objects.create(user=promoter))
    clock -= timedelta(seconds=2)
    assert _signup_referrers(client) == [promoter.pk]


def _link(name="clock-source"):
    return ReferralCode.objects.create(user=User.objects.create_user(email=f"{name}@example.com"))


@pytest.fixture
def read_at(monkeypatch):
    # Only the two referral clock readings are inputs; requests, session signing,
    # signup signals, role checks and PostgreSQL attribution remain real.
    def set_readings(utc_seconds=0, elapsed_ns=0, domain="synthetic-clock-a", *, micros=0):
        monkeypatch.setattr(attribution, "now", lambda: START + timedelta(seconds=utc_seconds, microseconds=micros))
        sample = None if domain is None else (domain, 10_000_000_000 + elapsed_ns)
        monkeypatch.setattr(attribution, "_boot_clock", lambda: sample, raising=False)

    set_readings()
    return set_readings


@pytest.mark.parametrize(
    "utc_seconds,elapsed_ns,credited",
    [
        pytest.param(WINDOW_SECONDS - 1, WINDOW_NS - 1, True, id="inside-both-limits"),
        pytest.param(WINDOW_SECONDS, 150_000_000, False, id="utc-at-limit"),
        pytest.param(-2, WINDOW_NS - 1, True, id="rollback-last-nanosecond"),
        pytest.param(-2, WINDOW_NS, False, id="rollback-at-elapsed-limit"),
        pytest.param(1, WINDOW_NS, False, id="elapsed-limit-even-with-positive-utc-age"),
        pytest.param(1, -1, False, id="counter-before-click"),
    ],
)
def test_both_upper_limits_are_exclusive(client, read_at, utc_seconds, elapsed_ns, credited):
    link = _link()
    _visit(client, link)
    read_at(utc_seconds, elapsed_ns)
    assert _signup_referrers(client) == ([link.user_id] if credited else [])


@pytest.mark.parametrize(
    "issuer,reader",
    [
        pytest.param(None, "synthetic-clock-b", id="no-clock-at-click"),
        pytest.param("synthetic-clock-a", None, id="clock-unavailable-at-signup"),
        pytest.param("synthetic-clock-a", "synthetic-clock-b", id="different-clock-domain"),
    ],
)
@pytest.mark.parametrize("utc_seconds,credited", [(-2, False), (1, True), (WINDOW_SECONDS, False)])
def test_no_comparable_clock_uses_the_original_utc_window(client, read_at, issuer, reader, utc_seconds, credited):
    link = _link()
    read_at(domain=issuer)
    _visit(client, link)
    assert client.session[attribution.SESSION_KEY]["code"] == str(link.code)
    # A foreign counter looking fresh cannot rescue future UTC; one looking old
    # must not invalidate a legitimate UTC-window registration either.
    read_at(utc_seconds, 150_000_000 if utc_seconds < 0 else WINDOW_NS, reader)
    assert _signup_referrers(client) == ([link.user_id] if credited else [])


@pytest.mark.parametrize("finish_ns,credited", [(200_000_000, True), (WINDOW_NS, False)])
def test_a_second_click_during_rollback_neither_replaces_nor_refreshes_the_first(client, read_at, finish_ns, credited):
    first, second = _link("first-clock-source"), _link("second-clock-source")
    _visit(client, first)
    read_at(-2, 150_000_000)
    _visit(client, second)
    read_at(-2, finish_ns)
    assert _signup_referrers(client) == ([first.user_id] if credited else [])


@pytest.mark.parametrize("field", ["code", "at"])
def test_clock_evidence_is_specific_to_the_saved_first_touch(client, read_at, field):
    _visit(client, _link())
    session = client.session
    touch = session[attribution.SESSION_KEY]
    assert "synthetic-clock-a" not in str(touch)
    # An inconsistent server-side record is not evidence for a different click.
    if field == "code":
        touch["code"] = str(_link("different-clock-source").code)
    else:
        utc_field = "at_us" if "at_us" in touch else "at"
        touch[utc_field] += 1
    session[attribution.SESSION_KEY] = touch
    session.save()
    read_at(-2, 150_000_000)
    assert _signup_referrers(client) == []


@pytest.mark.parametrize(
    "issuer,reader,seconds,micros,elapsed_ns,credited",
    [
        pytest.param(None, "a", 0, 100_000, 200_000_000, False, id="same-second-no-clock-at-click"),
        pytest.param("a", "b", 0, 100_000, 200_000_000, False, id="same-second-foreign-domain"),
        pytest.param("a", None, 0, 100_000, 200_000_000, False, id="same-second-clock-unavailable"),
        pytest.param("a", "a", 0, 100_000, 200_000_000, True, id="same-second-comparable-rollback"),
        pytest.param("a", "a", WINDOW_SECONDS, 100_000, WINDOW_NS - 800_000_000, True, id="both-0.8s-inside"),
        pytest.param("a", "a", WINDOW_SECONDS, 900_000, WINDOW_NS - 800_000_000, False, id="utc-exactly-30d"),
        pytest.param("a", "a", WINDOW_SECONDS, 100_000, WINDOW_NS, False, id="elapsed-exactly-30d"),
        pytest.param(None, "a", WINDOW_SECONDS, 899_999, WINDOW_NS, True, id="utc-only-last-microsecond"),
        pytest.param("a", "b", WINDOW_SECONDS, 100_000, WINDOW_NS, True, id="foreign-old-counter-not-an-upper-limit"),
    ],
)
def test_subsecond_first_touch_window(client, read_at, issuer, reader, seconds, micros, elapsed_ns, credited):
    link = _link()
    read_at(domain=issuer, micros=900_000)
    _visit(client, link)
    read_at(seconds, elapsed_ns, reader, micros=micros)
    assert _signup_referrers(client) == ([link.user_id] if credited else [])


def test_even_one_microsecond_of_rollback_needs_evidence(client, read_at):
    # In this year the two UTC readings are distinct datetimes but have the same float timestamp.
    seconds = (datetime(2500, 1, 1, tzinfo=UTC) - START) // timedelta(seconds=1)
    link = _link()
    read_at(seconds, domain=None, micros=2)
    _visit(client, link)
    read_at(seconds, domain=None, micros=1)
    assert _signup_referrers(client) == []


@pytest.mark.parametrize("last_microsecond,credited", [(899_999, True), (900_000, False)])
def test_second_click_inside_the_last_second_does_not_refresh(client, read_at, last_microsecond, credited):
    first, second = _link("first-precise"), _link("second-precise")
    read_at(micros=900_000)
    _visit(client, first)
    read_at(WINDOW_SECONDS, WINDOW_NS - 800_000_000, micros=100_000)
    _visit(client, second)
    read_at(WINDOW_SECONDS, WINDOW_NS - 1, micros=last_microsecond)
    assert _signup_referrers(client) == ([first.user_id] if credited else [])


@pytest.mark.parametrize(
    "damage",
    [
        "one-microsecond",
        "wrong-type",
        "missing-precision",
        "mixed-formats",
        "missing-proof",
        "broken-proof",
        "different-code",
    ],
)
def test_damaged_precision_cannot_fall_back_to_plausible_utc(client, read_at, damage):
    link = _link()
    read_at(micros=900_000)
    _visit(client, link)
    session = client.session
    touch = session[attribution.SESSION_KEY]
    seconds = (START - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(seconds=1)
    if damage == "one-microsecond":
        touch["at_us"] = seconds * 1_000_000 + 900_001
    elif damage == "wrong-type":
        touch["at_us"] = str(seconds * 1_000_000 + 900_000)
    elif damage == "missing-precision":
        touch.pop("at_us", None)
    elif damage == "mixed-formats":
        touch["at"] = seconds
    elif damage == "missing-proof":
        touch.pop("clock")
    elif damage == "different-code":
        touch["code"] = str(_link("other-promoter").code)
    else:
        touch["clock"] += "x"
    session[attribution.SESSION_KEY] = touch
    session.save()
    read_at(1, 200_000_000, "other-domain")  # Wall-time fallback alone would award credit.
    assert _signup_referrers(client) == []


@pytest.mark.parametrize("change", ["other-microsecond", "unsigned-sample-change"])
def test_proof_cannot_be_transplanted_between_precise_clicks(client, read_at, change):
    link = _link()
    read_at(micros=900_000)
    _visit(client, link)
    session = client.session
    touch = session[attribution.SESSION_KEY]

    donor = Client()
    if change == "other-microsecond":
        read_at(micros=900_001)  # Same code, domain, tick and whole UTC second.
    else:
        read_at(elapsed_ns=1, micros=900_000)  # Same exact UTC; only the clock sample differs.
    _visit(donor, link)
    donor_proof = donor.session[attribution.SESSION_KEY]["clock"]
    if change == "unsigned-sample-change":
        donor_value, _ = donor_proof.rsplit(":", 1)
        _, original_signature = touch["clock"].rsplit(":", 1)
        donor_proof = f"{donor_value}:{original_signature}"
    touch["clock"] = donor_proof
    session[attribution.SESSION_KEY] = touch
    session.save()
    read_at(1, 200_000_000)
    assert _signup_referrers(client) == []


# Actual Django JSONSerializer output from the old capture at START + .900s.
# The public fixture UUID is also its test-only signing key. Do not regenerate these with the current writer.
LEGACY_CODE = UUID(int=321)
LEGACY_WIRE = {
    "two-field": b'{"code":"00000000-0000-0000-0000-000000000141","at":1736942400}',
    "v1": (
        b'{"code":"00000000-0000-0000-0000-000000000141","at":1736942400,'
        b'"clock":"10000000000:2e9e6a490044a3a210cbca287f4961caf790770f7cb2560260aea375e1a3a204:'
        b'qUBEEeGBjMw2rP7cmsdQIOkn-9Zl0De4UcY_GkA0QiE"}'
    ),
}


@pytest.mark.parametrize(
    "wire,reader,seconds,micros,elapsed_ns,credited",
    [
        pytest.param("two-field", "other", 0, 100_000, 0, True, id="unknown-fraction-is-not-a-rollback"),
        pytest.param("two-field", None, -1, 999_999, 0, False, id="legacy-future"),
        pytest.param("two-field", None, WINDOW_SECONDS - 1, 999_999, 0, True, id="legacy-last-second"),
        pytest.param("two-field", None, WINDOW_SECONDS, 0, 0, False, id="legacy-utc-limit"),
        pytest.param("v1", "synthetic-clock-a", -1, 0, 1, True, id="v1-comparable-rollback"),
        pytest.param("v1", "other", -1, 0, 1, False, id="v1-foreign-rollback"),
        pytest.param("v1", None, 0, 100_000, 0, True, id="v1-no-invented-fraction"),
        pytest.param("v1", "synthetic-clock-a", WINDOW_SECONDS, 0, 1, False, id="v1-utc-limit"),
        pytest.param("v1", "synthetic-clock-a", 0, 100_000, WINDOW_NS, False, id="v1-elapsed-limit"),
    ],
)
def test_pre_upgrade_serialized_touches(client, settings, read_at, wire, reader, seconds, micros, elapsed_ns, credited):
    settings.SECRET_KEY = str(LEGACY_CODE)
    link = ReferralCode.objects.create(
        user=User.objects.create_user(email="legacy-promoter@example.com"), code=LEGACY_CODE
    )
    session = client.session
    session[attribution.SESSION_KEY] = JSONSerializer().loads(LEGACY_WIRE[wire])
    session.save()
    read_at(seconds, elapsed_ns, reader, micros=micros)
    assert _signup_referrers(client) == ([link.user_id] if credited else [])


@pytest.mark.parametrize("read_legacy", [False, True], ids=["old-proof-new-touch", "new-proof-old-touch"])
def test_clock_proofs_from_different_formats_are_not_interchangeable(client, settings, read_at, read_legacy):
    settings.SECRET_KEY = str(LEGACY_CODE)
    link = ReferralCode.objects.create(
        user=User.objects.create_user(email="format-promoter@example.com"), code=LEGACY_CODE
    )
    read_at(micros=900_000)
    _visit(client, link)
    session = client.session
    old = JSONSerializer().loads(LEGACY_WIRE["v1"])
    current = session[attribution.SESSION_KEY]
    target, donor = (old, current) if read_legacy else (current, old)
    session[attribution.SESSION_KEY] = {**target, "clock": donor["clock"]}
    session.save()
    read_at(1, 200_000_000, "other-domain")
    assert _signup_referrers(client) == []
