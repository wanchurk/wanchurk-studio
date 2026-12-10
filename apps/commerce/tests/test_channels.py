"""The commerce channel layer: shops, threads, ingest idempotency, webhook guard."""

import pytest
from django.db import IntegrityError, connection
from django.test import Client
from django.urls import reverse

from apps.commerce.channels import (
    ChannelAdapter,
    DeliveryNotSupportedError,
    InboundConversation,
    InboundMessage,
    UnknownChannelError,
    available_channels,
    get_adapter,
    register,
)
from apps.commerce.ingest import ingest_conversation, run_sync
from apps.commerce.models import (
    ConversationMessage,
    OrderSnapshot,
    Shop,
    SupportConversation,
    SyncRun,
)
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture
def workspace(organization):
    return Workspace.objects.create(name="Commerce", organization=organization)


@pytest.fixture
def shop(workspace):
    return Shop.objects.create(
        workspace=workspace, platform="tiktok_shop", channel="manual", name="Aura Carry US"
    )


def _inbound(**overrides):
    payload = {
        "subject": "Where is my order?",
        "external_id": "conv-1",
        "buyer_label": "buyer_42",
        "order_reference": "TT-1001",
        "messages": [
            InboundMessage(body="Hi, my order has not shipped.", external_id="msg-1"),
        ],
    }
    payload.update(overrides)
    return InboundConversation(**payload)


class TestShopModel:
    def test_a_shop_is_unique_per_workspace_platform_and_name(self, workspace, shop):
        with pytest.raises(IntegrityError):
            Shop.objects.create(
                workspace=workspace, platform="tiktok_shop", channel="manual", name="Aura Carry US"
            )

    def test_the_same_shop_name_can_exist_in_two_workspaces(self, organization, workspace, shop):
        other = Workspace.objects.create(name="Other", organization=organization)
        Shop.objects.create(workspace=other, platform="tiktok_shop", channel="manual", name="Aura Carry US")
        assert Shop.objects.count() == 2

    def test_credentials_are_encrypted_at_rest(self, shop):
        shop.credentials = {"api_key": "super-secret-token"}
        shop.save()
        shop.refresh_from_db()
        assert shop.credential("api_key") == "super-secret-token"
        with connection.cursor() as cursor:
            cursor.execute("select credentials from commerce_shop where id = %s", [shop.pk.hex])
            raw = cursor.fetchone()[0]
        assert "super-secret-token" not in (raw or "")

    def test_credential_lookup_does_not_raise_when_empty(self, shop):
        assert shop.credential("missing", "fallback") == "fallback"


class TestChannelRegistry:
    def test_the_built_in_channels_are_registered(self):
        assert {"manual", "csv", "email"} <= set(available_channels())

    def test_an_unknown_channel_raises(self):
        with pytest.raises(UnknownChannelError):
            get_adapter("does-not-exist")

    def test_a_read_only_channel_refuses_to_send(self, shop):
        adapter = get_adapter("csv")
        conversation = SupportConversation(workspace_id=shop.workspace_id, platform="tiktok_shop", shop_name=shop.name, subject="s", body="b")
        with pytest.raises(DeliveryNotSupportedError):
            adapter.send_reply(shop, conversation, "hello")

    def test_a_new_adapter_can_register_without_touching_the_core(self, shop):
        @register
        class FakeAdapter(ChannelAdapter):
            channel = "test-fake"
            label = "Fake"

            def fetch(self, shop, *, since=None):
                return [_inbound(external_id="fake-1")]

        try:
            assert "test-fake" in available_channels()
            shop.channel = "test-fake"
            shop.save(update_fields=["channel"])
            run, results = run_sync(shop, source="test")
            assert run.fetched == 1
            assert len(results) == 1
            assert results[0].conversation.external_id == "fake-1"
        finally:
            from apps.commerce import channels

            channels.base._REGISTRY.pop("test-fake", None)


