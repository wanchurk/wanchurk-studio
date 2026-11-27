"""Test-only mount for the unfinished shop inbox; runtime uses config.urls."""

from django.urls import include, path

urlpatterns = [
    path("workspace/<uuid:workspace_id>/commerce/inbox/", include("apps.commerce.urls")),
    path("", include("config.urls")),
]
