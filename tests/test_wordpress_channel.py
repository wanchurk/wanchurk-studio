"""Only synthetic site data. The provider transport is blocked in the test suite."""

import secrets
import socket
import uuid
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.members.models import WorkspaceMembership
from apps.publisher.tasks import run_publish_cycle
from apps.social_accounts.models import PlatformVisibility, SocialAccount
from apps.social_accounts.models import WordPressArticle as Article
from apps.workspaces.models import Workspace
from providers import PROVIDER_REGISTRY
from providers import wordpress as api


def test_registered():
    assert "wordpress" in PROVIDER_REGISTRY


@pytest.mark.parametrize(
    "site",
    [
        "http://blog.example.com",
        "https://127.0.0.1",
        "https://[::1]",
        "https://blog.example.com:444",
        "https://u@blog.example.com",
        "https://blog.example.com/?q=1",
        "https://blog.example.com/..",
        "https://blog.example.com/%20",
        "https://site.wordpress.com",
        "https://bad.local",
        "https://blog.example.com/#x",
        "https://blog.example.com/\\x",
        "https://blog.example.com/wp-admin",
        "https://blog.example.com/./blog",
        "https://example.com\n",
    ],
)
def test_invalid_site(site):
    assert "wordpress" in PROVIDER_REGISTRY
    from providers import wordpress as api

    with pytest.raises(api.WordPressError):
        api.canonical(site)


SITE = "https://blog.example.com"
ORIGIN = "https://studio.example.com"


@pytest.fixture
def ws(client, org_owner, organization, settings):
    settings.APP_URL = ORIGIN
    settings.STUDIO_WORDPRESS_ENABLED = True
    space = Workspace.objects.create(organization=organization, name="Paper")
    WorkspaceMembership.objects.create(workspace=space, user=org_owner, workspace_role="owner")
    client.defaults["HTTP_HOST"] = "studio.example.com"
    client.force_login(org_owner)
    return space


def route(name, ws, *args):
    return reverse("social_accounts:" + name, args=[ws.pk, *args])


def test_visible(client, ws):
    page = client.get(route("connect", ws), secure=True)
    assert page.status_code == 200 and b'value="wordpress"' in page.content
    hop = client.post(route("connect", ws), {"platform": "wordpress"}, secure=True)
    assert hop.status_code == 302 and hop.url == route("wp_connect", ws)
    form = client.get(hop.url, secure=True)
    assert form.status_code == 200 and b'type="password"' in form.content and "no-store" in form["Cache-Control"]
    assert form["Referrer-Policy"] == "same-origin"


@pytest.mark.parametrize(
    "bad",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "169.254.169.254",
        "100.100.100.200",
        "0.0.0.0",
        "192.168.2.1",
        "192.0.2.1",
        "198.18.1.1",
        "224.0.0.1",
        "168.63.129.16",
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "64:ff9b::7f00:1",
        "2002:7f00:1::1",
        "2001:db8::1",
    ],
)
def test_all_dns_answers(bad):
    good = (socket.AF_INET, 1, 6, "", ("1.1.1.1", 443))
    bad_answer = (socket.AF_INET6 if ":" in bad else socket.AF_INET, 1, 6, "", (bad, 443))
    with patch.object(socket, "getaddrinfo", return_value=[good, bad_answer]), patch.object(socket, "socket") as sock:
        with pytest.raises(api.WordPressError):
            api.resolve("blog.example.com")
        sock.assert_not_called()


