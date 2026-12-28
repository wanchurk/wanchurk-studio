"""Server & HTML/HTMX live-DOM regression tests for multi-account inbox filtering (#2537)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics.signals import suppress_analytics_backfills
from apps.inbox.models import InboxMessage
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class _InboxDOMParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_filters = 0
        self.in_tabs = 0
        self.filters_attrs = None
        self.controls = []
        self.filter_links = []
        self.tab_links = {}
        self.current_select = None
        self.current_option = None
        self.current_a = None
        self.current_sender = False
        self.row_ids = []
        self.sender_texts = []
        self._buf = []
        self.selection_scope = None
        self.oob_ids = set()

    def handle_starttag(self, tag, attrs):
        ad = {k: (v if v is not None else "") for k, v in attrs}
        if "hx-swap-oob" in ad and ad.get("id"):
            self.oob_ids.add(ad["id"])
        if ad.get("id") == "inbox-filters":
            self.in_filters = 1
            self.filters_attrs = ad
            return
        if ad.get("id") == "inbox-view-tabs":
            self.in_tabs = 1
            return

        if self.in_filters > 0:
            if tag == "div":
                self.in_filters += 1
            elif tag == "input":
                self.controls.append(
                    {
                        "kind": "input",
                        "type": ad.get("type", "text"),
                        "id": ad.get("id", ""),
                        "name": ad.get("name", ""),
                        "value": ad.get("value", ""),
                        "hx_get": ad.get("hx-get", ""),
                        "hx_include": ad.get("hx-include", ""),
                        "data_multi_for": ad.get("data-multi-for", ""),
                        "disabled": "disabled" in ad,
                    }
                )
            elif tag == "select":
                sel = {
                    "kind": "select",
                    "id": ad.get("id", ""),
                    "name": ad.get("name", ""),
                    "hx_get": ad.get("hx-get", ""),
                    "hx_include": ad.get("hx-include", ""),
                    "disabled": "disabled" in ad,
                    "options": [],
                }
                self.controls.append(sel)
                self.current_select = sel
            elif tag == "option" and self.current_select is not None:
                opt = {"value": ad.get("value", ""), "selected": "selected" in ad}
                self.current_select["options"].append(opt)
                self.current_option = opt
            elif tag == "a":
                self.current_a = {"attrs": ad, "text": []}
            return

        if self.in_tabs > 0:
            if tag == "div":
                self.in_tabs += 1
            elif tag == "a" and ad.get("id"):
                self.tab_links[ad["id"]] = ad
            return

        if "data-selection-scope" in ad:
            self.selection_scope = ad["data-selection-scope"]
        classes = ad.get("class", "").split()
        if "inbox-row" in classes and ad.get("id"):
            self.row_ids.append(ad["id"])
        if "inbox-row-sender" in classes:
            self.current_sender = True
            self._buf = []

    def handle_data(self, data):
        if self.current_a is not None:
            self.current_a["text"].append(data)
        if self.current_sender:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if self.current_option is not None and tag == "option":
            self.current_option = None
            return
        if self.current_select is not None and tag == "select":
            opts = self.current_select["options"]
            selected_opts = [o for o in opts if o["selected"]]
            if selected_opts:
                winner = selected_opts[-1]
                for o in opts:
                    o["selected"] = o is winner
            elif opts:
                opts[0]["selected"] = True
            self.current_select = None
            return
        if self.in_filters > 0 and tag == "a" and self.current_a is not None:
            self.filter_links.append({**self.current_a["attrs"], "text": "".join(self.current_a["text"]).strip()})
            self.current_a = None
            return
        if self.in_filters > 0 and tag == "div":
            self.in_filters -= 1
            return
        if self.in_tabs > 0 and tag == "div":
            self.in_tabs -= 1
            return
        if self.current_sender and tag == "a":
            self.sender_texts.append("".join(self._buf).strip())
            self.current_sender = False


class LiveInboxDOM:
    def __init__(self, html_text: str):
        self.raw_html = html_text
        p = _InboxDOMParser()
        p.feed(html_text)
        self.filters_attrs = p.filters_attrs
        self.controls = p.controls
        self.filter_links = p.filter_links
        self.tab_links = p.tab_links
        self.row_ids = p.row_ids
        self.sender_texts = p.sender_texts
        self.selection_scope = p.selection_scope
        self.oob_ids = p.oob_ids

    def apply_swap(self, html_text: str):
        self.raw_html = html_text
        p = _InboxDOMParser()
        p.feed(html_text)
        if "inbox-filters" in p.oob_ids and p.filters_attrs is not None:
            self.filters_attrs = p.filters_attrs
            self.controls = p.controls
            self.filter_links = p.filter_links
        if "inbox-view-tabs" in p.oob_ids:
            self.tab_links = p.tab_links
        self.row_ids = p.row_ids
        self.sender_texts = p.sender_texts
        self.selection_scope = p.selection_scope
        self.oob_ids = p.oob_ids

    def control_headers(self) -> dict[str, str]:
        hdrs = json.loads(self.filters_attrs.get("hx-headers", "{}"))
        return {"HX-Request": "true", "HX-Target": self.filters_attrs["hx-target"].removeprefix("#"), **hdrs}

    def hidden_accounts(self) -> list[str]:
        return [
            c["value"]
            for c in self.controls
            if c["kind"] == "input" and c["type"] == "hidden" and c["name"] == "account" and not c["disabled"]
        ]

    def build_control_get(self, control_id: str, new_value: str) -> tuple[str, dict[str, str]]:
        target = next(c for c in self.controls if c.get("id") == control_id)
        if target["kind"] == "input":
            target["value"] = new_value
        else:
            matched = False
            for o in target["options"]:
                if o["value"] == new_value and not matched:
                    o["selected"] = True
                    matched = True
                else:
                    o["selected"] = False
            assert matched, f"Option {new_value!r} missing from #{control_id}"
            for c in self.controls:
                if c.get("data_multi_for") == control_id:
                    c["disabled"] = True

        assert target["hx_include"] == "#inbox-filters"
        sp = urlsplit(target["hx_get"])
        pairs = list(parse_qsl(sp.query, keep_blank_values=True))
        for c in self.controls:
            if c["disabled"] or not c["name"]:
                continue
            if c["kind"] == "input":
                pairs.append((c["name"], c["value"]))
            else:
                sel = next((o for o in c["options"] if o["selected"]), None)
                if sel is not None:
                    pairs.append((c["name"], sel["value"]))
        return urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(pairs), "")), self.control_headers()


@pytest.fixture
def inbox_scope_fixture(db):
    org = Organization.objects.create(name="Inbox Filter Org")
    owner = User.objects.create_user(
        email="inbox-flt-owner@example.test",
        password=None,
        name="Inbox Owner",
        tos_accepted_at=timezone.now(),
    )
    OrgMembership.objects.create(user=owner, organization=org, org_role=OrgMembership.OrgRole.OWNER)
    ws = Workspace.objects.create(organization=org, name="Main Inbox WS")
    WorkspaceMembership.objects.create(user=owner, workspace=ws, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER)

    other_ws = Workspace.objects.create(organization=org, name="Foreign Inbox WS")
    viewer = User.objects.create_user(
        email="inbox-flt-viewer@example.test",
        password=None,
        name="Inbox Viewer",
        tos_accepted_at=timezone.now(),
    )
    OrgMembership.objects.create(user=viewer, organization=org, org_role=OrgMembership.OrgRole.MEMBER)
    WorkspaceMembership.objects.create(
        user=viewer, workspace=ws, workspace_role=WorkspaceMembership.WorkspaceRole.VIEWER
    )

    with suppress_analytics_backfills():
        a1 = SocialAccount.objects.create(
            workspace=ws,
            platform="facebook",
            account_platform_id="fb-a1",
            account_name="Home",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        a2 = SocialAccount.objects.create(
            workspace=ws,
            platform="instagram",
            account_platform_id="ig-a2",
            account_name="@Settings",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        c_excluded = SocialAccount.objects.create(
            workspace=ws,
            platform="facebook",
            account_platform_id="fb-excluded",
            account_name="Publish",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        empty_acc = SocialAccount.objects.create(
            workspace=ws,
            platform="tiktok",
            account_platform_id="tt-empty",
            account_name="Quiet Account",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        foreign_acc = SocialAccount.objects.create(
            workspace=other_ws,
            platform="facebook",
            account_platform_id="fb-foreign",
            account_name="Foreign Page",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )

    def add_msg(
        acc, label, *, mtype="comment", status="unread", assignee=owner, sentiment="neutral", body="Needle & thread"
    ):
        return InboxMessage.objects.create(
            workspace=acc.workspace,
            social_account=acc,
            platform_message_id=f"{acc.account_platform_id}-{label}",
            message_type=mtype,
            status=status,
            sentiment=sentiment,
            assigned_to=assignee,
            sender_name=label,
            sender_handle=f"h_{label}",
            extra={"sender_id": f"peer_{label}"},
            body=body,
            received_at=datetime(2024, 3, 10, 12, 0, tzinfo=UTC),
        )

    msgs = {
        "match": add_msg(a1, "match", mtype="comment", status="unread", assignee=owner, sentiment="positive"),
        "other-text": add_msg(
            a1, "other-text", mtype="comment", status="unread", assignee=owner, body="Different text"
        ),
        "already-open": add_msg(a1, "already-open", mtype="comment", status="open", assignee=owner),
        "other-platform": add_msg(
            a2, "other-platform", mtype="mention", status="unread", assignee=owner, sentiment="positive"
        ),
        "excluded-account": add_msg(
            c_excluded, "excluded-account", mtype="comment", status="unread", assignee=owner, sentiment="positive"
        ),
        "not-mine": add_msg(a1, "not-mine", mtype="comment", status="unread", assignee=None),
        "other-unassigned": add_msg(
            a2, "other-unassigned", mtype="dm", status="unread", assignee=None, sentiment="negative"
        ),
        "foreign-msg": add_msg(foreign_acc, "foreign-msg", mtype="comment", status="unread", assignee=None),
    }
    return {
        "ws": ws,
        "owner": owner,
        "viewer": viewer,
        "a1": a1,
        "a2": a2,
        "c_excluded": c_excluded,
        "empty_acc": empty_acc,
        "foreign_acc": foreign_acc,
        "msgs": msgs,
        "feed_url": reverse("inbox:feed", args=[ws.id]),
    }


def _client_for(actor, locale: str = "en") -> Client:
    client = Client()
    client.force_login(actor)
    client.cookies["ui_lang"] = "zh" if locale == "zh" else "en"
    client.cookies["django_language"] = "zh-hans" if locale == "zh" else "en"
    return client


def _raw_vals(url: str, key: str) -> list[str]:
    return [v for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True) if k == key]


@pytest.mark.parametrize("locale", ["en", "zh"])
def test_multi_account_filter_retained_across_all_controls_and_oob_swaps(inbox_scope_fixture, locale):
    fx = inbox_scope_fixture
    a1_id, a2_id = str(fx["a1"].pk), str(fx["a2"].pk)
    client = _client_for(fx["owner"], locale)

    r0 = client.get(f"{fx['feed_url']}?{urlencode({'account': [a1_id, a2_id], 'view': ['mine']}, doseq=True)}")
    assert r0.status_code == 200
    dom = LiveInboxDOM(r0.content.decode("utf-8"))
    assert dom.hidden_accounts() == [a1_id, a2_id]
    assert sorted(dom.sender_texts) == ["already-open", "match", "other-platform", "other-text"]

    # 1. Platform change preserves both account values and excludes unselected Facebook account C
    u1, h1 = dom.build_control_get("inbox-filter-platform", "facebook")
    assert _raw_vals(u1, "account") == [a1_id, a2_id]
    assert parse_qs(urlsplit(u1).query) == {"view": ["mine"], "account": [a1_id, a2_id], "platform": ["facebook"]}
    r1 = client.get(u1, headers=h1)
    dom.apply_swap(r1.content.decode("utf-8"))
    assert "inbox-filters" in dom.oob_ids
    assert dom.hidden_accounts() == [a1_id, a2_id]
    assert sorted(dom.sender_texts) == ["already-open", "match", "other-text"]

    # 2. Chained status + search + platform reset + sentiment + type
    u2, h2 = dom.build_control_get("inbox-filter-status", "unread")
    assert _raw_vals(u2, "account") == [a1_id, a2_id]
    dom.apply_swap(client.get(u2, headers=h2).content.decode("utf-8"))
    assert sorted(dom.sender_texts) == ["match", "other-text"]

    u3, h3 = dom.build_control_get("inbox-filter-q", "Needle & thread")
    assert _raw_vals(u3, "account") == [a1_id, a2_id]
    dom.apply_swap(client.get(u3, headers=h3).content.decode("utf-8"))
    assert sorted(dom.sender_texts) == ["match"]

    u4, h4 = dom.build_control_get("inbox-filter-platform", "")
    assert _raw_vals(u4, "account") == [a1_id, a2_id]
    dom.apply_swap(client.get(u4, headers=h4).content.decode("utf-8"))
    assert sorted(dom.sender_texts) == ["match", "other-platform"]

    u5, h5 = dom.build_control_get("inbox-filter-sentiment", "positive")
    dom.apply_swap(client.get(u5, headers=h5).content.decode("utf-8"))
    u6, h6 = dom.build_control_get("inbox-filter-type", "mention")
    assert _raw_vals(u6, "account") == [a1_id, a2_id]
    dom.apply_swap(client.get(u6, headers=h6).content.decode("utf-8"))
    assert sorted(dom.sender_texts) == ["other-platform"]
    assert _raw_vals(dom.tab_links["inbox-tab-unassigned"]["href"], "account") == [a1_id, a2_id]


@pytest.mark.parametrize("locale", ["en", "zh"])
def test_unedited_repeated_select_filter_preserved_until_edited(inbox_scope_fixture, locale):
    fx = inbox_scope_fixture
    a1_id, a2_id = str(fx["a1"].pk), str(fx["a2"].pk)
    client = _client_for(fx["owner"], locale)

    qs = urlencode({"account": [a1_id, a2_id], "view": ["mine"], "type": ["comment", "mention"]}, doseq=True)
    dom = LiveInboxDOM(client.get(f"{fx['feed_url']}?{qs}").content.decode("utf-8"))
    dom.build_control_get("inbox-filter-q", "Needle & thread")
    u1, h1 = dom.build_control_get("inbox-filter-status", "unread")
    assert parse_qs(urlsplit(u1).query) == {
        "view": ["mine"],
        "account": [a1_id, a2_id],
        "type": ["comment", "mention"],
        "q": ["Needle & thread"],
        "status": ["unread"],
    }
    dom.apply_swap(client.get(u1, headers=h1).content.decode("utf-8"))
    assert sorted(dom.sender_texts) == ["match", "other-platform"]

    u2, h2 = dom.build_control_get("inbox-filter-type", "comment")
    assert parse_qs(urlsplit(u2).query)["type"] == ["comment"]
    assert _raw_vals(u2, "account") == [a1_id, a2_id]
    dom.apply_swap(client.get(u2, headers=h2).content.decode("utf-8"))
    assert sorted(dom.sender_texts) == ["match"]


@pytest.mark.parametrize("locale", ["en", "zh"])
def test_account_toggle_single_unselect_and_clear_filters_leave_no_ghost_inputs(inbox_scope_fixture, locale):
    fx = inbox_scope_fixture
    a1_id, a2_id = str(fx["a1"].pk), str(fx["a2"].pk)
    client = _client_for(fx["owner"], locale)

    qs = urlencode({"account": [a1_id, a2_id], "view": ["mine"], "status": ["unread"]}, doseq=True)
    dom = LiveInboxDOM(client.get(f"{fx['feed_url']}?{qs}").content.decode("utf-8"))
    assert dom.hidden_accounts() == [a1_id, a2_id]

    # Unselect A2 via account filter control -> leaves only A1 without ghost A2
    tog_a2 = next(a for a in dom.filter_links if a.get("data-account-toggle") == a2_id)
    dom.apply_swap(client.get(tog_a2["href"], headers=dom.control_headers()).content.decode("utf-8"))
    assert dom.hidden_accounts() == [a1_id]
    u_after_tog, h_after_tog = dom.build_control_get("inbox-filter-q", "Needle & thread")
    assert _raw_vals(u_after_tog, "account") == [a1_id]
    dom.apply_swap(client.get(u_after_tog, headers=h_after_tog).content.decode("utf-8"))
    assert sorted(dom.sender_texts) == ["match"]

    # Click Clear filters -> resets all filters including hidden accounts while keeping view=mine
    clear_link = next(a for a in dom.filter_links if "data-clear-filters" in a)
    dom.apply_swap(client.get(clear_link["href"], headers=dom.control_headers()).content.decode("utf-8"))
    assert dom.hidden_accounts() == []
    assert sorted(dom.sender_texts) == ["already-open", "excluded-account", "match", "other-platform", "other-text"]
    u_after_clear, _ = dom.build_control_get("inbox-filter-platform", "facebook")
    assert _raw_vals(u_after_clear, "account") == []

    # Empty state shows Clear all filters when only account filter produces zero rows
    r_empty = client.get(f"{fx['feed_url']}?account={fx['empty_acc'].pk}")
    assert r_empty.status_code == 200
    empty_html = r_empty.content.decode("utf-8")
    assert ("清除全部筛选" if locale == "zh" else "Clear all filters") in empty_html


def test_malformed_and_foreign_workspace_account_params_safely_filtered(inbox_scope_fixture):
    fx = inbox_scope_fixture
    a2_id = str(fx["a2"].pk)
    foreign_id = str(fx["foreign_acc"].pk)
    client = _client_for(fx["owner"], "en")

    for bad_qs in ("account=not-a-uuid", f"account={foreign_id}", "assigned=not-a-uuid", "date_from=not-a-date"):
        resp = client.get(f"{fx['feed_url']}?{bad_qs}")
        assert resp.status_code == 200
        dom = LiveInboxDOM(resp.content.decode("utf-8"))
        assert dom.row_ids == []
        assert dom.hidden_accounts() == []

    mix_qs = urlencode({"account": [a2_id, foreign_id, "malformed-id"], "view": ["all"]}, doseq=True)
    r_mix = client.get(f"{fx['feed_url']}?{mix_qs}")
    assert r_mix.status_code == 200
    dom_mix = LiveInboxDOM(r_mix.content.decode("utf-8"))
    assert sorted(dom_mix.sender_texts) == ["other-platform", "other-unassigned"]
    assert dom_mix.hidden_accounts() == [a2_id]

    viewer_client = _client_for(fx["viewer"], "en")
    assert viewer_client.get(f"{fx['feed_url']}?account={a2_id}").status_code == 403


def test_custom_account_names_matching_ui_terms_not_mistranslated_in_zh(inbox_scope_fixture):
    fx = inbox_scope_fixture
    client = _client_for(fx["owner"], "zh")

    feed_html = client.get(f"{fx['feed_url']}?view=all").content.decode("utf-8")
    for literal_name in ("Home", "@Settings", "Publish"):
        assert f">{literal_name}<" in feed_html

    dm_m = re.search(r"data-dm-account[^>]*>(.*?)</p>", feed_html, re.S)
    assert dm_m is not None
    dm_text = re.sub(r"<[^>]+>", "", dm_m.group(1)).strip()
    assert dm_text == "接收账号：@Settings"

    panel_home = client.get(
        reverse("inbox:message_detail", args=[fx["ws"].id, fx["msgs"]["match"].id]),
        headers={"HX-Request": "true"},
    ).content.decode("utf-8")
    panel_publish = client.get(
        reverse("inbox:message_detail", args=[fx["ws"].id, fx["msgs"]["excluded-account"].id]),
        headers={"HX-Request": "true"},
    ).content.decode("utf-8")
    assert ">Home<" in panel_home
    assert ">Publish<" in panel_publish
