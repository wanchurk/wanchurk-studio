"""A shared grid, its actions and its tag suggestions belong to the page's organization."""

from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture
def library(client, user):
    left = user.workspace_memberships.get().workspace
    org = Organization.objects.create(name="Other org")
    OrgMembership.objects.create(user=user, organization=org, org_role="admin")
    right = Workspace.objects.create(name=left.name, organization=org)
    WorkspaceMembership.objects.create(user=user, workspace=right, workspace_role="manager")
    assets = []
    for ws, label in [(left, "alpha"), (right, "bravo")]:
        assets.append(
            MediaAsset.objects.create(
                organization=ws.organization,
                uploaded_by=user,
                workspace=None,
                file=f"synthetic/{label}.png",
                filename=f"example {label}.png",
                media_type="image",
                processing_status="completed",
                tags=["example", label],
            )
        )
    client.force_login(user)
    assert client.get(reverse("calendar:calendar", args=[left.pk])).status_code == 200
    assert client.get(reverse("media_library_org:shared_index")).status_code == 200
    assert client.get(reverse("calendar:calendar", args=[right.pk])).status_code == 200
    user.refresh_from_db()
    assert user.last_workspace_id == right.pk
    return assets


@pytest.mark.parametrize("read", ["search", "refresh", "pages", "autocomplete", "versions", "detail"])
@pytest.mark.parametrize("marker", ["before", "missing"])
def test_shared_partial_rejects_another_page_before_display(client, library, read, marker):
    left, right = library
    headers = {"HTTP_X_ORGANIZATION_CONTEXT": str(left.organization_id)} if marker == "before" else {}
    if read != "autocomplete":
        headers["HTTP_HX_REQUEST"] = "true"
    if read in {"detail", "versions"}:
        route = "shared_asset_detail" if read == "detail" else "shared_version_list"
        result = client.get(reverse("media_library_org:" + route, args=[left.pk]), **headers)
    else:
        route = "shared_tag_autocomplete" if read == "autocomplete" else "shared_index"
        params = {"page": "2"} if read == "pages" else {} if read == "refresh" else {"q": "example"}
        result = client.get(reverse("media_library_org:" + route), params, **headers)
    assert result.status_code == 409 and b"bravo" not in result.content
    assert result.wsgi_request.org.pk == right.organization_id


@pytest.mark.parametrize("action", ["edit", "delete", "tags", "json"])
@pytest.mark.parametrize("marker", ["before", "missing", "duplicate"])
def test_unbound_shared_actions_have_no_side_effects(client, library, marker, action):
    left, right = library
    # The displayed grid may have been refreshed on a previous release.
    # Both organizations are managed by this user; never infer the source.
    org = str(right.organization_id)
    value = {"before": str(left.organization_id), "missing": None, "duplicate": [org, org]}[marker]
    route = "shared_asset_" + ("tags" if action == "json" else action)
    url = reverse("media_library_org:" + route, args=[right.pk])
    data = {"tags": ["changed"]} if action == "tags" else {}
    if value is not None:
        data["organization_context"] = value
    before = list(MediaAsset.objects.order_by("pk").values())
    with (
        patch("apps.media_library.views.delete_asset") as delete,
        patch("apps.media_library.views.create_version") as version,
    ):
        if action == "json":
            hdrs = (
                {}
                if value is None
                else {"HTTP_X_ORGANIZATION_CONTEXT": ",".join(value) if isinstance(value, list) else value}
            )
            res = client.post(url, ["changed"], content_type="application/json", **hdrs)
        else:
            res = client.post(url, data)
        assert res.status_code == 409
        delete.assert_not_called()
        version.assert_not_called()
    assert list(MediaAsset.objects.order_by("pk").values()) == before


def test_bound_grid_and_edit_controls_work_for_current_organization(client, library):
    left, right = library
    org = str(right.organization_id)
    headers = {"HTTP_X_ORGANIZATION_CONTEXT": org}
    partial = {"HTTP_HX_REQUEST": "true", **headers}
    url = reverse("media_library_org:shared_index")
    grid = client.get(url, {"q": "example"}, **partial)
    assert grid.status_code == 200 and [a.pk for a in grid.context["page"]] == [right.pk]
    assert client.get(reverse("media_library_org:shared_tag_autocomplete"), {"q": "bravo"}, **headers).json() == [
        "bravo"
    ]
    for route in ("shared_asset_detail", "shared_version_list"):
        res = client.get(reverse("media_library_org:" + route, args=[right.pk]), **partial)
        assert res.status_code == 200 and res.context["asset"].pk == right.pk
    edit = reverse("media_library_org:shared_asset_edit", args=[right.pk])
    form = client.get(edit)
    assert form.status_code == 200 and f'name="organization_context" value="{org}"' in form.content.decode()
    assert client.post(edit, {"organization_context": org}).status_code == 302
    tags = client.post(
        reverse("media_library_org:shared_asset_tags", args=[right.pk]),
        ["current"],
        content_type="application/json",
        **headers,
    )
    assert tags.status_code == 200 and tags.json()["tags"] == ["current"]
    right.refresh_from_db()
    left.refresh_from_db()
    assert right.tags == ["current"] and left.tags == ["example", "alpha"]
    with patch("apps.media_library.views.delete_asset") as delete:
        res = client.post(reverse("media_library_org:shared_asset_delete", args=[right.pk]), **partial)
        assert res.status_code == 200 and res["HX-Trigger"] == "assetDeleted"
        delete.assert_called_once_with(right)


def test_failed_shared_action_cannot_mix_header_and_body_identities(client, library):
    left, right = library
    with patch("apps.media_library.views.delete_asset") as delete:
        result = client.post(
            reverse("media_library_org:shared_asset_delete", args=[right.pk]),
            {"organization_context": str(right.organization_id)},
            HTTP_X_ORGANIZATION_CONTEXT=str(left.organization_id),
        )
        assert result.status_code == 409
        delete.assert_not_called()


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_media_marker_is_on_the_actual_controls_not_the_new_workspace_dialog(client, library, lang):
    import re

    client.cookies["ui_lang"] = lang
    _, right = library
    org = str(right.organization_id)
    edit = client.get(reverse("media_library_org:shared_asset_edit", args=[right.pk])).content.decode()
    forms = re.findall(
        r'(?is)<form\b[^>]*action="'
        + re.escape(reverse("media_library_org:shared_asset_edit", args=[right.pk]))
        + r'"[^>]*>(.*?)</form>',
        edit,
    )
    assert forms and all(f'name="organization_context" value="{org}"' in form for form in forms)
    for url in [
        reverse("media_library_org:shared_index"),
        reverse("media_library_org:shared_asset_detail", args=[right.pk]),
    ]:
        page = client.get(url)
        assert page.status_code == 200
        html = page.content.decode()
        assert f'"X-Organization-Context": "{org}"' in html
        assert "data-shared-library" in html
