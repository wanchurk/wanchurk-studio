"""Template helpers for the approval-workflow UI."""

from contextlib import suppress

from django import template

register = template.Library()

# Presentation metadata per editorial status — mirrors the approved design's
# ``STATUS_META`` (dot / background / foreground / border + label). Kept here so
# every approval surface (publish tab, composer panel, client portal) renders an
# identical badge from one source.
STATUS_META = {
    "draft": {"label": "Draft", "dot": "#A8A29E", "bg": "#F5F5F4", "fg": "#57534E", "bd": "#E7E5E4"},
    "pending_review": {"label": "Pending Review", "dot": "#F97316", "bg": "#FFF7ED", "fg": "#C2410C", "bd": "#FED7AA"},
    "pending_client": {"label": "Pending Client", "dot": "#F97316", "bg": "#FFF7ED", "fg": "#C2410C", "bd": "#FED7AA"},
    "approved": {"label": "Approved", "dot": "#14B8A6", "bg": "#F0FDFA", "fg": "#0F766E", "bd": "#99F6E4"},
    "changes_requested": {
        "label": "Changes Requested",
        "dot": "#F97316",
        "bg": "#FFF7ED",
        "fg": "#C2410C",
        "bd": "#FED7AA",
    },
    "rejected": {"label": "Rejected", "dot": "#EF4444", "bg": "#FEF2F2", "fg": "#B91C1C", "bd": "#FECACA"},
    "scheduled": {"label": "Scheduled", "dot": "#3B82F6", "bg": "#EFF6FF", "fg": "#1D4ED8", "bd": "#BFDBFE"},
    "publishing": {"label": "Publishing", "dot": "#6366F1", "bg": "#EEF2FF", "fg": "#4338CA", "bd": "#C7D2FE"},
    "published": {"label": "Published", "dot": "#22C55E", "bg": "#F0FDF4", "fg": "#15803D", "bd": "#BBF7D0"},
    "partially_published": {
        "label": "Partially Published",
        "dot": "#F59E0B",
        "bg": "#FFFBEB",
        "fg": "#B45309",
        "bd": "#FDE68A",
    },
    "failed": {"label": "Failed", "dot": "#EF4444", "bg": "#FEF2F2", "fg": "#B91C1C", "bd": "#FECACA"},
    "on_hold": {"label": "Hold Requested", "dot": "#7C3AED", "bg": "#F5F3FF", "fg": "#6D28D9", "bd": "#DDD6FE"},
}


@register.inclusion_tag("approvals/partials/_status_badge.html")
def status_badge(status):
    """Render the editorial-status pill (dot + label) for *status*."""
    return {"meta": STATUS_META.get(status, STATUS_META["draft"])}


@register.simple_tag
def channel_review(post, portal=False):
    """Display exactly the reviewable rows on mixed posts, not a shared fallback."""
    from apps.approvals.review import client_review_rows, review_covers
    from providers.telegram import ChannelError, message_text

    if not hasattr(post, "platform_posts"):
        # Lightweight selection rows do not carry a delivery relation.
        return None
    rows = list(post.platform_posts.all())
    if not rows:
        return None
    # A single ordinary destination that truly inherits the body already
    # uses the shared card's compact preview and expandable full text.
    # An explicit empty override, a mixed post or a channel with its own
    # formatting must instead show each reviewed delivery's effective copy.
    covers = getattr(post, "review_covers", None)
    if covers is None:
        covers = review_covers(post, rows)
    if (
        not any(covers.values())
        and len(rows) == 1
        and rows[0].social_account.platform != "telegram"
        and rows[0].platform_specific_caption is None
    ):
        return None
    if portal:
        rows = client_review_rows(post)
    else:
        rows = [
            pp
            for pp in rows
            if pp.status not in {"draft", "published", "publishing", "scheduled", "failed"}
            and getattr(pp, "in_approval_scope", True)
            and (not hasattr(post, "review_row_ids") or pp.pk in post.review_row_ids)
        ]
    result = []
    for pp in rows:
        text = pp.effective_caption
        if pp.social_account.platform == "telegram":
            # Preserve the author's override even on an invalid legacy record.
            with suppress(ChannelError):
                text = message_text(text, (pp.platform_extra or {}).get("link_url"), bool(post.media_attachments.all()))
        result.append(
            {
                "account": pp.social_account,
                "text": text,
                "state": pp.status,
                "covers": list(covers.get(pp.pk, {}).values()),
            }
        )
    return result