class Site:
    def __init__(self):
        self.calls = []
        self.caps = dict(edit_posts=True, publish_posts=True, upload_files=True)
        self.uid = 31
        self.auth = str(uuid.uuid4())
        self.home = None
        self.writes = []

    def call(self, site, route, authorization=None, *, post=None, image=None):
        self.calls.append(route)
        if route == "":
            assert not authorization
            return dict(
                home=self.home or site,
                url=site,
                namespaces=["wp/v2"],
                authentication={
                    "application-passwords": {
                        "endpoints": {"authorization": site + "/wp-admin/authorize-application.php"}
                    }
                },
                routes={k: {"methods": ["GET", "POST"]} for k in ["/wp/v2/posts", "/wp/v2/media"]},
            )
        assert authorization and authorization.startswith("Basic ")
        if "introspect" in route:
            return {"uuid": self.auth}
        if route.startswith("users/me?"):
            return dict(id=self.uid, capabilities=self.caps)
        return self.write(site, route, post, image)

    fail = ""
    content = None

    def write(self, site, path, post, image):
        if post is not None or image:
            self.writes.append((path, post))
            if self.fail and self.fail == path:
                raise api.WordPressError("unknown")
        if image:
            return dict(
                id=70 + len(self.writes),
                author=self.uid,
                media_type="image",
                source_url=site + "/wp-content/uploads/article.png",
            )
        if post is not None:
            assert "date" not in post and "date_gmt" not in post and post["status"] != "future"
            if path == "posts":
                assert not self.content
            else:
                assert path == "posts/49" and self.content
            self.content = dict(
                id=49,
                author=self.uid,
                status=post["status"],
                modified_gmt="2026-01-01T00:00:00",
                featured_media=post.get("featured_media", 0),
                type="post",
                **{key: {"raw": post.get(key, "")} for key in ("title", "content", "excerpt")},
            )
        else:
            assert path == "posts/49" + api.CHECK
        return self.content.copy()


@pytest.fixture
def wire(monkeypatch):
    service = Site()
    monkeypatch.setattr(api, "call", service.call)
    return service


def link(client, ws, site=SITE, acct=None, **kw):
    dest = route("wp_connect", ws) if not acct else route("wp_reconnect", ws, acct.pk)
    get = client.get(dest, secure=True)
    assert get.status_code == 200
    data = dict(
        site=site,
        username="writer",
        application_password=secrets.token_hex(12),
        ticket=get.context["ticket"],
        confirm="app",
    )
    data.update(kw)
    return client.post(dest, data, secure=True)


@pytest.fixture
def bound(client, ws, wire):
    res = link(client, ws)
    assert res.status_code == 302 and res.url == route("list", ws)
    return SocialAccount.objects.get(workspace=ws, platform="wordpress")


def test_multi_and_encrypted(client, ws, wire, bound):
    from apps.social_accounts.models import WordPressGrant

    assert not bound.oauth_access_token
    result = link(client, ws, SITE + "/journal")
    assert result.status_code == 302 and WordPressGrant.objects.count() == 2
    g = WordPressGrant.objects.get(account=bound)
    assert g.site == SITE and g.author_id == 31 and g.authorization.startswith("Basic ")
    with connection.cursor() as cursor:
        cursor.execute('SELECT "authorization" FROM social_accounts_wordpressgrant WHERE account_id=%s', [bound.pk])
        assert g.authorization not in cursor.fetchone()[0]
    assert link(client, ws, acct=bound).status_code == 302
    wire.uid = 32
    assert link(client, ws, acct=bound).status_code == 400
    assert link(client, ws, site=SITE + "/other", acct=bound).status_code == 400
    assert client.post(route("disconnect", ws, bound.pk), secure=True).status_code in (204, 302)
    g.refresh_from_db()
    bound.refresh_from_db()
    assert not g.authorization and bound.connection_status == "disconnected"


@pytest.mark.parametrize(
    "what", ["upload_files", "edit_posts", "publish_posts", "bad_site", "auth", "wrong_secret", "not_confirmed"]
)
def test_refuse(client, ws, wire, what):
    kw = {}
    if what == "bad_site":
        wire.home = "https://other.example.com"
    elif what == "auth":
        wire.auth = ""
    elif what == "wrong_secret":
        kw["application_password"] = "normal-pass"
    elif what == "not_confirmed":
        kw["confirm"] = ""
    else:
        wire.caps[what] = False
    assert link(client, ws, **kw).status_code == 400 and not SocialAccount.objects.filter(platform="wordpress").exists()
    if what == "bad_site":
        assert wire.calls == [""]
    if kw:
        assert not wire.calls


@pytest.mark.parametrize("guard", ["switch", "visibility", "debug", "session", "sentry", "salt"])
def test_closed(client, ws, settings, guard):
    if guard == "visibility":
        PlatformVisibility.objects.create(platform="wordpress", is_visible=False)
    else:
        k, v = {
            "switch": ("STUDIO_WORDPRESS_ENABLED", False),
            "debug": ("DEBUG", True),
            "session": ("SESSION_ENGINE", "django.contrib.sessions.backends.signed_cookies"),
            "sentry": ("SENTRY_DSN", "on"),
            "salt": ("ENCRYPTION_KEY_SALT", ""),
        }[guard]
        setattr(settings, k, v)
    assert b'value="wordpress"' not in client.get(route("connect", ws), secure=True).content
    assert client.get(route("wp_connect", ws), secure=True).status_code in (302, 404)


