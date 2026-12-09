"""Private account groups are picker preferences, not changes to a post or its destinations."""

import json
import select
from html.parser import HTMLParser
from pathlib import Path
from subprocess import PIPE, Popen, run

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer import models as composer_models
from apps.composer.models import PlatformPost, Post
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class PickerPage(HTMLParser):
    def __init__(self, response):
        super().__init__()
        assert response.status_code == 200
        self.elements = {}
        self.scripts = {}
        self.script = None
        self.pills = {}
        self.pill_id = None
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.elements[attrs["id"]] = attrs
        if tag == "button" and "data-picker-item" in attrs:
            self.pill_id = attrs["value"]
            self.pills[self.pill_id] = []
        if tag == "script":
            self.script = attrs.get("id")

    def handle_data(self, data):
        if self.pill_id is not None:
            self.pills[self.pill_id].append(data)
        if self.script:
            self.scripts[self.script] = json.loads(data)

    def handle_endtag(self, tag):
        if tag == "button":
            self.pill_id = None
        if tag == "script":
            self.script = None

    @property
    def groups(self):
        return self.scripts["composer-account-picker-data"]["groups"]


@pytest.fixture
def workspace(user):
    user.refresh_from_db()
    return Workspace.objects.get(pk=user.last_workspace_id)


def account(workspace, handle, name="渠道", platform="threads", **kwargs):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform=platform,
        account_platform_id=handle,
        account_handle=handle,
        account_name=name,
        **kwargs,
    )


def group_url(workspace):
    return reverse("composer:compose", args=[workspace.pk]) + "account-groups/"


def test_same_platform_names_without_handles_have_distinct_visible_destinations(client, user, workspace):
    a = account(workspace, "native-north", "相同门店")
    b = account(workspace, "native-south", "相同门店")
    workspace.social_accounts.update(account_handle="")
    client.force_login(user)
    page = PickerPage(client.get(reverse("composer:compose", args=[workspace.pk])))
    assert "#native-north" in "".join(page.pills[str(a.pk)])
    assert "#native-south" in "".join(page.pills[str(b.pk)])


def test_matching_names_and_handles_can_be_found_by_the_distinct_reference_printed_on_each_button(
    client, user, workspace
):
    left, right = account(workspace, "native-first"), account(workspace, "native-next")
    normal = account(workspace, "normal")
    workspace.social_accounts.filter(pk__in=[left.pk, right.pk]).update(account_handle="stores")
    client.force_login(user)
    page = PickerPage(client.get(reverse("composer:compose", args=[workspace.pk])))
    records = {item["id"]: item for item in page.scripts["composer-account-picker-data"]["accounts"]}
    for acct in (left, right):
        ref = f"#{acct.account_platform_id}"
        assert "@stores" in "".join(page.pills[str(acct.pk)]) and ref in "".join(page.pills[str(acct.pk)])
        assert records[str(acct.pk)]["reference"] == ref
    assert "#normal" not in "".join(page.pills[str(normal.pk)])


@pytest.mark.django_db
@pytest.mark.parametrize(
    "names", [("River Store", "River  Store"), ("", "stores")], ids=["folded-space", "name-fallback"]
)
def test_identical_displayed_account_labels_still_have_searchable_references(client, names):
    from django.contrib.staticfiles import finders

    author = User.objects.create_user(email="search-owner@example.com", tos_accepted_at=timezone.now())
    author.refresh_from_db()
    ws = Workspace.objects.get(pk=author.last_workspace_id)
    pair = [account(ws, ref, name) for ref, name in zip(("first-shop", "second-shop"), names, strict=True)]
    ws.social_accounts.filter(pk__in=[a.pk for a in pair]).update(account_handle="stores")
    control = account(ws, "other", "Separate store")
    client.force_login(author)
    page = PickerPage(client.get(reverse("composer:compose", args=[ws.pk])))
    data = page.scripts["composer-account-picker-data"]
    for a in pair:
        assert f"#{a.account_platform_id}" in "".join(page.pills[str(a.pk)])
    assert "#other" not in "".join(page.pills[str(control.pk)])
    # Search with what the author reads on screen, not the unmodified database spelling.
    query = names[0] or "stores"
    script = Path(finders.find("js/composer-account-picker.js")).read_text() + "\n"
    script += "const p = composerAccountPicker(" + json.dumps(data) + ");\n"
    script += (
        "const results = "
        + json.dumps([query, "#first-shop", "#second-shop"])
        + ".map(q => {p.query=q; return p.shownIds.sort();}); console.log(JSON.stringify(results));"
    )
    checks = run(["node"], input=script, text=True, capture_output=True, check=True)
    ids = [str(a.pk) for a in pair]
    assert json.loads(checks.stdout) == [sorted(ids), [ids[0]], [ids[1]]]


