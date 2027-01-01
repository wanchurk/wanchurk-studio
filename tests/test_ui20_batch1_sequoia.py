"""End-to-end Django, CSP, WCAG 2.1 AA, icon-policy, and JS runtime tests for #20 Batch 1 Sequoia UI."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from django.template.loader import render_to_string
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.analytics.models import PostInsightsSnapshot
from apps.common.templatetags.common_extras import canonical_platform, platform_brand_label
from apps.composer.models import PlatformPost, Post
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.ui_zh import language

pytestmark = pytest.mark.django_db

REPO = Path(__file__).resolve().parents[1]
_INLINE_SCRIPT_RE = re.compile(r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", re.S | re.I)
_NONCE_ATTR_RE = re.compile(r'\bnonce="([^"]+)"')
_SRC_ATTR_RE = re.compile(r'\bsrc="[^"]+"')
_JSON_SCRIPT_RE = re.compile(r'\btype="application/json"', re.I)
_MULTILINE_TRANS_RE = re.compile(r'\{%\s*trans\s+"[^"]*\n[^"]*"\s*%\}')


def _rel_lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    rgb = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(fg: str, bg: str) -> float:
    l1, l2 = _rel_lum(fg), _rel_lum(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def test_translations_json_is_strictly_sorted_and_no_multiline_trans() -> None:
    data = json.loads((REPO / "apps/ui_zh/translations.json").read_text(encoding="utf-8"))
    assert list(data.keys()) == sorted(data.keys())
    for key in ("Accounts", "Compose", "Operations Overview", "Supported Channels"):
        assert key in data and data[key]
    for removed in ("Apply Copy Template", "Capture Content Idea", "Multi-Channel Editor"):
        assert removed not in data

    offenders: list[str] = []
    for path in sorted((REPO / "templates").rglob("*.html")):
        if _MULTILINE_TRANS_RE.search(path.read_text(encoding="utf-8")):
            offenders.append(str(path.relative_to(REPO)))
    assert offenders == [], f"Multi-line trans tags found: {offenders}"


def _parse_css_hex_tokens(css_text: str, selector: str) -> dict[str, str]:
    match = re.search(rf"{re.escape(selector)}\s*\{{(.*?)\n\}}", css_text, re.S)
    assert match is not None, f"CSS block not found: {selector}"
    return dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*(#[0-9A-Fa-f]{6})\s*;", match.group(1)))


def test_sequoia_tokens_and_wcag_aa_contrast_both_themes() -> None:
    styles = (REPO / "theme/static_src/src/styles.css").read_text(encoding="utf-8")
    sequoia = (REPO / "theme/static_src/src/sequoia.css").read_text(encoding="utf-8")
    assert '@import "./sequoia.css";' in styles
    assert ".sel-label {\n  font-size: 11px; font-weight: 600; color: var(--text-tertiary);" in styles
    assert "background-color: #F9F5EC;" in sequoia
    assert "html.dark .sq-main-pane" in sequoia and "background-color: #000000;" in sequoia

    light = _parse_css_hex_tokens(styles, ":root")
    dark = _parse_css_hex_tokens(styles, "html.dark")
    # Owner Warm Paper Beige Light Mode tokens
    assert light["--surface-page"] == "#F4EFE4"
    assert light["--surface-0"] == "#FCF9F2"
    assert light["--surface-1"] == "#EFE9DC"
    assert light["--surface-2"] == "#E6DEC9"
    # Owner True OLED Black (#000000) Dark Mode tokens
    assert dark["--surface-page"] == "#000000"
    assert dark["--surface-0"] == "#0A0A0C"
    assert dark["--surface-1"] == "#101014"
    assert dark["--surface-2"] == "#16161B"

    # Verify WCAG 2.1 AA >= 4.7:1 Light & >= 5.7:1 Dark directly on parsed :root & html.dark tokens
    # across all foregrounds and primary/secondary surfaces + white on accent-primary.
    fg_tokens = ("--text-primary", "--text-secondary", "--text-tertiary", "--text-ghost", "--accent-text")
    bg_tokens = ("--surface-page", "--surface-0", "--surface-1", "--surface-2")
    for theme_name, tokens in (("light", light), ("dark", dark)):
        min_ratio = 5.7 if theme_name == "dark" else 4.7
        for fg_key in fg_tokens:
            for bg_key in bg_tokens:
                assert fg_key in tokens and bg_key in tokens, f"Missing {theme_name} token: {fg_key}/{bg_key}"
                ratio = _contrast(tokens[fg_key], tokens[bg_key])
                assert ratio >= min_ratio, (
                    f"WCAG AA failed for {theme_name} {fg_key}={tokens[fg_key]} on "
                    f"{bg_key}={tokens[bg_key]}: {ratio:.2f}:1"
                )
        accent_ratio = _contrast("#FFFFFF", tokens["--accent-primary"])
        assert accent_ratio >= 4.5, f"{theme_name} #FFFFFF on --accent-primary failed: {accent_ratio:.2f}:1"


@pytest.mark.parametrize(
    "platform",
    [
        "instagram",
        "instagram_login",
        "tiktok",
        "threads",
        "facebook",
        "linkedin",
        "linkedin_personal",
        "linkedin_company",
        "pinterest",
        "wordpress",
        "whatsapp",
        "discord",
        "bluesky",
        "mastodon",
        "twitter",
        "x",
        "telegram",
        "line",
        "shopify",
        "shopify_blog",
        "google_business",
        "devto",
    ],
)
def test_platform_squircle_renders_all_channels_cleanly(platform: str) -> None:
    html = render_to_string("partials/_platform_squircle.html", {"platform": platform, "size": "md"})
    assert f"sq-squircle sq-squircle-md sq-plat-{canonical_platform(platform)}" in html
    assert "<svg" in html
    assert "<a " not in html


def test_youtube_squircle_and_icon_policy_iii_f_2_a() -> None:
    for size in ("md", "lg"):
        html = render_to_string("partials/_platform_squircle.html", {"platform": "youtube", "size": size})
        assert f"sq-squircle-{size} sq-squircle-yt" in html
        assert "brand/youtube/icon-red.png" in html
        assert "<svg" not in html
        assert "<a " not in html

    for size in ("xs", "sm"):
        html = render_to_string("partials/_platform_squircle.html", {"platform": "youtube", "size": size})
        assert "sq-squircle-yt-mini" in html
        assert "icon-red.png" not in html
        assert "<a " not in html

    for icon_tpl in ("partials/_platform_icon.html", "social_accounts/partials/_platform_icon.html"):
        yt_icon = render_to_string(icon_tpl, {"platform": "youtube", "size": "sm"})
        assert "youtube-label" in yt_icon and "YouTube" in yt_icon


@pytest.mark.parametrize(
    ("raw", "expected_slug", "expected_label"),
    [
        ("youtube", "youtube", "YouTube"),
        ("instagram_login", "instagram", "Instagram"),
        ("linkedin_company", "linkedin", "LinkedIn"),
        ("linkedin_personal", "linkedin", "LinkedIn"),
        ("google_business", "google_business", "Google Business Profile"),
        ("devto", "devto", "DEV.to"),
        ("telegram", "telegram", "Telegram"),
        ("twitter", "x", "X"),
        ("x", "x", "X"),
        ("shopify_blog", "shopify", "Shopify"),
    ],
)
def test_canonical_platform_and_brand_label_filters(raw: str, expected_slug: str, expected_label: str) -> None:
    assert canonical_platform(raw) == expected_slug
    assert platform_brand_label(raw) == expected_label


@override_settings(UI_LANGUAGE="zh-hans")
@pytest.mark.parametrize(
    ("lang", "heading", "matrix_heading", "compose_label"),
    [
        ("en", "Operations Overview · My home", "Supported Channels", "Compose"),
        ("zh", "运营总览 · 我的主页", "支持渠道矩阵", "多平台发帖台"),
    ],
)
def test_dashboard_command_deck_and_sidebar_en_zh(
    client: Any, user: Any, lang: str, heading: str, matrix_heading: str, compose_label: str
) -> None:
    ws = WorkspaceMembership.objects.get(user=user).workspace
    ig_acc = SocialAccount.objects.create(
        workspace=ws,
        platform="instagram_login",
        account_platform_id="ig-seq-1",
        account_name="Sequoia IG",
    )
    post = Post.objects.create(workspace=ws, author=user, caption="Sequoia launch")
    pp = PlatformPost.objects.create(
        post=post,
        social_account=ig_acc,
        status=PlatformPost.Status.PUBLISHED,
        published_at=timezone.now(),
    )
    PostInsightsSnapshot.objects.create(platform_post=pp, metric_key="views", date=date(2026, 12, 30), value=1200)
    client.force_login(user)
    client.cookies[language.LANGUAGE_COOKIE] = lang

    resp = client.get(reverse("dashboard"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert heading in html
    assert matrix_heading in html
    assert compose_label in html
    assert "js/overview-deck.js" in html
    assert "css/member-home.css" in html
    assert 'id="fan-viewport"' in html
    assert 'id="fan-cards-track"' in html
    assert 'id="ov-donut-svg"' in html
    assert 'id="ov-detail-triplet"' in html
    assert 'id="ov-channels-matrix"' in html
    assert 'data-platform="instagram"' in html
    assert 'data-views-fmt="1,200"' in html
    assert ">1,200<" in html  # SSR-formatted on first paint
    assert 'data-followers-fmt="—"' in html
    assert 'data-share="100.0"' in html
    assert 'data-share-fmt="100.0%"' in html
    assert 'data-status="healthy"' in html
    assert '<span class="metric-missing">—</span>' in html
    assert ">100.0%</div>" in html
    assert "3.24M" not in html  # Honest real data only; never prototype demo numbers
    assert "sq-squircle" in html

    assert reverse("social_accounts:list", kwargs={"workspace_id": ws.id}) in html
    assert reverse("composer:compose", kwargs={"workspace_id": ws.id}) in html


@override_settings(UI_LANGUAGE="zh-hans")
@pytest.mark.parametrize(
    ("lang", "expected_tokens"),
    [
        ("en", ["Save group", "Name this group from the selected accounts", "Preview", "platform"]),
        ("zh", ["保存分组", "为所选账号命名分组", "预览", "个平台"]),
    ],
)
def test_composer_sequoia_workbench_en_zh_and_csp(
    client: Any, user: Any, lang: str, expected_tokens: list[str]
) -> None:
    ws = WorkspaceMembership.objects.get(user=user).workspace
    SocialAccount.objects.create(
        workspace=ws,
        platform="instagram_login",
        account_platform_id="ig-comp-1",
        account_name="Composer IG",
    )
    SocialAccount.objects.create(
        workspace=ws,
        platform="youtube",
        account_platform_id="yt-comp-1",
        account_name="Composer YT",
    )
    client.force_login(user)
    client.cookies[language.LANGUAGE_COOKIE] = lang

    resp = client.get(reverse("composer:compose", kwargs={"workspace_id": ws.id}))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "composer-topbar" in html
    assert "action-bar" in html
    assert "composer-mode-bar" not in html
    assert "toggle-compose-templates" not in html
    assert "open-create-idea-modal" not in html
    assert "sq-squircle sq-squircle-sm sq-plat-instagram" in html
    assert "Composer YT <small>YouTube</small>" in html
    for tok in expected_tokens:
        assert tok in html

    csp = resp.headers.get("Content-Security-Policy", "")
    nonce_match = re.search(r"'nonce-([^']+)'", csp)
    expected_nonce = nonce_match.group(1) if nonce_match else None
    for match in _INLINE_SCRIPT_RE.finditer(html):
        attrs = match.group("attrs")
        if _SRC_ATTR_RE.search(attrs) or _JSON_SCRIPT_RE.search(attrs):
            continue
        found = _NONCE_ATTR_RE.search(attrs)
        assert found is not None and found.group(1)
        if expected_nonce is not None:
            assert found.group(1) == expected_nonce


def test_overview_deck_js_syntax_and_spring_runtime() -> None:
    js_path = REPO / "static/js/overview-deck.js"
    assert js_path.is_file()
    check = subprocess.run(["node", "--check", str(js_path)], text=True, capture_output=True, check=False)
    assert check.returncode == 0, check.stderr

    probe = r"""