def cycle():
    with patch("apps.publisher.engine.PublishEngine.poll_and_publish", return_value=0):
        run_publish_cycle.now()


def photo():
    f = BytesIO()
    Image.new("RGB", (48, 24), "green").save(f, format="PNG")
    return SimpleUploadedFile("photo.png", f.getvalue(), content_type="image/png")


def form(client, account, item=None):
    path = (
        route("wp_editor", account.workspace, account.pk)
        if not item
        else route("wp_article", account.workspace, account.pk, item.pk)
    )
    r = client.get(path, secure=True)
    assert r.status_code == 200 and r["Referrer-Policy"] == "same-origin" and "no-store" in r["Cache-Control"]
    return path, dict(
        title="Home", excerpt="Post", body="Arrival\n这里是正文", ticket=r.context["ticket"], action="save"
    )


def send(client, account, item=None, **changes):
    path, data = form(client, account, item)
    data.update(changes)
    if data["action"] not in ("save", "cancel"):
        data.setdefault("confirm", "yes")
    return client.post(path, data, secure=True)


def test_draft_round_trip(client, ws, bound, wire):
    wire.calls.clear()
    res = send(client, bound, cover=photo(), inline=photo())
    assert res.status_code == 302
    job = Article.objects.get()
    assert job.status == "local" and job.size > 0
    text = client.get(res.url, secure=True).content.decode()
    assert "Arrival" in text and "这里是正文" in text and "data:image/png" in text and not wire.calls
    assert send(client, bound, job, action="sync").status_code == 302
    cycle()
    job.refresh_from_db()
    assert job.status == "synced" and job.remote_id == 49 and job.remote_status == "draft"
    assert wire.content["featured_media"] and "<img " in wire.content["content"]["raw"]
    assert send(client, bound, job, action="now", title="Updated").status_code == 302
    cycle()
    job.refresh_from_db()
    assert job.status == "published" and job.remote_id == 49 and wire.content["title"]["raw"] == "Updated"
    assert [v[0] for v in wire.writes] == ["media", "media", "posts", "posts/49"]
    before = list(wire.writes)
    cycle()
    assert wire.writes == before
    assert send(client, bound, job, action="sync").status_code == 409


@pytest.mark.parametrize("action", ["now", "sync", "schedule"])
def test_confirmation(client, bound, action, wire):
    assert send(client, bound, action=action, confirm="").status_code == 400
    assert not Article.objects.exists() and not wire.writes


@pytest.mark.parametrize("mode", ["required_internal", "required_internal_and_client"])
@pytest.mark.parametrize("phase", ["submit", "run"])
def test_approval(client, ws, bound, wire, mode, phase):
    if phase == "run":
        assert send(client, bound, action="now").status_code == 302
    ws.approval_workflow_mode = mode
    ws.save()
    if phase == "submit":
        assert send(client, bound, action="now").status_code == 403
        assert send(client, bound, action="sync").status_code == 403
        assert send(client, bound).status_code == 302
    cycle()
    assert not wire.writes


@pytest.mark.parametrize("when", ["2032-03-14T02:30", "2032-11-07T01:30", "1990-01-01T12:00", "invalid"])
def test_clock(client, bound, ws, when):
    ws.timezone = "America/Los_Angeles"
    ws.save()
    assert send(client, bound, action="schedule", when=when).status_code == 400


@pytest.mark.parametrize("finish", ["cancel", "run", "disconnect", "reconnect", "author", "credential", "permission"])
def test_due(client, bound, ws, wire, finish):
    ws.timezone = "America/Los_Angeles"
    ws.save()
    assert send(client, bound, action="schedule", when="2032-06-01T12:30").status_code == 302
    item = Article.objects.get()
    assert item.due.hour == 19
    cycle()
    assert not wire.writes
    if finish == "cancel":
        assert send(client, bound, item, action="cancel").status_code == 302
    if finish == "disconnect":
        client.post(route("disconnect", ws, bound.pk), secure=True)
    if finish == "reconnect":
        assert link(client, ws, acct=bound).status_code == 302
    if finish == "author":
        wire.uid += 1
    if finish == "credential":
        wire.auth = str(uuid.uuid4())
    if finish == "permission":
        wire.caps["publish_posts"] = False
    Article.objects.update(due=timezone.now() - timedelta(seconds=5))
    cycle()
    cycle()
    item.refresh_from_db()
    if finish == "run":
        assert item.status == "published" and item.remote_id == 49 and wire.content["status"] == "publish"
    else:
        assert not wire.writes and item.status in ("cancelled", "failed")


