"""Selection controls are local to their picker, never an implicit form action."""

import json
import re
from html.parser import HTMLParser
from pathlib import Path
from subprocess import run
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from django.template import Context, Template
from django.template.loader import render_to_string
from django.urls import reverse

from apps.common.validators import MAX_TAGS
from apps.composer.models import PlatformPost, Post
from apps.media_library.models import MediaAsset
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def matching(self, attr, value=None):
        return [(tag, attrs) for tag, attrs in self.tags if attr in attrs and (value is None or attrs[attr] == value)]

    def picker(self, name):
        controls = self.matching("data-picker", name)
        assert len(controls) == 1, f"Expected one visible-selection toolbar for {name}"
        return controls[0][1]


def get_page(client, user, view, **params):
    user.refresh_from_db()
    client.force_login(user)
    url = reverse(view, kwargs={"workspace_id": user.last_workspace_id})
    response = client.get(url, params)
    assert response.status_code == 200
    return Elements(response.content.decode())


def test_existing_tag_pickers_have_separate_scoped_controls(client, user):
    compose = get_page(client, user, "composer:compose")
    compose.picker("post-tags")
    compose.picker("sidebar-idea-tags")
    ideas = get_page(client, user, "composer:create_landing")
    for group in ("create-idea-tags", "edit-idea-tags", "sidebar-idea-tags"):
        ideas.picker(group)
    assert all(tag == "button" and attrs.get("type") == "button" for tag, attrs in ideas.matching("data-picker-clear"))
    assert all(tag == "input" and attrs.get("type") == "checkbox" for tag, attrs in ideas.matching("data-picker-all"))
    assert not ideas.matching("data-picker", "board-tag-filter")  # links to one tag, not a multi-select


@pytest.mark.parametrize(
    ("language", "retry_label", "limit_label"),
    [
        ("en", "Could not load account settings. Try again.", "Tag limit"),
        ("zh", "无法加载账号设置，请重试。", "标签数量上限"),
    ],
    ids=["en", "zh"],
)
def test_composer_picker_messages_follow_the_visitors_language(client, user, language, retry_label, limit_label):
    user.refresh_from_db()
    SocialAccount.objects.create(workspace_id=user.last_workspace_id, platform="pinterest", account_platform_id="qa")
    client.force_login(user)
    client.cookies["ui_lang"] = language
    response = client.get(reverse("composer:compose", args=[user.last_workspace_id]))
    assert response.status_code == 200
    html = response.content.decode()
    assert f">{retry_label}</span>" in html
    assert f"{limit_label}: {MAX_TAGS}</span>" in html


def test_post_tag_picker_has_a_keyboard_entry_and_is_locked_on_readonly_posts(client, user, settings):
    settings.UNSPLASH_ACCESS_KEY = "fixture-only"
    editable = get_page(client, user, "composer:compose")
    editable.picker("stock-photos")
    triggers = editable.matching(":aria-expanded", "tagDropdownOpen")
    assert len(triggers) == 1 and triggers[0][0] == "button" and triggers[0][1]["type"] == "button"
    account = SocialAccount.objects.create(
        workspace_id=user.last_workspace_id, platform="facebook", account_platform_id="primary"
    )
    post = Post.objects.create(workspace_id=user.last_workspace_id, author=user)
    PlatformPost.objects.create(post=post, social_account=account, status=PlatformPost.Status.PUBLISHED)
    response = client.get(reverse("composer:compose_edit", args=[user.last_workspace_id, post.pk]))
    assert response.status_code == 200
    readonly = Elements(response.content.decode())
    assert not readonly.matching("data-picker", "post-tags") and not readonly.matching(
        "data-picker", "composer-accounts"
    )
    assert not readonly.matching("data-picker", "stock-photos")
    assert not [(t, a) for t, a in readonly.matching(":aria-expanded", "tagDropdownOpen") if "disabled" not in a]


