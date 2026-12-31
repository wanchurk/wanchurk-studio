"""Layer-0 extension registry for optional deployment modules (stdlib only)."""

from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
from importlib.util import find_spec
from typing import Any

_context_providers: dict[str, list[Any]] = {}
_social_pre_login: dict[str, list[Any]] = {}
_social_auth_error: dict[str, list[Any]] = {}


def register_context(slot: str, fn: Callable[[Any], dict[str, Any]]) -> None:
    if fn not in (bucket := _context_providers.setdefault(slot, [])):
        bucket.append(fn)


def get_context(slot: str, request: Any) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for fn in _context_providers.get(slot, ()):
        if data := fn(request):
            merged.update(data)
    return merged


def register_social_login_hook(provider_id: str, *, pre_login: Any = None, on_auth_error: Any = None) -> None:
    for hook, store in ((pre_login, _social_pre_login), (on_auth_error, _social_auth_error)):
        if hook is not None and hook not in (bucket := store.setdefault(provider_id, [])):
            bucket.append(hook)


def has_social_pre_login(provider_id: str) -> bool:
    return bool(_social_pre_login.get(provider_id))


def run_social_pre_login(provider_id: str, request: Any, sociallogin: Any) -> None:
    for hook in _social_pre_login.get(provider_id, ()):
        hook(request, sociallogin)


def run_social_auth_error(provider_id: str, request: Any, **kwargs: Any) -> Any:
    for hook in _social_auth_error.get(provider_id, ()):
        if (response := hook(request, **kwargs)) is not None:
            return response
    return None


def _import_optional(module_path: str) -> Any | None:
    try:
        spec = find_spec(module_path)
    except (ModuleNotFoundError, ValueError):
        return None
    return import_module(module_path) if spec is not None else None


def load_optional_extension(module_path: str) -> None:
    if callable(register := getattr(_import_optional(module_path), "register_extensions", None)):
        register()


def discover_optional_urlpatterns(module_path: str, attr: str = "urlpatterns") -> list[Any]:
    return list(getattr(_import_optional(module_path), attr, ()))
