"""Restrict the development preview to direct loopback requests."""

from django.http.request import split_domain_port


def local_commerce_routes(get_response):
    """Do not show the preview when the same dev server is accessed via a tunnel."""

    def middleware(request):
        forwarded = any(
            key.startswith("HTTP_X_FORWARDED_")
            or key in {"HTTP_FORWARDED", "HTTP_VIA", "HTTP_X_REAL_IP", "HTTP_CF_CONNECTING_IP"}
            for key in request.META
        )
        if not forwarded and split_domain_port(request.get_host())[0] in {"localhost", "127.0.0.1", "[::1]"}:
            request.urlconf = "config.urls_commerce"
        return get_response(request)

    return middleware
