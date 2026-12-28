from django import template

from apps.tiktok_inbox import page
from apps.tiktok_inbox.consent import scoped
from apps.tiktok_inbox.selection import attached_proof

register = template.Library()


@register.simple_tag(takes_context=True)
def inbox_version(context, asset):
    request = context.get("request")
    ws = getattr(request, "workspace", None)
    if not ws or not scoped(ws.organization_id) or not getattr(request, "session", None):
        return ""
    nonce, _ = page.sheet(request, ws)
    post = context.get("post")
    return attached_proof(request, asset, nonce or (str(post.pk) if post else ""))