const assert = require('node:assert/strict');
function makeEl(tag, ds = {}, classes = []) {
  const listeners = {};
  const clsSet = new Set(classes);
  return {
    tagName: tag, dataset: Object.assign({}, ds), style: {}, children: [],
    classList: {
      _s: clsSet,
      add(c){ clsSet.add(c); },
      remove(c){ clsSet.delete(c); },
      toggle(c, v){ v ? clsSet.add(c) : clsSet.delete(c); },
      contains(c){ return clsSet.has(c); }
    },
    attrs: {}, textContent: '', offsetWidth: 64, offsetHeight: 26, offsetLeft: 4, offsetTop: 3,
    setAttribute(k, v){ this.attrs[k] = String(v); },
    addEventListener(ev, fn){ (listeners[ev] ||= []).push(fn); },
    removeEventListener(ev, fn){
      if (!listeners[ev]) return;
      listeners[ev] = listeners[ev].filter(f => f !== fn);
    },
    dispatch(ev, payload) {
      for (const fn of (listeners[ev] || [])) fn(payload);
    },
    appendChild(ch){ this.children.push(ch); return ch; },
    removeChild(ch){ const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); },
    get firstChild(){ return this.children[0] || null; },
    querySelector(){ return null; },
    querySelectorAll(){ return []; },
    cloneNode(){ return makeEl(tag, ds, Array.from(clsSet)); },
  };
}
const ytSquircle = makeEl('span', {}, ['sq-squircle', 'sq-squircle-lg', 'sq-squircle-yt']);
const igSquircle = makeEl('span', {}, ['sq-squircle', 'sq-squircle-lg', 'sq-plat-instagram']);
const card0 = makeEl('button', {
  platform: 'youtube', name: 'YouTube', accounts: '1', followersFmt: '128.4K', posts: '5',
  viewsFmt: '1,200', likesFmt: '80', commentsFmt: '', share: '75', shareFmt: '75.0%',
  status: 'healthy', nextSlot: '01-02 18:00'
});
card0.querySelector = (s) => (s === '.sq-squircle' ? ytSquircle : null);
const card1 = makeEl('button', {
  platform: 'instagram', name: 'Instagram', accounts: '1', followersFmt: '500', posts: '0',
  viewsFmt: '', likesFmt: '', commentsFmt: '', share: '0', shareFmt: '0.0%',
  status: 'error', nextSlot: '—'
});
card1.querySelector = (s) => (s === '.sq-squircle' ? igSquircle : null);
const chip0 = makeEl('button'); const chip1 = makeEl('button');
const nextBtn = makeEl('button'); const prevBtn = makeEl('button');
const viewport = makeEl('div');
const track = makeEl('div'); track.querySelectorAll = () => [card0, card1];
const dotsBar = makeEl('div'); dotsBar.querySelectorAll = () => [chip0, chip1];
const pillBg = makeEl('span');
const donutSvg = makeEl('svg'); const donutLegend = makeEl('div');
const donutPct = makeEl('div'); const donutName = makeEl('div');
const detailEmblem = makeEl('span');
const detailMeta = makeEl('div'); const detailName = makeEl('span');
const connectedBadge = makeEl('a', { matrixPlatform: 'instagram' }, ['ch-matrix-badge']);
const unconnectedBadge = makeEl('a', { matrixPlatform: 'threads' }, ['ch-matrix-badge', 'is-ready']);
const unconnectedMatchingBadge = makeEl('a', { matrixPlatform: 'instagram' }, ['ch-matrix-badge', 'is-ready']);

