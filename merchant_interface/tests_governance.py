"""Tests for issue 7: owner removal majority rule and 100% share reassignment."""

from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from notifications.models import Notification

from .models import Membership
from .tests import make_membership, make_store, make_user

D = Decimal


class OwnerShareTests(TestCase):
    def setUp(self):
        self.store = make_store("Founder Goods")
        self.founder = make_user("founder")
        self.partner = make_user("partner")
        self.minor = make_user("minor")
        self.helper = make_user("helper")

    def owner_share(self, user):
        return Membership.objects.get(
            user=user, store=self.store, role="owner", is_active=True
        ).wage

    def total_owner_share(self):
        return sum(
            Membership.objects.filter(
                store=self.store, role="owner", is_active=True
            ).values_list("wage", flat=True),
            D("0.00"),
        )

    def assert_deactivated(self, membership):
        membership.refresh_from_db()
        self.assertFalse(membership.is_active)
        self.assertIsNotNone(membership.end_date)

    def test_minor_owner_cannot_remove_majority_owner(self):
        make_membership(self.founder, self.store, "owner", wage=D("99.00"))
        make_membership(self.minor, self.store, "owner", wage=D("1.00"))
        self.client.force_login(self.minor)
        response = self.client.post(
            reverse("remove_membership", args=[Membership.objects.get(user=self.founder, store=self.store, is_active=True).pk]),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Membership.objects.filter(user=self.founder, store=self.store).exists())
        self.assertEqual(self.owner_share(self.founder), D("99.00"))
        self.assertEqual(self.owner_share(self.minor), D("1.00"))
        self.assertContains(response, "more than 50%")
        self.assertFalse(
            Notification.objects.filter(recipient=self.founder, sender=self.minor).exists()
        )

    def test_exactly_half_cannot_remove_the_other_half(self):
        make_membership(self.founder, self.store, "owner", wage=D("50.00"))
        make_membership(self.partner, self.store, "owner", wage=D("50.00"))
        self.client.force_login(self.founder)
        self.client.post(
            reverse("remove_membership", args=[Membership.objects.get(user=self.partner, store=self.store, is_active=True).pk])
        )
        self.assertTrue(Membership.objects.filter(user=self.partner, store=self.store, is_active=True).exists())
        self.assertEqual(self.total_owner_share(), D("100.00"))

    def test_majority_owner_removes_minor_owner_and_share_is_reassigned(self):
        make_membership(self.founder, self.store, "owner", wage=D("99.00"))
        make_membership(self.minor, self.store, "owner", wage=D("1.00"))
        self.client.force_login(self.founder)
        minor_m = Membership.objects.get(user=self.minor, store=self.store)
        response = self.client.post(
            reverse("remove_membership", args=[minor_m.pk]),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assert_deactivated(Membership.objects.get(user=self.minor, store=self.store))
        self.assertEqual(self.owner_share(self.founder), D("100.00"))
        self.assertEqual(self.total_owner_share(), D("100.00"))
        self.assertTrue(
            Notification.objects.filter(recipient=self.minor, sender=self.founder).exists()
        )

    def test_voluntary_owner_leave_reassigns_share_exactly_to_100_percent(self):
        make_membership(self.founder, self.store, "owner", wage=D("33.33"))
        make_membership(self.partner, self.store, "owner", wage=D("33.33"))
        make_membership(self.minor, self.store, "owner", wage=D("33.34"))
        self.assertEqual(self.total_owner_share(), D("100.00"))

        self.client.force_login(self.minor)
        minor_m = Membership.objects.get(user=self.minor, store=self.store)
        response = self.client.post(
            reverse("remove_membership", args=[minor_m.pk]),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assert_deactivated(Membership.objects.get(user=self.minor, store=self.store))
        self.assertEqual(self.total_owner_share(), D("100.00"))
        # 33.34 split proportionally over two equal 33.33 holders -> 16.67 each.
        self.assertEqual(self.owner_share(self.founder), D("50.00"))
        self.assertEqual(self.owner_share(self.partner), D("50.00"))

    def test_uneven_leave_distributes_remainder_without_losing_cents(self):
        make_membership(self.founder, self.store, "owner", wage=D("70.00"))
        make_membership(self.partner, self.store, "owner", wage=D("20.00"))
        make_membership(self.minor, self.store, "owner", wage=D("10.00"))
        self.client.force_login(self.minor)
        self.client.post(
            reverse("remove_membership", args=[Membership.objects.get(user=self.minor, is_active=True).pk])
        )
        self.assertEqual(self.total_owner_share(), D("100.00"))
        self.assertEqual(self.owner_share(self.founder), D("77.78"))
        self.assertEqual(self.owner_share(self.partner), D("22.22"))

    def test_majority_owner_can_remove_helper_without_changing_owner_shares(self):
        make_membership(self.founder, self.store, "owner", wage=D("60.00"))
        make_membership(self.partner, self.store, "owner", wage=D("40.00"))
        helper_m = make_membership(self.helper, self.store, "helper", wage=D("1000.00"))
        self.client.force_login(self.founder)
        self.client.post(reverse("remove_membership", args=[helper_m.pk]))
        self.assert_deactivated(helper_m)
        self.assertEqual(self.owner_share(self.founder), D("60.00"))
        self.assertEqual(self.owner_share(self.partner), D("40.00"))
