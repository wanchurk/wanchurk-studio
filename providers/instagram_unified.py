"""The separately configured Instagram Login Compatible flow (not Facebook Pages)."""

from urllib.parse import urlencode

from django.conf import settings


def _has_instagram_credentials(app: dict | None) -> bool:
    creds = app or {}
    return bool(
        (str(creds.get("client_id") or "").strip() or str(creds.get("app_id") or "").strip())
        and (str(creds.get("client_secret") or "").strip() or str(creds.get("app_secret") or "").strip())
    )


def config_id() -> str:
    value = settings.PLATFORM_INSTAGRAM_UNIFIED_CONFIG_ID.strip()
    app = settings.PLATFORM_CREDENTIALS_FROM_ENV.get("instagram", {})
    if value.isascii() and value.isdigit() and _has_instagram_credentials(app):
        return value
    return ""


def login_url(client_id: str, redirect_uri: str, state: str) -> str:
    params = {
        "client_id": client_id,
        "config_id": config_id(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "override_default_response_type": "true",
        "display": "popup",
        "prompt": "login",
        "state": state,
    }
    return "https://www.facebook.com/dialog/oauth?" + urlencode(params)


GRAPH = "https://graph.facebook.com/v27.0"


def _identifier(value) -> str:
    value = str(value)
    if not value.isascii() or not value.isdigit() or len(value) > 64:
        raise ValueError("Invalid Meta asset identifier")
    return value


def assigned_accounts(provider, token):
    """Use only assets granted to this system user. Never follow a remote next URL."""
    me = provider._request("GET", GRAPH + "/me", access_token=token, params={"fields": "client_business_id"}).json()
    business = _identifier(me.get("client_business_id"))
    accounts: dict[str, dict] = {}
    cursors: set[str] = set()
    params = {"fields": "id,username", "limit": "100"}
    for _ in range(25):
        result = provider._request(
            "GET", GRAPH + "/me/assigned_instagram_accounts", access_token=token, params=dict(params)
        ).json()
        if not isinstance(result.get("data"), list):
            raise ValueError("Invalid Instagram asset response")
        for item in result["data"]:
            key = _identifier(item.get("id"))
            handle = str(item.get("username") or "")[:220]
            accounts[key] = {"id": key, "name": handle or key, "handle": handle, "can_publish": True}
        paging = result.get("paging") or {}
        if not paging.get("next"):
            return business, list(accounts.values())
        after = (paging.get("cursors") or {}).get("after")
        if not isinstance(after, str) or not after or after in cursors:
            raise ValueError("Invalid Instagram pagination")
        cursors.add(after)
        params["after"] = after
    raise ValueError("Instagram asset pagination limit exceeded")
