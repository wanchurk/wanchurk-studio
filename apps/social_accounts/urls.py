from django.urls import path

from . import discord, discord_delivery, telegram, views, wordpress, wp_delivery, x_channel, x_delivery

app_name = "social_accounts"

urlpatterns = [
    path("<uuid:workspace_id>/<uuid:account_id>/wordpress/", wp_delivery.editor, name="wp_editor"),
    path("<uuid:workspace_id>/<uuid:account_id>/wordpress/<uuid:article_id>/", wp_delivery.editor, name="wp_article"),
    path("<uuid:workspace_id>/connect/wordpress/", wordpress.connect, name="wp_connect"),
    path("<uuid:workspace_id>/<uuid:account_id>/wordpress/reconnect/", wordpress.connect, name="wp_reconnect"),
    path("<uuid:workspace_id>/<uuid:account_id>/discord/", discord_delivery.publish, name="discord_publish"),
    path(
        "<uuid:workspace_id>/<uuid:account_id>/discord/<uuid:delivery_id>/cancel/",
        discord_delivery.cancel,
        name="discord_cancel",
    ),
    path("<uuid:workspace_id>/<uuid:account_id>/x/", x_delivery.publish, name="x_publish"),
    path("<uuid:workspace_id>/<uuid:account_id>/x/<uuid:delivery_id>/cancel/", x_delivery.cancel, name="x_cancel"),
    path("<uuid:workspace_id>/<uuid:account_id>/x/<uuid:delivery_id>/metrics/", x_delivery.sync, name="x_sync"),
    path("callback/x/", x_channel.callback, name="x_callback"),
    path("callback/discord/", discord.callback, name="discord_callback"),
    path("<uuid:workspace_id>/telegram/<uuid:pair_id>/", telegram.confirm, name="telegram_confirm"),
    # Workspace-scoped views
    path(
        "<uuid:workspace_id>/",
        views.account_list,
        name="list",
    ),
    path(
        "<uuid:workspace_id>/connect/",
        views.connect_platform,
        name="connect",
    ),
    path(
        "<uuid:workspace_id>/connect/bluesky/",
        views.connect_bluesky,
        name="connect_bluesky",
    ),
    path(
        "<uuid:workspace_id>/connect/mastodon/",
        views.connect_mastodon,
        name="connect_mastodon",
    ),
    path(
        "<uuid:workspace_id>/connect/devto/",
        views.connect_devto,
        name="connect_devto",
    ),
    path(
        "<uuid:workspace_id>/connect/whatsapp/",
        views.connect_whatsapp,
        name="connect_whatsapp",
    ),
    # OAuth callback (not workspace-scoped - platform redirects here)
    path(
        "callback/<str:platform>/",
        views.oauth_callback,
        name="oauth_callback",
    ),
    # Account selection (Facebook multi-page)
    path(
        "select-account/",
        views.select_account,
        name="select_account",
    ),
    # Per-account actions
    path(
        "<uuid:workspace_id>/<uuid:account_id>/reconnect/",
        views.reconnect,
        name="reconnect",
    ),
    path(
        "<uuid:workspace_id>/<uuid:account_id>/retry-webhooks/",
        views.retry_webhooks,
        name="retry_webhooks",
    ),
    path(
        "<uuid:workspace_id>/<uuid:account_id>/disconnect/",
        views.disconnect,
        name="disconnect",
    ),
    # Per-account detail page (single connected account)
    path(
        "<uuid:workspace_id>/<uuid:account_id>/",
        views.account_detail,
        name="detail",
    ),
]
