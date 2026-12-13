"""Read the operations lists through their real routes, using synthetic accounts and receipts."""

from datetime import timedelta
from urllib.parse import parse_qs, urljoin, urlsplit
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group, Permission
from django.test import Client
from django.test.html import parse_html
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.member_finance import services
from apps.member_finance.models import Receipt
from apps.referrals.models import Referral
from tests.test_member_finance import T0, event, historical_user, payload

pytestmark = pytest.mark.django_db
USERS = "/operations/users/"
FINANCE = "/operations/finance/"
REFERRALS = "/operations/referrals/"
IMPORT = "/operations/receipts/import/"
RATE = "/operations/referral-rate/"


def grant(account, app, code):
    account.user_permissions.add(Permission.objects.get(content_type__app_label=app, codename=code))


def elements(node, tag):
    if not isinstance(node, str):
        if node.name == tag:
            yield node
        for child in node.children:
            yield from elements(child, tag)


def text(node):
    return node if isinstance(node, str) else " ".join(text(child) for child in node.children)


def rows(page):
    return [
        [text(cell).strip() for cell in tr.children if getattr(cell, "name", None) in {"td", "th"}]
        for tr in elements(page, "tr")
    ]


def hrefs(page):
    return {dict(link.attributes)["href"] for link in elements(page, "a") if "href" in dict(link.attributes)}


def document(response, title):
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"] and b'hx-history="false"' in response.content
    page = parse_html(response.content.decode())
    assert [text(heading) for heading in elements(page, "h1")] == [title]
    return page


@pytest.fixture
def supervisor():
    return User.objects.create_superuser("supervisor@example.com", tos_accepted_at=timezone.now())


@pytest.fixture
def reader(user):
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    grant(user, "platform_ops", "view_operations")
    return user


@pytest.fixture
def statement(supervisor):
    people = {
        key: historical_user(f"{key}@example.com")
        for key in ("p1", "p2", "rated", "early", "mixed", "unpaid", "direct")
    }
    for key, promoter in (("rated", "p1"), ("early", "p2"), ("mixed", "p1"), ("unpaid", "p2")):
        attribution = Referral.objects.create(member=people[key], referrer=people[promoter])
        Referral.objects.filter(pk=attribution.pk).update(created_at=T0 - timedelta(days=4))
    services.set_rate("12.50", T0, supervisor)
    services.apply_import(
        payload(
            event("rated-first", email=people["rated"].email, kind="first_payment", amount="80"),
            event("renewal-cny", email=people["rated"].email, currency="CNY", amount="27", days=1),
            event("back-usd", email="", kind="refund", original="rated-first", amount="20", days=2),
            event("early-cny", email=people["early"].email, kind="first_payment", currency="CNY", amount="60", days=-1),
            event("early-usd", email=people["mixed"].email, kind="first_payment", amount="8", days=-1),
            event("direct-cny", email=people["direct"].email, kind="first_payment", currency="CNY", amount="12"),
        ),
        supervisor,
    )
    return people


@pytest.mark.parametrize("staff,ops,directory", [(True, True, False), (True, False, True), (False, True, True)])
def test_directory_denies_without_each_required_grant(client, user, staff, ops, directory):
    user.is_staff = staff
    user.save(update_fields=["is_staff"])
    if ops:
        grant(user, "platform_ops", "view_operations")
    if directory:
        grant(user, "accounts", "view_user")
    hidden = User.objects.create_user("not-public@example.com")
    client.force_login(user)
    for response in (client.get(USERS, {"q": hidden.email}), client.post(USERS)):
        assert response.status_code == 403
        assert hidden.email.encode() not in response.content


def test_directory_shows_real_unreferred_signup_and_distinguishes_admins(client, supervisor):
    email = "unreferred-signup@example.com"
    # Give this signup its own client address; the real auth limiter spans tests.
    visitor = Client(REMOTE_ADDR="192.0.2.83")
    signup = visitor.post("/accounts/signup/", {"email": email, "password1": uuid4().hex})
    assert signup.status_code == 302
    member = User.objects.get(email=email)
    assert not Referral.objects.exists() and not Receipt.objects.exists()
    operator = User.objects.create_user("inactive-staff@example.com", name="Operator", is_staff=True, is_active=False)
    private_avatar = "avatars/synthetic-private-file.png"
    User.objects.filter(pk=member.pk).update(avatar=private_avatar)
    client.force_login(supervisor)
    response = client.get(USERS)
    page = document(response, "Site users")
    for private_value in (private_avatar, member.password, str(member.pk)):
        assert private_value.encode() not in response.content
    assert reverse("member_ops:users") == USERS
    by_email = {row[0]: row for row in rows(page)}
    assert by_email[email][2:] == ["Member", "Active", member.created_at.strftime("%Y-%m-%d %H:%M")]
    assert by_email[operator.email][1:4] == ["Operator", "Administrator", "Inactive"]
    assert by_email[supervisor.email][2:4] == ["Super administrator", "Active"]
    assert client.post(USERS, {"email": "never-created@example.com"}).status_code == 405
    assert not User.objects.filter(email="never-created@example.com").exists()


