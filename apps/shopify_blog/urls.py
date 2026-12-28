from django.urls import path

from . import desk, views

app_name = "shopify_blog"

urlpatterns = [
    path("", views.catalog, name="catalog"),
    path("desk/", desk.page, name="desk"),
    path("desk/targets/<int:target_id>/", desk.page, name="target_desk"),
    path("desk/targets/<int:target_id>/read/<uuid:draft_id>/", desk.page, name="desk_draft"),
    path("<slug:shop>/session/", views.merchant_session, name="merchant_session"),
    path("<slug:shop>/session/authorize/", views.authorize, name="authorize"),
    path("<slug:shop>/session/revoke/", views.revoke, name="revoke"),
    path("<slug:shop>/<int:blog_id>/requests/<uuid:request_id>/reconcile/", views.reconcile, name="reconcile"),
    path("<slug:shop>/<int:blog_id>/bind/", views.bind, name="bind"),
    path("<slug:shop>/<int:blog_id>/drafts/", views.create_draft, name="create_draft"),
    path("<slug:shop>/<int:blog_id>/drafts/<uuid:draft_id>/", views.read_draft, name="read_draft"),
    path("<slug:shop>/<int:blog_id>/drafts/<uuid:draft_id>/edit/", views.edit_draft, name="edit_draft"),
    path("<slug:shop>/<int:blog_id>/drafts/<uuid:draft_id>/schedule/", views.schedule_draft, name="schedule_draft"),
    path(
        "<slug:shop>/<int:blog_id>/drafts/<uuid:draft_id>/schedule/<uuid:schedule_id>/cancel/",
        views.cancel_schedule,
        name="cancel_schedule",
    ),
]
