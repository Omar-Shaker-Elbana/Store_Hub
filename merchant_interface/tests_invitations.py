"""Tests for issue 9: verified email required, expiring one-time invitation links."""

from datetime import timedelta

from allauth.account.models import EmailAddress
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Membership, MembershipInvitation
from .tests import make_membership, make_store, make_user


class InvitationSecurityTests(TestCase):
    def setUp(self):
        self.store = make_store("Secure Store")
        self.owner = make_user("owner", email="owner@example.com")
        self.invitee = make_user("invitee", email="invitee@example.com")
        make_membership(self.owner, self.store, "owner")
        self.invitation = MembershipInvitation.objects.create(
            inviter=self.owner,
            invitee_email="invitee@example.com",
            store=self.store,
            role="helper",
            wage_type="salary",
            wage=1000,
            status="pending",
        )

    def test_unverified_user_cannot_see_or_accept_invitation(self):
        # No verified EmailAddress => invitation is invisible and not acceptable.
        self.client.force_login(self.invitee)
        response = self.client.get(reverse("my_job_invitations"))
        self.assertNotContains(response, "Secure Store")

        response = self.client.post(
            reverse("my_job_invitations"),
            {
                "item_type": "invitation",
                "invitation_id": self.invitation.id,
                "action": "accept",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.status, "pending")
        self.assertFalse(
            Membership.objects.filter(user=self.invitee, store=self.store).exists()
        )

    def test_verified_user_can_accept_via_one_time_link(self):
        EmailAddress.objects.create(
            user=self.invitee, email=self.invitee.email, verified=True, primary=True
        )
        self.client.force_login(self.invitee)
        url = reverse("accept_invitation", kwargs={"token": self.invitation.token})
        response = self.client.get(url, follow=True)
        self.assertEqual(response.status_code, 200)
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.status, "accepted")
        self.assertTrue(
            Membership.objects.filter(user=self.invitee, store=self.store, role="helper").exists()
        )

        # One-time: second use fails.
        other = make_user("other", email="invitee2@example.com")
        EmailAddress.objects.create(user=other, email=other.email, verified=True, primary=True)
        self.client.force_login(other)
        response = self.client.get(url, follow=True)
        self.assertContains(response, "no longer available")

    def test_expired_invitation_cannot_be_seen_or_accepted(self):
        self.invitation.expires_at = timezone.now() - timedelta(minutes=1)
        self.invitation.save(update_fields=["expires_at"])
        EmailAddress.objects.create(
            user=self.invitee, email=self.invitee.email, verified=True, primary=True
        )
        self.client.force_login(self.invitee)
        response = self.client.get(reverse("my_job_invitations"))
        self.assertNotContains(response, "Secure Store")

        response = self.client.get(
            reverse("accept_invitation", kwargs={"token": self.invitation.token}),
            follow=True,
        )
        self.assertContains(response, "expired")
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.status, "pending")

    def test_wrong_verified_user_cannot_accept_someone_elses_invitation(self):
        attacker = make_user("attacker", email="attacker@example.com")
        EmailAddress.objects.create(
            user=attacker, email=attacker.email, verified=True, primary=True
        )
        self.client.force_login(attacker)
        response = self.client.get(
            reverse("accept_invitation", kwargs={"token": self.invitation.token}),
            follow=True,
        )
        self.assertContains(response, "Verify the invited email address")
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.status, "pending")
        self.assertFalse(
            Membership.objects.filter(user=attacker, store=self.store).exists()
        )