def test_scoped_edit_loads_only_target_account_settings(client, user, workspace):
    north = account(workspace, "north", "同名门店")
    south = account(workspace, "south", "同名门店")
    post = Post.objects.create(workspace=workspace, author=user)
    for target in (north, south):
        PlatformPost.objects.create(post=post, social_account=target, platform_extra={"display": target.account_handle})
    client.force_login(user)
    url = reverse("composer:compose_edit", args=[workspace.pk, post.pk])
    scoped_settings = PickerPage(client.get(url, {"account": north.pk})).scripts["composer-platform-extras"]
    assert scoped_settings == {str(north.pk): {"display": "north"}}
    assert PickerPage(client.get(url)).scripts["composer-platform-extras"] == {
        str(north.pk): {"display": "north"},
        str(south.pk): {"display": "south"},
    }


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_picker_labels_follow_ui_language(client, user, workspace, lang):
    account(workspace, "north", "示例商店")
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    response = client.get(reverse("composer:compose", args=[workspace.pk]))
    assert response.status_code == 200
    for en, zh in (
        ("Posting accounts", "发布账号"),
        ("Find accounts", "搜索账号"),
        ("Business group", "业务分组"),
        ("Total selected", "已选账号总数"),
    ):
        assert f">{zh if lang == 'zh' else en}<" in response.content.decode()


def test_saved_selection_survives_new_session_without_selecting_destinations(client, user, workspace):
    primary = account(workspace, "north", "北区")
    sibling = account(workspace, "south", "南区")
    post = Post.objects.create(workspace=workspace, author=user, caption="do not edit")
    delivery = PlatformPost.objects.create(post=post, social_account=sibling)
    client.force_login(user)
    response = client.post(
        group_url(workspace), {"action": "create", "name": "  春季业务  ", "account_ids": [primary.pk]}
    )
    assert response.status_code == 201
    persisted = response.json()["group"]
    assert persisted == {"id": persisted["id"], "name": "春季业务", "account_ids": [str(primary.pk)]}

    fresh = Client()
    fresh.force_login(user)
    opened = PickerPage(fresh.get(reverse("composer:compose_edit", args=[workspace.pk, post.pk])))
    assert opened.groups == [persisted]
    assert opened.scripts["composer-selected-accounts"] == [str(sibling.pk)]
    assert list(post.platform_posts.values_list("pk", flat=True)) == [delivery.pk]
    post.refresh_from_db()
    assert post.caption == "do not edit"
    assert Post.objects.filter(workspace=workspace).count() == 1


def test_explicit_rename_replace_remove_change_only_the_private_group(client, user, workspace):
    first, second = account(workspace, "first"), account(workspace, "second")
    post = Post.objects.create(workspace=workspace, author=user, caption="keep this")
    delivery = PlatformPost.objects.create(post=post, social_account=first)
    client.force_login(user)
    url = group_url(workspace)
    created = client.post(url, {"action": "create", "name": "原名", "account_ids": [first.pk]}).json()["group"]
    group = composer_models.ComposerAccountGroup.objects.get(pk=created["id"])
    # A rename must not treat the current posting selection as new group members.
    renamed = client.post(url, {"action": "rename", "group_id": group.pk, "name": "改名", "account_ids": [second.pk]})
    assert renamed.status_code == 200
    group.refresh_from_db()
    assert group.name == "改名" and list(group.accounts.all()) == [first]
    replaced = client.post(url, {"action": "replace", "group_id": group.pk, "account_ids": [second.pk]})
    assert replaced.status_code == 200
    assert list(group.accounts.all()) == [second]
    assert group.name == "改名"
    deleted = client.post(url, {"action": "remove", "group_id": group.pk})
    assert deleted.status_code == 200
    assert not composer_models.ComposerAccountGroup.objects.filter(pk=created["id"]).exists()
    assert set(workspace.social_accounts.values_list("pk", flat=True)) == {first.pk, second.pk}
    assert list(post.platform_posts.values_list("pk", "social_account_id")) == [(delivery.pk, first.pk)]
    post.refresh_from_db()
    assert post.caption == "keep this"


