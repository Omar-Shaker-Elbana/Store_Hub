from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import Notification

User = get_user_model()


class NotificationsPageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="shopper", email="shopper@example.com", password="testpass123"
        )
        self.other = User.objects.create_user(
            username="other", email="other@example.com", password="testpass123"
        )
        self.unread_old = Notification.objects.create(
            recipient=self.user, message="Older unread"
        )
        self.unread_new = Notification.objects.create(
            recipient=self.user, message="Newer unread"
        )
        self.read = Notification.objects.create(
            recipient=self.user, message="Already read", is_read=True
        )
        self.someone_elses = Notification.objects.create(
            recipient=self.other, message="Private message"
        )
        self.client.force_login(self.user)

    def test_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse("notifications"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response.url)

    def test_loads_and_lists_only_own_notifications_newest_first(self):
        response = self.client.get(reverse("notifications"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "notifications/notifications.html")
        self.assertEqual(
            list(response.context["unread_messages"]),
            [self.unread_new, self.unread_old],
        )
        self.assertEqual(list(response.context["read_messages"]), [self.read])
        self.assertContains(response, "Newer unread")
        self.assertContains(response, "Already read")
        self.assertNotContains(response, "Private message")
        self.assertContains(response, reverse("notifications"))
        self.assertContains(response, "2")

    def test_opening_a_notification_marks_it_read(self):
        response = self.client.get(
            reverse("notifications") + f"?mark_read={self.unread_new.pk}",
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.unread_new.refresh_from_db()
        self.assertTrue(self.unread_new.is_read)
        self.assertEqual(response.context["unread_count"], 1)
        self.assertContains(response, "Newer unread")
        self.assertContains(response, "1")

    def test_dismissing_marks_it_read(self):
        response = self.client.post(
            reverse("notifications"),
            {"notification_id": self.unread_old.pk, "action": "dismiss"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.unread_old.refresh_from_db()
        self.assertTrue(self.unread_old.is_read)
        self.assertEqual(response.context["unread_count"], 1)

    def test_mark_all_read_only_touches_own_notifications(self):
        self.client.post(reverse("notifications"), {"mark_all_read": "1"})
        self.assertEqual(
            self.user.notifications.filter(is_read=False).count(), 0
        )
        self.someone_elses.refresh_from_db()
        self.assertFalse(self.someone_elses.is_read)

    def test_cannot_mark_other_users_notification_read(self):
        self.client.post(
            reverse("notifications"),
            {"notification_id": self.someone_elses.pk, "action": "dismiss"},
        )
        self.someone_elses.refresh_from_db()
        self.assertFalse(self.someone_elses.is_read)
        self.client.get(
            reverse("notifications") + f"?mark_read={self.someone_elses.pk}"
        )
        self.someone_elses.refresh_from_db()
        self.assertFalse(self.someone_elses.is_read)
