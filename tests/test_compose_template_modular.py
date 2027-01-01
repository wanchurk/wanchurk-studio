"""End-to-end rendering, CSP, i18n, and JS runtime tests for modularized compose.html."""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any

import pytest
from django.test import override_settings
from django.urls import reverse

from apps.approvals.models import ApprovalAction
from apps.composer.models import ContentCategory, PlatformPost, Post, Tag
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.ui_zh import language

pytestmark = pytest.mark.django_db

_INLINE_SCRIPT_RE = re.compile(r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", re.S | re.I)
_NONCE_ATTR_RE = re.compile(r'\bnonce="([^"]+)"')
_SRC_ATTR_RE = re.compile(r'\bsrc="[^"]+"')
_JSON_SCRIPT_RE = re.compile(r'\btype="application/json"', re.I)

EXPECTED_PARTIALS = {
    "composer/compose.html",
    "composer/partials/_compose_styles.html",
    "composer/partials/_compose_accounts_and_banners.html",
    "composer/partials/_compose_settings_fb_pin_yt.html",
    "composer/partials/_compose_settings_tiktok.html",
    "composer/partials/_compose_overrides_and_meta.html",
    "composer/partials/_compose_action_bar.html",
    "composer/partials/_compose_approvals_and_autosave.html",
    "composer/partials/_compose_drawers_and_modals.html",
    "composer/partials/_compose_script_media_and_pickers.html",
    "composer/partials/_compose_script_submit_and_publish.html",
    "composer/partials/_compose_script_state.html",
}

_RUNTIME_PROBE = """
const assert = require('node:assert/strict');
const jsonMap = {
  'composer-selected-accounts': JSON.stringify(['yt1', 'fb1']),
  'composer-account-groups': '[]',
  'composer-char-limits': JSON.stringify({
    yt1: {platform: 'youtube', limit: 5000, needs_title: true, title_max_length: 100, title_label: 'Video Title', supports_first_comment: true},
    fb1: {platform: 'facebook', limit: 63206, needs_title: false, supports_first_comment: true},
  }),
  'composer-platform-extras': '{}', 'composer-channel-captions': '{}',
  'composer-channel-titles': '{}', 'composer-youtube-overrides': '{}', 'composer-media-items': '[]',
};
global.document = {
  getElementById: (id) => (id in jsonMap ? {textContent: jsonMap[id]} : null),
  querySelector: () => null, querySelectorAll: () => [],
  body: {addEventListener: () => {}, dispatchEvent: () => {}},
};
global.gettext = (s) => s;
__SCRIPTS__
const app = composerApp();
assert.equal(app.anyPlatformNeedsTitle, true);
assert.equal(app.titleLabel, 'Video Title');
assert.equal(app.fbPostType('fb1'), 'video');
assert.equal(app.matchesAccountQuery('Acme Tube acmeyt YouTube'), true);
for (const fn of ['init', 'toggleAccount', 'openThumbnailPicker', 'openFramePicker', 'saveDraft', 'onFormSaved', 'uploadFile']) {
  assert.equal(typeof app[fn], 'function', `missing method: ${fn}`);
}
"""


def _csp_nonce(response: Any) -> str | None:
    match = re.search(r"'nonce-([^']+)'", response.headers.get("Content-Security-Policy", ""))
    return match.group(1) if match else None


def _extract_and_check_inline_scripts(html: str, expected_nonce: str | None) -> list[str]:
    bodies: list[str] = []
    for match in _INLINE_SCRIPT_RE.finditer(html):
        attrs = match.group("attrs")
        if _SRC_ATTR_RE.search(attrs) or _JSON_SCRIPT_RE.search(attrs):
            continue
        nonce_match = _NONCE_ATTR_RE.search(attrs)
        assert nonce_match is not None and nonce_match.group(1), f"Missing CSP nonce: {match.group(0)[:100]}"
        if expected_nonce is not None:
            assert nonce_match.group(1) == expected_nonce
        bodies.append(match.group("body"))
    assert len(bodies) >= 4
    for idx, body in enumerate(bodies):
        proc = subprocess.run(["node", "--check"], input=body, text=True, capture_output=True, check=False)
        assert proc.returncode == 0, f"Inline script #{idx} failed node --check:\n{proc.stderr}"
    return bodies


def _connect_four_platforms(workspace: Any) -> dict[str, SocialAccount]:
    specs = [
        ("facebook", "fb-1", "Acme FB Page", "acmefb"),
        ("pinterest", "pin-1", "Acme Pins", "acmepin"),
        ("youtube", "yt-1", "Acme Tube", "acmeyt"),
        ("tiktok", "tt-1", "Acme Tok", "acmett"),
    ]
    return {
        platform: SocialAccount.objects.create(
            workspace=workspace,
            platform=platform,
            account_platform_id=pid,
            account_name=name,
            account_handle=handle,
        )
        for platform, pid, name, handle in specs
    }


@override_settings(UI_LANGUAGE="zh-hans", UNSPLASH_ACCESS_KEY="test-unsplash-key")
@pytest.mark.parametrize(
    ("lang", "expected_copy"),
    [
        ("en", ["Save Draft", "Add to Queue", "Media Library", "Search Unsplash", "Choose thumbnail from video"]),
        ("zh", ["存为草稿", "加入队列", "素材库", "可见范围", "是否面向儿童？"]),
    ],
)
def test_compose_create_renders_all_partials_en_and_zh(client, user, lang, expected_copy):
    ws = WorkspaceMembership.objects.get(user=user).workspace
    accounts = _connect_four_platforms(ws)
    client.force_login(user)
    client.cookies[language.LANGUAGE_COOKIE] = lang

    response = client.get(reverse("composer:compose", kwargs={"workspace_id": ws.id}))
    assert response.status_code == 200
    html = response.content.decode("utf-8")
    assert EXPECTED_PARTIALS.issubset({t.name for t in response.templates})

    assert html.count('class="acct-pill"') == 4
    for acct in accounts.values():
        assert acct.account_name in html
    for marker in (
        'id="composer-form"',
        'x-data="composerApp()"',
        'id="preview-panel"',
        reverse("composer:preview", kwargs={"workspace_id": ws.id}),
        'x-model.debounce.80ms="accountQuery"',
        "facebook_post_type_",
        "pin_board_id_",
        "yt_privacy_status_",
        "yt_made_for_kids_",
        "tiktok_privacy_level_",
        "tiktok_is_aigc_",
        "override_caption_",
        'id="publish-anchor"',
        'id="publish-popover"',
        'id="publish-schedule-view"',
        'id="autosave-trigger"',
        'x-show="showMediaPicker"',
        'x-show="showThumbnailPicker"',
        'x-show="showUnsplashModal"',
        'x-show="showFramePicker"',
        'class="toast-saved"',
        *expected_copy,
    ):
        assert marker in html

    _extract_and_check_inline_scripts(html, _csp_nonce(response))


@override_settings(UI_LANGUAGE="zh-hans")
def test_compose_edit_renders_approvals_banners_and_composer_app_runtime(client, user):
    ws = WorkspaceMembership.objects.get(user=user).workspace
    accounts = _connect_four_platforms(ws)
    category = ContentCategory.objects.create(workspace=ws, name="Launches")
    Tag.objects.create(workspace=ws, name="q1-launch")
    post = Post.objects.create(
        workspace=ws,
        author=user,
        title="Launch Demo Video",
        caption="Main launch caption",
        first_comment="Check the link below",
        internal_notes="Internal review note",
        tags=["q1-launch"],
        category=category,
    )
    PlatformPost.objects.create(
        post=post,
        social_account=accounts["youtube"],
        status=PlatformPost.Status.FAILED,
        publish_error="Quota exceeded on YouTube fixture",
    )
    PlatformPost.objects.create(
        post=post, social_account=accounts["tiktok"], status=PlatformPost.Status.CHANGES_REQUESTED
    )
    ApprovalAction.objects.create(
        post=post, user=user, action=ApprovalAction.ActionType.CHANGES_REQUESTED, comment="Tighten opening hook."
    )

    client.force_login(user)
    response = client.get(reverse("composer:compose_edit", kwargs={"workspace_id": ws.id, "post_id": post.id}))
    assert response.status_code == 200
    html = response.content.decode("utf-8")
    assert EXPECTED_PARTIALS.issubset({t.name for t in response.templates})
    for expected in (
        "Quota exceeded on YouTube fixture",
        "Tighten opening hook.",
        'id="composer-comments"',
        "open-delete-modal",
        "存为模板",
        "Launches",
        "Internal review note",
    ):
        assert expected in html

    selected = re.search(r'<script id="composer-selected-accounts" type="application/json">(.*?)</script>', html)
    assert selected is not None
    assert set(json.loads(selected.group(1))) == {str(accounts["youtube"].id), str(accounts["tiktok"].id)}

    scripts = _extract_and_check_inline_scripts(html, _csp_nonce(response))
    composer_scripts = [b for b in scripts if "function composerApp()" in b or "_composer" in b]
    assert len(composer_scripts) == 3
    script = _RUNTIME_PROBE.replace("__SCRIPTS__", "\n".join(composer_scripts))
    proc = subprocess.run(["node", "-e", script], text=True, capture_output=True, check=False)
    assert proc.returncode == 0, f"Composer JS runtime probe failed:\n{proc.stderr}"
