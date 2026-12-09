"""Every place that offers a bulk selection also offers invert.

Selecting twenty of twenty-four Pages by hand is the usual reason someone wants
"select the rest"; each selection surface carries its own control, so each is
checked here rather than assumed to inherit one.
"""

from pathlib import Path

import pytest

pytestmark = pytest.mark.django_db

REPO = Path(__file__).resolve().parents[1]


def test_generic_picker_toolbar_has_an_invert_button():
    html = (REPO / "templates/components/_picker_controls.html").read_text(encoding="utf-8")
    assert "data-picker-invert" in html
    assert '@click="invert()"' in html
    assert "Invert shown" in html


def test_generic_picker_invert_flips_only_the_shown_ids_and_respects_the_cap():
    script = (REPO / "static/js/scoped-picker.js").read_text(encoding="utf-8")
    invert = script.split("invert() {", 1)[1].split("setShown(check) {", 1)[0]
    # Uncheck what is shown and checked, check what is shown and unchecked.
    assert "shown.has(id)" in invert
    assert "!before.includes(id)" in invert
    # A capped picker never grows past its limit.
    assert "slice(0, Math.max(before.length, limit))" in invert


def test_calendar_bulk_bar_has_an_invert_button():
    html = (REPO / "templates/calendar/partials/_selection_controls.html").read_text(encoding="utf-8")
    assert "$store.sel.invert()" in html
    assert "Invert visible posts" in html


def test_calendar_store_invert_mirrors_the_visible_rows():
    script = (REPO / "templates/calendar/partials/_bulk_selection_script.html").read_text(encoding="utf-8")
    invert = script.split("invert() {", 1)[1].split("clear() {", 1)[0]
    assert "this.rows().map(el => el.dataset.bulkRow)" in invert
    assert "!this.has(id)" in invert
    # Busy means a bulk request is in flight; selection must not change under it.
    assert "if (this.busy) return;" in invert


def test_inbox_bulk_bar_has_an_invert_button():
    html = (REPO / "templates/inbox/feed.html").read_text(encoding="utf-8")
    assert "invertVisible()" in html
    assert "Invert visible" in html
    assert "box.checked = !box.checked" in html
