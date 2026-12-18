import re
import sys
from datetime import timedelta
from secrets import compare_digest, token_hex, token_urlsafe

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.common.first_run import available, challenge_digest, digest, pristine, proof_digest
from apps.common.models import FirstRun


class Command(BaseCommand):
    help = "Issue a single-use setup code on an empty, closed self-hosted installation."

    def add_arguments(self, parser):
        action = parser.add_mutually_exclusive_group()
        action.add_argument(
            "--challenge", action="store_true", help="Begin a short, installation-specific origin check."
        )
        action.add_argument(
            "--issue", action="store_true", help="Verify the origin response from stdin and issue a code."
        )

    def handle(self, *args, **options):
        if not available():
            raise CommandError("Setup requires a closed self-hosted installation.")
        if not (options["challenge"] or options["issue"]):
            raise CommandError("Verify this installation through the installer before requesting a code.")
        # Never wait on a pipe while holding the first-run lock. PowerShell appends a line ending.
        proof = b""
        if options["issue"]:
            if sys.stdin.isatty():
                raise CommandError("The installer must supply the instance response.")
            data = sys.stdin.buffer.read(67)
            if not re.fullmatch(rb"[0-9a-f]{64}(?:\r?\n)?", data):
                raise CommandError("Invalid instance response. Check the origin and try again.")
            proof = data[:64]
        with transaction.atomic():
            state, _ = FirstRun.objects.select_for_update().get_or_create(pk=1)
            if state.completed_at or not pristine():
                raise CommandError("Setup is closed. Sign in with the existing administrator.")
            if options["challenge"]:
                result = token_hex(32)
                state.challenge_hash = challenge_digest(result)
                state.challenge_expires_at = timezone.now() + timedelta(minutes=5)
            else:
                if (
                    not state.challenge_hash
                    or not state.challenge_expires_at
                    or state.challenge_expires_at <= timezone.now()
                    or not compare_digest(proof, proof_digest(state.challenge_hash).encode("ascii"))
                ):
                    raise CommandError("Instance mismatch or expired check. No code issued.")
                state.challenge_hash = ""
                state.challenge_expires_at = None
                result = token_urlsafe(24)
                state.code_hash = digest(result)
                state.session_hash = ""
                state.expires_at = timezone.now() + timedelta(minutes=20)
            state.save()
        self.stdout.write(result)
