"""Display labels and local search data for the accounts already visible in the composer."""

from collections import Counter

from apps.ui_zh.language import is_chinese
from apps.ui_zh.middleware import lookup


def picker_identities(accounts, request, *, scoped):
    """Distinguish visible destinations without reading any sibling on a scoped page."""

    def key(account):
        # Compare the text painted on the button: HTML collapses whitespace, and a blank name uses the handle.
        display_name = " ".join((account.account_name or account.account_handle).split())
        display_handle = " ".join(account.account_handle.strip().lstrip("@").casefold().split())
        return account.platform, display_name, display_handle

    counts = Counter(key(a) for a in accounts)
    result = {}
    for a in accounts:
        handle = a.account_handle.strip().lstrip("@")
        handle = f"@{handle}" if handle else ""
        reference = f"#{a.account_platform_id or a.pk}" if scoped or not handle or counts[key(a)] > 1 else ""
        platform = str(a.get_platform_display())
        if is_chinese(request):
            platform = lookup(platform)
        result[str(a.pk)] = {
            "handle": handle,
            "reference": reference,
            "platform_label": platform,
            "identity": " · ".join(part for part in (platform, a.account_name, handle, reference) if part),
            # A closed preview select can clip its tail; put the same distinguishing number first.
            "preview_label": " · ".join(part for part in (reference, platform, a.account_name, handle) if part),
        }
    return result


def picker_context(social_accounts, identities):
    return {
        "accounts": [
            {
                "id": str(a.pk),
                "name": a.account_name,
                "handle": a.account_handle,
                "reference": identities[str(a.pk)]["reference"],
                "platform": a.platform,
                "platform_label": a.get_platform_display(),
                "platform_display": identities[str(a.pk)]["platform_label"],
            }
            for a in social_accounts
        ],
    }