function makeDetailCol() {
  const big = makeEl('div'); const v1 = makeEl('div'); const v2 = makeEl('div');
  const col = makeEl('div');
  col.querySelector = (s) => ({ '[data-detail-big]': big, '[data-detail-v1]': v1, '[data-detail-v2]': v2 })[s] || null;
  col._big = big; col._v1 = v1; col._v2 = v2;
  return col;
}
const detailCols = [makeDetailCol(), makeDetailCol(), makeDetailCol()];
const detailTriplet = makeEl('div'); detailTriplet.querySelectorAll = () => detailCols;
const host = makeEl('div', { uiLang: 'zh' });
host.querySelector = (s) => ({
  '#fan-cards-track': track, '#fan-viewport': viewport, '#fan-dots-bar': dotsBar,
  '#fan-dots-pill-bg': pillBg, '#deck-next-btn': nextBtn, '#deck-prev-btn': prevBtn,
  '#ov-donut-svg': donutSvg, '#ov-donut-legend': donutLegend,
  '#donut-center-pct': donutPct, '#donut-center-name': donutName,
  '#ov-detail-emblem': detailEmblem, '#ov-detail-meta': detailMeta,
  '#ov-detail-plat-name': detailName, '#ov-detail-triplet': detailTriplet,
})[s] || null;
host.querySelectorAll = (s) => (
  s === '[data-matrix-platform]' ? [connectedBadge, unconnectedBadge, unconnectedMatchingBadge] : []
);

