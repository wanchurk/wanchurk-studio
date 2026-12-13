"""The deployment's real routes, plus the optional hosted-tool namespaces for offline tests."""

from django.urls import include, path

from apps.intelligence import urls as intelligence_urls
from config.urls import urlpatterns as site_patterns

urlpatterns = [
    *(p for p in site_patterns if getattr(p, "namespace", None) not in {"intelligence", "intelligence_global"}),
    path("orgs/<uuid:org_id>/intelligence/", include((intelligence_urls.org_scoped_patterns, "intelligence"))),
    path("intelligence/", include((intelligence_urls.user_scoped_patterns, "intelligence_global"))),
]
