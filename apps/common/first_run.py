"""Local operator proof first. No setup links, default passwords or automatic sign-in."""

import hashlib
import re
import secrets
from urllib.parse import urlsplit

from allauth.account.models import EmailAddress
from django import forms
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.contrib.sites.models import Site
from django.db import transaction
from django.http import Http404, HttpResponse
from django.middleware.csrf import rotate_token
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from apps.accounts.models import User
from apps.common.models import FirstRun
from apps.credentials.models import PlatformCredential
from apps.members.models import OrgMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

PROOF = "selfhost_setup"
PLATFORMS = {"facebook", "instagram", "instagram_login", "tiktok", "youtube", "threads", "pinterest", "google_business"}
APPS = [(key, label) for key, label in PlatformCredential.Platform.choices if key in PLATFORMS]


def available():
    return getattr(settings, "STUDIO_SELF_HOSTED", False) and settings.SIGNUP_MODE == "closed" and not settings.DEBUG


def pristine():
    return not (User.objects.exists() or Organization.objects.exists())


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def challenge_digest(value):
    # Bind the challenge to the configured origin and this deployment's random key.
    return salted_hmac("studio.probe.v1", f"{settings.APP_URL}\n{value}", algorithm="sha256").hexdigest()


def proof_digest(challenge_hash):
    return salted_hmac("studio.reply.v1", challenge_hash, algorithm="sha256").hexdigest()


@never_cache
@require_http_methods(["GET"])
def instance_proof(request):
    challenge = request.headers.get("X-Studio-Challenge", "")
    if (
        not available()
        or bool(request.COOKIES)
        or f"{request.scheme}://{request.get_host()}" != settings.APP_URL
        or not re.fullmatch("[0-9a-f]{64}", challenge)
    ):
        raise Http404
    state = FirstRun.objects.filter(pk=1, completed_at=None, challenge_expires_at__gt=timezone.now()).first()
    if not state or not secrets.compare_digest(challenge_digest(challenge), state.challenge_hash) or not pristine():
        raise Http404
    response = HttpResponse(proof_digest(state.challenge_hash), content_type="text/plain")
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


class OwnerForm(forms.Form):
    site_name = forms.RegexField(r"\A[\w .-]+\Z", max_length=50)
    email = forms.EmailField(max_length=254)
    password = forms.CharField(min_length=12, max_length=128, strip=False)
    confirm = forms.CharField(max_length=128, strip=False)

    platform = forms.ChoiceField(required=False, choices=APPS)
    client_id = forms.CharField(required=False, max_length=512)
    client_secret = forms.CharField(required=False, max_length=2048)

    def clean(self):
        data = super().clean()
        if not self.errors:
            if data["password"] != data["confirm"]:
                self.add_error("confirm", "Mismatch")
            validate_password(data["password"], User(email=data["email"]))
            platform = data["platform"]
            if platform:
                if any(settings.PLATFORM_CREDENTIALS_FROM_ENV.get(platform, {}).values()):
                    self.add_error("platform", "Deployment already has credentials")
                elif not data["client_id"] or not data["client_secret"]:
                    self.add_error("client_secret", "Both fields are required")
            elif data["client_id"] or data["client_secret"]:
                self.add_error("platform", "Select a platform")
        return data


def finish(request, state, data):
    name = data["site_name"]
    owner = User.objects.create_superuser(email=data["email"].lower(), password=data["password"])
    EmailAddress.objects.create(user=owner, email=owner.email, primary=True, verified=False)
    org = OrgMembership.objects.get(user=owner, org_role=OrgMembership.OrgRole.OWNER).organization
    org.name = name
    org.save(update_fields=["name"])
    Workspace.objects.get(organization=org)
    if platform := data["platform"]:
        field = "client_key" if platform == "tiktok" else "client_id"
        PlatformCredential.objects.create(
            organization=org,
            platform=platform,
            credentials={field: data["client_id"], "client_secret": data["client_secret"]},
        )
    Site.objects.update_or_create(
        pk=settings.SITE_ID, defaults={"domain": urlsplit(settings.APP_URL).netloc, "name": name}
    )
    state.site_name = name
    state.completed_at = timezone.now()
    state.challenge_hash = ""
    state.challenge_expires_at = None
    state.expires_at = None
    state.code_hash = state.session_hash = ""
    state.save()
    request.session.flush()
    rotate_token(request)
    return redirect("accounts:account_login")


@sensitive_post_parameters()
@never_cache
@require_http_methods(["GET", "POST"])
@csrf_protect
def setup(request):
    if not available() or request.user.is_authenticated:
        raise Http404
    posting = request.method == "POST"
    if posting and (
        request.content_type not in {"application/x-www-form-urlencoded", "multipart/form-data"} or request.FILES
    ):
        raise Http404
    with transaction.atomic():
        states = FirstRun.objects.select_for_update() if posting else FirstRun.objects
        state = states.filter(pk=1, completed_at=None, expires_at__gt=timezone.now()).first()
        if not state or not pristine() or state.expires_at <= timezone.now():
            raise Http404
        proof = request.session.get(PROOF)
        paired = bool(proof and state.session_hash and secrets.compare_digest(state.session_hash, digest(proof)))
        if not paired and not state.code_hash:
            raise Http404
        error = ""
        if posting and not paired:
            code = request.POST.get("code", "").strip()
            if len(code) == 32 and secrets.compare_digest(state.code_hash, digest(code)):
                request.session.flush()
                proof = secrets.token_urlsafe(32)
                request.session[PROOF] = proof
                state.code_hash = ""
                state.session_hash = digest(proof)
                state.save(update_fields=["code_hash", "session_hash"])
                rotate_token(request)
                return redirect("first_run")
            error = "code"
        elif posting:
            if any(len(values) != 1 for _, values in request.POST.lists()):
                raise Http404
            form = OwnerForm(request.POST)
            if form.is_valid():
                return finish(request, state, form.cleaned_data)
            error = next(iter(form.errors))
    context = {"paired": paired, "problem": error, "apps": APPS, "origin": settings.APP_URL}
    response = render(request, "selfhost/setup.html", context, status=400 if error else 200)
    response["Referrer-Policy"] = "same-origin"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