@pytest.mark.parametrize("path", ["media", "posts", "posts/49"])
def test_lost_reply(client, bound, wire, path):
    wire.fail = path
    assert send(client, bound, action="now", cover=photo()).status_code == 302
    cycle()
    item = Article.objects.get()
    assert item.status == "unknown"
    if path == "posts/49":
        assert item.remote_id == 49
    before = len(wire.writes)
    assert before and send(client, bound, item, action="now").status_code == 409
    cycle()
    assert len(wire.writes) == before


def test_revision_and_workspace(client, ws, bound, wire, organization):
    path, data = form(client, bound)
    assert client.post(path, data, secure=True).status_code == 302
    assert client.post(path, data, secure=True).status_code == 409
    item = Article.objects.get()
    path, stale = form(client, bound, item)
    assert send(client, bound, item, title="latest").status_code == 302
    assert client.post(path, stale, secure=True).status_code == 409
    other = Workspace.objects.create(name="Elsewhere", organization=organization)
    assert client.get(route("wp_article", other, bound.pk, item.pk), secure=True).status_code in (403, 404, 302)
    assert not wire.writes and Article.objects.get().title == "latest"


def test_foreign_mutation(client, bound, wire):
    assert send(client, bound, action="sync").status_code == 302
    cycle()
    item = Article.objects.get()
    wire.content["title"]["raw"] = "different"
    assert send(client, bound, item, action="now").status_code == 302
    cycle()
    item.refresh_from_db()
    assert item.status == "failed" and len(wire.writes) == 1


@pytest.mark.parametrize(
    "dest",
    [
        "http://blog.example.com/img",
        "https://blog.example.com.evil.example.com/image",
        "https://127.0.0.1/x",
        "//blog.example.com/path",
        "https://blog.example.com/p?q=1",
        SITE + "/%2e%2e/",
        "https://blog.example.com/../abc",
        SITE + "/x#id",
    ],
)
def test_remote_media(dest):
    with pytest.raises(api.WordPressError):
        api.media_url(SITE, dest)


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_desktop_surfaces(client, ws, bound, lang):
    client.cookies["ui_lang"] = lang
    editor = route("wp_editor", ws, bound.pk)
    for url in [route("list", ws), route("detail", ws, bound.pk), reverse("composer:compose", args=[ws.pk])]:
        response = client.get(url, secure=True)
        assert response.status_code == 200 and editor in response.content.decode()
    jump = client.get(reverse("composer:compose", args=[ws.pk]), {"account": bound.pk}, secure=True)
    assert jump.status_code == 302 and jump.url == editor
    assert client.post(route("reconnect", ws, bound.pk), secure=True).url == route("wp_reconnect", ws, bound.pk)
    assert client.get("/social-accounts/callback/wordpress/", secure=True).status_code == 404


def test_no_general_api(bound, ws):
    from apps.api_keys.views import _resolve_account_allowlist

    accounts, error = _resolve_account_allowlist([str(bound.pk)], ws)
    assert not accounts and error


@pytest.mark.django_db(transaction=True)
def test_claim_once(bound, client, wire):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections

    from apps.social_accounts.wp_delivery import claim

    assert send(client, bound, action="now").status_code == 302
    item = Article.objects.get()
    gate = Barrier(2, timeout=10)

    def attempt():
        try:
            with connection.cursor() as cursor:
                cursor.execute("select pg_backend_pid()")
                pid = cursor.fetchone()[0]
            gate.wait()
            return (pid, claim(item.pk, item.revision))
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        values = [x.result(timeout=15) for x in futures]
    assert len({x[0] for x in values}) == 2 and sum(x[1] for x in values) == 1
    Article.objects.update(changed=timezone.now() - timedelta(hours=1))
    cycle()
    item.refresh_from_db()
    assert item.status == "unknown" and not wire.writes


