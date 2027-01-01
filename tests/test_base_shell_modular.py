"""End-to-end rendering and block-inheritance tests for modularized base.html."""

from __future__ import annotations

import re
from typing import Any

import pytest
from django.template import engines
from django.test import RequestFactory, override_settings
from django.urls import reverse

from apps.ui_zh import language

pytestmark = pytest.mark.django_db

_INLINE_SCRIPT_RE = re.compile(r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", re.S | re.I)
_NONCE_ATTR_RE = re.compile(r'\bnonce="([^"]+)"')
_SRC_ATTR_RE = re.compile(r'\bsrc="[^"]+"')
_JSON_SCRIPT_RE = re.compile(r'\btype="application/json"', re.I)


def _assert_inline_scripts_have_csp_nonce(html: str, expected_nonce: str | None = None) -> None:
    inline_scripts = [
        m
        for m in _INLINE_SCRIPT_RE.finditer(html)
        if not _SRC_ATTR_RE.search(m.group("attrs")) and not _JSON_SCRIPT_RE.search(m.group("attrs"))
    ]
    assert inline_scripts, "Expected inline scripts in rendered shell"
    for match in inline_scripts:
        nonce_match = _NONCE_ATTR_RE.search(match.group("attrs"))
        assert nonce_match is not None, f"Inline script missing CSP nonce: {match.group(0)[:120]}"
        assert nonce_match.group(1), "Inline script has empty CSP nonce"
        if expected_nonce is not None:
            assert nonce_match.group(1) == expected_nonce


def _csp_nonce_from_header(response: Any) -> str | None:
    csp = response.headers.get("Content-Security-Policy", "")
    match = re.search(r"'nonce-([^']+)'", csp)
    return match.group(1) if match else None


@override_settings(UI_LANGUAGE="zh-hans")
@pytest.mark.parametrize(
    ("lang", "home_label", "switch_label", "lang_heading"),
    [
        ("en", "Go to my home", "Switch workspace", "Language"),
        ("zh", "返回我的主页", "切换工作区", "界面语言"),
    ],
)
def test_authenticated_workspace_shell_renders_all_partials(client, user, lang, home_label, switch_label, lang_heading):
    user.refresh_from_db()
    ws_id = user.last_workspace_id
    assert ws_id is not None

    client.force_login(user)
    client.cookies[language.LANGUAGE_COOKIE] = lang

    dash_resp = client.get(reverse("dashboard"))
    assert dash_resp.status_code == 200
    dash_html = dash_resp.content.decode("utf-8")
    dash_templates = {t.name for t in dash_resp.templates}
    assert {
        "base.html",
        "partials/_base_head_assets.html",
        "partials/_sidebar_header.html",
        "partials/_sidebar_footer.html",
        "partials/_base_footer_scripts.html",
    }.issubset(dash_templates)
    assert home_label in dash_html
    assert switch_label in dash_html
    assert lang_heading in dash_html
    _assert_inline_scripts_have_csp_nonce(dash_html, _csp_nonce_from_header(dash_resp))

    compose_resp = client.get(reverse("composer:compose", kwargs={"workspace_id": ws_id}))
    assert compose_resp.status_code == 200
    html = compose_resp.content.decode("utf-8")
    compose_templates = {t.name for t in compose_resp.templates}
    assert {
        "base.html",
        "partials/_base_head_assets.html",
        "partials/_sidebar_header.html",
        "partials/_create_idea_modal.html",
        "partials/_sidebar_footer.html",
        "partials/_base_footer_scripts.html",
    }.issubset(compose_templates)

    # Head assets + pre-paint theme/sidebar script
    assert "css/dist/styles.css" in html
    assert "sidebarCollapsed" in html
    assert ".idea-modal-overlay" in html
    # Workspace switcher & Create Idea modal
    assert 'id="workspace-sidebar"' in html
    assert 'id="workspace-picker"' in html
    assert 'x-data="sidebarNewMenu()"' in html
    assert reverse("composer:idea_create", kwargs={"workspace_id": ws_id}) in html
    assert "function sidebarNewMenu()" in html
    assert "window.ideaModalHelpers" in html
    # Org footer popover (language + theme + team/settings/logout)
    assert "sidebar-org-footer" in html
    assert 'data-theme-option="light"' in html
    assert 'data-theme-option="dark"' in html
    assert reverse("ui_zh:set_language") in html
    assert reverse("members:list") in html
    assert reverse("accounts:settings") in html
    assert reverse("accounts:logout") in html
    # Footer scripts & Create Workspace modal
    assert "js/htmx.min.js" in html
    assert "js/alpine.min.js" in html
    assert "htmx:configRequest" in html
    assert "htmx:responseError" in html
    assert "@open-create-ws.window" in html
    assert reverse("workspaces:create") in html
    _assert_inline_scripts_have_csp_nonce(html, _csp_nonce_from_header(compose_resp))


@override_settings(UI_LANGUAGE="zh-hans")
@pytest.mark.parametrize(
    ("lang", "expected_copy", "forbidden_copy"),
    [
        ("en", "Welcome back", "欢迎回来"),
        ("zh", "欢迎回来", "Welcome back"),
    ],
)
def test_anonymous_login_renders_auth_shell(client, lang, expected_copy, forbidden_copy):
    client.cookies[language.LANGUAGE_COOKIE] = lang
    resp = client.get(reverse("account_login"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    used = {t.name for t in resp.templates}
    assert {"base.html", "partials/_base_head_assets.html", "partials/_base_footer_scripts.html"}.issubset(used)
    assert "partials/_sidebar_header.html" not in used
    assert "partials/_create_idea_modal.html" not in used
    assert "partials/_sidebar_footer.html" not in used
    assert "auth-bg" in html
    assert 'id="workspace-sidebar"' not in html
    assert "function sidebarNewMenu()" not in html
    assert expected_copy in html
    assert forbidden_copy not in html
    _assert_inline_scripts_have_csp_nonce(html, _csp_nonce_from_header(resp))


def test_settings_layout_overrides_sidebar_nav_and_keeps_footer(client, user):
    client.force_login(user)
    resp = client.get(reverse("accounts:settings"))
    assert resp.status_code == 200
    _, _, body_html = resp.content.decode("utf-8").partition("</head>")
    assert 'class="sidebar-connect-channels"' not in body_html
    assert "sidebar-org-footer" in body_html
    assert 'id="workspace-picker"' in body_html


def test_child_template_can_override_all_base_shell_blocks(user: Any) -> None:
    child_src = """
    {% extends "base.html" %}
    {% block html_lang %}en-custom{% endblock %}
    {% block html_style %}--custom-token: 1;{% endblock %}
    {% block title %}Custom Shell Title{% endblock %}
    {% block extra_head %}<meta name="x-shell-probe" content="head-ok">{% endblock %}
    {% block sidebar_nav %}<a id="custom-sidebar-item" href="#">Custom Nav</a>{% endblock %}
    {% block page_header %}<h1 id="custom-page-header">Custom Header</h1>{% endblock %}
    {% block content %}<section id="custom-main-body">Body Content</section>{% endblock %}
    {% block extra_js %}<script nonce="{{ request.csp_nonce }}">window.__shellExtraJs = true;</script>{% endblock %}
    """
    request: Any = RequestFactory().get("/")
    request.user = user
    request.csp_nonce = "test-nonce-123"
    request.workspace = None
    request.org = None

    rendered = (
        engines["django"]
        .from_string(child_src)
        .render(
            {"brand_name": "Studio", "LANGUAGE_CODE": "en", "can_create_workspace": False},
            request=request,
        )
    )
    head_part, _, body_part = rendered.partition("</head>")
    assert '<html lang="en-custom" style="--custom-token: 1;">' in head_part
    assert "<title>Custom Shell Title</title>" in head_part
    assert '<meta name="x-shell-probe" content="head-ok">' in head_part
    assert '<a id="custom-sidebar-item" href="#">Custom Nav</a>' in body_part
    assert '<h1 id="custom-page-header">Custom Header</h1>' in body_part
    assert '<section id="custom-main-body">Body Content</section>' in body_part
    assert "window.__shellExtraJs = true;" in body_part
    assert body_part.index("js/alpine.min.js") < body_part.index("window.__shellExtraJs = true;")
    _assert_inline_scripts_have_csp_nonce(rendered, expected_nonce="test-nonce-123")
