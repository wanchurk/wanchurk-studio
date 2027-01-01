"""Phase 2 AST layer-boundary guards and provider deduplication contract tests."""

from __future__ import annotations

import ast
from pathlib import Path

from django.conf import settings
from django.urls import reverse

from providers import instagram_unified
from providers.instagram import InstagramProvider, _InstagramGraphProvider
from providers.instagram_login import InstagramLoginProvider
from providers.youtube import VISIBILITY, upload_issue

REPO_ROOT = Path(settings.BASE_DIR)
MAX_LOCAL_APPS = 33

# Frozen allowlist of legacy apps/common modules that still bridge upper layers;
# any other file under apps/common/ (including newly added modules) must stay L0.
FROZEN_COMMON_UPPER_BRIDGES = frozenset(
    {
        "context_processors.py",
        "first_run.py",
        "quota.py",
        "management/commands/run_studio_worker.py",
        "templatetags/common_extras.py",
    }
)

# Frozen allowlist of audited runtime security-gate lazy imports inside provider
# functions; only shrinkage is permitted.
ALLOWED_PROVIDER_LAZY_APP_IMPORTS = frozenset(
    {
        ("providers/discord.py", "apps.social_accounts.discord"),
        ("providers/mastodon.py", "apps.common.branding"),
        ("providers/pinterest.py", "apps.media_library.validators"),
        ("providers/pinterest.py", "apps.media_library.services"),
        ("providers/telegram.py", "apps.social_accounts.telegram"),
        ("providers/telegram.py", "apps.social_accounts.telegram_delivery"),
        ("providers/tiktok.py", "apps.analytics.tiktok_access"),
        ("providers/x.py", "apps.social_accounts.x_control"),
    }
)


def _iter_imports(path: Path) -> list[tuple[int, str, bool]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    rel_parts = path.relative_to(REPO_ROOT).parent.as_posix().split("/")
    found: list[tuple[int, str, bool]] = []

    def visit(node: ast.AST, in_func: bool) -> None:
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name, in_func) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                base = ".".join(rel_parts[: len(rel_parts) - (node.level - 1)] if node.level > 1 else rel_parts)
                target = f"{base}.{mod}".strip(".") if mod else base
            else:
                target = mod
            if target:
                found.append((node.lineno, target, in_func))
            else:
                found.extend((node.lineno, alias.name, in_func) for alias in node.names)
        else:
            nested = in_func or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            for child in ast.iter_child_nodes(node):
                visit(child, nested)

    visit(tree, False)
    return found


def test_common_l0_core_has_zero_upward_or_provider_imports() -> None:
    common_root = REPO_ROOT / "apps/common"
    assert not (common_root / "webhook_urls.py").exists()
    violations: list[str] = []
    checked = 0
    for path in sorted(common_root.rglob("*.py")):
        rel_path = path.relative_to(common_root)
        if any(part in ("tests", "migrations") for part in rel_path.parts):
            continue
        name = rel_path.as_posix()
        if name in FROZEN_COMMON_UPPER_BRIDGES:
            continue
        checked += 1
        for lineno, mod, _ in _iter_imports(path):
            is_provider = mod == "providers" or mod.startswith("providers.")
            is_other_app = (mod == "apps" or mod.startswith("apps.")) and not (
                mod == "apps.common" or mod.startswith("apps.common.")
            )
            if is_provider or is_other_app:
                violations.append(f"apps/common/{name}:{lineno} -> {mod}")
    assert checked >= 17, f"Expected at least 17 L0 core modules, scanned {checked}"
    assert violations == [], f"L0 boundary violation in apps/common: {violations}"


def test_providers_have_zero_top_level_app_imports_and_frozen_lazy_allowlist() -> None:
    top_level: list[str] = []
    lazy: set[tuple[str, str]] = set()
    for path in sorted((REPO_ROOT / "providers").rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        for lineno, mod, in_func in _iter_imports(path):
            if mod == "apps" or mod.startswith("apps."):
                if in_func:
                    lazy.add((rel, mod))
                else:
                    top_level.append(f"{rel}:{lineno} -> {mod}")
    assert top_level == [], f"Top-level provider -> apps imports: {top_level}"
    assert sorted(lazy - ALLOWED_PROVIDER_LAZY_APP_IMPORTS) == []


def test_installed_apps_and_provider_contracts(settings) -> None:
    local_apps = [app for app in settings.INSTALLED_APPS if app.startswith("apps.")]
    assert len(local_apps) <= MAX_LOCAL_APPS

    assert not (REPO_ROOT / "providers/youtube_upload.py").exists()
    assert VISIBILITY == ("private", "unlisted", "public")
    valid = {"privacy_status": "unlisted", "self_declared_made_for_kids": False, "youtube_notice_acknowledged": True}
    assert upload_issue("Launch video", "Clean description", valid) == ""
    assert upload_issue("Launch video", "Desc", {**valid, "privacy_status": "draft"}) != ""
    assert upload_issue("Launch video", "Desc", {**valid, "self_declared_made_for_kids": "no"}) != ""
    assert upload_issue("<bad>", "Desc", valid) != ""
    assert upload_issue("Launch video", "x" * 5001, valid) != ""
    assert upload_issue("Launch video", "Desc", {**valid, "youtube_notice_acknowledged": False}) != ""

    assert issubclass(InstagramProvider, _InstagramGraphProvider)
    assert issubclass(InstagramLoginProvider, _InstagramGraphProvider)
    assert InstagramProvider({}).platform_name == "Instagram"
    assert InstagramLoginProvider({}).platform_name == "Instagram (Direct)"
    assert InstagramProvider._api_base != InstagramLoginProvider._api_base
    assert InstagramProvider._require_insights_success is True
    assert InstagramLoginProvider._require_insights_success is False

    settings.PLATFORM_INSTAGRAM_UNIFIED_CONFIG_ID = "123456"
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {"instagram": {"app_id": "id", "app_secret": "sec"}}
    assert instagram_unified.config_id() == "123456"
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {"instagram": {"client_id": "id", "client_secret": ""}}
    assert instagram_unified.config_id() == ""

    assert reverse("telegram_webhook") == "/webhooks/telegram/"
    assert reverse("resend_webhook") == "/webhooks/resend/"
