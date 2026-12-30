def unread_notification_count(request):
    """Expose the logged-in user's unread count to every navbar."""
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}
    return {
        "unread_notification_count": request.user.notifications.filter(
            is_read=False
        ).count()
    }
