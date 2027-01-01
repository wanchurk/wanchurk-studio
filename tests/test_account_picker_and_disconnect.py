"""Picking an account out of a long list, and getting rid of one at all.

Two complaints from a workspace with 24 Pages: the composer's account row had no
way to narrow it, and the disconnect control was a bare ✕ that read as "dismiss
this card" (the detail page had none at all).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.django_db

REPO = Path(__file__).resolve().parents[1]


def _read(path: str) -> str:
    return (REPO / path).read_text(encoding="utf-8")


def _read_compose_bundle() -> str:
    parts = [REPO / "templates/composer/compose.html"]
    parts.extend(sorted((REPO / "templates/composer/partials").glob("_compose_*.html")))
    return "\n".join(path.read_text(encoding="utf-8") for path in parts)


def test_the_composer_account_row_has_a_search_field():
    html = _read_compose_bundle()
    assert 'x-model.debounce.80ms="accountQuery"' in html
    assert "Filter accounts" in html
    assert "Search by name or handle" in html


def test_the_search_narrows_pills_by_name_handle_and_platform():
    html = _read_compose_bundle()
    # Each pill declares the haystack it matches on, so a Page is findable by
    # its name, its handle or the platform label.
    pills = re.findall(r'class="acct-pill".*?x-show="matchesAccountQuery\((.*?)\)"', html, re.S)
    assert pills, "no pill carries the filter"
    haystack = pills[0]
    assert "{{ account.account_name" in haystack
    assert "account.account_handle" in haystack


def test_the_filter_helper_treats_an_empty_query_as_no_filter():
    html = _read_compose_bundle()
    helper = html.split("matchesAccountQuery(haystack) {", 1)[1].split("},", 1)[0]
    assert "return !query" in helper
    assert "toLowerCase" in helper


def test_a_hidden_pill_is_not_selectable_by_select_all():
    """The picker scans for visible items; x-show removes them from that set."""
    script = _read("static/js/scoped-picker.js")
    scan = script.split("scan = () => {", 1)[1].split("};", 1)[0]
    assert "getClientRects().length" in scan
    assert "getComputedStyle(el).visibility" in scan


def test_the_account_card_names_the_disconnect_action():
    html = _read("templates/social_accounts/partials/_account_card.html")
    trigger = re.search(r'data-disconnect-trigger="\{\{ account\.id \}\}"', html)
    assert trigger, "the card lost its disconnect trigger"
    button = html[: trigger.end()]
    tail = button[button.rindex("<button") :]
    assert "Disconnect" in tail  # a label, not only an icon


def test_the_disconnect_endpoint_is_reachable_from_the_detail_page():
    html = _read("templates/social_accounts/account_detail.html")
    assert "social_accounts:disconnect" in html
    assert 'method="post"' in html
    assert "Disconnect this account" in html
    # The confirmation has to say what is destroyed, not just ask "are you sure".
    assert "cannot be undone" in html
    # Interpolated sentences bypass the render-time dictionary, so both
    # languages are spelled out rather than left to the dictionary.
    assert "ui_is_zh" in html
    assert "此操作不可撤销" in html


def test_the_card_explains_disconnect_in_both_languages():
    html = _read("templates/social_accounts/partials/_account_card.html")
    assert "仅从 {{ brand_name }} 移除该账号" in html
    assert "This removes the account from {{ brand_name }} only" in html


def test_both_surfaces_post_to_the_same_endpoint():
    card = _read("templates/social_accounts/partials/_account_card.html")
    detail = _read("templates/social_accounts/account_detail.html")
    url = "{% url 'social_accounts:disconnect' workspace_id=workspace_id account_id=account.id %}"
    assert url in card
    assert url in detail
