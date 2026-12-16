"""Public account pages respect browser preferences only until a language is chosen."""

import pytest
from django.urls import reverse

from apps.ui_zh import language


@pytest.mark.django_db
@pytest.mark.parametrize(
    "path,english,chinese",
    [
        ("/accounts/login/", "Welcome back", "欢迎回来"),
        ("/accounts/signup/", "Create your account", "创建你的账号"),
        ("/accounts/password/reset/", "Reset your password", "重置密码"),
    ],
)
def test_account_language_choice(client, settings, path, english, chinese):
    settings.UI_LANGUAGE = "zh-hans"
    page = client.get(path, HTTP_ACCEPT_LANGUAGE="fr, en-US;q=0.9, zh;q=0.4")
    assert page.status_code == 200
    html = page.content.decode()
    assert english in html and chinese not in html
    assert '<html lang="en"' in html
    assert "data-auth-language" in html and reverse("ui_zh:set_language") in html
    assert "accept-language" in page.get("Vary", "").lower()
    assert language.LANGUAGE_COOKIE not in page.cookies
    client.cookies[language.LANGUAGE_COOKIE] = "zh"
    html = client.get(path, HTTP_ACCEPT_LANGUAGE="en").content.decode()
    assert chinese in html and '<html lang="zh-Hans"' in html
    client.cookies[language.LANGUAGE_COOKIE] = "en"
    assert english in client.get(path, HTTP_ACCEPT_LANGUAGE="zh-CN").content.decode()


@pytest.mark.parametrize(
    "path,header,result",
    [
        ("/accounts/signup/", "zh-CN,en;q=0.3", "zh"),
        ("/accounts/login/", "zh;q=0,en-US", "en"),
        ("/accounts/password/reset/", "en;q=0,zh;q=0.5", "zh"),
        ("/accounts/login/", "fr-FR", "en"),
        ("/accounts/settings/", "zh-CN", "en"),
        ("/", "zh-CN", "en"),
    ],
)
def test_language_fallback_scope(rf, path, header, result, settings):
    settings.UI_LANGUAGE = "en"
    assert language.resolve(rf.get(path, HTTP_ACCEPT_LANGUAGE=header)) == result


@pytest.mark.django_db
@pytest.mark.parametrize("count", [0, 1, 5])
@pytest.mark.parametrize("lang", ["en", "zh"])
def test_account_picker_empty_state(client, user, count, lang):
    from apps.members.models import WorkspaceMembership
    from apps.social_accounts.models import SocialAccount

    ws = WorkspaceMembership.objects.get(user=user).workspace
    for index in range(count):
        SocialAccount.objects.create(
            workspace=ws, platform="facebook", account_name=f"Page {index}", account_platform_id=f"test-{index}"
        )
    client.force_login(user)
    client.cookies[language.LANGUAGE_COOKIE] = lang
    response = client.get(reverse("composer:compose", kwargs={"workspace_id": ws.id}))
    assert response.status_code == 200
    html = response.content.decode()
    assert html.count('class="acct-pill"') == count
    assert html.count("还没有连接账号" if lang == "zh" else "No accounts connected") == int(not count)
    assert ("data-account-no-match" in html) == (count > 3)


@pytest.mark.django_db
@pytest.mark.parametrize("lang,help_text", [("en", "contact your site administrator"), ("zh", "联系站点管理员")])
def test_sole_owner_guidance(client, user, lang, help_text):
    from django.contrib.messages import get_messages

    client.force_login(user)
    client.cookies[language.LANGUAGE_COOKIE] = lang
    url = reverse("accounts:settings")
    page = client.get(url).content.decode()
    assert "data-ownership-help" in page and help_text in page
    response = client.post(url, {"action": "delete_account"})
    assert response.status_code == 302 and response.url == url
    assert any(help_text in str(msg) for msg in get_messages(response.wsgi_request))
    user.refresh_from_db()


@pytest.mark.django_db
@pytest.mark.parametrize("page", ["acceptable_use", "cookies"])
def test_self_hosted_policy_warning_preserved(client, page):
    assert "Template notice" in client.get(reverse("legal:" + page)).content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("page", ["acceptable_use", "terms"])
def test_retired_channel_not_promoted(client, page):
    body = client.get(reverse("legal:" + page)).content.decode()
    assert "LinkedIn" not in body
    assert "YouTube" in body and "Pinterest" in body