let nowMs = 0;
let nextRafId = 1;
const rafQueue = new Map();
global.requestAnimationFrame = (fn) => {
  const id = nextRafId++;
  rafQueue.set(id, fn);
  return id;
};
global.cancelAnimationFrame = (id) => { rafQueue.delete(id); };
global.performance = { now: () => nowMs };
function advanceFrames(count, stepMs = 16) {
  for (let i = 0; i < count; i++) {
    nowMs += stepMs;
    const batch = Array.from(rafQueue.entries());
    rafQueue.clear();
    for (const [, fn] of batch) fn(nowMs);
  }
}

global.window = {
  innerWidth: 1280,
  matchMedia: () => ({ matches: false }),
  addEventListener: () => {},
  removeEventListener: () => {},
};
global.document = {
  readyState: 'complete',
  documentElement: makeEl('html'),
  body: makeEl('body'),
  querySelector: (s) => (s === '[data-overview-deck]' ? host : null),
  createElement: (t) => makeEl(t),
  createElementNS: (_ns, t) => makeEl(t),
};

require(process.argv[1]);
advanceFrames(2);

assert.equal(global.window.StudioOverviewDeck, undefined);
assert.equal(host._deckCleanup, undefined);
assert.equal(donutName.textContent, 'YouTube');
assert.equal(donutPct.textContent, '75.0%');
assert.equal(detailCols[0]._big.textContent, '1,200');
assert.equal(detailCols[0]._v1.textContent, '128.4K');
assert.equal(detailCols[2]._big.textContent, '—');
assert.equal(detailCols[2]._v2.textContent, '正常');
// Native CSS var(--chart-N) drives Donut strokes and legend swatches without MutationObserver
assert.equal(donutSvg.children[1].attrs.stroke, 'var(--chart-1)');
assert.equal(donutLegend.children[0].children[0].style.background, 'var(--chart-1)');
assert.equal(donutLegend.children[0].children[1].className, 'donut-legend-label');
assert.equal(donutLegend.children[0].children[2].className, 'donut-legend-pct tabular-nums');
// YouTube Policy III.F.2.a: detail emblem must use sq-squircle-md (36px), NEVER sq-squircle-sm.
assert.ok(detailEmblem.firstChild.classList.contains('sq-squircle-md'));
assert.ok(!detailEmblem.firstChild.classList.contains('sq-squircle-sm'));
assert.ok(donutSvg.children[2].attrs['stroke-dasharray'].startsWith('0 '));

