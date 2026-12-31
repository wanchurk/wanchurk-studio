"""Phase 1 v2 architecture decoupling & SM-26 privacy sub-processor guard tests."""

from __future__ import annotations

import ast
import copy
import secrets
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from allauth.core.exceptions import ImmediateHttpResponse
from django.conf import settings
from django.http import Http404
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from apps.accounts.adapters import SocialAccountAdapter
from apps.accounts.home import _billing_summary, home_context
from apps.accounts.models import User
from apps.common import extensions
from apps.common.context_processors import sidebar_context
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.workspaces.models import Workspace

REPO_ROOT = Path(settings.BASE_DIR)

FORBIDDEN_CORE_IMPORTS = (
    "apps.billing",
    "apps.commerce",
    "apps.integrations.prospect_desk",
    "apps.accounts.google_login",
)


@contextmanager
def _isolated_registry() -> Iterator[None]:
    stores = (extensions._context_providers, extensions._social_pre_login, extensions._social_auth_error)
    saved = [{k: list(v) for k, v in store.items()} for store in stores]
    for store in stores:
        store.clear()
    try:
        yield
    finally:
        for store, orig in zip(stores, saved, strict=True):
            store.clear()
            store.update(orig)


def _imported_targets(path: Path) -> list[tuple[int, str]]:
    """Extract all imported module names (including resolved relative imports)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    rel_dir = path.relative_to(REPO_ROOT).parent.as_posix()
    targets: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                pkg_parts = rel_dir.split("/")
                up = node.level - 1
                base_parts = pkg_parts[: len(pkg_parts) - up] if up else pkg_parts
                base = ".".join(base_parts)
                if mod:
                    targets.append((node.lineno, f"{base}.{mod}" if base else mod))
                for alias in node.names:
                    joined = f"{base}.{mod}.{alias.name}" if mod else f"{base}.{alias.name}"
                    targets.append((node.lineno, joined.lstrip(".")))
            else:
                if mod:
                    targets.append((node.lineno, mod))
                for alias in node.names:
                    targets.append((node.lineno, f"{mod}.{alias.name}" if mod else alias.name))
    return targets


def _matches_forbidden(target: str, forbidden: tuple[str, ...]) -> bool:
    return any(target == item or target.startswith(item + ".") for item in forbidden)


def test_extensions_module_is_layer_zero_stdlib_only_and_lean():
    """apps/common/extensions.py must stay <=70 lines and import stdlib/typing only."""
    ext_path = REPO_ROOT / "apps" / "common" / "extensions.py"
    lines = ext_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 70, f"extensions.py grew to {len(lines)} lines (limit 70)"

    stdlib = sys.stdlib_module_names
    violations: list[tuple[int, str]] = []
    for lineno, target in _imported_targets(ext_path):
        top = target.split(".", 1)[0]
        if top in {"apps", "providers", "django"} or top not in stdlib:
            violations.append((lineno, target))
    assert violations == [], f"Layer-0 violation in extensions.py: {violations}"


def test_core_packages_have_zero_direct_optional_plugin_imports():
    """Core org/account/common/integration routing must not hard-import optional modules."""
    targets_to_scan: list[Path] = []
    for pkg in ("apps/organizations", "apps/accounts"):
        for py_file in sorted((REPO_ROOT / pkg).rglob("*.py")):
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            if "/tests/" in rel or rel.endswith("/tests.py") or rel == "apps/accounts/google_login.py":
                continue
            targets_to_scan.append(py_file)
    targets_to_scan.extend(
        [
            REPO_ROOT / "apps" / "common" / "context_processors.py",
            REPO_ROOT / "apps" / "integrations" / "urls.py",
            REPO_ROOT / "apps" / "member_portal" / "urls.py",
        ]
    )

    violations: list[str] = []
    for py_file in targets_to_scan:
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        for lineno, imported in _imported_targets(py_file):
            if _matches_forbidden(imported, FORBIDDEN_CORE_IMPORTS):
                violations.append(f"{rel}:{lineno} -> {imported}")
    assert violations == [], f"Direct optional-module imports found: {violations}"


def test_optional_url_discovery_degrades_cleanly():
    assert extensions.discover_optional_urlpatterns("apps.does_not_exist.plugin") == []
    assert len(extensions.discover_optional_urlpatterns("apps.accounts.google_login")) == 3
    assert len(extensions.discover_optional_urlpatterns("apps.integrations.prospect_desk")) == 1


@pytest.mark.django_db
def test_real_entrypoints_account_settings_sidebar_and_home_context(client, settings):
    """Exercise real account_settings view, sidebar_context, and home_context with/without extensions."""
    providers = copy.deepcopy(settings.SOCIALACCOUNT_PROVIDERS)
    providers["google"]["APP"] = {"client_id": "test-web-client", "secret": secrets.token_urlsafe()}
    settings.SOCIALACCOUNT_PROVIDERS = providers

    user = User.objects.create_user(
        email="phase1-entry@example.com",
        password="test-password-1234",
        name="Phase1 User",
        tos_accepted_at=timezone.now(),
    )
    om = OrgMembership.objects.get(user=user)
    ws = Workspace.objects.filter(organization=om.organization).first()
    assert ws is not None
    wm = WorkspaceMembership.objects.get(user=user, workspace=ws)
    client.force_login(user)

    # 1. account_settings view: populated when google_login registered, clean 200 without key when empty
    resp_on = client.get(reverse("accounts:settings"), secure=True, HTTP_HOST="studio.example.com")
    assert resp_on.status_code == 200
    assert resp_on.context["google_link"] in {"verify", "password", "ready", "linked"}
    with _isolated_registry():
        resp_off = client.get(reverse("accounts:settings"), secure=True, HTTP_HOST="studio.example.com")
        assert resp_off.status_code == 200
        assert "google_link" not in resp_off.context

    # 2. sidebar_context: reflects Prospect Desk grant when registered, safe False when empty
    grant = f"{om.organization_id}:{ws.pk}:{user.pk}:{om.pk}:{wm.pk}:{om.org_role}:{wm.workspace_role}"
    settings.APP_URL = "https://studio.example.com"
    settings.STUDIO_PROSPECT_DESK_ENABLED = True
    settings.STUDIO_PROSPECT_DESK_ORIGIN = "https://desk.example.com"
    settings.STUDIO_PROSPECT_DESK_GRANTS = [grant]

    req = RequestFactory().get("/", secure=True, HTTP_HOST="studio.example.com")
    req.user = user
    req.org = om.organization
    req.org_membership = om
    req.workspace = ws
    req.workspace_membership = wm

    nav_on = sidebar_context(req)
    assert nav_on["sidebar_can_open_prospect_desk"] is True
    with _isolated_registry():
        nav_off = sidebar_context(req)
        assert nav_off["sidebar_can_open_prospect_desk"] is False

    # 3. home_context / _billing_summary: None when unregistered, merges registered billing plugin idempotently
    assert _billing_summary(req) is None
    assert home_context(req)["home_billing"] is None
    invocations = 0

    def billing_provider(_request):
        nonlocal invocations
        invocations += 1
        return {"exempt": False, "plan": None, "available": 120}

    with _isolated_registry():
        extensions.register_context("dashboard_billing", billing_provider)
        extensions.register_context("dashboard_billing", billing_provider)
        ctx = home_context(req)
        assert ctx["home_billing"] == {"exempt": False, "plan": None, "available": 120}
        assert invocations == 1


@pytest.mark.django_db
def test_google_social_adapter_fails_closed_when_hook_unregistered(settings):
    """Without the Google pre-login hook registered, allauth must reject Google even if APP env is set."""
    providers = copy.deepcopy(settings.SOCIALACCOUNT_PROVIDERS)
    providers["google"]["APP"] = {"client_id": "configured-client", "secret": secrets.token_urlsafe()}
    settings.SOCIALACCOUNT_PROVIDERS = providers

    adapter = SocialAccountAdapter()
    req = RequestFactory().get("/accounts/google/login/", secure=True, HTTP_HOST="studio.example.com")

    # Sanity check: with google_login registered, the website app resolves.
    assert len(adapter.list_apps(req, provider="google")) == 1

    # Fail-closed check: without the pre-login guard hook, Google app is hidden and pre_social_login returns 404.
    with _isolated_registry():
        assert adapter.list_apps(req, provider="google") == []
        with pytest.raises(Http404):
            adapter.get_provider(req, "google")
        fake_login = SimpleNamespace(account=SimpleNamespace(provider="google"), is_existing=False)
        with pytest.raises(ImmediateHttpResponse) as exc_info:
            adapter.pre_social_login(req, fake_login)
        assert exc_info.value.response.status_code == 404


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_privacy_sentry_row_and_subprocessor_config(client, settings, lang):
    """Verify /legal/privacy/ Sentry DSN gating, sub-processor config, and YouTube 30-day clause."""
    client.cookies["ui_lang"] = lang
    settings.SENTRY_DSN = ""
    res_default = client.get(reverse("legal:privacy"))
    assert res_default.status_code == 200
    body_default = res_default.content.decode()
    assert "Error monitoring (e.g. Sentry)" not in body_default
    assert "Hosting and database provider" in body_default
    assert "Transactional email (e.g. Resend)" in body_default

    settings.SENTRY_DSN = "https://examplePublicKey@o0.ingest.sentry.io/0"
    res_sentry = client.get(reverse("legal:privacy"))
    assert res_sentry.status_code == 200
    assert "Error monitoring (e.g. Sentry)" in res_sentry.content.decode()

    settings.SENTRY_DSN = ""
    settings.LEGAL_CONTACT_EMAIL = "privacy@example.com"
    settings.LEGAL_HOSTING_SUBPROCESSOR_NAME = (
        "Example Cloud International (Example Cloud LLC, United States — Virginia data center; "
        "international contracting entity: Example Cloud Pte. Ltd., Singapore)"
    )
    settings.LEGAL_HOSTING_SUBPROCESSOR_PURPOSE = "Runs the application, PostgreSQL database, and media storage"
    settings.LEGAL_EMAIL_SUBPROCESSOR_NAME = "Transactional email (Example Mail)"

    res_custom = client.get(reverse("legal:privacy"))
    assert res_custom.status_code == 200
    body = res_custom.content.decode()
    assert "Example Cloud LLC" in body
    assert "Example Cloud Pte. Ltd." in body
    assert "Runs the application, PostgreSQL database, and media storage" in body
    assert "Transactional email (Example Mail)" in body
    assert "Hosting and database provider" not in body
    assert "Error monitoring (e.g. Sentry)" not in body
    assert settings.LEGAL_CONTACT_EMAIL in body
    assert "[CONTACT EMAIL" not in body
    assert 'id="youtube"' in body
    assert "30 calendar days" in body
    assert "This document is provided in English only." in body
