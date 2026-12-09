"""Dark mode is token-driven, and the controls added for groups and publish mode use it.

Inline hex survives a token re-point untouched, which is exactly how the first
version of these rows turned white-on-white under dark and carried a UA font
into a page set in --font-body.
"""

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.django_db

REPO = Path(__file__).resolve().parents[1]
STYLES = (REPO / "theme/static_src/src/styles.css").read_text(encoding="utf-8")


def block(selector: str) -> str:
    """The declarations of one rule, whatever spacing the author aligned."""
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", STYLES)
    assert match, f"{selector} is missing"
    return match.group(1)


def _hex_styles(path: str) -> list[str]:
    text = (REPO / path).read_text(encoding="utf-8")
    # A var() with a hex fallback still follows the theme; a bare hex does not.
    return [
        m
        for m in re.findall(r'style="[^"]*(?:background|color)\s*:\s*#[0-9a-fA-F]{3,6}[^"]*"', text)
        if "var(" not in m
    ]


@pytest.mark.parametrize(
    "template",
    [
        "templates/composer/compose.html",
        "templates/client_portal/_client_card.html",
        "templates/approvals/partials/version_diff.html",
    ],
)
def test_no_bare_hex_colours_left_in_these_views(template):
    assert _hex_styles(template) == []


@pytest.mark.parametrize(
    "selector",
    [".sel-row", ".sel-chip", ".sel-new", ".sel-btn", ".sel-seg", ".sel-label", ".sel-hint", ".sel-error"],
)
def test_selection_classes_read_semantic_tokens(selector):
    assert "var(--" in block(selector)


def test_selection_rows_inherit_the_page_font():
    # A bare <button>/<input> with an inline font-size falls back to the UA font.
    for selector in (".sel-row", ".sel-label", ".sel-chip-main", ".sel-btn", ".sel-new-input"):
        declarations = block(selector)
        assert "font: inherit" in declarations or "var(--font-body)" in declarations


def test_status_controls_use_status_tokens_not_pastels():
    for selector in (".s-btn-changes", ".s-btn-reject", ".s-btn-hold", ".s-diff-add", ".s-diff-remove"):
        declarations = block(selector)
        assert "var(--" in declarations
        assert not re.search(r"#[0-9a-fA-F]{6}", declarations)


def test_dark_theme_re_points_the_hold_tokens():
    dark = STYLES.split("html.dark {", 1)[1]
    assert "--hold-soft:" in dark
    assert "--hold-700:" in dark


def test_dark_theme_covers_the_mid_step_status_colours_the_templates_use():
    # 500/600-step text is what the validation lines and counters use; on
    # #1B1817 the light values sit near 2:1.
    for utility in (
        ".text-red-600",
        ".text-red-500",
        ".text-green-600",
        ".text-blue-600",
        ".text-amber-600",
        ".text-emerald-600",
        ".text-indigo-600",
    ):
        assert f"html.dark {utility}" in STYLES


def test_dark_theme_dims_the_focus_rings():
    assert r"html.dark .focus\:ring-orange-100:focus" in STYLES
    assert r"html.dark .focus\:ring-orange-200:focus" in STYLES
