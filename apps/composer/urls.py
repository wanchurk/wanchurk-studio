from django.urls import path

from apps.tiktok_inbox import views as inbox_views

from . import (
    views,
    views_catalog_csv,
    views_feeds,
    views_ideas,
    views_media_attach,
    views_media_picker,
    views_post_actions,
    views_unsplash,
)
from .account_groups import manage_account_groups

app_name = "composer"

urlpatterns = [
    # Create landing page
    path("create/", views_ideas.create_landing, name="create_landing"),
    # Idea CRUD (HTMX endpoints)
    path("ideas/upload-media/", views_ideas.idea_upload_media, name="idea_upload_media"),
    path("ideas/create/", views_ideas.idea_create, name="idea_create"),
    path("ideas/<uuid:idea_id>/create-post/", views_ideas.idea_create_post, name="idea_create_post"),
    path("ideas/<uuid:idea_id>/edit/", views_ideas.idea_edit, name="idea_edit"),
    path("ideas/<uuid:idea_id>/delete/", views_ideas.idea_delete, name="idea_delete"),
    path("ideas/<uuid:idea_id>/move/", views_ideas.idea_move, name="idea_move"),
    path("ideas/board/", views_ideas.idea_board, name="idea_board"),
    # Idea groups (Kanban columns)
    path("ideas/groups/create/", views_ideas.idea_group_create, name="idea_group_create"),
    path("ideas/groups/<uuid:group_id>/delete/", views_ideas.idea_group_delete, name="idea_group_delete"),
    path("ideas/groups/reorder/", views_ideas.idea_group_reorder, name="idea_group_reorder"),
    path("compose/tiktok-inbox/<uuid:account_id>/preview/", inbox_views.preview, name="tt_inbox_preview"),
    path("compose/tiktok-inbox/<uuid:account_id>/send/", inbox_views.send, name="tt_inbox_send"),
    path("compose/tiktok-inbox/<uuid:account_id>/", inbox_views.history, name="tt_inbox_history"),
    # Composer page
    path("compose/account-groups/", manage_account_groups, name="account_groups"),
    path("compose/", views.compose, name="compose"),
    path("compose/<uuid:post_id>/", views.compose, name="compose_edit"),
    # Save actions
    path("compose/save/", views.save_post, name="save_post"),
    path("compose/<uuid:post_id>/save/", views.save_post, name="save_post_edit"),
    # Per-platform status transition (one PlatformPost at a time)
    path(
        "compose/<uuid:post_id>/platform-posts/<uuid:platform_post_id>/transition/",
        views_post_actions.transition_platform_post,
        name="transition_platform_post",
    ),
    # Auto-save
    path("compose/autosave/", views_post_actions.autosave, name="autosave"),
    path("compose/<uuid:post_id>/autosave/", views_post_actions.autosave, name="autosave_edit"),
    # Live preview
    path("compose/preview/", views_post_actions.preview, name="preview"),
    # Media & stock photos
    path("compose/media-picker/", views_media_picker.media_picker, name="media_picker"),
    path("compose/thumbnail-picker/", views_media_picker.thumbnail_picker, name="thumbnail_picker"),
    path("compose/thumbnail-upload/", views_media_picker.thumbnail_upload, name="thumbnail_upload"),
    path("compose/media-stream/<uuid:asset_id>/", views_media_picker.media_stream, name="media_stream"),
    path("compose/media-filmstrip/<uuid:asset_id>/", views_media_picker.media_filmstrip, name="media_filmstrip"),
    path("compose/unsplash-search/", views_unsplash.unsplash_search, name="unsplash_search"),
    path("compose/unsplash-import/", views_unsplash.unsplash_import, name="unsplash_import"),
    path("compose/<uuid:post_id>/unsplash-import/", views_unsplash.unsplash_import, name="unsplash_import_post"),
    path("compose/pinterest-boards/<uuid:account_id>/", views_media_picker.pinterest_boards, name="pinterest_boards"),
    path(
        "compose/tiktok-creator-info/<uuid:account_id>/",
        views_media_picker.tiktok_creator_info,
        name="tiktok_creator_info",
    ),
    path("compose/<uuid:post_id>/media-picker/", views_media_picker.media_picker, name="media_picker_post"),
    path("compose/<uuid:post_id>/attach-media/", views_media_attach.attach_media, name="attach_media"),
    path("compose/attach-pending-media/", views_media_attach.attach_pending_media, name="attach_pending_media"),
    path("compose/upload-media/", views_media_attach.upload_media, name="upload_media"),
    path("compose/<uuid:post_id>/upload-media/", views_media_attach.upload_media, name="upload_media_post"),
    path("compose/<uuid:post_id>/remove-media/<uuid:media_id>/", views_media_attach.remove_media, name="remove_media"),
    path(
        "compose/remove-pending-media/<uuid:asset_id>/",
        views_media_attach.remove_pending_media,
        name="remove_pending_media",
    ),
    # Drafts, delete, clone
    path("drafts/", views_post_actions.drafts_list, name="drafts_list"),
    path("compose/<uuid:post_id>/delete/", views_post_actions.post_delete, name="post_delete"),
    path("compose/<uuid:post_id>/clone/", views_post_actions.clone_post_view, name="clone_post"),
    # Content Categories
    path("categories/", views_catalog_csv.category_list, name="category_list"),
    path("categories/create/", views_catalog_csv.category_create, name="category_create"),
    path("categories/<uuid:category_id>/edit/", views_catalog_csv.category_edit, name="category_edit"),
    path("categories/<uuid:category_id>/delete/", views_catalog_csv.category_delete, name="category_delete"),
    # Post Templates
    path("templates/", views_catalog_csv.template_list, name="template_list"),
    path("templates/<uuid:template_id>/delete/", views_catalog_csv.template_delete, name="template_delete"),
    path("templates/<uuid:template_id>/use/", views_catalog_csv.use_template, name="use_template"),
    path("templates/picker/", views_catalog_csv.template_picker, name="template_picker"),
    path("compose/<uuid:post_id>/save-as-template/", views_catalog_csv.save_as_template, name="save_as_template"),
    # CSV Import
    path("import/csv/", views_catalog_csv.csv_upload, name="csv_upload"),
    path("import/csv/preview/", views_catalog_csv.csv_preview, name="csv_preview"),
    path("import/csv/confirm/", views_catalog_csv.csv_confirm_import, name="csv_confirm_import"),
    # Tags
    path("tags/", views_catalog_csv.tag_list, name="tag_list"),
    path("tags/create/", views_catalog_csv.tag_create, name="tag_create"),
    # Feeds
    path("feeds/", views_feeds.feed_list, name="feed_list"),
    path("feeds/add/", views_feeds.feed_add, name="feed_add"),
    path("feeds/<uuid:feed_id>/delete/", views_feeds.feed_delete, name="feed_delete"),
    path("feeds/explore/", views_feeds.feed_explore, name="feed_explore"),
]
