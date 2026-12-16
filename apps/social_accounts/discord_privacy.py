"""Strip the Discord query before authentication, redirects and exception handling."""

from django.http import QueryDict

CALLBACK = "/social-accounts/callback/discord/"


class DiscordPrivacy:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        meta = request.META
        if CALLBACK in meta.get("HTTP_REFERER", ""):
            meta.pop("HTTP_REFERER", None)
        if request.path_info.rstrip("/") != CALLBACK.rstrip("/"):
            return self.get_response(request)
        raw = meta.get("QUERY_STRING", "")
        meta.update(QUERY_STRING="", RAW_URI=request.path, REQUEST_URI=request.path)
        request.GET = QueryDict("")
        for key in ("HTTP_X_ORIGINAL_URI", "HTTP_X_FORWARDED_URI", "HTTP_X_ORIGINAL_URL", "HTTP_REFERER"):
            meta.pop(key, None)
        if hasattr(request, "scope"):
            request.scope["query_string"] = b""
        if len(raw) <= 4096 and raw.count("&") < 12:
            request._discord_query = QueryDict(raw)
        del raw
        try:
            response = self.get_response(request)
        finally:
            request.__dict__.pop("_discord_query", None)
        response["Referrer-Policy"] = "no-referrer"
        response["Cache-Control"] = "private, no-store"
        return response


class DiscordForms:
    """Allow Chromium's form redirect only where a Discord action is rendered."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if getattr(request, "discord_form", False) and response.get("Content-Type", "").startswith("text/html"):
            additions = dict(getattr(response, "_csp_update", {}) or {})
            values = additions.get("form-action", ())
            if isinstance(values, str):
                values = (values,)
            additions["form-action"] = (*values, "https://discord.com")
            response._csp_update = additions
        return response
