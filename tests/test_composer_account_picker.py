"""Selecting and filtering posting accounts never needs a group or a write endpoint."""

import json
from html.parser import HTMLParser
from pathlib import Path
from subprocess import run

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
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


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_picker_labels_and_scope_are_rendered_without_group_or_post_writes(client, user, workspace, lang):
    a = account(workspace, "north", "North branch")
    account(workspace, "south", "South branch")
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    response = client.get(reverse("composer:compose", args=[workspace.pk]), {"account": str(a.pk)})
    page = PickerPage(response)
    for en, zh in (("Posting accounts", "发布账号"), ("Find accounts", "搜索账号"), ("Total selected", "已选账号总数")):
        assert f">{zh if lang == 'zh' else en}<" in response.content.decode()
    assert list(page.pills) == [str(a.pk)]
    assert page.scripts["composer-selected-accounts"] == [str(a.pk)]
    assert [r["id"] for r in page.scripts["composer-account-picker-data"]["accounts"]] == [str(a.pk)]
    assert "account-group-filter" not in page.elements
    assert not Post.objects.filter(workspace=workspace).exists()


def test_platform_and_search_intersect_without_replacing_hidden_picks(client, user, workspace):
    a = account(workspace, "@NORTH", "上海一店")
    b = account(workspace, "other", "上海二店")
    c = account(workspace, "remote", "上海三店", "linkedin_company")
    client.force_login(user)
    client.cookies["ui_lang"] = "zh"
    page = PickerPage(client.get(reverse("composer:compose", args=[workspace.pk])))
    assert page.elements["account-search"]["form"] == "composer-account-ui-form"
    assert "name" not in page.elements["account-search"]
    assert page.elements["account-search"]["@keydown.enter.stop"] == "guardPickerEnter($event)"
    assert page.elements["account-match-count"]["x-text"] == "visibleIds.size"
    assert page.elements["account-selected-count"]["x-text"] == "selectedAccounts.length"
    root = Path(__file__).resolve().parents[1] / "static/js"
    code = (root / "composer-account-picker.js").read_text() + "\n" + (root / "scoped-picker.js").read_text()
    script = code + "\nconst data=" + json.dumps(page.scripts["composer-account-picker-data"]) + ";\n"
    script += "const [a,b,c]=" + json.dumps([str(x.pk) for x in (a, b, c)]) + ";\n"
    script += """
const assert = require('node:assert/strict'), p = composerAccountPicker(data);
let selected=[c], writes=0;
const bulk=studioPicker(()=>p.shownIds,()=>selected,v=>{selected=v;writes++});
p.platform='threads';p.query='上海';assert.deepEqual(new Set(p.shownIds),new Set([a,b]));
assert.deepEqual(selected,[c]);assert.equal(writes,0);bulk.setShown(true);assert.deepEqual(new Set(selected),new Set([a,b,c]));
p.query='  @ｎORTH ';assert.deepEqual(p.shownIds,[a]);bulk.setShown(false);assert.deepEqual(new Set(selected),new Set([b,c]));
p.query='no match';bulk.setShown(true);assert.equal(writes,2);
p.resetFilters();p.query='公司主页';assert.deepEqual(p.shownIds,[c]);assert.deepEqual(new Set(selected),new Set([b,c]));
for(const [ime,key,expected] of [[true,13,false],[false,229,false],[false,13,true]]){
 let prevented=false;p.guardPickerEnter({isComposing:ime,keyCode:key,preventDefault(){prevented=true}});assert.equal(prevented,expected);}
"""
    outcome = run(["node"], text=True, input=script, capture_output=True)
    assert outcome.returncode == 0, outcome.stderr


def test_existing_draft_keeps_its_selections_when_an_account_is_disconnected(client, user, workspace):
    a = account(workspace, "north")
    b = account(workspace, "formerly-connected")
    post = Post.objects.create(author=user, workspace=workspace, caption="existing draft")
    for item in (a, b):
        PlatformPost.objects.create(post=post, social_account=item)
    b.connection_status = SocialAccount.ConnectionStatus.DISCONNECTED
    b.save(update_fields=["connection_status"])
    client.force_login(user)
    page = PickerPage(client.get(reverse("composer:compose_edit", args=[workspace.pk, post.pk])))
    assert list(page.pills) == [str(a.pk)]
    assert set(page.scripts["composer-selected-accounts"]) == {str(a.pk), str(b.pk)}
    assert set(post.platform_posts.values_list("social_account_id", flat=True)) == {a.pk, b.pk}
    post.refresh_from_db()
    assert post.caption == "existing draft"