@pytest.mark.parametrize(
    ("view", "group", "selected", "choices"),
    [
        ("composer:compose", "post-tags", "tags", "filteredTags"),
        ("composer:create_landing", "create-idea-tags", "createSelectedTags", "filteredCreateTags"),
        ("composer:create_landing", "edit-idea-tags", "editSelectedTags", "filteredEditTags"),
        ("composer:compose", "sidebar-idea-tags", "createSelectedTags", "filteredCreateTags"),
    ],
)
def test_tag_pickers_respect_the_server_limit_and_keep_hidden_picks(client, user, view, group, selected, choices):
    page = get_page(client, user, view)
    toolbar = page.picker(group)["x-data"]
    helper = Path(__file__).resolve().parents[1] / "static/js/scoped-picker.js"
    result = run(
        ["node"],
        input=helper.read_text()
        + f"""
const assert = require('node:assert/strict');
let {choices} = Array.from({{length: {MAX_TAGS} + 2}}, (_, i) => 'tag-' + i), {selected} = ['hidden'];
const p = {toolbar};
p.setShown(true); assert.equal({selected}.length, {MAX_TAGS}); assert.equal(p.mixed, true); assert.equal(p.unavailable, true);
assert.equal({selected}[0], 'hidden'); p.setShown(false); assert.deepEqual({selected}, ['hidden']);
""",
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    checkbox = next(a for _, a in page.matching(":checked", f"{selected}.includes(tag)"))
    assert selected in checkbox[":disabled"]
    if group in ("create-idea-tags", "edit-idea-tags"):
        target = group.split("-")[0]
        create_new = page.matching("@click", f"openIdeaCreateTagModal('{target}')")[0][1]
        assert selected in create_new.get(":disabled", ""), "Don't open a create-and-select modal at the limit"


def test_select_and_clear_only_the_visible_choices_in_one_update():
    # Execute the shipping Alpine controller; the supplied choices are the search results.
    js = Path(__file__).resolve().parents[1] / "static/js/scoped-picker.js"
    assert js.is_file(), "Missing local picker controller"
    result = run(
        ["node"],
        input=js.read_text()
        + """
const assert = require('node:assert/strict');
let visible = ['a', 'b', 'a'], selected = ['offscreen', 'b'], writes = 0;
const p = studioPicker(() => visible, () => selected, next => { selected = next; writes++; });
assert.equal(p.count, 1); assert.equal(p.total, 2); assert.equal(p.mixed, true);
p.setShown(true); assert.deepEqual(selected, ['offscreen','b','a']); assert.equal(writes, 1);
p.setShown(true); assert.equal(writes, 1); assert.equal(p.complete, true);
visible = ['a']; p.setShown(false); assert.deepEqual(selected, ['offscreen','b']); assert.equal(writes, 2);
visible = []; p.setShown(true); assert.equal(writes, 2); assert.equal(p.complete, false);
""",
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr


def test_clearing_last_choice_keeps_keyboard_focus_in_this_picker():
    page = Elements(render_to_string("components/_picker_controls.html", {"group": "example", "selected": "ids"}))
    clear_handler = page.matching("data-picker-clear")[0][1]["@click"]
    js = Path(__file__).resolve().parents[1] / "static/js/scoped-picker.js"
    result = run(
        ["node"],
        input=js.read_text()
        + """
const assert = require('node:assert/strict');
let ids = ['one']; const master = {focus() { document.activeElement = this; }};
const clear = {isConnected:true, get disabled(){ return !ids.length; }, closest: () => ({querySelector: () => master})};
const document = {activeElement:clear, body:{}};
const p = studioPicker(() => ['one'], () => ids, next => { ids=next; document.activeElement=document.body; });
p.$nextTick = queueMicrotask;
with (p) { const $event = {currentTarget:clear}; CLEAR_HANDLER; }
queueMicrotask(() => { assert.equal(ids.length,0); assert.equal(document.activeElement,master); });
""".replace("CLEAR_HANDLER", clear_handler),
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("shared", [False, True], ids=["workspace", "organization"])
def test_media_picks_are_current_filtered_page_only(client, user, shared):
    user.refresh_from_db()
    ws = Workspace.objects.get(pk=user.last_workspace_id)
    for index in range(50):
        MediaAsset.objects.create(
            organization=ws.organization,
            workspace=None if shared else ws,
            uploaded_by=user,
            file=f"synthetic/{index}.png",
            filename=f"asset-{index:02}.png",
            media_type="video" if index == 49 else "image",
            processing_status="completed",
        )
    client.force_login(user)
    url = reverse("media_library_org:shared_index") if shared else reverse("media_library:index", args=[ws.pk])
    fragment_headers = {"HTTP_X_ORGANIZATION_CONTEXT": str(ws.organization_id)} if shared else {}
    response = client.get(url, {"type": "image", "sort": "name"}, HTTP_HX_REQUEST="true", **fragment_headers)
    assert response.status_code == 200
    page = Elements(response.content.decode())
    page.picker("shared-media" if shared else "workspace-media")
    ids = {str(asset.pk) for asset in response.context["page"]}
    items = page.matching("data-picker-item")
    assert len(ids) == 48 and {attrs["value"] for _, attrs in items} == ids
    assert len(items) == (48 if shared else 96)  # grid and list share IDs, not independent picks
    assert all(tag == "input" and attrs["type"] == "checkbox" and attrs["aria-label"] for tag, attrs in items)
    next_page = next(attrs["hx-get"] for _, attrs in page.matching("hx-get") if "page=2" in attrs["hx-get"])
    assert parse_qs(urlsplit(next_page).query) == {"type": ["image"], "sort": ["name"], "page": ["2"]}
    last = client.get(next_page, HTTP_HX_REQUEST="true", **fragment_headers)
    assert last.status_code == 200
    final_ids = {attrs["value"] for _, attrs in Elements(last.content.decode()).matching("data-picker-item")}
    assert len(final_ids) == 1 and ids.isdisjoint(final_ids)
    empty = client.get(url, {"q": "nothing-matches"}, HTTP_HX_REQUEST="true", **fragment_headers)
    assert not Elements(empty.content.decode()).matching("data-picker")


def test_approval_master_only_operates_on_actionable_rows_for_approvers():
    posts = [
        SimpleNamespace(id=uuid4(), is_actionable=n > 0, status="pending_review", title=f"Post {n}", caption_snippet="")
        for n in range(3)
    ]
    ctx = {"posts": posts, "workspace": {"id": uuid4()}, "display_timezone": "UTC"}
    template = "calendar/partials/publish_approvals.html"
    approver = Elements(render_to_string(template, {**ctx, "can_approve": True}))
    approver.picker("approval-posts")  # even if the first row isn't actionable
    assert [attrs["value"] for _, attrs in approver.matching("data-picker-item")] == [
        str(post.id) for post in posts[1:]
    ]
    assert not Elements(render_to_string(template, {**ctx, "can_approve": False})).matching("data-picker")


@pytest.mark.parametrize("shared", [False, True], ids=["workspace", "organization"])
def test_search_and_sort_do_not_widen_the_media_selection_scope(client, user, shared):
    user.refresh_from_db()
    client.force_login(user)
    url = (
        reverse("media_library_org:shared_index")
        if shared
        else reverse("media_library:index", args=[user.last_workspace_id])
    )
    fixed = {"type": "image"} if shared else {"type": "image", "starred": "1", "folder": str(uuid4())}
    response = client.get(url, {**fixed, "sort": "name", "page": "2", "q": "previous"})
    assert response.status_code == 200
    page = Elements(response.content.decode())
    search = page.matching("type", "search")[-1][1]
    expected = {key: [value] for key, value in fixed.items()}
    if shared:
        expected["sort"] = ["name"]  # no separate sort control on the org library
    assert parse_qs(urlsplit(search["hx-get"]).query) == expected
    if not shared:
        sort = page.matching("name", "sort")[0][1]
        assert parse_qs(urlsplit(sort["hx-get"]).query) == expected
        assert search["hx-include"] == sort["hx-include"] and "sort" in search["hx-include"]


def test_only_multiple_filter_options_get_bulk_controls():
    template = Template(
        '{% load common_extras %}{% ui_select model="filters.channels" options=options multiple=multi onchange="reloadResults()" %}'
    )
    params = {"options": [("one", "Channel A"), ("two", "Channel B")]}
    multi = Elements(template.render(Context({**params, "multi": True})))
    multi.picker("filter-options")
    assert [attrs["value"] for _, attrs in multi.matching("data-picker-item")] == ["one", "two"]
    assert not Elements(template.render(Context({**params, "multi": False}))).matching("data-picker")

    disabled_option = {"value": "blocked", "label": "Unavailable channel", "disabled": True}
    with_disabled = Elements(
        template.render(Context({"options": [*params["options"], disabled_option], "multi": True}))
    )
    assert [(a["value"], "disabled" in a) for _, a in with_disabled.matching("data-picker-item")] == [
        ("one", False),
        ("two", False),
        ("blocked", True),
    ]


def test_research_filter_keeps_opt_in_and_explicit_submit(settings):
    settings.ROOT_URLCONF = "apps.intelligence.tests.test_discard_checkout"  # optional module's isolated URLconf
    page = Elements(
        render_to_string("intelligence/_panel_research_content_gaps.html", {"organization": {"id": uuid4()}})
    )
    page.picker("research-gap-types")
    inputs = page.matching("name", "gap_type")
    assert [attrs["value"] for _, attrs in inputs if "checked" in attrs] == ["underserved", "stale"]
    assert all("data-picker-item" in attrs and "hx-post" not in attrs for _, attrs in inputs)
    assert len(page.matching("type", "submit")) == 1


def test_oauth_pages_report_partial_selection_without_connecting(client, user):
    user.refresh_from_db()
    client.force_login(user)
    session = client.session
    session["oauth_page_select"] = {
        "workspace_id": str(user.last_workspace_id),
        "platform": "facebook",
        "pages": [
            {"id": "new", "name": "New page", "can_publish": True},
            {"id": "refresh", "name": "Existing page", "can_publish": True, "already_connected": True},
            {"id": "readonly", "name": "Read only", "can_publish": False},
        ],
    }
    session.save()
    response = client.get(reverse("social_accounts:select_account"))
    assert response.status_code == 200
    page = Elements(response.content.decode())
    page.picker("oauth-pages")
    assert any("indeterminate" in a.get("x-effect", "") for _, a in page.matching("data-picker-all"))
    rows = page.matching("name", "selected_pages")
    assert [(a["value"], "disabled" in a) for _, a in rows] == [("new", False), ("refresh", False), ("readonly", True)]
    assert all("data-picker-item" in a and "checked" not in a for _, a in rows)
    assert page.matching("id", "connect-btn")[0][1]["type"] == "submit"
    assert "Already connected · select to refresh" in response.content.decode()


def test_composer_accounts_are_scoped_buttons_without_automatic_provider_setup(client, user):
    user.refresh_from_db()
    accounts = [
        SocialAccount.objects.create(
            workspace_id=user.last_workspace_id, platform=p, account_platform_id=p, account_name=p
        )
        for p in ("facebook", "pinterest", "tiktok")
    ]
    page = get_page(client, user, "composer:compose")
    page.picker("composer-accounts")
    items = page.matching("data-picker-item")
    assert {a["value"] for _, a in items} == {str(a.pk) for a in accounts}
    assert all(tag == "button" and a["type"] == "button" and ":aria-pressed" in a for tag, a in items)
    scoped = get_page(client, user, "composer:compose", account=str(accounts[0].pk))
    assert [a["value"] for _, a in scoped.matching("data-picker-item")] == [str(accounts[0].pk)]
    # These GETs may refresh an OAuth token. Neither a manual pick, a mass pick,
    # nor opening a preselected draft should implicitly ask for remote settings.
    for endpoint in ("tiktok-creator-info", "pinterest-boards"):
        directives = [k for _, attrs in page.tags for k, v in attrs.items() if v and endpoint in v and "fetch(" in v]
        assert directives == ["@load-account-settings"]
    assert all(a["type"] == "button" for _, a in page.matching("data-load-account-settings"))
    assert len(page.matching("data-load-account-settings")) == 2

    # Run the shipping button and its event handler with a local transport. One
    # activation belongs to ONE account; changing selection is not that event.
    handlers = [a["@load-account-settings"] for _, a in page.matching("@load-account-settings")]
    buttons = [a for _, a in page.matching("data-load-account-settings")]
    result = run(
        ["node"],
        input=f"const handlers = {json.dumps(handlers)}, buttons = {json.dumps(buttons)};\n"
        + """
const assert = require('node:assert/strict'), vm = require('node:vm');
const requested = [];
const pin = {accId: 'pin', charLimits: {pin: {platform: 'pinterest'}}, boardsLoaded: false, boardsLoading: false, boards: [], settingsError: false};
const tt = {accId: 'tt', charLimits: {tt: {platform: 'tiktok'}}, ttLoaded: false, ttLoading: false, ttPrivacy: '', tt: null,
    settingsError: false, ttAllowComment: true, ttAllowDuet: true, ttAllowStitch: true};
let creatorInfo = {available: false, error: 'Failed to fetch creator info', creator_nickname: '', privacy_level_options: [],
    comment_disabled: false, duet_disabled: false, stitch_disabled: false, max_video_post_duration_sec: null};
for (const [row, endpoint] of [[pin, 'pinterest-boards'], [tt, 'tiktok-creator-info']]) {
    const handler = handlers.find(x => x.includes(endpoint));
    row.fetch = async url => {
        requested.push(url);
        return {ok: true, status: 200, json: async () => row === pin ? {boards:[{id:'board'}]} : creatorInfo};
    };
    row.$dispatch = ev => { assert.equal(ev,'load-account-settings'); vm.runInNewContext(handler, row); };
}
const pinButton = buttons.find(b => b['x-show'].includes('boardsLoading'));
const ttButton = buttons.find(b => b['x-show'].includes('ttLoading'));
const click = (button, row) => vm.runInNewContext(button['@click'], row);
const retryVisible = () => vm.runInNewContext(ttButton['x-show'], tt);
const settle = () => new Promise(setImmediate);
(async () => {
    assert.deepEqual(requested, []);
    click(pinButton, pin); click(pinButton, pin); await settle();
    assert.equal(requested.length, 1); assert.match(requested[0], /pinterest-boards\\/pin\\/$/); assert.equal(pin.boards[0].id, 'board');
    assert.equal(tt.ttLoaded, false);
    click(ttButton, tt); click(ttButton, tt); await settle();
    assert.equal(requested.length, 2); assert.match(requested[1], /tiktok-creator-info\\/tt\\/$/);
    assert.equal(tt.settingsError, true, 'HTTP 200 available:false must show the localized load error');
    assert.equal(tt.tt, null); assert.equal(tt.ttLoaded, false); assert.equal(retryVisible(), true);
    assert.equal(tt.ttPrivacy, '');
    assert.deepEqual([tt.ttAllowComment, tt.ttAllowDuet, tt.ttAllowStitch], [true, true, true]);

    creatorInfo = {available: true, creator_nickname: 'fixture', privacy_level_options: ['SELF_ONLY'],
        comment_disabled: true, duet_disabled: false, stitch_disabled: true, max_video_post_duration_sec: 60};
    await settle();
    assert.equal(requested.length, 2, 'recovery must wait for an explicit retry');
    click(ttButton, tt); await settle();
    assert.equal(requested.length, 3); assert.equal(requested[2], requested[1]);
    assert.equal(tt.settingsError, false); assert.equal(tt.ttLoaded, true); assert.equal(retryVisible(), false);
    assert.equal(tt.tt.creator_nickname, 'fixture'); assert.equal(tt.ttPrivacy, 'SELF_ONLY');
    assert.deepEqual([tt.ttAllowComment, tt.ttAllowDuet, tt.ttAllowStitch], [false, true, false]);
    click(ttButton, tt); assert.equal(requested.length, 3);
})().catch(e => { console.error(e); process.exitCode = 1; });
""",
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr


def test_stock_photo_selection_uses_the_import_cap_without_importing(client, user, settings):
    from apps.composer.views import UNSPLASH_MAX_IMPORT

    settings.UNSPLASH_ACCESS_KEY = "fixture-only"
    user.refresh_from_db()
    client.force_login(user)
    html = client.get(reverse("composer:compose", args=[user.last_workspace_id])).content.decode()
    page = Elements(html)
    toolbar = page.picker("stock-photos")["x-data"]
    app_scripts = re.findall(r"(function (?:_composer\w+Mixin|composerApp)\(\).*?^})", html, re.S | re.M)
    assert len(app_scripts) == 3
    helper = Path(__file__).resolve().parents[1] / "static/js/scoped-picker.js"
    result = run(
        ["node"],
        input=helper.read_text()
        + "\n".join(app_scripts)
        + """
const assert = require('node:assert/strict');
const document = {getElementById: () => ({textContent:'[]'}), querySelector: () => null};
global.fetch = () => { throw Error('selection must not import or query'); };
const c = composerApp(); c.unsplashResults = Array.from({length: 17}, (_, i) => ({id: 'p' + i}));
with (c) {
    const p = TOOLBAR;
    c.toggleUnsplashSelect(c.unsplashResults.at(-1)); p.setShown(true);
    assert.equal(c.unsplashSelectedCount, CAP); assert.equal(p.mixed, true); assert.equal(p.count, CAP);
    c.toggleUnsplashSelect(c.unsplashResults.at(-2)); assert.equal(c.unsplashSelectedCount, CAP);
    c.toggleUnsplashSelect(c.unsplashResults.at(-1)); assert.equal(c.unsplashSelectedCount, CAP-1);
    p.setShown(false); assert.equal(c.unsplashSelectedCount, 0);
    c.hasVideoAttached = true; p.setShown(true); assert.equal(c.unsplashSelectedCount, 0);
    c.hasVideoAttached = false;
    const original = c.unsplashResults[0]; c.toggleUnsplashSelect(original);
    const second = {id:'new-photo', photographer:'Fixture'};
    global.fetch = async (url, opts) => {assert.ok(!opts); return {ok:true, json:async()=>({results:[second]})};};
    c.unsplashQuery = 'another'; c.searchUnsplash();
    setImmediate(() => {
        assert.deepEqual(c.unsplashSelected, [original.id]); assert.equal(p.count, 0);
        p.setShown(true); assert.deepEqual(c.unsplashSelected, [original.id,second.id]);
        p.setShown(false); assert.deepEqual(c.unsplashSelected, [original.id]);
        let payload;
        global.fetch = (url, opts) => { assert.equal(opts.method,'POST'); payload=JSON.parse(opts.body); return new Promise(()=>{}); };
        c.importUnsplashPhotos(); assert.deepEqual(payload.photos, [original]);
    });
}
""".replace("TOOLBAR", toolbar).replace("CAP", str(UNSPLASH_MAX_IMPORT)),
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
