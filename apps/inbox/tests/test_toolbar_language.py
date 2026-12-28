"""A workspace uses the site choice or the user's language, not the browser locale."""

import re

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils.html import strip_tags

from apps.members.models import WorkspaceMembership


@pytest.mark.parametrize(
    "cookie, browser",
    [(None, "zh-CN"), (None, "en-US"), ("en", "zh-CN"), ("zh", "en-US")],
)
def test_inbox_selection_toolbar_follows_workspace_language(client, inbox_account, org_owner, cookie, browser):
    chinese = (cookie or settings.UI_LANGUAGE).lower().startswith("zh")
    WorkspaceMembership.objects.create(workspace=inbox_account.workspace, user=org_owner, workspace_role="owner")
    client.force_login(org_owner)
    if cookie:
        client.cookies["ui_lang"] = cookie
    response = client.get(reverse("inbox:feed", args=[inbox_account.workspace_id]), HTTP_ACCEPT_LANGUAGE=browser)
    assert response.status_code == 200
    html = response.content.decode().split('class="bulk-bar"', 1)[1].split('id="inbox-message-list"', 1)[0]
    clear = re.search(r'@click="selectVisible\(false\)"[^>]*>(.*?)</button>', html, re.S)
    count = re.search(r'role="status".*?</span>\s*([^<]+)</span>', html, re.S)
    assert clear and count
    assert count[1].strip() == ("项已选" if chinese else "selected")
    label = strip_tags(clear[1]).strip()
    if chinese:
        assert label in {"清除选择", "清除选中"}
    else:
        assert label == "Clear selection"