@pytest.mark.parametrize("what", ["revoked", "removed", "disconnect", "hidden", "generation"])
def test_recheck_after_identify(client, ws, bound, wire, what):
    assert send(client, bound, action="now").status_code == 302
    old = api.identify

    def changed(*args):
        result = old(*args)
        if what == "disconnect":
            client.post(route("disconnect", ws, bound.pk), secure=True)
        if what == "revoked":
            WorkspaceMembership.objects.filter(workspace=ws).update(workspace_role="viewer")
        if what == "removed":
            WorkspaceMembership.objects.filter(workspace=ws).delete()
        if what == "hidden":
            PlatformVisibility.objects.create(platform="wordpress", is_visible=False)
        if what == "generation":
            from apps.social_accounts.models import WordPressGrant

            WordPressGrant.objects.update(generation=uuid.uuid4())
        return result

    with patch.object(api, "identify", side_effect=changed):
        cycle()
    assert not wire.writes and Article.objects.get().status in ("failed", "cancelled")


@pytest.mark.parametrize("field", ["cover", "inline"])
def test_corrupt_image(client, bound, field, wire):
    assert (
        send(client, bound, action="now", **{field: SimpleUploadedFile("bad.png", b"not a photo")}).status_code == 400
    )
    assert not Article.objects.exists() and not wire.writes


@pytest.mark.parametrize("key", ["title", "body", "excerpt"])
def test_untrusted_text(client, bound, wire, key):
    literal = "<script>alert(1)</script>[embed]"
    assert send(client, bound, action="sync", **{key: literal}).status_code == 302
    cycle()
    item = Article.objects.get()
    assert item.status == "synced"
    assert (
        literal not in client.get(route("wp_article", bound.workspace, bound.pk, item.pk), secure=True).content.decode()
    )
    assert "<script>" not in str(wire.content) and "[embed]" not in str(wire.content)


@pytest.mark.parametrize(
    "status,code",
    [
        (301, "unknown"),
        (302, "unknown"),
        (307, "unknown"),
        (308, "unknown"),
        (401, "auth"),
        (403, "permission"),
        (429, "limited"),
        (502, "unknown"),
        (202, "unknown"),
    ],
)
def test_status_and_single_request(status, code):
    with (
        patch.object(api, "resolve", return_value=(socket.AF_INET, "1.1.1.1")),
        patch.object(api, "dial") as dial,
        patch.object(api.ssl, "create_default_context") as tls,
        patch.object(api.http.client, "HTTPSConnection") as conn,
    ):
        conn.return_value.getresponse.return_value.__enter__.return_value.status = status
        with pytest.raises(api.WordPressError) as err:
            api.call(SITE, "posts", api.credentials("writer", secrets.token_hex(12)), post={"status": "draft"})
        assert err.value.code == code and conn.return_value.request.call_count == 1
        dial.assert_called_once_with(socket.AF_INET, "1.1.1.1")
        assert tls.return_value.wrap_socket.call_args.kwargs["server_hostname"] == "blog.example.com"


def test_invalid_response_does_not_recreate(client, bound, wire):
    def bad(*args):
        return {"id": 67, "status": "draft"}

    with patch.object(wire, "write", side_effect=bad) as f:
        assert send(client, bound, action="now").status_code == 302
        cycle()
        cycle()
        assert f.call_count == 1 and Article.objects.get().status == "unknown"


def test_replaced_before_claim(client, bound, wire):
    from apps.social_accounts import wp_delivery

    assert send(client, bound, action="now").status_code == 302
    orig = wp_delivery.claim

    def replace(pk, *args, **kwargs):
        Article.objects.filter(pk=pk).update(revision=2, title="Later revision")
        return orig(pk, *args, **kwargs)

    with patch.object(wp_delivery, "claim", side_effect=replace):
        cycle()
    assert not wire.writes and Article.objects.get().status == "scheduled"


def test_partial_ack_keeps_id(client, bound, wire):
    with patch.object(wire, "write", return_value={"id": 49, "author": wire.uid, "type": "post", "status": "draft"}):
        assert send(client, bound, action="now").status_code == 302
        cycle()
        item = Article.objects.get()
        assert item.status == "unknown" and item.remote_id == 49


def test_missing_cover_not_published(client, bound, wire):
    original = wire.write

    def drop(site, path, post, photo):
        result = original(site, path, post, photo)
        if path == "posts":
            wire.content["featured_media"] = 0
            result["featured_media"] = 0
        return result

    with patch.object(wire, "write", side_effect=drop):
        assert send(client, bound, action="now", cover=photo()).status_code == 302
        cycle()
        item = Article.objects.get()
        assert item.status == "unknown" and item.remote_id == 49 and len(wire.writes) == 2