def test_search_platform_and_private_group_intersect_without_replacing_hidden_picks(client, user, workspace):
    a = account(workspace, "@NORTH", "上海一店")
    b = account(workspace, "Second", "上海二店")
    c = account(workspace, "south", "广州一店")
    d = account(workspace, "remote", "上海三店", "linkedin_company")
    client.force_login(user)
    group = client.post(
        group_url(workspace), {"action": "create", "name": "经销", "account_ids": [a.pk, c.pk, d.pk]}
    ).json()["group"]
    client.cookies["ui_lang"] = "zh"
    page = PickerPage(client.get(reverse("composer:compose", args=[workspace.pk])))
    assert page.elements["account-selected-count"]["x-text"] == "selectedAccounts.length"
    assert page.elements["account-match-count"]["x-text"] == "visibleIds.size"
    assert "account-search" in page.elements
    assert page.elements["account-search"]["form"] != "composer-form" and "name" not in page.elements["account-search"]
    assert page.elements["account-search"].get("@keydown.enter.stop") == "guardPickerEnter($event)", (
        "Do not cancel Enter while a Chinese input method commits a character"
    )
    assert page.elements["account-group-name"].get("@keydown.enter.stop") == "guardPickerEnter($event)"
    assert page.elements["account-group-name"]["form"] == page.elements["account-search"]["form"]
    for control in (
        "account-group-save",
        "account-group-rename",
        "account-group-replace",
        "account-group-remove",
        "account-group-confirm",
        "account-clear-filters",
    ):
        assert page.elements[control]["type"] == "button"
    # Execute the actual filter and bulk controllers against the scoped data sent by Django.
    root = Path(__file__).resolve().parents[1] / "static/js"
    script = (root / "composer-account-picker.js").read_text() + "\n" + (root / "scoped-picker.js").read_text()
    result = run(
        ["node"],
        text=True,
        capture_output=True,
        input=script
        + f"\nconst data = {json.dumps(page.scripts['composer-account-picker-data'])};\n"
        + f"const [a,b,c,d,g] = {json.dumps([str(x.pk) for x in (a, b, c, d)] + [group['id']])};\n"
        + """
const assert = require('node:assert/strict');
const p = composerAccountPicker(data);
for (const [isComposing,keyCode,want] of [[true,13,false],[false,229,false],[false,13,true]]) {
    let prevented = false;
    p.guardPickerEnter({isComposing,keyCode,preventDefault() { prevented=true; }});
    assert.equal(prevented,want);
}
let selected = [b,d], writes = 0;
const bulk = studioPicker(() => p.shownIds, () => selected, ids => { selected = ids; writes++; });
p.query = '  @ｎOrTh  '; assert.deepEqual(p.shownIds,[a]);
p.query = 'tHrEaDs'; assert.deepEqual(new Set(p.shownIds),new Set([a,b,c]));
p.query = '公司主页'; assert.deepEqual(p.shownIds,[d]);
p.query = '上海'; p.platform = 'threads'; assert.deepEqual(new Set(p.shownIds),new Set([a,b]));
p.groupId = g; assert.deepEqual(p.shownIds,[a]);
assert.deepEqual(selected,[b,d]); assert.equal(writes,0);
bulk.setShown(true); assert.deepEqual(selected,[b,d,a]);
bulk.setShown(false); assert.deepEqual(selected,[b,d]);
p.query = 'nothing matches'; assert.deepEqual(p.shownIds,[]); bulk.setShown(true); assert.equal(writes,2);
p.resetFilters(); assert.equal(p.shownIds.length,4); assert.deepEqual(selected,[b,d]);
""",
    )
    assert result.returncode == 0, result.stderr


