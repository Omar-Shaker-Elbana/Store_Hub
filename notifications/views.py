from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseRedirect
from django.shortcuts import redirect, render
from django.urls import reverse

from .models import Notification


@login_required
def notifications(request):
    """List only the logged-in user's notifications, unread then read,
    newest first. Opening or dismissing one marks it read."""
    if request.method == "POST":
        if request.POST.get("mark_all_read"):
            request.user.notifications.filter(is_read=False).update(is_read=True)
        else:
            notification_id = request.POST.get("notification_id")
            notification = Notification.objects.filter(
                pk=notification_id, recipient=request.user
            ).first()
            if notification is None:
                messages.error(request, "Notification not found.")
            elif not notification.is_read:
                notification.is_read = True
                notification.save(update_fields=["is_read"])
        return redirect("notifications")

    # A plain link (opening a notification) can mark it read too.
    mark_read = request.GET.get("mark_read")
    if mark_read:
        Notification.objects.filter(
            pk=mark_read, recipient=request.user, is_read=False
        ).update(is_read=True)
        return HttpResponseRedirect(reverse("notifications"))

    unread_messages = request.user.notifications.filter(is_read=False).order_by(
        "-created_at"
    )
    read_messages = request.user.notifications.filter(is_read=True).order_by(
        "-created_at"
    )
    return render(
        request,
        "notifications/notifications.html",
        {
            "unread_messages": unread_messages,
            "read_messages": read_messages,
            "unread_count": unread_messages.count(),
        },
    )
