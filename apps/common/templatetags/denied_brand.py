from django import template
from django.conf import settings
from django.utils.html import format_html_join

register = template.Library()


@register.filter
def denied_title_brand(name: str, ui_is_zh: bool) -> str:
    """Keep the resolved brand literal in the 403 title, where a translate=no span is not valid HTML."""
    if not ui_is_zh or name == settings.SHIPPED_BRAND_NAME:
        return name
    # The browser decodes the digits to text after the UI dictionary has processed the response.
    return format_html_join("", "&#{};", ((ord(char),) for char in name))