def test_neither_peers_nor_another_workspace_can_see_or_mutate_a_private_group(client, user, workspace):
    a = account(workspace, "own")
    my_name = "私有业务名称"
    client.force_login(user)
    group = client.post(group_url(workspace), {"action": "create", "name": my_name, "account_ids": [a.pk]}).json()[
        "group"
    ]
    other_ws = Workspace.objects.create(organization=workspace.organization, name="二工作区")
    WorkspaceMembership.objects.create(user=user, workspace=other_ws, workspace_role="editor")
    peer = User.objects.create_user(email="peer@example.com", tos_accepted_at=timezone.now())
    WorkspaceMembership.objects.create(user=peer, workspace=workspace, workspace_role="editor")
    for actor, target_ws in [(user, other_ws), (peer, workspace)]:
        client.force_login(actor)
        page = PickerPage(client.get(reverse("composer:compose", args=[target_ws.pk])))
        assert not page.groups
        for action in ("rename", "replace", "remove"):
            rejected = client.post(
                group_url(target_ws),
                {"action": action, "group_id": group["id"], "name": "stolen", "account_ids": [a.pk]},
            )
            assert rejected.status_code == 404 and my_name not in rejected.content.decode()
    # A peer may independently use the same name in the same workspace.
    assert (
        client.post(group_url(workspace), {"action": "create", "name": my_name, "account_ids": [a.pk]}).status_code
        == 201
    )
    client.force_login(user)
    assert PickerPage(client.get(reverse("composer:compose", args=[workspace.pk]))).groups == [group]


def test_cross_workspace_and_disconnected_accounts_fail_atomically_and_never_reappear_in_picker(
    client, user, workspace
):
    first, second = account(workspace, "first"), account(workspace, "second")
    foreign = account(Workspace.objects.create(organization=workspace.organization, name="foreign"), "foreign")
    client.force_login(user)
    url = group_url(workspace)
    saved = client.post(url, {"action": "create", "name": "原组", "account_ids": [first.pk, second.pk]}).json()["group"]
    second.connection_status = SocialAccount.ConnectionStatus.DISCONNECTED
    second.save(update_fields=["connection_status"])
    for bad in (str(foreign.pk), str(second.pk), "not-an-account", "00000000-0000-0000-0000-000000000000"):
        for action in ("create", "replace"):
            response = client.post(
                url, {"action": action, "group_id": saved["id"], "name": "未保存", "account_ids": [first.pk, bad]}
            )
            assert response.status_code == 400
    assert composer_models.ComposerAccountGroup.objects.count() == 1
    group = composer_models.ComposerAccountGroup.objects.get(pk=saved["id"])
    assert set(group.accounts.all()) == {first, second}
    # Even obsolete cross-workspace data in storage cannot escape the actual compose scope.
    group.accounts.add(foreign)
    page = PickerPage(client.get(reverse("composer:compose", args=[workspace.pk])))
    assert page.groups == [{**saved, "account_ids": [str(first.pk)]}]
    assert [a["id"] for a in page.scripts["composer-account-picker-data"]["accounts"]] == [str(first.pk)]
    renamed = client.post(url, {"action": "rename", "group_id": group.pk, "name": "改名"})
    assert renamed.json()["group"]["account_ids"] == [str(first.pk)]


