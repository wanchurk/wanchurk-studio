"""A translation tag must never reach the page as text.

``{% trans "…" %}`` with a line break inside the quoted string is not parsed:
Django's lexer emits the whole tag as literal text, so a wrapped string (what
a formatter produces on a long sentence) shows up on screen verbatim. Prose
that needs wrapping belongs in ``{% blocktrans trimmed %}``.
"""

import re
from pathlib import Path

import pytest
from django.template import engines

pytestmark = pytest.mark.django_db

REPO = Path(__file__).resolve().parents[1]
WRAPPED_TRANS = re.compile(r'\{%\s*trans\s+"[^"%]*\n[^"]*"\s*%\}', re.S)


def _templates() -> list[Path]:
    return [p for p in REPO.glob("templates/**/*.html")] + [p for p in REPO.glob("apps/**/templates/**/*.html")]


def test_no_trans_tag_wraps_its_string_across_lines():
    offenders = []
    for path in _templates():
        text = path.read_text(encoding="utf-8")
        for match in WRAPPED_TRANS.finditer(text):
            line = text[: match.start()].count("\n") + 1
            offenders.append(f"{path.relative_to(REPO)}:{line}")
    assert offenders == [], "wrap these in blocktrans trimmed: " + ", ".join(offenders)


def test_a_wrapped_trans_literal_really_does_leak():
    """The regression this file guards against, pinned at the engine level."""
    template = engines["django"].from_string('{% load i18n %}{% trans "one.\n  two." %}')
    rendered = template.render({})
    assert rendered.strip() == '{% trans "one.\n  two." %}'


def test_blocktrans_trimmed_is_the_safe_way_to_wrap():
    template = engines["django"].from_string("{% load i18n %}{% blocktrans trimmed %}one.\n  two.{% endblocktrans %}")
    assert template.render({}).strip() == "one.\n  two."