class TestIngestIdempotency:
    def test_the_same_external_id_does_not_create_a_second_conversation(self, shop):
        first = ingest_conversation(shop, _inbound())
        second = ingest_conversation(shop, _inbound())
        assert first.created is True
        assert second.created is False
        assert SupportConversation.objects.count() == 1
        assert ConversationMessage.objects.count() == 1

    def test_a_new_message_on_an_existing_conversation_is_appended(self, shop):
        ingest_conversation(shop, _inbound())
        result = ingest_conversation(
            shop,
            _inbound(
                messages=[
                    InboundMessage(body="any update?", external_id="msg-2"),
                ]
            ),
        )
        assert result.created is False
        assert result.new_messages == 1
        assert ConversationMessage.objects.filter(conversation=result.conversation).count() == 2

    def test_a_payload_without_an_id_still_deduplicates(self, shop):
        payload = _inbound(external_id="")
        ingest_conversation(shop, payload)
        ingest_conversation(shop, payload)
        assert SupportConversation.objects.count() == 1

    def test_unread_count_tracks_inbound_messages_only(self, shop):
        ingest_conversation(
            shop,
            _inbound(
                messages=[
                    InboundMessage(body="a", external_id="m1"),
                    InboundMessage(body="b", external_id="m2"),
                    InboundMessage(body="our reply", direction="outbound", external_id="m3"),
                ]
            ),
        )
        conversation = SupportConversation.objects.get()
        assert conversation.unread_count == 2
        assert conversation.last_message_at is not None

    def test_the_shop_platform_and_channel_are_stamped_on_the_conversation(self, shop):
        result = ingest_conversation(shop, _inbound())
        assert result.conversation.platform == "tiktok_shop"
        assert result.conversation.channel == "manual"
        assert result.conversation.shop_id == shop.pk

    def test_two_shops_never_share_a_conversation(self, organization, workspace, shop):
        other = Shop.objects.create(
            workspace=workspace, platform="amazon", channel="manual", name="Amazon US"
        )
        ingest_conversation(shop, _inbound())
        ingest_conversation(other, _inbound())
        assert SupportConversation.objects.count() == 2


class TestRunSync:
    def test_a_sync_records_what_it_did(self, shop):
        run, results = run_sync(shop, source="manual")
        assert run.status == SyncRun.Status.OK
        assert run.fetched == 0
        assert run.finished_at is not None
        shop.refresh_from_db()
        assert shop.last_sync_at is not None

    def test_a_failing_adapter_is_recorded_not_raised(self, shop, monkeypatch):
        from apps.commerce import channels

        def boom(shop, *, since=None):
            raise RuntimeError("platform said no")

        monkeypatch.setattr(channels.get_adapter("manual"), "fetch", boom)
        run, results = run_sync(shop, source="manual")
        assert run.status == SyncRun.Status.FAILED
        assert "platform said no" in run.error
        assert results == []


class TestOrderSnapshot:
    def test_one_row_per_order_per_shop(self, workspace, shop):
        OrderSnapshot.objects.create(
            workspace=workspace, shop=shop, order_reference="TT-1", status="shipped"
        )
        with pytest.raises(IntegrityError):
            OrderSnapshot.objects.create(
                workspace=workspace, shop=shop, order_reference="TT-1", status="delivered"
            )


@pytest.fixture
def commerce_urls(settings):
    """Mount the opt-in commerce URLconf for the webhook route only."""
    settings.ROOT_URLCONF = "config.urls_commerce"
    return settings


class TestWebhookGuard:
    def test_an_unknown_shop_is_404(self, commerce_urls):
        response = Client().post(
            reverse("commerce_webhook", kwargs={"shop_id": "8bb9a2c7-0f43-4a3e-9a10-4a36b1a3f001"}),
            data=b"{}",
            content_type="application/json",
        )
        assert response.status_code == 404

    def test_an_inactive_shop_is_not_reachable(self, shop, commerce_urls):
        shop.is_active = False
        shop.save(update_fields=["is_active"])
        response = Client().post(
            reverse("commerce_webhook", kwargs={"shop_id": shop.pk}), data=b"{}", content_type="application/json"
        )
        assert response.status_code == 404

    def test_an_unsigned_push_is_rejected(self, shop, commerce_urls):
        response = Client().post(
            reverse("commerce_webhook", kwargs={"shop_id": shop.pk}), data=b"{}", content_type="application/json"
        )
        assert response.status_code == 400
        assert SupportConversation.objects.count() == 0

    def test_get_is_not_allowed(self, shop, commerce_urls):
        response = Client().get(reverse("commerce_webhook", kwargs={"shop_id": shop.pk}))
        assert response.status_code == 405


class TestTriageScreenStillWorks:
    def test_a_legacy_ticket_renders_with_its_thread(self, workspace, org_owner, shop, commerce_urls):
        from apps.members.models import WorkspaceMembership

        WorkspaceMembership.objects.create(user=org_owner, workspace=workspace, workspace_role="manager")
        conversation = SupportConversation.objects.create(
            workspace=workspace,
            shop=shop,
            platform="tiktok_shop",
            channel="manual",
            shop_name=shop.name,
            subject="Legacy",
            body="Original body",
            created_by=org_owner,
        )
        client = Client()
        client.force_login(org_owner)
        response = client.get(
            reverse("commerce:conversation", kwargs={"workspace_id": workspace.pk, "conversation_id": conversation.pk})
        )
        assert response.status_code == 200
        assert "Legacy" in response.content.decode()