@pytest.mark.parametrize("existing_post", [False, True], ids=["new", "edit"])
def test_single_account_has_no_sibling_metadata_group_data_or_management_endpoint(
    client, user, workspace, existing_post
):
    a, b = account(workspace, "first"), account(workspace, "second")
    client.force_login(user)
    saved = client.post(
        group_url(workspace), {"action": "create", "name": "private group", "account_ids": [b.pk]}
    ).json()["group"]
    if existing_post:
        post = Post.objects.create(author=user, workspace=workspace)
        PlatformPost.objects.create(post=post, social_account=a)
        PlatformPost.objects.create(post=post, social_account=b, status="failed", publish_error="private sibling error")
        url = reverse("composer:compose_edit", args=[workspace.pk, post.pk])
    else:
        url = reverse("composer:compose", args=[workspace.pk])
    response = client.get(url, {"account": str(a.pk)})
    page = PickerPage(response)
    data = page.scripts["composer-account-picker-data"]
    assert "private sibling error" not in response.content.decode()
    assert str(b.pk) not in response.content.decode()  # includes navigation, hidden links and data attributes
    if existing_post:
        delete_url = reverse("composer:post_delete", args=[workspace.pk, post.pk])
        # The release preserves the original page query instead of rebuilding it from display state.
        assert f"const deleteUrl = '{delete_url}' + window.location.search;" in response.content.decode()
        assert response.wsgi_request.GET["account"] == str(a.pk)
    assert not data["groups"] and not data["can_manage"]
    assert [item["id"] for item in data["accounts"]] == [str(a.pk)]
    assert page.scripts["composer-selected-accounts"] == [str(a.pk)]
    assert "account-group-filter" not in page.elements and "account-group-new" not in page.elements
    assert group_url(workspace) not in response.content.decode()
    for data, suffix in [({"account_scope": a.pk}, ""), ({}, f"?account={a.pk}")]:
        assert (
            client.post(
                group_url(workspace) + suffix, {"action": "remove", "group_id": saved["id"], **data}
            ).status_code
            == 403
        )
    assert composer_models.ComposerAccountGroup.objects.filter(pk=saved["id"]).exists()


def test_revoked_or_missing_permission_cannot_create_or_modify_groups(client, user, workspace):
    a = account(workspace, "private")
    url = group_url(workspace)
    client.force_login(user)
    group = client.post(url, {"action": "create", "name": "only mine", "account_ids": [a.pk]}).json()["group"]
    membership = WorkspaceMembership.objects.get(user=user, workspace=workspace)
    membership.workspace_role = "viewer"
    membership.save(update_fields=["workspace_role"])
    outsider = User.objects.create_user(email="visitor@example.com", tos_accepted_at=timezone.now())
    for actor in (user, outsider):
        client.force_login(actor)
        assert client.get(reverse("composer:compose", args=[workspace.pk])).status_code == 403
        for action in ("create", "rename", "replace", "remove"):
            response = client.post(
                url, {"action": action, "group_id": group["id"], "name": "denied", "account_ids": [a.pk]}
            )
            assert response.status_code == 403
    only = composer_models.ComposerAccountGroup.objects.get()
    assert only.name == "only mine" and list(only.accounts.all()) == [a]
    # Leaving and rejoining does not restore preferences from an old membership.
    membership.delete()
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="editor")
    client.force_login(user)
    assert PickerPage(client.get(reverse("composer:compose", args=[workspace.pk]))).groups == []
    assert SocialAccount.objects.filter(pk=a.pk).exists()


@pytest.mark.parametrize("bad_name", ["  ", "长" * 81, "bad\x00name"], ids=["blank", "too-long", "nul"])
def test_invalid_group_name_rejects_create_and_preserves_existing_name(client, user, workspace, bad_name):
    a = account(workspace, "first")
    client.force_login(user)
    url = group_url(workspace)
    group = client.post(url, {"action": "create", "name": "经销商", "account_ids": [a.pk]}).json()["group"]
    for action in ("create", "rename"):
        response = client.post(
            url, {"action": action, "group_id": group["id"], "name": bad_name, "account_ids": [a.pk]}
        )
        assert response.status_code == 400
    assert list(composer_models.ComposerAccountGroup.objects.values_list("name", flat=True)) == ["经销商"]