def test_directory_rejects_unusable_search_text_without_returning_accounts(client, supervisor):
    client.force_login(supervisor)
    for query in ("x" * 256, "bad\x00text"):
        response = client.get(USERS, {"q": query})
        assert response.status_code == 400 and supervisor.email.encode() not in response.content


@pytest.mark.parametrize("staff,active,ops", [(False, True, True), (True, True, False), (True, False, True)])
def test_private_lists_require_active_operations_staff_on_every_route(client, user, staff, active, ops):
    user.is_staff, user.is_active = staff, active
    user.save(update_fields=["is_staff", "is_active"])
    if ops:
        grant(user, "platform_ops", "view_operations")
    grant(user, "accounts", "view_user")
    client.force_login(user)
    for url in (USERS, FINANCE, REFERRALS):
        for response in (client.get(url), client.post(url)):
            # The auth backend may treat an inactive user's session as anonymous.
            assert response.status_code in ((403,) if active else (302, 403))


def test_directory_search_preserves_filters_across_pages_with_an_explicit_group_grant(client, user):
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    grant(user, "platform_ops", "view_operations")
    group = Group.objects.create(name="Directory readers")
    group.permissions.add(Permission.objects.get(content_type__app_label="accounts", codename="view_user"))
    user.groups.add(group)
    # Quoted data should survive both the translated table and the next-page query string.
    name = "Local & Team"
    addresses = {f"page-{n:02d}@example.com" for n in range(31)}
    User.objects.bulk_create([User(email=email, name=name) for email in sorted(addresses)])
    client.force_login(user)
    client.cookies["ui_lang"] = "zh"
    query = name.upper()
    first = document(client.get(USERS, {"q": query}), "网站用户")
    page_one = {row[0] for row in rows(first) if row[1] == name}
    assert 0 < len(page_one) < len(addresses)
    assert user.email not in {row[0] for row in rows(first)}
    (next_link,) = [url for url in hrefs(first) if parse_qs(urlsplit(url).query) == {"q": [query], "page": ["2"]}]
    second = document(client.get(urljoin(USERS, next_link)), "网站用户")
    page_two = {row[0] for row in rows(second) if row[1] == name}
    assert page_one.isdisjoint(page_two) and page_one | page_two == addresses
    for email, count in [("PAGE-01@EXAMPLE", 1), ("absent@example.com", 0)]:
        page = document(client.get(USERS, {"q": email}), "网站用户")
        assert sum(row[0] in addresses for row in rows(page)) == count
        if count:
            assert ["page-01@example.com", name, "普通会员", "启用"] in [row[:4] for row in rows(page)]
        else:
            assert "没有符合条件的账号" in text(page)
    user.groups.remove(group)
    assert client.get(USERS, {"q": query}).status_code == 403


def test_finance_reconciles_payments_refunds_and_pending_by_currency(client, reader, statement):
    client.force_login(reader)
    page = document(client.get(FINANCE), "Finance ledger")
    assert reverse("member_ops:finance") == FINANCE
    ledger = rows(page)
    assert ["CNY", "99.00", "0.00", "99.00", "2", "1", "Rate pending", "1"] in ledger
    usd = next(row for row in ledger if row[0] == "USD")
    assert usd[:6] == ["USD", "88.00", "20.00", "68.00", "2", "0"]
    assert "7.50" in usd[6] and "Partial amount" in usd[6] and usd[7] == "1"
    for tx, kind, amount in (
        ("rated-first", "First payment", "80.00 USD"),
        ("back-usd", "Refund", "−20.00 USD"),
        ("renewal-cny", "Renewal", "27.00 CNY"),
    ):
        assert any(tx in row and kind in row and amount in row for row in ledger)
    assert statement["unpaid"].email not in text(page)
    assert IMPORT not in hrefs(page) and USERS not in hrefs(page)
    assert client.post(FINANCE).status_code == 405
    grant(reader, "platform_ops", "import_verified_receipts")
    client.cookies["ui_lang"] = "zh"
    zh = document(client.get(FINANCE), "财务流水")
    assert IMPORT in hrefs(zh)
    assert ["CNY", "99.00", "0.00", "99.00", "2", "1", "费率待定", "1"] in rows(zh)
    assert "应计返利是账面金额，不代表已打款" in text(zh)


def test_finance_filters_only_the_ledger_with_localized_options(client, reader, statement):
    client.force_login(reader)
    client.cookies["ui_lang"] = "zh"
    page = document(client.get(FINANCE, {"kind": "refund", "currency": "USD"}), "财务流水")
    entries = [row for row in rows(page) if len(row) == 5 and row[2] == statement["rated"].email]
    assert [(row[1], row[3], row[4]) for row in entries] == [("back-usd", "退款", "−20.00 USD")]
    assert "direct-cny" not in text(page) and "early-cny" not in text(page)
    assert ["CNY", "99.00", "0.00", "99.00", "2", "1", "费率待定", "1"] in rows(page)
    selects = {dict(select.attributes)["name"]: select for select in elements(page, "select")}
    assert {text(option) for option in elements(selects["kind"], "option")} == {"全部类型", "首次实付", "续费", "退款"}
    assert {text(option) for option in elements(selects["currency"], "option")} == {"全部币种", "USD", "CNY"}
    for name, value in (("kind", "refund"), ("currency", "USD")):
        selected = [
            dict(opt.attributes)["value"]
            for opt in elements(selects[name], "option")
            if "selected" in dict(opt.attributes)
        ]
        assert selected == [value]
    empty = document(client.get(FINANCE, {"kind": "refund", "currency": "CNY"}), "财务流水")
    assert "没有符合筛选条件的流水" in text(empty)
    assert FINANCE in hrefs(empty)
    assert client.get(FINANCE, {"kind": "not-a-receipt-kind"}).status_code == 400


