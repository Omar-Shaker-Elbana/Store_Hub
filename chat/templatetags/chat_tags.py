from django import template

from chat.permissions import has_chat_access

register = template.Library()


@register.simple_tag(takes_context=True)
def can_use_chat(context):
    """True for store members and users with an active job invitation (23)."""
    request = context.get("request")
    user = context.get("user") or (request.user if request else None)
    return has_chat_access(user)
