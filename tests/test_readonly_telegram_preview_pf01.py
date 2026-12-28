"""Read-only published Telegram preview parent-post resolution (#2566 PF01)."""

import json
import re
import uuid
from html.parser import HTMLParser

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


class _ComposeDom(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_form = False
        self.controls = []
        self._textarea = None
        self._script = None
        self.scripts = {}
        self.inline_scripts = []
        self.panel = None
        self.has_autosave_trigger = False

    def handle_starttag(self, tag, attrs):
        ad = dict(attrs)
        if tag == "form" and ad.get("id") == "composer-form":
            self.in_form = True
        if ad.get("id") == "autosave-trigger":
            self.has_autosave_trigger = True
        if tag == "div" and ad.get("id") == "preview-panel":
            self.panel = {
                "hx_post": ad.get("hx-post"),
                "hx_include": ad.get("hx-include", ""),
                "hx_vals": ad.get("hx-vals", ""),
            }
        if tag == "input":
            self.controls.append(
                {
                    "tag": "input",
                    "type": (ad.get("type") or "text").lower(),
                    "name": ad.get("name"),
                    "value": ad.get("value", ""),
                    "x_value": ad.get(":value"),
                    "form": ad.get("form"),
                    "in_form": self.in_form,
                    "disabled": "disabled" in ad,
                    "checked": "checked" in ad,
                }
            )
        elif tag == "textarea":
            ctrl = {
                "tag": "textarea",
                "type": "textarea",
                "name": ad.get("name"),
                "value": "",
                "x_value": ad.get(":value"),
                "form": ad.get("form"),
                "in_form": self.in_form,
                "disabled": "disabled" in ad,
                "checked": True,
                "buf": [],
            }
            self.controls.append(ctrl)
            self._textarea = ctrl
        elif tag == "script":
            self._script = {"id": ad.get("id"), "buf": []}

    def handle_data(self, data):
        if self._textarea is not None:
            self._textarea["buf"].append(data)
        if self._script is not None:
            self._script["buf"].append(data)

    def handle_endtag(self, tag):
        if tag == "textarea" and self._textarea is not None:
            val = "".join(self._textarea.pop("buf"))
            self._textarea["value"] = val[1:] if val.startswith("\n") else val
            self._textarea = None
        elif tag == "script" and self._script is not None:
            txt = "".join(self._script["buf"])
            if self._script["id"]:
                self.scripts[self._script["id"]] = txt
            else:
                self.inline_scripts.append(txt)
            self._script = None
        elif tag == "form" and self.in_form:
            self.in_form = False


def _match_sel(ctrl, sel):
    m = re.fullmatch(r"([a-z]+)?\[name=([A-Za-z0-9_:-]+)\]", sel.strip())
    assert m, sel
    tag_req, name_req = m.group(1), m.group(2)
    return ctrl["name"] == name_req and (not tag_req or ctrl["tag"] == tag_req)


def _natural_preview_from_get(client, get_url, get_resp):
    assert get_resp.status_code == 200
    dom = _ComposeDom()
    dom.feed(get_resp.content.decode("utf-8"))
    dom.close()
    assert dom.panel and dom.panel["hx_post"]

    selected = json.loads(dom.scripts.get("composer-selected-accounts", "[]"))
    overrides = json.loads(dom.scripts.get("composer-channel-captions", "{}"))
    autosaved_lit = ""
    for sc in dom.inline_scripts:
        m = re.search(r"autosavedPostId:\s*'([^']*)'", sc)
        if m:
            autosaved_lit = m.group(1)
            break

    for c in dom.controls:
        if c["x_value"] == "selectedAccounts.join(',')":
            c["value"] = ",".join(str(x) for x in selected)
        elif c["x_value"] == "autosavedPostId":
            c["value"] = autosaved_lit

    data = {}
    for c in dom.controls:
        if not (c["in_form"] or c["form"] == "composer-form"):
            continue
        if c["disabled"] or not c["name"] or c["type"] in ("submit", "button", "file", "reset"):
            continue
        if c["type"] in ("checkbox", "radio") and not c["checked"]:
            continue
        if c["name"] in data:
            cur = data[c["name"]]
            data[c["name"]] = [*cur, c["value"]] if isinstance(cur, list) else [cur, c["value"]]
        else:
            data[c["name"]] = c["value"]

    for acc in selected:
        key = str(acc)
        if key in overrides and overrides[key] is not None:
            data[f"caption_mode_{key}"] = "custom"
            data[f"override_caption_{key}"] = str(overrides[key])

    expr = dom.panel["hx_vals"].strip()
    assert expr.startswith("js:{")
    for m in re.finditer(r'"([A-Za-z0-9_]+)"\s*:\s*document\.querySelector\("([^"]+)"\)\?\.value\s*\|\|\s*""', expr):
        param, sel = m.group(1), m.group(2)
        hit = next((c for c in dom.controls if _match_sel(c, sel)), None)
        data[param] = (hit["value"] if hit is not None else "") or ""

    headers = {
        "HTTP_HX_REQUEST": "true",
        "HTTP_HX_TARGET": "preview-panel",
        "HTTP_HX_CURRENT_URL": f"http://testserver{get_url}",
        "HTTP_ORIGIN": "http://testserver",
        "HTTP_X_CSRFTOKEN": client.cookies["csrftoken"].value,
    }
    sheet = next((c["value"] for c in dom.controls if c["name"] == "composer_sheet" and c["value"]), "")
    if sheet:
        headers["HTTP_X_COMPOSER_SHEET"] = sheet
    return dom, dom.panel["hx_post"], data, headers


@pytest.fixture
def pf01_env():
    now = timezone.now()
    org = Organization.objects.create(name="PF01 Suite Org")
    ws1 = Workspace.objects.create(organization=org, name="WS1")
    ws2 = Workspace.objects.create(organization=org, name="WS2")

    def mk_user(label, ws, org_role, ws_role):
        u = User.objects.create_user(
            email=f"{label}@example.com",
            password="test-password-123",
            tos_accepted_at=now,
        )
        u.last_workspace_id = ws.id
        u.save(update_fields=["last_workspace_id"])
        OrgMembership.objects.get_or_create(organization=org, user=u, defaults={"org_role": org_role})
        WorkspaceMembership.objects.get_or_create(workspace=ws, user=u, defaults={"workspace_role": ws_role})
        return u

    editor = mk_user("pf01-editor", ws1, OrgMembership.OrgRole.ADMIN, WorkspaceMembership.WorkspaceRole.EDITOR)
    contrib = mk_user("pf01-contrib", ws1, OrgMembership.OrgRole.MEMBER, WorkspaceMembership.WorkspaceRole.CONTRIBUTOR)
    viewer = mk_user("pf01-viewer", ws1, OrgMembership.OrgRole.MEMBER, WorkspaceMembership.WorkspaceRole.VIEWER)
    outsider = mk_user("pf01-outsider", ws2, OrgMembership.OrgRole.MEMBER, WorkspaceMembership.WorkspaceRole.OWNER)

    tg = SocialAccount.objects.create(
        workspace=ws1,
        platform="telegram",
        account_platform_id="-100991",
        account_name="Telegram News",
        connection_status="connected",
    )
    tg_ws2 = SocialAccount.objects.create(
        workspace=ws2,
        platform="telegram",
        account_platform_id="-100992",
        account_name="Other TG",
        connection_status="connected",
    )

    asset_a = MediaAsset.objects.create(
        organization=org,
        workspace=ws1,
        uploaded_by=editor,
        filename="first-a.jpg",
        file="pf/first-a.jpg",
        media_type="image",
    )
    asset_b = MediaAsset.objects.create(
        organization=org,
        workspace=ws1,
        uploaded_by=editor,
        filename="second-b.jpg",
        file="pf/second-b.jpg",
        media_type="image",
    )
    asset_ws2 = MediaAsset.objects.create(
        organization=org,
        workspace=ws2,
        uploaded_by=outsider,
        filename="other-ws.jpg",
        file="pf/other-ws.jpg",
        media_type="image",
    )

    pub = Post.objects.create(workspace=ws1, author=editor, caption="Previous")
    PlatformPost.objects.create(post=pub, social_account=tg, status=PlatformPost.Status.PUBLISHED, published_at=now)
    PostMedia.objects.create(post=pub, media_asset=asset_a, position=0)
    PostMedia.objects.create(post=pub, media_asset=asset_b, position=1)

    other_ws_post = Post.objects.create(workspace=ws2, author=outsider, caption="Other WS")
    PlatformPost.objects.create(
        post=other_ws_post, social_account=tg_ws2, status=PlatformPost.Status.PUBLISHED, published_at=now
    )
    PostMedia.objects.create(post=other_ws_post, media_asset=asset_ws2, position=0)

    return {
        "ws1": ws1,
        "ws2": ws2,
        "editor": editor,
        "contrib": contrib,
        "viewer": viewer,
        "outsider": outsider,
        "tg": tg,
        "a": asset_a,
        "b": asset_b,
        "ws2_asset": asset_ws2,
        "pub": pub,
        "other_ws_post": other_ws_post,
    }


@pytest.mark.parametrize("lang", ["en", "zh-hans"])
def test_readonly_published_telegram_natural_preview_keeps_attachments_and_first_image(pf01_env, lang):
    c = Client(enforce_csrf_checks=True)
    c.force_login(pf01_env["editor"])
    c.cookies["ui_lang"] = lang

    pub = pf01_env["pub"]
    edit_url = reverse("composer:compose_edit", kwargs={"workspace_id": pf01_env["ws1"].id, "post_id": pub.id})
    get_resp = c.get(edit_url, HTTP_ACCEPT_LANGUAGE=lang)
    assert get_resp.status_code == 200 and get_resp.context["post_is_readonly"] is True

    dom, post_url, payload, headers = _natural_preview_from_get(c, edit_url, get_resp)
    assert not dom.has_autosave_trigger
    assert not any(ctrl["name"] == "_autosave_post_id" for ctrl in dom.controls)
    assert not any(
        ctrl["name"] == "_preview_post_id" and (ctrl["in_form"] or ctrl["form"] == "composer-form")
        for ctrl in dom.controls
    )
    assert payload["_autosave_post_id"] == ""
    assert payload["_preview_post_id"] == str(pub.id)

    before_post = Post.objects.filter(pk=pub.pk).values().get()
    prev = c.post(post_url, payload, HTTP_ACCEPT_LANGUAGE=lang, **headers)
    assert prev.status_code == 200
    assert [m["filename"] for m in prev.context["media_items"]] == ["first-a.jpg", "second-b.jpg"]
    html = prev.content.decode("utf-8")
    assert f'src="{pf01_env["a"].file.url}"' in html
    assert f'src="{pf01_env["b"].file.url}"' not in html
    assert '<span translate="no">Previous</span>' in html
    assert prev.context["previews"][0]["char_limit"] == 1024
    assert Post.objects.filter(pk=pub.pk).values().get() == before_post


def test_readonly_preview_field_never_enables_autosave_or_leaks_unauthorized_media(pf01_env):
    ws1 = pf01_env["ws1"]
    pub = pf01_env["pub"]
    tg = pf01_env["tg"]
    preview_url = reverse("composer:preview", kwargs={"workspace_id": ws1.id})

    # Editor cannot mutate published post via autosave/autosave_edit even if _preview_post_id is posted
    c_ed = Client(enforce_csrf_checks=True)
    c_ed.force_login(pf01_env["editor"])
    c_ed.get(reverse("composer:compose", kwargs={"workspace_id": ws1.id}))
    hdr = {"HTTP_ORIGIN": "http://testserver", "HTTP_X_CSRFTOKEN": c_ed.cookies["csrftoken"].value}

    before = Post.objects.filter(pk=pub.pk).values().get()
    r_edit = c_ed.post(
        reverse("composer:autosave_edit", kwargs={"workspace_id": ws1.id, "post_id": pub.id}),
        {"caption": "Changed", "_preview_post_id": str(pub.id)},
        **hdr,
    )
    assert r_edit.status_code == 200 and "Read-only" in r_edit.content.decode("utf-8")
    r_conflict = c_ed.post(
        reverse("composer:autosave", kwargs={"workspace_id": ws1.id}),
        {"caption": "Changed", "_autosave_post_id": str(pub.id)},
        **hdr,
    )
    assert r_conflict.status_code == 409
    assert Post.objects.filter(pk=pub.pk).values().get() == before

    # Cross-workspace, malformed, and nonexistent post IDs yield 200 with zero media and no pending bleed
    for bad_id in (str(pf01_env["other_ws_post"].id), "not-a-uuid", str(uuid.uuid4())):
        resp = c_ed.post(
            preview_url,
            {"selected_accounts": str(tg.id), "_preview_post_id": bad_id, "pending_media_ids": str(pf01_env["a"].id)},
            **hdr,
        )
        assert resp.status_code == 200 and resp.context["media_items"] == []
        assert pf01_env["ws2_asset"].filename not in resp.content.decode("utf-8")

    # Contributor without edit_others_posts cannot read another author's attachments via preview
    c_ct = Client(enforce_csrf_checks=True)
    c_ct.force_login(pf01_env["contrib"])
    c_ct.get(reverse("composer:compose", kwargs={"workspace_id": ws1.id}))
    hdr_ct = {"HTTP_ORIGIN": "http://testserver", "HTTP_X_CSRFTOKEN": c_ct.cookies["csrftoken"].value}
    r_ct = c_ct.post(preview_url, {"selected_accounts": str(tg.id), "_preview_post_id": str(pub.id)}, **hdr_ct)
    assert r_ct.status_code == 200 and r_ct.context["media_items"] == []
    assert pf01_env["a"].filename not in r_ct.content.decode("utf-8")

    # Viewer without create_posts is rejected with 403
    c_vw = Client(enforce_csrf_checks=True)
    c_vw.get("/accounts/login/")
    c_vw.force_login(pf01_env["viewer"])
    hdr_vw = {"HTTP_ORIGIN": "http://testserver", "HTTP_X_CSRFTOKEN": c_vw.cookies["csrftoken"].value}
    assert (
        c_vw.post(preview_url, {"selected_accounts": str(tg.id), "_preview_post_id": str(pub.id)}, **hdr_vw).status_code
        == 403
    )


def test_blank_new_post_and_editable_draft_natural_previews_unchanged(pf01_env):
    ws1 = pf01_env["ws1"]
    tg = pf01_env["tg"]
    c = Client(enforce_csrf_checks=True)
    c.force_login(pf01_env["editor"])

    # Blank new post
    new_url = reverse("composer:compose", kwargs={"workspace_id": ws1.id})
    dom_new, post_url, payload_new, headers_new = _natural_preview_from_get(c, new_url, c.get(new_url))
    assert not any(ctrl["name"] == "_preview_post_id" for ctrl in dom_new.controls)
    payload_new.update(
        {"selected_accounts": str(tg.id), "pending_media_ids": [str(pf01_env["a"].id), str(pf01_env["b"].id)]}
    )
    r_new = c.post(post_url, payload_new, **headers_new)
    assert r_new.status_code == 200
    assert [m["filename"] for m in r_new.context["media_items"]] == ["first-a.jpg", "second-b.jpg"]

    # Normal editable draft
    draft = Post.objects.create(workspace=ws1, author=pf01_env["editor"], caption="Draft")
    PlatformPost.objects.create(post=draft, social_account=tg, status=PlatformPost.Status.DRAFT)
    PostMedia.objects.create(post=draft, media_asset=pf01_env["a"], position=0)
    PostMedia.objects.create(post=draft, media_asset=pf01_env["b"], position=1)

    draft_url = reverse("composer:compose_edit", kwargs={"workspace_id": ws1.id, "post_id": draft.id})
    dom_d, post_url_d, payload_d, headers_d = _natural_preview_from_get(c, draft_url, c.get(draft_url))
    assert any(ctrl["name"] == "_autosave_post_id" for ctrl in dom_d.controls)
    assert not any(ctrl["name"] == "_preview_post_id" for ctrl in dom_d.controls)
    assert payload_d["_autosave_post_id"] == str(draft.id) and payload_d["_preview_post_id"] == ""
    r_draft = c.post(post_url_d, payload_d, **headers_d)
    assert r_draft.status_code == 200
    assert [m["filename"] for m in r_draft.context["media_items"]] == ["first-a.jpg", "second-b.jpg"]
    assert f'src="{pf01_env["a"].file.url}"' in r_draft.content.decode("utf-8")