// Step deck via connected matrix badge click -> calls preventDefault() and drives real rAF 3D spring frames
const initTransform = card0.style.transform;
let preventedConnected = false;
connectedBadge.dispatch('click', { preventDefault() { preventedConnected = true; } });
assert.equal(preventedConnected, true);

advanceFrames(4, 16);
const midTransform = card0.style.transform;
assert.match(midTransform, /^translate3d\([^)]+\) rotateY\([^)]+\) scale\([^)]+\)$/);
assert.notEqual(midTransform, initTransform);

advanceFrames(40, 16);
const settledTransform = card0.style.transform;
assert.notEqual(midTransform, settledTransform);
assert.equal(donutName.textContent, 'Instagram');
assert.equal(detailCols[0]._big.textContent, '—');
assert.equal(detailCols[2]._v2.textContent, '异常');

// Next/prev button & keyboard ArrowLeft drive selection back to YouTube
viewport.dispatch('keydown', { key: 'ArrowLeft', preventDefault() {} });
advanceFrames(40, 16);
assert.equal(donutName.textContent, 'YouTube');
nextBtn.dispatch('click', {});
advanceFrames(40, 16);
assert.equal(donutName.textContent, 'Instagram');
chip0.dispatch('click', {});
advanceFrames(40, 16);
assert.equal(donutName.textContent, 'YouTube');

// Unconnected (is-ready) matrix badges MUST NOT intercept clicks (let href navigate to connect)
let preventedUnconnected = false;
unconnectedBadge.dispatch('click', { preventDefault() { preventedUnconnected = true; } });
assert.equal(preventedUnconnected, false);
let preventedUnconnectedMatch = false;
unconnectedMatchingBadge.dispatch('click', { preventDefault() { preventedUnconnectedMatch = true; } });
assert.equal(preventedUnconnectedMatch, false);
"""
    res = subprocess.run(["node", "-e", probe, str(js_path)], text=True, capture_output=True, check=False)
    assert res.returncode == 0, res.stderr