def test_explicit_group_writes_require_csrf_and_do_not_change_navigation_or_posts(client, user, workspace):
    elsewhere = Workspace.objects.create(organization=workspace.organization, name="settings")
    WorkspaceMembership.objects.create(user=user, workspace=elsewhere, workspace_role="editor")
    a = account(workspace, "first")
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    page = PickerPage(client.get(reverse("composer:compose", args=[workspace.pk])))
    root = page.elements["composer-account-picker"]
    url, token = root["data-groups-url"], root["data-csrf"]
    assert url == group_url(workspace)
    assert "composer-account-ui-form" in page.elements
    # The workspace tab remained open while the user navigated elsewhere.
    User.objects.filter(pk=user.pk).update(last_workspace_id=elsewhere.pk)
    payload = {"action": "create", "name": "临时组", "account_ids": [a.pk]}
    assert client.get(url, payload).status_code == 405
    assert client.post(url, payload).status_code == 403
    assert not composer_models.ComposerAccountGroup.objects.exists()
    assert client.post(url, payload, HTTP_X_CSRFTOKEN=token).status_code == 201
    assert client.post(url, payload, HTTP_X_CSRFTOKEN=token).status_code == 409
    assert client.post(url, {**payload, "name": "空组", "account_ids": []}, HTTP_X_CSRFTOKEN=token).status_code == 400
    assert list(composer_models.ComposerAccountGroup.objects.values_list("name", flat=True)) == ["临时组"]
    user.refresh_from_db()
    assert user.last_workspace_id == elsewhere.pk
    assert not Post.objects.filter(workspace=workspace).exists()


def test_readonly_post_does_not_render_or_serialize_private_groups(client, user, workspace):
    a = account(workspace, "first")
    client.force_login(user)
    group = client.post(
        group_url(workspace), {"action": "create", "name": "Hidden group", "account_ids": [a.pk]}
    ).json()["group"]
    post = Post.objects.create(author=user, workspace=workspace)
    PlatformPost.objects.create(post=post, social_account=a, status=PlatformPost.Status.PUBLISHED)
    response = client.get(reverse("composer:compose_edit", args=[workspace.pk, post.pk]))
    page = PickerPage(response)
    assert page.groups == [] and not page.scripts["composer-account-picker-data"]["can_manage"]
    assert "account-group-new" not in page.elements and "account-group-editor" not in page.elements
    assert group["name"] not in response.content.decode() and group_url(workspace) not in response.content.decode()


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("action", ["create", "replace"])
@pytest.mark.parametrize("eligible", [True, False], ids=["mixed", "only-disconnected"])
def test_group_uses_connected_posting_choices_not_only_search_results(client, user, workspace, lang, action, eligible):
    visible = account(workspace, "near", "Near store")
    hidden = account(workspace, "elsewhere", "Far store")
    other = account(workspace, "unselected", "Other store")
    retired = account(workspace, "retired", connection_status=SocialAccount.ConnectionStatus.DISCONNECTED)
    post = Post.objects.create(author=user, workspace=workspace, caption="Keep all existing deliveries")
    selected = [visible, hidden, retired] if eligible else [retired]
    for dest in selected:
        PlatformPost.objects.create(post=post, social_account=dest)
    before = list(post.platform_posts.order_by("pk").values())
    gid = None
    if action == "replace":
        membership = WorkspaceMembership.objects.get(user=user, workspace=workspace)
        original = composer_models.ComposerAccountGroup.objects.create(membership=membership, name="Original")
        original.accounts.add(other)
        gid = str(original.pk)
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    page = PickerPage(client.get(reverse("composer:compose_edit", args=[workspace.pk, post.pk])))
    root = page.elements["composer-account-picker"]
    assert set(page.scripts["composer-selected-accounts"]) == {str(dest.pk) for dest in selected}
    assert set(page.pills) == {str(dest.pk) for dest in (visible, hidden, other)}
    controls = ("new", "save") if action == "create" else ("replace", "confirm")
    fixture = {
        "data": page.scripts["composer-account-picker-data"],
        "selection": page.scripts["composer-selected-accounts"],
        "gid": gid,
        "action": action,
        "url": root["data-groups-url"],
        "disabled": [page.elements["account-group-" + key][":disabled"] for key in controls],
    }
    js = (Path(__file__).resolve().parents[1] / "static/js/composer-account-picker.js").read_text()
    # Capture the outgoing form only; no simulated server success. Django handles those exact bytes below.
    probe = """
const p=composerAccountPicker(f.data), writes=[];
p.selectedAccounts=Object.freeze([...f.selection]); p.groupName='Stores';
p.platform='threads'; p.query='Near store'; const shown=p.shownIds;
p.groupId=f.gid || ''; p.mode=f.action; p.$root={dataset:{groupsUrl:f.url}};
p.$refs={saveErrorFallback:{textContent:'capture only'}};
const disabled=f.disabled.map(expr=>new Function('p','with(p){return !!('+expr+')}')(p));
global.fetch=async(url,opts)=>{if(url!==f.url || opts.method!=='POST') throw Error('unexpected transport');
    writes.push(opts.body.toString());throw Error('captured');};
p.saveGroup(f.action).then(()=>console.log(JSON.stringify({disabled,shown,writes,selection:p.selectedAccounts})));
"""
    observed = run(
        ["node"],
        input=js + "\nconst f=" + json.dumps(fixture) + ";\n" + probe,
        text=True,
        capture_output=True,
        check=True,
    )
    wire = json.loads(observed.stdout)
    assert wire["shown"] == [str(visible.pk)]
    assert wire["selection"] == fixture["selection"]
    assert wire["disabled"] == [not eligible, not eligible]
    if eligible:
        assert len(wire["writes"]) == 1
        response = client.post(
            group_url(workspace),
            wire["writes"][0],
            content_type="application/x-www-form-urlencoded",
            HTTP_X_CSRFTOKEN=root["data-csrf"],
        )
        assert response.status_code == (201 if action == "create" else 200)
        group = composer_models.ComposerAccountGroup.objects.get(pk=response.json()["group"]["id"])
        assert set(group.accounts.all()) == {visible, hidden}
        if gid:
            assert str(group.pk) == gid
    else:
        assert wire["writes"] == []
        if gid:
            assert list(composer_models.ComposerAccountGroup.objects.get(pk=gid).accounts.all()) == [other]
        else:
            assert not composer_models.ComposerAccountGroup.objects.exists()
    assert list(post.platform_posts.order_by("pk").values()) == before
    post.refresh_from_db()
    assert post.caption == "Keep all existing deliveries"


