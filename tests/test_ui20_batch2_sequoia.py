"""End-to-end Django, CSP, WCAG 2.1 AA, YouTube policy, and DOM contract tests for #20 Batch 2 Sequoia UI."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.template.loader import render_to_string
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import ComposerAccountGroup, PlatformPost, Post
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.ui_zh import language

pytestmark = pytest.mark.django_db

REPO = Path(__file__).resolve().parents[1]
_INLINE_SCRIPT_RE = re.compile(r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", re.S | re.I)
_NONCE_ATTR_RE = re.compile(r'\bnonce="([^"]+)"')
_SRC_ATTR_RE = re.compile(r'\bsrc="[^"]+"')
_JSON_SCRIPT_RE = re.compile(r'\btype="application/json"', re.I)
_HEX_STYLE_RE = re.compile(r'style="[^"]*(?:background|color)\s*:\s*#[0-9a-fA-F]{3,6}[^"]*"')
_BB_RESIDUE_RE = re.compile(
    "|".join(
        [
            "bright" + "bean",
            "post" + "bean",
            "bb" + "_studio",
            "bb-toast",
            "bbFailure",
            "__bbToastInit",
            r"(^|[^a-zA-Z0-9])bb-[a-z]",
        ]
    ),
    re.I,
)

BATCH2_TEMPLATES = (
    "templates/social_accounts/list.html",
    "templates/social_accounts/connect.html",
    "templates/social_accounts/partials/_account_card.html",
    "templates/social_accounts/partials/_status_badge.html",
    "templates/social_accounts/partials/_connect_account_modal.html",
    "templates/calendar/calendar.html",
    "templates/calendar/partials/publish_list_shell.html",
    "templates/calendar/partials/publish_calendar_shell.html",
    "templates/calendar/partials/publish_queue.html",
    "templates/calendar/partials/publish_drafts.html",
    "templates/calendar/partials/publish_sent.html",
    "templates/calendar/partials/publish_approvals.html",
    "templates/approvals/partials/_toasts.html",
    "templates/calendar/partials/_bulk_selection_script.html",
    "templates/composer/partials/_compose_script_media_and_pickers.html",
)


def _rel_lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    rgb = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(fg: str, bg: str) -> float:
    l1, l2 = _rel_lum(fg), _rel_lum(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _blend_rgba_over(fg_rgba: tuple[int, int, int, float], bg_hex: str) -> str:
    h = bg_hex.lstrip("#")
    br, bg_c, bb = (int(h[i : i + 2], 16) for i in (0, 2, 4))
    r, g, b, a = fg_rgba
    out = (round(r * a + br * (1 - a)), round(g * a + bg_c * (1 - a)), round(b * a + bb * (1 - a)))
    return "#{:02X}{:02X}{:02X}".format(*out)


def _parse_css_tokens(css_text: str, selector: str) -> dict[str, str]:
    match = re.search(rf"{re.escape(selector)}\s*\{{(.*?)\n\}}", css_text, re.S)
    assert match is not None, f"CSS block not found: {selector}"
    return dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", match.group(1)))


def _resolve_color(val: str, tokens: dict[str, str], base_bg: str) -> str:
    cur = val.strip()
    while cur.startswith("var("):
        inner = cur[4:-1].split(",")[0].strip()
        cur = tokens[inner].strip()
    if cur.startswith("#") and len(cur) == 7:
        return cur
    m = re.match(r"rgba\(\s*(\d+),\s*(\d+),\s*(\d+),\s*([0-9.]+)\s*\)", cur)
    assert m is not None, f"Unsupported color syntax: {cur}"
    return _blend_rgba_over((int(m.group(1)), int(m.group(2)), int(m.group(3)), float(m.group(4))), base_bg)


def _assert_all_inline_scripts_have_csp_nonce(resp: Any) -> None:
    html = resp.content.decode("utf-8")
    csp = resp.headers.get("Content-Security-Policy", "")
    nonce_match = re.search(r"'nonce-([^']+)'", csp)
    expected_nonce = nonce_match.group(1) if nonce_match else None
    for match in _INLINE_SCRIPT_RE.finditer(html):
        attrs = match.group("attrs")
        if _SRC_ATTR_RE.search(attrs) or _JSON_SCRIPT_RE.search(attrs):
            continue
        found = _NONCE_ATTR_RE.search(attrs)
        assert found is not None and found.group(1), f"Inline script missing CSP nonce: {attrs}"
        if expected_nonce is not None:
            assert found.group(1) == expected_nonce


def test_zero_bb_toast_residue_and_zero_bare_hex_in_batch2_templates() -> None:
    for rel in BATCH2_TEMPLATES:
        text = (REPO / rel).read_text(encoding="utf-8")
        assert not _BB_RESIDUE_RE.search(text), f"Legacy bb- token found in {rel}"
        bare_hex = [m for m in _HEX_STYLE_RE.findall(text) if "var(" not in m]
        assert bare_hex == [], f"Bare hex inline style found in {rel}: {bare_hex}"

    # Zero legacy bb- CSS/template residue across templates/, theme/static_src/, and static/
    for root_rel in ("templates", "theme/static_src", "static"):
        for path in (REPO / root_rel).rglob("*"):
            if path.is_file() and path.suffix in {".html", ".css", ".js", ".txt"}:
                assert not _BB_RESIDUE_RE.search(path.read_text(encoding="utf-8")), f"bb- residue in {path}"

    # Verify compiled Tailwind bundle includes Batch 2 Sequoia classes & zero bb- classes
    compiled = (REPO / "theme/static/css/dist/styles.css").read_text(encoding="utf-8")
    for token in ("sq-accounts-split", "sq-dashed-connect-card", "sq-platform-tile", "sq-modal-card", "sq-checkbox"):
        assert token in compiled
    assert not _BB_RESIDUE_RE.search(compiled)

    # Verify translations.json remains strictly sorted
    trans = json.loads((REPO / "apps/ui_zh/translations.json").read_text(encoding="utf-8"))
    assert list(trans.keys()) == sorted(trans.keys())


def test_batch2_status_chips_modals_and_toasts_wcag_aa_both_themes() -> None:
    styles = (REPO / "theme/static_src/src/styles.css").read_text(encoding="utf-8")
    sequoia = (REPO / "theme/static_src/src/sequoia.css").read_text(encoding="utf-8")

    light = {**_parse_css_tokens(styles, ":root"), **_parse_css_tokens(sequoia, ":root")}
    dark = {**_parse_css_tokens(styles, "html.dark"), **_parse_css_tokens(sequoia, "html.dark")}

    # Light Warm Paper Beige & Dark Pure #000000 OLED Black anchor check
    assert light["--surface-page"] == "#F4EFE4"
    assert light["--surface-0"] == "#FCF9F2"
    assert dark["--surface-page"] == "#000000"
    assert dark["--surface-0"] == "#0A0A0C"

    # Status chip pairs: (fg_token, bg_token) — must achieve >= 4.5:1 WCAG 2.1 AA in BOTH themes
    chip_pairs = (
        ("--text-secondary", "--surface-1"),  # draft
        ("--accent-text", "--accent-soft"),  # pending_review / pending_client / changes_requested
        ("--info-700", "--info-soft"),  # scheduled
        ("--success-700", "--success-soft"),  # published / connected pill
        ("--status-approved-fg", "--status-approved-bg"),  # approved
        ("--status-publishing-fg", "--status-publishing-bg"),  # publishing
        ("--warning-700", "--warning-soft"),  # partially_published / token_expiring
        ("--error-700", "--error-soft"),  # failed / rejected / error
        ("--hold-700", "--hold-soft"),  # on_hold
    )
    for theme_name, tokens, page_bg in (("light", light, "#F9F5EC"), ("dark", dark, "#000000")):
        card_bg = _resolve_color(tokens["--surface-0"], tokens, page_bg)
        for fg_key, bg_key in chip_pairs:
            fg_hex = _resolve_color(tokens[fg_key], tokens, card_bg)
            bg_hex = _resolve_color(tokens[bg_key], tokens, card_bg)
            ratio = _contrast(fg_hex, bg_hex)
            assert ratio >= 4.5, f"{theme_name} chip {fg_key}({fg_hex}) on {bg_key}({bg_hex}) = {ratio:.2f}:1"

        # Toast title & body on --surface-0, modal labels on --surface-0 & --surface-1
        for text_key in ("--text-primary", "--text-secondary", "--text-tertiary", "--accent-text"):
            fg_hex = _resolve_color(tokens[text_key], tokens, card_bg)
            for surface_key in ("--surface-0", "--surface-1"):
                bg_hex = _resolve_color(tokens[surface_key], tokens, page_bg)
                ratio = _contrast(fg_hex, bg_hex)
                assert ratio >= 4.5, f"{theme_name} {text_key} on {surface_key} = {ratio:.2f}:1"


@override_settings(UI_LANGUAGE="zh-hans")
@pytest.mark.parametrize(
    ("lang", "empty_copy", "modal_title"),
    [
        ("en", "No accounts connected yet", "Connect Account"),
        ("zh", "还没有连接账号", "账号授权"),
    ],
)
def test_social_accounts_list_empty_state_and_modal_en_zh(
    client: Any, user: Any, lang: str, empty_copy: str, modal_title: str
) -> None:
    ws = WorkspaceMembership.objects.get(user=user).workspace
    client.force_login(user)
    client.cookies[language.LANGUAGE_COOKIE] = lang

    resp = client.get(reverse("social_accounts:list", kwargs={"workspace_id": ws.id}))
    assert resp.status_code == 200
    _assert_all_inline_scripts_have_csp_nonce(resp)
    html = resp.content.decode("utf-8")
    assert not _BB_RESIDUE_RE.search(html)
    assert "sq-page-shell" in html
    assert "sq-accounts-split" in html
    assert empty_copy in html
    assert modal_title in html
    assert "data-connect-account-modal" in html
    assert 'name="group_id"' in html


@override_settings(UI_LANGUAGE="zh-hans")
@pytest.mark.parametrize("lang", ["en", "zh"])
def test_social_accounts_list_populated_filtered_and_youtube_policy(client: Any, user: Any, lang: str) -> None:
    membership = WorkspaceMembership.objects.get(user=user)
    ws = membership.workspace
    ig = SocialAccount.objects.create(
        workspace=ws,
        platform="instagram_login",
        account_platform_id="ig-b2-1",
        account_name="Sequoia Studio IG",
        account_handle="sequoia_ig",
    )
    yt = SocialAccount.objects.create(
        workspace=ws,
        platform="youtube",
        account_platform_id="UC-seq-123",
        account_name="Sequoia Studio YT",
        account_handle="@sequoia_yt",
    )
    group = ComposerAccountGroup.objects.create(membership=membership, name="Launch Team")
    group.accounts.add(ig, yt)

    client.force_login(user)
    client.cookies[language.LANGUAGE_COOKIE] = lang
    url = reverse("social_accounts:list", kwargs={"workspace_id": ws.id})

    resp = client.get(url)
    assert resp.status_code == 200
    _assert_all_inline_scripts_have_csp_nonce(resp)
    html = resp.content.decode("utf-8")

    # Filter invariant: data-account-filters precedes group <option> and #accounts-list
    filters_pos = html.index("data-account-filters")
    option_pos = html.index(">Launch Team</option>")
    list_pos = html.index('id="accounts-list"')
    assert filters_pos < option_pos < list_pos

    # Dashed connect card + real cards + disconnect confirmation markup
    assert "data-connect-card-trigger" in html
    assert "sq-dashed-connect-card" in html
    assert "sq-account-metrics" in html
    assert "data-account-confirm" in html
    assert "Sequoia Studio IG" in html
    assert "Sequoia Studio YT" in html

    # YouTube III.F.2.a: small account card uses neutral mini squircle (no icon-red.png inside #account-yt)
    yt_card = html.split(f'id="account-{yt.id}"', 1)[1].split("<!-- Posting Schedule -->", 1)[0]
    assert "sq-squircle-yt-mini" in yt_card
    assert "icon-red.png" not in yt_card
    assert "https://www.youtube.com/channel/UC-seq-123" in yt_card

    # Connect modal inside page renders YouTube at md (36px) with official icon-red.png on white clearspace
    modal_html = html.split("data-connect-account-modal", 1)[1]
    assert "sq-squircle-md sq-squircle-yt" in modal_html
    assert "brand/youtube/icon-red.png" in modal_html

    # Filtered search works cleanly
    filtered = client.get(url, {"q": "Sequoia Studio IG", "group": str(group.pk)})
    assert filtered.status_code == 200
    assert list(filtered.context["accounts"]) == [ig]


def test_connect_account_modal_16_tiles_fail_closed_and_youtube_clearspace(user: Any) -> None:
    membership = WorkspaceMembership.objects.get(user=user)
    ws = membership.workspace
    group = ComposerAccountGroup.objects.create(membership=membership, name="Storefront")

    tiles = [
        {"key": "youtube", "value": "youtube", "label": "YouTube", "login_method": "", "available": True},
        {"key": "instagram", "value": "instagram", "label": "Instagram", "login_method": "", "available": True},
        {"key": "tiktok", "value": "tiktok", "label": "TikTok", "login_method": "", "available": False},
        {"key": "facebook", "value": "facebook", "label": "Facebook", "login_method": "", "available": True},
        {"key": "threads", "value": "threads", "label": "Threads", "login_method": "", "available": False},
        {"key": "pinterest", "value": "pinterest", "label": "Pinterest", "login_method": "", "available": False},
        {"key": "bluesky", "value": "bluesky", "label": "Bluesky", "login_method": "", "available": True},
        {"key": "mastodon", "value": "mastodon", "label": "Mastodon", "login_method": "", "available": True},
        {
            "key": "google_business",
            "value": "google_business",
            "label": "Google Business",
            "login_method": "",
            "available": False,
        },
        {"key": "whatsapp", "value": "whatsapp", "label": "WhatsApp", "login_method": "", "available": False},
        {"key": "devto", "value": "devto", "label": "DEV.to", "login_method": "", "available": True},
        {"key": "wordpress", "value": "wordpress", "label": "WordPress", "login_method": "", "available": True},
        {"key": "x", "value": "x", "label": "X", "login_method": "", "available": False},
        {"key": "discord", "value": "discord", "label": "Discord", "login_method": "", "available": False},
        {"key": "telegram", "value": "telegram", "label": "Telegram", "login_method": "", "available": False},
        {"key": "line", "value": "line", "label": "LINE", "login_method": "", "available": False},
    ]
    ctx = {
        "workspace_id": ws.id,
        "ui_is_zh": True,
        "accounts": [],
        "connected_accounts_count": 2,
        "groups": [group],
        "modal_platform_tiles": tiles,
        "sidebar_can_create_posts": True,
    }
    rendered = render_to_string("social_accounts/partials/_connect_account_modal.html", ctx)
    assert rendered.count("data-platform-tile=") == 16
    assert 'name="group_id"' in rendered and ">Storefront</option>" in rendered
    assert 'name="group_id"' not in render_to_string(
        "social_accounts/partials/_connect_account_modal.html", {**ctx, "sidebar_can_create_posts": False}
    )
    assert "sq-squircle sq-squircle-md sq-squircle-yt" in rendered
    assert "brand/youtube/icon-red.png" in rendered
    assert "<a " not in rendered  # YouTube PNG is never wrapped in an anchor

    # Fail-closed check: unconfigured TikTok tile is disabled; configured YouTube tile is clickable
    yt_btn = re.search(r"<button[^>]*data-platform-tile=\"youtube\"[^>]*>", rendered)
    tt_btn = re.search(r"<button[^>]*data-platform-tile=\"tiktok\"[^>]*>", rendered)
    assert yt_btn is not None and "disabled" not in yt_btn.group(0)
    assert tt_btn is not None and "disabled" in tt_btn.group(0) and 'aria-disabled="true"' in tt_btn.group(0)


@override_settings(UI_LANGUAGE="zh-hans")
def test_social_accounts_connect_page_sequoia_contract(client: Any, user: Any) -> None:
    ws = WorkspaceMembership.objects.get(user=user).workspace
    client.force_login(user)
    client.cookies[language.LANGUAGE_COOKIE] = "zh"

    resp = client.get(reverse("social_accounts:connect", kwargs={"workspace_id": ws.id}))
    assert resp.status_code == 200
    _assert_all_inline_scripts_have_csp_nonce(resp)
    html = resp.content.decode("utf-8")
    assert "连接平台" in html
    assert "sq-page-shell" in html
    assert "sq-squircle sq-squircle-md sq-squircle-yt" in html
    assert "brand/youtube/icon-red.png" in html


@override_settings(UI_LANGUAGE="zh-hans")
@pytest.mark.parametrize("tab", ["queue", "drafts", "approvals", "sent"])
def test_calendar_list_mode_all_tabs_sequoia_csp_and_zero_bb_toast(client: Any, user: Any, tab: str) -> None:
    ws = WorkspaceMembership.objects.get(user=user).workspace
    ig = SocialAccount.objects.create(
        workspace=ws,
        platform="instagram_login",
        account_platform_id="ig-cal-1",
        account_name="Calendar IG",
    )
    yt = SocialAccount.objects.create(
        workspace=ws,
        platform="youtube",
        account_platform_id="UC-cal-1",
        account_name="Calendar YT",
    )
    now = timezone.now()
    p_queue = Post.objects.create(workspace=ws, author=user, caption="Queued story")
    PlatformPost.objects.create(
        post=p_queue,
        social_account=ig,
        status=PlatformPost.Status.SCHEDULED,
        scheduled_at=now + timedelta(hours=3),
    )
    p_draft = Post.objects.create(workspace=ws, author=user, caption="Draft video")
    PlatformPost.objects.create(post=p_draft, social_account=yt, status=PlatformPost.Status.DRAFT)
    p_sent = Post.objects.create(workspace=ws, author=user, caption="Published recap")
    PlatformPost.objects.create(
        post=p_sent,
        social_account=ig,
        status=PlatformPost.Status.PUBLISHED,
        published_at=now - timedelta(hours=2),
    )

    client.force_login(user)
    client.cookies[language.LANGUAGE_COOKIE] = "zh"
    resp = client.get(reverse("calendar:calendar", kwargs={"workspace_id": ws.id}), {"mode": "list", "tab": tab})
    assert resp.status_code == 200
    _assert_all_inline_scripts_have_csp_nonce(resp)
    html = resp.content.decode("utf-8")

    assert not _BB_RESIDUE_RE.search(html)
    assert 'id="sq-toast-host"' in html
    assert "studioFailureToast" in html
    assert 'id="publish-body"' in html
    assert 'id="tab-content"' in html
    assert 'hx-target="#publish-body"' in html
    assert "sq-page-head" in html
    assert "sq-segmented" in html

    if tab in ("queue", "drafts"):
        assert "data-publish-quick-create" in html
        assert "sq-squircle-xs" in html
    if tab == "drafts":
        # YouTube at xs (22px) in drafts table must render neutral mini squircle, never icon-red.png
        assert "sq-squircle-yt-mini" in html
        assert "icon-red.png" not in html
    if tab == "sent":
        assert "sq-publish-table" in html
        assert "sq-squircle-xs" in html


@override_settings(UI_LANGUAGE="zh-hans")
@pytest.mark.parametrize("view_type", ["month", "week", "day"])
def test_calendar_grid_modes_sequoia_tokens_and_legend_classes(client: Any, user: Any, view_type: str) -> None:
    ws = WorkspaceMembership.objects.get(user=user).workspace
    client.force_login(user)
    client.cookies[language.LANGUAGE_COOKIE] = "zh"

    resp = client.get(
        reverse("calendar:calendar", kwargs={"workspace_id": ws.id}),
        {"mode": "calendar", "view": view_type},
    )
    assert resp.status_code == 200
    _assert_all_inline_scripts_have_csp_nonce(resp)
    html = resp.content.decode("utf-8")

    assert not _BB_RESIDUE_RE.search(html)
    assert 'id="sq-toast-host"' in html
    assert 'id="calendar-content"' in html
    assert "legend-dot legend-dot--draft" in html
    assert "legend-dot legend-dot--scheduled" in html
    assert "legend-dot legend-dot--failed" in html
    assert 'style="background:#' not in html


def test_connect_group_id_requires_create_posts_permission(client: Any, user: Any, settings: Any) -> None:
    """Members with manage_social_accounts=True but create_posts=False cannot attach via connect group_id."""
    from apps.members.models import CustomRole

    membership = WorkspaceMembership.objects.get(user=user)
    ws = membership.workspace
    own_group = ComposerAccountGroup.objects.create(membership=membership, name="Restricted")
    no_post_role = CustomRole.objects.create(
        organization=ws.organization,
        name="Accounts No Post",
        permissions={"manage_social_accounts": True, "create_posts": False},
    )
    membership.custom_role = no_post_role
    membership.save(update_fields=["custom_role"])

    settings.PLATFORM_CREDENTIALS_FROM_ENV = {"threads": {"app_id": "TH", "app_secret": "SEC"}}
    client.force_login(user)

    # Modal omits group_id selector when sidebar_can_create_posts is False
    list_html = client.get(reverse("social_accounts:list", kwargs={"workspace_id": ws.id})).content.decode("utf-8")
    assert 'name="group_id"' not in list_html

    # POST connect_platform with group_id refuses to store social_oauth_group_id
    connect_url = reverse("social_accounts:connect", kwargs={"workspace_id": ws.id})
    resp = client.post(connect_url, {"platform": "threads", "group_id": str(own_group.pk)})
    assert resp.status_code == 302
    assert "social_oauth_group_id" not in client.session

    # Even a pre-populated session payload is refused during select_account without create_posts
    sess = client.session
    sess["social_oauth_group_id"] = {
        "workspace_id": str(ws.id),
        "membership_id": str(membership.pk),
        "group_id": str(own_group.pk),
    }
    sess["oauth_page_select"] = {
        "workspace_id": str(ws.id),
        "platform": "facebook",
        "user_tokens": {"access_token": "u", "refresh_token": None},
        "pages": [{"id": "fb-rbac-1", "name": "FB RBAC", "access_token": "p1"}],
    }
    sess.save()
    assert client.post(reverse("social_accounts:select_account"), {"selected_pages": ["fb-rbac-1"]}).status_code == 302
    assert not own_group.accounts.filter(account_platform_id="fb-rbac-1").exists()
    assert "social_oauth_group_id" not in client.session