@pytest.mark.parametrize("attribute", ["scheme", "method", "credentials", "wrong_site"])
def test_index_must_match(attribute):
    service = Site()
    info = service.call(SITE, "")
    if attribute == "scheme":
        info["url"] = SITE.replace("https", "http")
    if attribute == "method":
        info["routes"]["/wp/v2/posts"]["methods"] = ["GET"]
    if attribute == "credentials":
        info["authentication"] = {}
    if attribute == "wrong_site":
        info["url"] = "https://different.example.com"
    with patch.object(api, "call", return_value=info) as req:
        with pytest.raises(api.WordPressError):
            api.identify(SITE, api.credentials("writer", secrets.token_hex(12)))
        req.assert_called_once_with(SITE, "")


@pytest.mark.parametrize("action", ["now", "sync", "schedule"])
def test_grant_and_workspace_tickets(client, ws, bound, wire, action):
    path, payload = form(client, bound)
    payload.update(action=action, confirm="yes")
    assert link(client, ws, acct=bound).status_code == 302
    assert client.post(path, payload, secure=True).status_code == 409 and not Article.objects.exists()
    assert not wire.writes


def test_site_without_staff_access(client, ws, bound, wire):
    WorkspaceMembership.objects.filter(workspace=ws).update(workspace_role="contributor")
    wire.calls.clear()
    assert client.get(route("wp_connect", ws), secure=True).status_code == 403
    assert client.post(route("disconnect", ws, bound.pk), secure=True).status_code == 403
    assert send(client, bound, action="sync").status_code == 403
    assert not wire.calls


@pytest.mark.parametrize("case", ["expired", "invalid", "missing", "duplicate", "unexpected"])
def test_old_form_error_cannot_refresh_revision(client, bound, wire, case):
    from django.core import signing

    assert send(client, bound, title="Original").status_code == 302
    job = Article.objects.get()
    with patch.object(signing.TimestampSigner, "timestamp", return_value="1"):
        path, old = form(client, bound, job)
    assert send(client, bound, job, title="Current", body="Current text").status_code == 302
    job.refresh_from_db()
    revision = job.revision
    if case == "missing":
        old.pop("ticket")
    elif case == "invalid":
        old["ticket"] = "invalid"
    elif case == "duplicate":
        old["ticket"] = [old["ticket"], old["ticket"]]
    elif case == "unexpected":
        old["unexpected"] = "yes"
    response = client.post(path, old, secure=True)
    if b'name="ticket"' in response.content:
        data = dict(title="Old page", body="Older text", action="save", ticket=response.context["ticket"])
        client.post(path, data, secure=True)
    job.refresh_from_db()
    assert (job.title, job.body, job.revision) == ("Current", "Current text", revision)
    assert response.status_code == 409 and b'name="ticket"' not in response.content and not wire.writes


def test_validation_error_stays_on_original_revision(client, bound, wire):
    assert send(client, bound).status_code == 302
    job = Article.objects.get()
    path, data = form(client, bound, job)
    response = client.post(path, {**data, "title": ""}, secure=True)
    unchanged = response.context["ticket"] == data["ticket"]
    assert response.status_code == 400 and unchanged
    assert client.post(path, {**data, "title": "Corrected"}, secure=True).status_code == 302
    assert Article.objects.get().title == "Corrected" and not wire.writes


@pytest.mark.parametrize("action", ["sync", "now"])
@pytest.mark.parametrize(
    ("key", "wrong"),
    [
        ("title", "A different title"),
        ("content", "<p>A different body</p>"),
        ("excerpt", "An old excerpt"),
        ("title", 42),
        ("content", ["wrong data"]),
        ("excerpt", {"raw": "Post"}),
        ("modified_gmt", True),
    ],
)
def test_wrong_receipt_is_never_accepted(client, bound, wire, action, key, wrong):
    write = wire.write

    def substitute(site, path, post, image):
        result = write(site, path, post, image)
        if path == "posts":
            # A later read agrees with the incorrect acknowledgement, not the submitted material.
            wire.content[key] = wrong if key == "modified_gmt" else {"raw": wrong}
            return wire.content.copy()
        return result

    with patch.object(wire, "write", side_effect=substitute):
        assert send(client, bound, action=action).status_code == 302
        cycle()
        cycle()
    job = Article.objects.get()
    assert (job.status, job.remote_id, job.remote_status) == ("unknown", 49, "draft")
    assert [entry[0] for entry in wire.writes] == ["posts"]
    assert wire.content["status"] == "draft"


