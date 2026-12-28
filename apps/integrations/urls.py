from django.urls import include, path

from . import prospect_desk, views

app_name = "integrations"

urlpatterns = [
    path("prospect-desk/", prospect_desk.open_desk, name="prospect_desk"),
    path("github/status/", views.github_status, name="github_status"),
    path("shopify-blog/sandbox/", include("apps.shopify_blog.urls")),
]
