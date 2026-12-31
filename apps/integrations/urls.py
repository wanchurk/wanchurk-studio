from django.urls import include, path

from apps.common.extensions import discover_optional_urlpatterns

from . import views

app_name = "integrations"

urlpatterns = [
    *discover_optional_urlpatterns("apps.integrations.prospect_desk"),
    path("github/status/", views.github_status, name="github_status"),
    path("shopify-blog/sandbox/", include("apps.shopify_blog.urls")),
]