def test_group_buttons_reach_only_the_group_endpoint_and_roundtrip_the_real_database(user, workspace):
    # Twenty-one stores share one platform; platform alone cannot identify a business group.
    accounts = SocialAccount.objects.bulk_create(
        [
            SocialAccount(
                workspace=workspace,
                platform="threads" if i < 21 else "facebook",
                account_name=f"门店 {i:02}",
                account_handle=f"store_{i:02}",
                account_platform_id=str(i),
            )
            for i in range(24)
        ]
    )
    ids = [str(a.pk) for a in accounts]
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    page_url = reverse("composer:compose", args=[workspace.pk])
    controller = (Path(__file__).resolve().parents[1] / "static/js/composer-account-picker.js").read_text()
    group_id = ""
    for action in ("create", "rename", "replace", "remove"):
        page = PickerPage(client.get(page_url))
        root = page.elements["composer-account-picker"]
        picked = [ids[0], ids[-1]] if action == "create" else [ids[1]]
        props = {
            "data": page.scripts["composer-account-picker-data"],
            "groupId": group_id,
            "selected": picked,
            "action": action,
            "url": root["data-groups-url"],
            "csrf": root["data-csrf"],
            "handlers": {
                k: e.get("@click") for k, e in page.elements.items() if k.startswith("account-group-") and "@click" in e
            },
        }
        # Relay the shipping controller's one fetch to Django's real CSRF-checked client,
        # then give its actual response back to JS. No sockets or simulated success responses.
        script = (
            controller
            + "\nconst f="
            + json.dumps(props)
            + ";\n"
            + """
const assert = require('node:assert/strict'), fs = require('node:fs');
const p = composerAccountPicker(f.data), ref = {focus(){}};
p.$refs = new Proxy({}, {get:()=>ref}); p.$nextTick = cb => cb();
p.$root = {dataset:{groupsUrl:f.url,csrf:f.csrf}};
Object.defineProperty(p,'selectedAccounts',{get:() => Object.freeze([...f.selected]),set:() => assert.fail('selection changed')});
let armed = false, requests = 0;
global.fetch = async (url, opts) => {
    assert.equal(armed,true); assert.equal(++requests,1); assert.equal(url,f.url); assert.equal(opts.method,'POST');
    process.stdout.write(JSON.stringify({url,body:opts.body.toString(),csrf:opts.headers['X-CSRFToken']})+'\\n');
    const reply = JSON.parse(fs.readFileSync(0,'utf8'));
    return {ok:reply.ok,json:async()=>reply.payload};
};
const click = key => new Function('p','with(p){ return '+f.handlers['account-group-'+key]+'; }')(p);
(async () => {
    assert.equal(p.shownIds.length,24); p.platform='threads'; assert.equal(p.shownIds.length,21);
    p.query='@store_00'; assert.equal(p.shownIds.length,1); p.groupId=f.groupId;
    if (f.action === 'create') { click('new'); p.groupName='  华东选品  '; }
    else {
        click('manage');
        if (f.action === 'rename') p.groupName='华北选品';
        else { click(f.action); click('cancel'); click('manage'); click(f.action); }
    }
    assert.equal(requests,0); armed=true;
    await click({create:'save',rename:'rename',replace:'confirm',remove:'confirm'}[f.action]);
    assert.equal(requests,1); assert.equal(p.groupError,''); assert.equal(p.notice,f.action);
    assert.deepEqual(p.selectedAccounts,f.selected);
    process.stdout.write(JSON.stringify(p.groups));
})().catch(err=>{ console.error(err); process.exitCode=1; });
"""
        )
        with Popen(["node", "-e", script], stdin=PIPE, stdout=PIPE, stderr=PIPE, text=True) as proc:
            try:
                assert proc.stdout is not None and proc.stderr is not None
                assert select.select([proc.stdout], [], [], 5)[0], "group click did not produce a request"
                line = proc.stdout.readline()
                assert line, proc.stderr.read()
                wire = json.loads(line)
                assert wire["url"] == group_url(workspace)
                response = client.post(
                    wire["url"],
                    wire["body"],
                    content_type="application/x-www-form-urlencoded",
                    HTTP_X_CSRFTOKEN=wire["csrf"],
                )
                payload = response.json()
                out, err = proc.communicate(
                    json.dumps({"ok": response.status_code in {200, 201}, "payload": payload}), timeout=5
                )
            finally:
                proc.kill()
        assert proc.returncode == 0, err
        reopened = PickerPage(client.get(page_url))
        assert json.loads(out) == reopened.groups
        if action != "remove":
            group_id = payload["group"]["id"]
            expected = [ids[1]] if action == "replace" else [ids[0], ids[-1]]
            assert set(reopened.groups[0]["account_ids"]) == set(expected)
        else:
            assert not reopened.groups
    assert not Post.objects.filter(workspace=workspace).exists() and workspace.social_accounts.count() == 24


