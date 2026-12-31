"""Global docs stay usable after switching to any authorized workspace."""

import re
from html import unescape

import pytest
from django.urls import reverse

from apps.api.docs_catalog import GROUPS


@pytest.mark.django_db
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_docs_csp_and_copy_targets(client, user, lang):
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    for host in ("docs.example.com", "other.example.com"):
        res = client.get(reverse("api_keys:docs"), secure=True, HTTP_HOST=host)
        assert res.status_code == 200
        body = res.content.decode()
        match = re.search(r'<script nonce="([^"]+)">\s*function apiDocs\(', body)
        policy = res.get("Content-Security-Policy") or res["Content-Security-Policy-Report-Only"]
        assert match and ("'nonce-" + match[1] + "'") in policy
        assert "'unsafe-inline'" not in policy.split("script-src ", 1)[1].split(";", 1)[0]
        snippets = [unescape(t) for t in re.findall(r"<pre[^>]*>(.*?)</pre>", body, re.S)]
        for group in GROUPS:
            for ep in group.endpoints:
                assert ep.example.replace("{base}", f"https://{host}/api/v1") in snippets
        assert all("{base}" in ep.example for group in GROUPS for ep in group.endpoints)
