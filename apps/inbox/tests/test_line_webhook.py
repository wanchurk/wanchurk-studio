"""Isolated tests for the default-closed LINE Messaging API webhook receiver.

Covers all four security contracts with synthetic credentials and zero network:
1. Default-closed protection (STUDIO_LINE_WEBHOOK_ENABLED defaults to False -> 404).
2. Raw-body HMAC-SHA256 verification via X-Line-Signature.
3. Strict account and organization ownership binding (anti cross-tenant forgery).
4. Event deduplication (webhookEventId / isRedelivery / message.id) and log/DB sanitization.
"""

import base64
import hashlib
import hmac
import json
import logging

import pytest
from django.conf import settings as django_settings
from django.core.cache import cache
from django.urls import reverse

from apps.credentials.forms import PlatformCredentialAdminForm
from apps.credentials.models import PlatformCredential
from apps.inbox.models import InboxMessage
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

LINE_BOT_ID = "U00000000000000000000000000000001"
SYNTHETIC_SECRET = "synthetic-line-channel-secret-not-real-01"


@pytest.fixture(autouse=True)
def _clear_rate_limit_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def line_workspace(db, organization):
    return Workspace.objects.create(name="LINE Test WS", organization=organization)


@pytest.fixture
def line_account(db, line_workspace):
    return SocialAccount.objects.create(
        workspace=line_workspace,
        platform="line",
        account_platform_id=LINE_BOT_ID,
        account_name="Synthetic LINE OA",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


def _sign_line_body(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def _line_message_event(
    *,
    webhook_event_id: str | None = "01FZ74A0TDDPYRVKNK77XKC3ZR",
    message_id: str = "444573844083572737",
    message_type: str = "text",
    text: str = "Hello from LINE",
    reply_token: str = "synthetic-reply-token-never-persist-999",
    user_id: str = "U99999999999999999999999999999999",
    timestamp: int = 1767225600000,
    is_redelivery: bool = False,
    extra_message_fields: dict | None = None,
) -> dict:
    message: dict[str, object] = {"id": message_id, "type": message_type}
    if message_type == "text":
        message["text"] = text
    if extra_message_fields:
        message.update(extra_message_fields)
    event: dict[str, object] = {
        "type": "message",
        "timestamp": timestamp,
        "source": {"type": "user", "userId": user_id},
        "replyToken": reply_token,
        "mode": "active",
        "deliveryContext": {"isRedelivery": is_redelivery},
        "message": message,
    }
    if webhook_event_id is not None:
        event["webhookEventId"] = webhook_event_id
    return event


def _line_payload(events: list[dict], destination: str = LINE_BOT_ID) -> dict:
    return {"destination": destination, "events": events}


def _post_line(client, body: bytes, signature: str | None):
    headers = {}
    if signature is not None:
        headers["HTTP_X_LINE_SIGNATURE"] = signature
    return client.post(
        reverse("inbox_webhooks:webhook_line"),
        data=body,
        content_type="application/json",
        **headers,
    )


@pytest.mark.django_db
class TestLineWebhookDefaultClosed:
    """Contract 1: receiver defaults to closed (404, zero DB queries, zero writes)."""

    def test_setting_defaults_to_false(self):
        assert django_settings.STUDIO_LINE_WEBHOOK_ENABLED is False

    def test_admin_credential_form_does_not_expose_line(self):
        choice_values = [value for value, _label in PlatformCredentialAdminForm().fields["platform"].choices]
        assert "line" not in choice_values

    def test_get_returns_404_without_db_queries_when_closed(self, client, django_assert_num_queries):
        url = reverse("inbox_webhooks:webhook_line")
        with django_assert_num_queries(0):
            response = client.get(url)
        assert response.status_code == 404
        assert InboxMessage.objects.count() == 0

    def test_post_returns_404_without_db_queries_or_writes_when_closed(
        self, client, line_account, django_assert_num_queries, settings
    ):
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {"line": {"channel_secret": SYNTHETIC_SECRET}}
        body = json.dumps(_line_payload([_line_message_event()])).encode("utf-8")
        signature = _sign_line_body(body, SYNTHETIC_SECRET)
        with django_assert_num_queries(0):
            response = _post_line(client, body, signature)
        assert response.status_code == 404
        assert InboxMessage.objects.count() == 0

    def test_put_returns_404_when_closed(self, client, django_assert_num_queries):
        url = reverse("inbox_webhooks:webhook_line")
        with django_assert_num_queries(0):
            response = client.put(url, data=b"{}", content_type="application/json")
        assert response.status_code == 404


@pytest.mark.django_db
class TestLineWebhookMethodAndSignature:
    """Contract 2: method guard (405) + raw-body HMAC-SHA256 verification (403/400/200)."""

    @pytest.fixture(autouse=True)
    def _enable_line(self, settings):
        settings.STUDIO_LINE_WEBHOOK_ENABLED = True
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {"line": {"channel_secret": SYNTHETIC_SECRET}}

    def test_get_returns_405_when_enabled(self, client):
        response = client.get(reverse("inbox_webhooks:webhook_line"))
        assert response.status_code == 405
        assert response["Allow"] == "POST"

    def test_missing_signature_returns_403(self, client, line_account):
        body = json.dumps(_line_payload([_line_message_event()])).encode("utf-8")
        response = _post_line(client, body, signature=None)
        assert response.status_code == 403
        assert InboxMessage.objects.count() == 0

    def test_forged_signature_returns_403(self, client, line_account):
        body = json.dumps(_line_payload([_line_message_event()])).encode("utf-8")
        response = _post_line(client, body, signature="Zm9yZ2VkLXNpZ25hdHVyZQ==")
        assert response.status_code == 403
        assert InboxMessage.objects.count() == 0

    def test_single_byte_tampered_raw_body_returns_403(self, client, line_account):
        original_body = json.dumps(_line_payload([_line_message_event(text="hello")])).encode("utf-8")
        signature = _sign_line_body(original_body, SYNTHETIC_SECRET)
        tampered_body = original_body.replace(b"hello", b"hellO", 1)
        assert len(tampered_body) == len(original_body)
        assert tampered_body != original_body

        response = _post_line(client, tampered_body, signature=signature)
        assert response.status_code == 403
        assert InboxMessage.objects.count() == 0

    def test_unconfigured_secret_returns_403(self, client, line_account, settings):
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {}
        body = json.dumps(_line_payload([])).encode("utf-8")
        signature = _sign_line_body(body, "any-secret")
        response = _post_line(client, body, signature=signature)
        assert response.status_code == 403
        assert InboxMessage.objects.count() == 0

    def test_whitespace_only_secret_returns_403(self, client, line_account, settings):
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {"line": {"channel_secret": "   "}}
        body = json.dumps(_line_payload([])).encode("utf-8")
        signature = _sign_line_body(body, "   ")
        response = _post_line(client, body, signature=signature)
        assert response.status_code == 403

    def test_invalid_json_with_valid_signature_returns_400(self, client, line_account):
        raw_body = b"{not-valid-json"
        signature = _sign_line_body(raw_body, SYNTHETIC_SECRET)
        response = _post_line(client, raw_body, signature=signature)
        assert response.status_code == 400
        assert InboxMessage.objects.count() == 0

    def test_non_list_events_with_valid_signature_returns_400(self, client, line_account):
        raw_body = json.dumps({"destination": LINE_BOT_ID, "events": "invalid"}).encode("utf-8")
        signature = _sign_line_body(raw_body, SYNTHETIC_SECRET)
        response = _post_line(client, raw_body, signature=signature)
        assert response.status_code == 400
        assert InboxMessage.objects.count() == 0

    def test_empty_events_probe_with_valid_signature_returns_200_and_zero_writes(self, client, line_account):
        raw_body = json.dumps(_line_payload([])).encode("utf-8")
        signature = _sign_line_body(raw_body, SYNTHETIC_SECRET)
        response = _post_line(client, raw_body, signature=signature)
        assert response.status_code == 200
        assert InboxMessage.objects.count() == 0


@pytest.mark.django_db
class TestLineWebhookCrossTenantOwnership:
    """Contract 3: strict destination + org secret ownership binding."""

    @pytest.fixture(autouse=True)
    def _enable_line_db_only(self, settings):
        settings.STUDIO_LINE_WEBHOOK_ENABLED = True
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {}

    def _create_org_line_account(self, name: str, bot_id: str, secret: str | None) -> SocialAccount:
        org = Organization.objects.create(name=name)
        ws = Workspace.objects.create(name=f"{name} WS", organization=org)
        if secret is not None:
            PlatformCredential.objects.create(
                organization=org,
                platform="line",
                credentials={"channel_secret": secret},  # type: ignore[misc]
            )
        return SocialAccount.objects.create(
            workspace=ws,
            platform="line",
            account_platform_id=bot_id,
            account_name=f"{name} LINE OA",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )

    def test_org_a_secret_cannot_write_into_org_b_account(self, client):
        self._create_org_line_account("OrgA", "U_BOT_A", "SYNTHETIC_SECRET_ORG_A")
        self._create_org_line_account("OrgB", "U_BOT_B", "SYNTHETIC_SECRET_ORG_B")

        body = json.dumps(
            _line_payload(
                [_line_message_event(webhook_event_id="evt-cross-1", message_id="msg-cross-1", text="forged")],
                destination="U_BOT_B",
            )
        ).encode("utf-8")
        response = _post_line(client, body, signature=_sign_line_body(body, "SYNTHETIC_SECRET_ORG_A"))

        assert response.status_code == 200
        assert InboxMessage.objects.count() == 0

    def test_org_a_secret_cannot_write_into_org_without_line_secret(self, client):
        self._create_org_line_account("OrgA", "U_BOT_A", "SYNTHETIC_SECRET_ORG_A")
        self._create_org_line_account("OrgC", "U_BOT_C", None)

        body = json.dumps(
            _line_payload(
                [_line_message_event(webhook_event_id="evt-cross-2", message_id="msg-cross-2", text="forged")],
                destination="U_BOT_C",
            )
        ).encode("utf-8")
        response = _post_line(client, body, signature=_sign_line_body(body, "SYNTHETIC_SECRET_ORG_A"))

        assert response.status_code == 200
        assert InboxMessage.objects.count() == 0

    def test_matching_org_secret_and_destination_persists_one_message(self, client):
        account_a = self._create_org_line_account("OrgA", "U_BOT_A", "SYNTHETIC_SECRET_ORG_A")
        self._create_org_line_account("OrgB", "U_BOT_B", "SYNTHETIC_SECRET_ORG_B")

        body = json.dumps(
            _line_payload(
                [_line_message_event(webhook_event_id="evt-own-1", message_id="msg-own-1", text="legit inquiry")],
                destination="U_BOT_A",
            )
        ).encode("utf-8")
        response = _post_line(client, body, signature=_sign_line_body(body, "SYNTHETIC_SECRET_ORG_A"))

        assert response.status_code == 200
        assert InboxMessage.objects.count() == 1
        msg = InboxMessage.objects.get(social_account=account_a, platform_message_id="evt-own-1")
        assert msg.workspace_id == account_a.workspace_id
        assert msg.message_type == InboxMessage.MessageType.DM
        assert msg.body == "legit inquiry"
        assert msg.extra["destination"] == "U_BOT_A"
        assert msg.extra["line_message_id"] == "msg-own-1"

    def test_disconnected_and_non_line_accounts_are_ignored(self, client):
        account_a = self._create_org_line_account("OrgA", "U_BOT_DISC", "SYNTHETIC_SECRET_DISC")
        account_a.connection_status = SocialAccount.ConnectionStatus.DISCONNECTED
        account_a.save(update_fields=["connection_status"])

        SocialAccount.objects.create(
            workspace=account_a.workspace,
            platform="facebook",
            account_platform_id="U_BOT_DISC",
            account_name="Same ID Facebook Page",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )

        body = json.dumps(
            _line_payload(
                [_line_message_event(webhook_event_id="evt-disc-1", message_id="msg-disc-1")],
                destination="U_BOT_DISC",
            )
        ).encode("utf-8")
        response = _post_line(client, body, signature=_sign_line_body(body, "SYNTHETIC_SECRET_DISC"))

        assert response.status_code == 200
        assert InboxMessage.objects.count() == 0


@pytest.mark.django_db
class TestLineWebhookDeduplicationAndMessageTypes:
    """Contract 4a: message types, non-message filtering, and idempotent deduplication."""

    @pytest.fixture(autouse=True)
    def _enable_line(self, settings):
        settings.STUDIO_LINE_WEBHOOK_ENABLED = True
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {"line": {"channel_secret": SYNTHETIC_SECRET}}

    def test_duplicate_webhook_event_id_and_redelivery_produces_single_record(self, client, line_account):
        first_body = json.dumps(
            _line_payload(
                [
                    _line_message_event(
                        webhook_event_id="01FZ-DUP-EVENT-001",
                        message_id="line-msg-101",
                        text="First delivery",
                        is_redelivery=False,
                    )
                ]
            )
        ).encode("utf-8")
        second_body = json.dumps(
            _line_payload(
                [
                    _line_message_event(
                        webhook_event_id="01FZ-DUP-EVENT-001",
                        message_id="line-msg-101",
                        text="First delivery",
                        is_redelivery=True,
                    )
                ]
            )
        ).encode("utf-8")

        resp1 = _post_line(client, first_body, signature=_sign_line_body(first_body, SYNTHETIC_SECRET))
        resp2 = _post_line(client, second_body, signature=_sign_line_body(second_body, SYNTHETIC_SECRET))

        assert resp1.status_code == 200
        assert resp2.status_code == 200
        assert InboxMessage.objects.filter(social_account=line_account).count() == 1
        msg = InboxMessage.objects.get(social_account=line_account, platform_message_id="01FZ-DUP-EVENT-001")
        assert msg.body == "First delivery"

    def test_fallback_to_message_id_is_idempotent(self, client, line_account):
        body = json.dumps(
            _line_payload(
                [
                    _line_message_event(
                        webhook_event_id=None,
                        message_id="line-msg-fallback-202",
                        text="No webhookEventId",
                    )
                ]
            )
        ).encode("utf-8")
        sig = _sign_line_body(body, SYNTHETIC_SECRET)

        resp1 = _post_line(client, body, signature=sig)
        resp2 = _post_line(client, body, signature=sig)

        assert resp1.status_code == 200
        assert resp2.status_code == 200
        assert InboxMessage.objects.filter(social_account=line_account).count() == 1
        assert InboxMessage.objects.filter(
            social_account=line_account, platform_message_id="line-msg-fallback-202"
        ).exists()

    def test_same_message_id_with_different_webhook_event_id_is_deduplicated(self, client, line_account):
        body1 = json.dumps(
            _line_payload([_line_message_event(webhook_event_id="evt-a", message_id="line-msg-same-303", text="Once")])
        ).encode("utf-8")
        body2 = json.dumps(
            _line_payload([_line_message_event(webhook_event_id="evt-b", message_id="line-msg-same-303", text="Once")])
        ).encode("utf-8")

        assert _post_line(client, body1, signature=_sign_line_body(body1, SYNTHETIC_SECRET)).status_code == 200
        assert _post_line(client, body2, signature=_sign_line_body(body2, SYNTHETIC_SECRET)).status_code == 200
        assert InboxMessage.objects.filter(social_account=line_account).count() == 1

    def test_non_message_events_are_ignored_and_media_summaries_persisted(self, client, line_account):
        events = [
            {
                "type": "follow",
                "webhookEventId": "evt-follow-1",
                "timestamp": 1767225600000,
                "source": {"type": "user", "userId": "U_FOLLOWER"},
                "replyToken": "follow-reply-token-never-store",
            },
            _line_message_event(webhook_event_id="evt-img", message_id="m-img", message_type="image"),
            _line_message_event(webhook_event_id="evt-vid", message_id="m-vid", message_type="video"),
            _line_message_event(webhook_event_id="evt-aud", message_id="m-aud", message_type="audio"),
            _line_message_event(
                webhook_event_id="evt-file",
                message_id="m-file",
                message_type="file",
                extra_message_fields={"fileName": "catalog.pdf"},
            ),
            _line_message_event(
                webhook_event_id="evt-stk",
                message_id="m-stk",
                message_type="sticker",
                extra_message_fields={"packageId": "446", "stickerId": "1988"},
            ),
        ]
        body = json.dumps(_line_payload(events)).encode("utf-8")
        response = _post_line(client, body, signature=_sign_line_body(body, SYNTHETIC_SECRET))

        assert response.status_code == 200
        assert not InboxMessage.objects.filter(platform_message_id="evt-follow-1").exists()
        assert InboxMessage.objects.get(platform_message_id="evt-img").body == "[LINE image]"
        assert InboxMessage.objects.get(platform_message_id="evt-vid").body == "[LINE video]"
        assert InboxMessage.objects.get(platform_message_id="evt-aud").body == "[LINE audio]"
        assert InboxMessage.objects.get(platform_message_id="evt-file").body == "[LINE file: catalog.pdf]"
        stk = InboxMessage.objects.get(platform_message_id="evt-stk")
        assert stk.body == "[LINE sticker]"
        assert stk.extra["sticker_package_id"] == "446"
        assert stk.extra["sticker_id"] == "1988"


@pytest.mark.django_db
class TestLineWebhookSanitization:
    """Contract 4b: zero leakage of secret, signature, replyToken, or message text in logs/DB."""

    @pytest.fixture(autouse=True)
    def _enable_line_canary(self, settings):
        settings.STUDIO_LINE_WEBHOOK_ENABLED = True
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {"line": {"channel_secret": "SECRET_CANARY_LINE_987654"}}

    def test_sensitive_values_never_appear_in_logs_responses_or_reply_token_storage(self, client, line_account, caplog):
        secret_canary = "SECRET_CANARY_LINE_987654"
        reply_token_canary = "REPLY_TOKEN_CANARY_DO_NOT_STORE_555"
        sensitive_text_canary = "PRIVATE_CUSTOMER_PII_TOKEN_XYZ789"

        payload = _line_payload(
            [
                _line_message_event(
                    webhook_event_id="evt-sanitize-1",
                    message_id="msg-sanitize-1",
                    text=sensitive_text_canary,
                    reply_token=reply_token_canary,
                )
            ]
        )
        valid_body = json.dumps(payload).encode("utf-8")
        valid_sig = _sign_line_body(valid_body, secret_canary)
        bad_sig = "BAD_SIGNATURE_CANARY_ABC123=="
        bad_json = b'{"broken": "' + sensitive_text_canary.encode("utf-8")
        bad_json_sig = _sign_line_body(bad_json, secret_canary)

        with caplog.at_level(logging.DEBUG):
            r_ok = _post_line(client, valid_body, signature=valid_sig)
            r_bad_sig = _post_line(client, valid_body, signature=bad_sig)
            r_bad_json = _post_line(client, bad_json, signature=bad_json_sig)

        assert r_ok.status_code == 200
        assert r_bad_sig.status_code == 403
        assert r_bad_json.status_code == 400

        combined_logs = "\n".join(record.getMessage() for record in caplog.records)
        combined_responses = (
            r_ok.content.decode("utf-8", errors="ignore")
            + r_bad_sig.content.decode("utf-8", errors="ignore")
            + r_bad_json.content.decode("utf-8", errors="ignore")
        )

        for canary in (secret_canary, valid_sig, bad_sig, bad_json_sig, reply_token_canary, sensitive_text_canary):
            assert canary not in combined_logs
            assert canary not in combined_responses

        msg = InboxMessage.objects.get(social_account=line_account, platform_message_id="evt-sanitize-1")
        assert msg.body == sensitive_text_canary
        serialized_extra = json.dumps(msg.extra)
        assert "replyToken" not in serialized_extra
        assert "reply_token" not in serialized_extra
        assert reply_token_canary not in serialized_extra
        assert secret_canary not in serialized_extra
        assert valid_sig not in serialized_extra

    def test_cross_org_rejection_logs_remain_sanitized(self, client, settings, caplog):
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {}
        secret_a = "SECRET_CANARY_ORG_A_111"
        secret_b = "SECRET_CANARY_ORG_B_222"
        reply_token = "REPLY_TOKEN_CROSS_ORG_333"
        private_text = "CROSS_ORG_SECRET_BODY_444"

        org_a = Organization.objects.create(name="Sanitize OrgA")
        ws_a = Workspace.objects.create(name="Sanitize WS A", organization=org_a)
        PlatformCredential.objects.create(
            organization=org_a,
            platform="line",
            credentials={"channel_secret": secret_a},  # type: ignore[misc]
        )
        SocialAccount.objects.create(
            workspace=ws_a,
            platform="line",
            account_platform_id="U_SAN_A",
            account_name="Sanitize A",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )

        org_b = Organization.objects.create(name="Sanitize OrgB")
        ws_b = Workspace.objects.create(name="Sanitize WS B", organization=org_b)
        PlatformCredential.objects.create(
            organization=org_b,
            platform="line",
            credentials={"channel_secret": secret_b},  # type: ignore[misc]
        )
        SocialAccount.objects.create(
            workspace=ws_b,
            platform="line",
            account_platform_id="U_SAN_B",
            account_name="Sanitize B",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )

        body = json.dumps(
            _line_payload(
                [
                    _line_message_event(
                        webhook_event_id="evt-san-cross-1",
                        message_id="msg-san-cross-1",
                        text=private_text,
                        reply_token=reply_token,
                    )
                ],
                destination="U_SAN_B",
            )
        ).encode("utf-8")
        sig = _sign_line_body(body, secret_a)

        with caplog.at_level(logging.DEBUG):
            response = _post_line(client, body, signature=sig)

        assert response.status_code == 200
        assert InboxMessage.objects.count() == 0
        combined_logs = "\n".join(record.getMessage() for record in caplog.records)
        assert "skipping" in combined_logs
        for canary in (secret_a, secret_b, sig, reply_token, private_text):
            assert canary not in combined_logs
            assert canary not in response.content.decode("utf-8", errors="ignore")