def test_update_receipt_cannot_acknowledge_previous_text(client, bound, wire):
    assert send(client, bound, action="sync", body="First version").status_code == 302
    cycle()
    job = Article.objects.get()
    assert job.status == "synced"
    first = wire.content.copy()
    write = wire.write

    def echo_previous(site, path, post, image):
        result = write(site, path, post, image)
        return first if post is not None else result

    with patch.object(wire, "write", side_effect=echo_previous):
        assert send(client, bound, job, action="sync", body="Second version").status_code == 302
        cycle()
        cycle()
    job.refresh_from_db()
    assert (job.status, job.remote_id, job.body) == ("unknown", 49, "Second version")
    assert [entry[0] for entry in wire.writes] == ["posts", "posts/49"]


@pytest.mark.parametrize("field", ["cover", "inline"])
def test_conflict_before_image_upload(client, bound, wire, field):
    assert send(client, bound, action="sync").status_code == 302
    cycle()
    job = Article.objects.get()
    assert job.status == "synced" and job.remote_id == 49
    before = list(wire.writes)
    wire.content["content"]["raw"] = "Edited on the site"
    assert send(client, bound, job, action="now", **{field: photo()}).status_code == 302
    cycle()
    cycle()
    job.refresh_from_db()
    assert (job.status, job.error, job.remote_id) == ("failed", "conflict", 49)
    assert wire.writes == before
    assert not job.media


@pytest.mark.parametrize("second_image", [True, False])
def test_check_again_after_first_image(client, bound, wire, second_image):
    assert send(client, bound, action="sync").status_code == 302
    cycle()
    job = Article.objects.get()
    write = wire.write

    def changed(site, path, post, image):
        result = write(site, path, post, image)
        if image:
            wire.content["title"]["raw"] = "Changed while uploading the cover"
        return result

    extra = {"inline": photo()} if second_image else {}
    with patch.object(wire, "write", side_effect=changed):
        assert send(client, bound, job, action="now", cover=photo(), **extra).status_code == 302
        cycle()
        cycle()
    job.refresh_from_db()
    assert job.status == "failed" and job.error == "conflict"
    assert [entry[0] for entry in wire.writes] == ["posts", "media"]
    assert set(job.media) == {"cover"}


def test_unchanged_remote_allows_both_new_images(client, bound, wire):
    assert send(client, bound, action="sync").status_code == 302
    cycle()
    job = Article.objects.get()
    assert send(client, bound, job, action="sync", cover=photo(), inline=photo()).status_code == 302
    cycle()
    job.refresh_from_db()
    assert (job.status, job.remote_id) == ("synced", 49)
    assert [entry[0] for entry in wire.writes] == ["posts", "media", "media", "posts/49"]


@pytest.mark.parametrize("change", ["order", "body", "url", "extra-attribute"])
def test_wordpress_image_attribute_order(client, bound, wire, change):
    write = wire.write

    def reordered(site, path, post, image):
        result = write(site, path, post, image)
        if path == "posts":
            submitted = post["content"]
            src = site + "/wp-content/uploads/article.png"
            original = f'<img src="{src}" alt="">'
            assert original in submitted
            got = submitted.replace(original, f'<img alt="" src="{src}">')
            if change == "body":
                got = got.replace("Arrival", "Wrong text")
            elif change == "url":
                got = got.replace(src, src + ".different")
            elif change == "extra-attribute":
                got = got.replace("<img ", '<img title="another" ')
            wire.content["content"]["raw"] = got
        return result

    with patch.object(wire, "write", side_effect=reordered):
        assert send(client, bound, action="now", inline=photo()).status_code == 302
        cycle()
        cycle()
    item = Article.objects.get()
    assert item.remote_id == 49
    if change == "order":
        assert item.status == "published"
        assert [entry[0] for entry in wire.writes] == ["media", "posts", "posts/49"]
    else:
        assert item.status == "unknown"
        assert [entry[0] for entry in wire.writes] == ["media", "posts"]
