from django import template

from apps.calendar.selection import bulk_publishable, selection_version
from apps.composer.services import _require_approval_gate_passes, require_publishable, usable_media_types
from apps.members.decorators import can_edit_post

register = template.Library()


@register.simple_tag
def calendar_pick(request, workspace, pp):
    if not pp.is_bulk_selectable or not can_edit_post(request, pp.post):
        return None
    account = pp.social_account
    identity = f"@{account.account_handle.lstrip('@')}" if account.account_handle else account.account_platform_id
    publishable = bulk_publishable(pp)
    if publishable and pp.status != "scheduled":
        try:
            if pp.status == "draft":
                _require_approval_gate_passes(workspace)
            # List and grid querysets already prefetch these for thumbnails.
            media = usable_media_types(item.media_asset for item in pp.post.media_attachments.all())
            require_publishable(pp, media_types=media)
        except ValueError:
            publishable = False
    label = " · ".join(
        dict.fromkeys(filter(None, [account.get_platform_display(), account.account_name, identity or str(account.pk)]))
    )
    return {
        "label": label,
        "version": selection_version(pp),
        "publishable": publishable,
    }