def test_single_account_save_returns_only_its_own_delivery_and_leaves_sibling_unchanged(client, user, workspace):
    a, b = account(workspace, "current"), account(workspace, "sibling")
    post = Post.objects.create(workspace=workspace, author=user, caption="shared")
    row = PlatformPost.objects.create(post=post, social_account=a)
    other = PlatformPost.objects.create(
        post=post, social_account=b, status="pending_review", platform_extra={"local": "intact"}
    )
    before = post.platform_posts.filter(pk=other.pk).values().get()
    client.force_login(user)
    url = reverse("composer:save_post_edit", args=[workspace.pk, post.pk])
    fields = {
        "account_scope": str(a.pk),
        "selected_accounts": str(a.pk),
        "action": "save_draft",
        "caption": post.caption,
    }
    response = client.post(url, fields, HTTP_HX_REQUEST="true")
    assert response.status_code == 204
    assert json.loads(response.headers["X-Platform-Statuses"]) == {str(row.pk): "draft"}
    assert json.loads(response.headers["HX-Trigger"])["postSaved"]["status"] == "draft"
    assert post.platform_posts.filter(pk=other.pk).values().get() == before
    assert client.post(url, {**fields, "caption": "cannot change shared text"}).status_code == 400
    post.refresh_from_db()
    assert post.caption == "shared" and post.platform_posts.filter(pk=other.pk).values().get() == before