def test_referrals_is_a_global_report_of_attributed_firsts_not_frontend_or_all_signups(
    client, reader, supervisor, statement
):
    client.force_login(reader)
    page = document(client.get(REFERRALS), "Referral management")
    assert reverse("member_ops:referrals") == REFERRALS
    assert "/referrals/" not in hrefs(page) and RATE not in hrefs(page)
    assert statement["direct"].email not in text(page)
    assert "rated-first" not in text(page)
    ledger = rows(page)
    for key in ("p1", "p2"):
        assert reverse("member_ops:promoter", args=[statement[key].pk]) in hrefs(page)
    assert any(statement["unpaid"].email in row and "No qualifying first payment" in row for row in ledger)
    assert any(statement["rated"].email in row and "Verified first payment" in row for row in ledger)
    assert ["CNY", "1", "Rate pending", "1"] in ledger
    assert ["USD", "2", "7.50 Partial amount", "1"] in ledger
    metrics = {text(dt): text(dd) for dt, dd in zip(elements(page, "dt"), elements(page, "dd"), strict=True)}
    assert metrics["Referred signups"] == "4" and metrics["Referred first payments"] == "3"
    assert "not paid out" in text(page) and client.post(REFERRALS).status_code == 405
    # Cover the two previously unpriced referrals with an explicit zero rate.
    services.set_rate(0, T0 - timedelta(days=2), supervisor)
    grant(reader, "platform_ops", "manage_referral_rate")
    client.cookies["ui_lang"] = "zh"
    zh = document(client.get(REFERRALS), "推广返利")
    assert RATE in hrefs(zh) and IMPORT not in hrefs(zh)
    assert ["CNY", "1", "0.00", "0"] in rows(zh)
    assert ["USD", "2", "7.50", "0"] in rows(zh)
    assert "未核实有效首付" in text(zh) and "不代表已打款" in text(zh)


def test_dashboard_and_referrer_drilldown_keep_the_business_links_inside_the_console(
    client, reader, supervisor, statement
):
    root = reverse("member_ops:dashboard")
    scoped = reverse("member_ops:promoter", args=[statement["p1"].pk])
    client.force_login(reader)
    response = client.get(root)
    assert b"data-operations-console" in response.content
    page = document(response, "Membership operations")
    assert {FINANCE, REFERRALS, scoped} <= hrefs(page)
    assert not {USERS, IMPORT, RATE, "/admin/", "/referrals/"} & hrefs(page)
    assert {"Financial summary by currency", "Verified receipt ledger", "Referral registrations"} <= {
        text(h) for h in elements(page, "h2")
    }
    assert "rated-first" in text(page) and statement["unpaid"].email in text(page)
    drilldown = document(client.get(scoped), "Referrer report")
    assert root in hrefs(drilldown) and REFERRALS in hrefs(drilldown)
    assert statement["rated"].email in text(drilldown) and statement["early"].email not in text(drilldown)
    client.force_login(supervisor)
    full = document(client.get(root), "Membership operations")
    assert {FINANCE, REFERRALS, USERS, IMPORT, RATE, reverse("member_ops:administrators")} <= hrefs(full)


def test_referrer_drilldown_only_identifies_actual_referrers(client, reader, statement):
    client.force_login(reader)
    unrelated = statement["direct"]
    response = client.get(reverse("member_ops:promoter", args=[unrelated.pk]))
    assert response.status_code == 404 and unrelated.email.encode() not in response.content
    # Historical attribution still permits the same report when a live referral record disappears.
    Referral.objects.filter(referrer=statement["p1"]).delete()
    report = document(client.get(reverse("member_ops:promoter", args=[statement["p1"].pk])), "Referrer report")
    assert "rated-first" in text(report)


@pytest.mark.parametrize("language", ["en", "zh"])
def test_each_navigation_label_opens_its_own_matching_page(client, supervisor, language):
    client.force_login(supervisor)
    client.cookies["ui_lang"] = language
    root = parse_html(client.get(reverse("member_ops:dashboard")).content.decode())
    nav = next(n for n in elements(root, "nav") if dict(n.attributes).get("id") == "operations-navigation")
    destinations = {dict(a.attributes)["href"]: text(a) for a in elements(nav, "a")}
    for url in (FINANCE, REFERRALS, USERS):
        document(client.get(url), destinations[url])
