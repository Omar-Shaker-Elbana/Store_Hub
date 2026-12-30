from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse


class LandingPageTests(TestCase):
    def test_anonymous_visitor_sees_landing_page(self):
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "landing/index.html")
        self.assertIn("commission_percent", response.context)

    def test_logged_in_user_is_sent_to_shopper_home(self):
        user = get_user_model().objects.create_user(
            username="landing-shopper",
            email="landing-shopper@example.com",
            password="StrongPass123",
        )
        self.client.force_login(user)
        response = self.client.get(reverse("home"))
        self.assertRedirects(response, reverse("shopper_interface:home"))
