"""An empty shared library still needs a tenant-bound refresh after an upload."""

import re
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest
from django.urls import reverse

from apps.media_library.models import MediaAsset

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("search", ["", "alpha"])
def test_empty_library_and_filtered_partial_keep_one_refresh_target(client, user, lang, search):
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    org = user.org_memberships.get().organization
    url = reverse("media_library_org:shared_index")
    headers = {"HTTP_HX_REQUEST": "true", "HTTP_X_ORGANIZATION_CONTEXT": str(org.pk)}
    filters = {"q": search, "type": "document"}
    page = client.get(url, filters)
    assert page.status_code == 200
    markup = page.content.decode()
    assert f'"X-Organization-Context": "{org.pk}"' in markup
    fragment = client.get(url, filters, **headers)
    assert fragment.status_code == 200 and not fragment.context["page"].object_list
    assert "uploadsComplete" in fragment.content.decode(), "refresh listener missing in empty grid"
    assert markup.count('hx-trigger="uploadsComplete from:body"') == 1
    controls = re.findall(r'<[^>]+hx-trigger="uploadsComplete from:body"[^>]*>', fragment.content.decode())
    assert len(controls) == 1
    assert 'hx-target="#shared-grid"' in controls[0]
    endpoint = unescape(controls[0].split('hx-get="', 1)[1].split('"', 1)[0])
    assert urlsplit(endpoint).path == url
    query = parse_qs(urlsplit(endpoint).query)
    assert query["page"] == ["1"] and query["type"] == ["document"]
    if search:
        assert query["q"] == [search]
    asset = MediaAsset.objects.create(
        organization=org,
        uploaded_by=user,
        workspace=None,
        file="synthetic/alpha.pdf",
        filename="alpha file.pdf",
        media_type="document",
        processing_status="completed",
    )
    result = client.get(endpoint, **headers)
    assert result.status_code == 200 and [a.pk for a in result.context["page"]] == [asset.pk]
    assert result.content.decode().count('hx-trigger="uploadsComplete from:body"') == 1
