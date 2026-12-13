"""A public referral is a first touch, never an invitation or permission."""

import re
import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from django.core.signing import BadSignature, Signer
from django.utils.timezone import now

from .models import ReferralCode

SESSION_KEY = "referrals.first_touch"
MAX_AGE = timedelta(days=30)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
MAX_AGE_US = MAX_AGE // _MICROSECOND
MAX_AGE_NS = MAX_AGE_US * 1_000
_UTC_ONLY = "utc-only"
_CLOCK_SAMPLE = re.compile(r"(0|[1-9][0-9]*):([0-9a-f]{64})")


def _utc_us() -> int:
    return (now() - _EPOCH) // _MICROSECOND


def _boot_clock() -> tuple[str, int] | None:
    """Sample a suspend-aware clock only if its Linux time domain is identifiable."""
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is None:
        return None
    try:
        boot = UUID(Path("/proc/sys/kernel/random/boot_id").read_text("ascii").strip())
        proc = Path("/proc/self")
        namespace = Path("/proc/thread-self/ns/time").readlink()
        # timens_offsets describes the children's namespace. Include its offsets
        # as well as the namespace ID, which may be reused within one boot.
        if boot.version != 4 or namespace != (proc / "ns/time_for_children").readlink():
            return None
        offsets = (proc / "timens_offsets").read_text("ascii")
        if "boottime" not in offsets:
            return None
        return f"{boot}:{namespace}:{offsets}", time.clock_gettime_ns(clock)
    except (OSError, ValueError):
        return None


def _domain_tag(domain, tick):
    # Touch-specific: no boot ID, namespace ID or reusable host identifier in the session.
    return sha256(f"{domain}:{tick}".encode("ascii")).hexdigest()


def _clock_signer(code: str, at: int, *, precise: bool) -> Signer:
    version = "v2" if precise else "v1"
    return Signer(salt=f"{SESSION_KEY}.boottime.{version}:{code}:{at}")


def _within_window(touch: dict, code: str) -> bool:
    # Old writers saved whole epoch seconds, optionally with a v1 sample. Never
    # infer a missing fraction or reinterpret a damaged precise touch as an old one.
    precise = "at_us" in touch
    field = "at_us" if precise else "at"
    at = touch.get(field)
    if type(at) is not int or touch.keys() - {"code", field, "clock"}:
        return False
    utc_age = _utc_us() - (at if precise else at * 1_000_000)
    if utc_age >= MAX_AGE_US:
        return False
    if not precise and "clock" not in touch:
        return utc_age >= 0
    proof = touch.get("clock")
    if not isinstance(proof, str):
        return False
    try:
        value = _clock_signer(code, at, precise=precise).unsign(proof)
        if precise and value == _UTC_ONLY:
            return utc_age >= 0
        match = _CLOCK_SAMPLE.fullmatch(value)
        if match is None:
            return False
        start_ns, tag = int(match[1]), match[2]
    except (BadSignature, ValueError):
        return False
    sample = _boot_clock()
    if sample is None or _domain_tag(sample[0], start_ns) != tag:
        return utc_age >= 0  # Another boot/clock domain: counters are not comparable.
    return 0 <= sample[1] - start_ns < MAX_AGE_NS


def _eligible_codes():
    # Staff access is free for the payer; it does not disable sharing by a promoter.
    return ReferralCode.objects.filter(user__is_active=True)


def referrer_from_touch(touch, *, lock=False):
    if not isinstance(touch, dict):
        return None
    code = touch.get("code")
    if not isinstance(code, str):
        return None
    try:
        parsed = UUID(code)
    except ValueError:
        return None
    if str(parsed) != code or not _within_window(touch, code):
        return None
    codes = _eligible_codes().filter(code=parsed)
    if lock:
        # A plain SELECT can see an owner with an uncommitted deletion. Hold
        # the eligible code and its joined owner until the new FK is committed.
        codes = codes.select_for_update(no_key=True)
    return codes.values_list("user_id", flat=True).first()


def capture_first_touch(session, code):
    if referrer_from_touch(session.get(SESSION_KEY)) is not None:
        return
    session.pop(SESSION_KEY, None)
    if _eligible_codes().filter(code=code).exists():
        # Expire just this touch, not an invitation or the browser's entire session.
        sample = _boot_clock()
        at_us = _utc_us()
        public_code = str(code)
        value = _UTC_ONLY  # Sign absence too: losing a sampled proof must not enable UTC-only fallback.
        if sample is not None:
            domain, tick = sample
            value = f"{tick}:{_domain_tag(domain, tick)}"
        session[SESSION_KEY] = {
            "code": public_code,
            "at_us": at_us,
            "clock": _clock_signer(public_code, at_us, precise=True).sign(value),
        }
