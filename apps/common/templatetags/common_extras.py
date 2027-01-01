import json

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

from apps.common.context_processors import _SIDEBAR_NETWORKS
from apps.common.validators import MAX_TAGS
from apps.credentials.models import PlatformCredential
from apps.ui_zh.middleware import lookup

register = template.Library()

_CANONICAL_PLATFORM_MAP: dict[str, str] = {
    **{raw: cid for raw, (cid, _) in _SIDEBAR_NETWORKS.items()},
    "twitter": "x",
    "shopify_blog": "shopify",
}
_PLATFORM_LABELS: dict[str, str] = {
    **dict(PlatformCredential.Platform.choices),
    **{cid: label for cid, label in _SIDEBAR_NETWORKS.values()},
    "x": "X",
}


@register.simple_tag
def tag_selection_limit():
    """Use the post / idea save limit in every tag picker, including the sidebar."""
    return MAX_TAGS


@register.simple_tag
def signup_mode():
    """The configured SIGNUP_MODE, so the closed-signup notice can say why."""
    from django.conf import settings

    return settings.SIGNUP_MODE


@register.simple_tag(takes_context=True)
def invite_lapsed(context):
    """Whether the visitor's invitation expired or was used since they followed it."""
    from apps.accounts.signup_links import has_lapsed_invite

    return has_lapsed_invite(context.get("request"))


@register.filter
def canonical_platform(platform: str) -> str:
    """Canonical channel slug shared by overview deck, templates, and squircles."""
    key = str(platform or "").strip()
    return _CANONICAL_PLATFORM_MAP.get(key, key)


@register.filter
def platform_brand_label(platform: str) -> str:
    """Human-readable channel brand label from repo platform single sources."""
    key = str(platform or "").strip()
    if not key:
        return ""
    cid = canonical_platform(key)
    return str(_PLATFORM_LABELS.get(cid) or cid.replace("_", " ").title())


@register.filter(is_safe=True)
def json_attr(value):
    """Serialize a Python value as a JSON literal safe to embed inside an
    HTML attribute (e.g. Alpine.js x-data).

    json.dumps produces JSON, then HTML-escape covers &, <, >, ", '. The
    browser HTML-decodes the attribute value before the JS engine parses
    it, so Alpine still sees valid JSON.

    Pass Python values (list/dict/None), NOT pre-serialized JSON strings.
    None and empty-string (Django's `string_if_invalid` fallback when a
    template variable like `post.tags` doesn't resolve) both become `[]`,
    matching the prior `|default:'[]'|safe` idiom.
    """
    if value is None or value == "":
        return mark_safe(escape("[]"))
    return mark_safe(escape(json.dumps(value, ensure_ascii=False, default=str)))


@register.inclusion_tag("components/ui_select.html", takes_context=True)
def ui_select(
    context,
    *,
    model,
    options,
    multiple=False,
    onchange="",
    placeholder="Select",
    value_field="id",
    label_field="",
    icon_field="",
    icon="",
):
    """A styled single/multi select dropdown (Alpine + checkbox/click list).

    A drop-in upgrade for a plain ``<select>`` in an Alpine/HTMX toolbar. The
    panel is ``position: fixed`` (anchored on open) so an ``overflow`` filter
    row can't clip it. Bind it to a property in the enclosing ``x-data`` scope:
    an **array** when ``multiple`` (empty = "all"), otherwise a **string**.

    Params:
      model        Alpine expression holding the selection, e.g. "filters.status".
      options      iterable of model instances, or value/label/icon dicts. A
                   multi-select dict can set ``disabled=True`` to exclude a choice.
      multiple     checkbox multi-select (True) vs single-select (False).
      onchange     Alpine expression run after a change, e.g. "reloadTab()".
      placeholder  trigger label shown when nothing is selected.
      value_field / label_field / icon_field
                   attribute names read off model instances (ignored for dicts).
                   ``icon_field`` is read as a platform code and rendered as a
                   per-option badge.
      icon         leading glyph for the trigger itself — one of
                   status / channel / tag / clock (see components/_filter_icon.html).
                   Omit for no icon.
    """
    norm = []
    for o in options:
        if isinstance(o, dict):
            value, label, opt_icon = o.get("value"), o.get("label"), o.get("icon")
        elif isinstance(o, (tuple, list)) and len(o) >= 2:
            # (value, label) pairs, e.g. Django `choices`.
            value, label, opt_icon = o[0], o[1], None
        elif isinstance(o, str):
            value = label = o
            opt_icon = None
        else:
            value = getattr(o, value_field, None)
            label = getattr(o, label_field) if label_field else str(o)
            opt_icon = getattr(o, icon_field, None) if icon_field else None
        norm.append(
            {
                "value": str(value) if value is not None else "",
                "label": label,
                "icon": opt_icon,
                "disabled": isinstance(o, dict) and bool(o.get("disabled")),
            }
        )

    return {
        "model": model,
        "options": norm,
        # value+label only, for the Alpine trigger-label lookup in single mode.
        "options_js": [{"value": o["value"], "label": str(o["label"])} for o in norm],
        "multiple": bool(multiple),
        "onchange": onchange,
        # The placeholder lands inside an Alpine JS string literal, where the
        # render-time dictionary cannot reach it, so translate it here.
        "placeholder": lookup(placeholder) if context.get("ui_is_zh") else placeholder,
        "icon": icon,
    }
