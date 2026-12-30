"""Tests for issue 8: manager salary/commission limits, owner approval for
manager staffing & pay changes, and owner notifications."""

from decimal import Decimal

from allauth.account.models import EmailAddress
from django.test import TestCase
from django.urls import reverse

from notifications.models import Notification

from .forms import MembershipInvitationForm, StoreForm
from .models import Membership, MembershipChangeRequest, MembershipInvitation
from .tests import make_membership, make_store, make_user

D = Decimal


class ManagerPayLimitTests(TestCase):
    def setUp(self):
        self.store = make_store("Pay Limit Shop")
        self.owner = make_user("owner")
        self.other_owner = make_user("other_owner")
        self.manager = make_user("manager")
        self.helper = make_user("helper")
        self.invitee = make_user("newstaff", email="newstaff@example.com")
        make_membership(self.owner, self.store, "owner", wage=D("70.00"))
        make_membership(self.other_owner, self.store, "owner", wage=D("30.00"))
        make_membership(self.manager, self.store, "manager", wage=D("3000.00"))
        make_membership(self.helper, self.store, "helper", wage=D("1000.00"))
        self.invite_url = reverse("manage_store_invitations", args=[self.store.id])

    def owner_notifications(self, recipient=None):
        qs = Notification.objects.filter(message__contains="Pay Limit Shop")
        if recipient is not None:
            qs = qs.filter(recipient=recipient)
        return qs

    def test_manager_cannot_invite_at_unlimited_salary(self):
        self.client.force_login(self.manager)
        form = MembershipInvitationForm(
            data={
                "invitee_email": "high@example.com",
                "role": "helper",
                "wage_type": "salary",
                "wage": "999999",
            },
            inviter_membership=Membership.objects.get(user=self.manager, store=self.store),
        )
        self.assertFalse(form.is_valid())
        self.assertIn("wage", form.errors)
        self.assertIn("limit of $5000.00", str(form.errors["wage"]))

        response = self.client.post(
            self.invite_url,
            {
                "send_invitation_btn": "1",
                "invitee_email": "high@example.com",
                "role": "helper",
                "wage_type": "salary",
                "wage": "999999",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            MembershipInvitation.objects.filter(invitee_email="high@example.com").exists()
        )

    def test_owner_can_set_custom_pay_limits_in_store_form(self):
        form = StoreForm(
            data={
                "name": self.store.name,
                "niche": self.store.niche_id,
                "max_staff_salary": "2500.00",
                "max_staff_commission": "10.00",
            },
            instance=self.store,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.store.refresh_from_db()
        self.assertEqual(self.store.max_staff_salary, D("2500.00"))
        self.assertEqual(self.store.max_staff_commission, D("10.00"))

        self.client.force_login(self.manager)
        self.client.post(
            self.invite_url,
            {
                "send_invitation_btn": "1",
                "invitee_email": "mid@example.com",
                "role": "helper",
                "wage_type": "salary",
                "wage": "3000",
            },
        )
        self.assertFalse(
            MembershipInvitation.objects.filter(invitee_email="mid@example.com").exists()
        )
        self.client.post(
            self.invite_url,
            {
                "send_invitation_btn": "1",
                "invitee_email": "percent@example.com",
                "role": "helper",
                "wage_type": "percentage",
                "wage": "20",
            },
        )
        self.assertFalse(
            MembershipInvitation.objects.filter(invitee_email="percent@example.com").exists()
        )

    def test_manager_cannot_create_manager_without_owner_approval(self):
        self.client.force_login(self.manager)
        self.client.post(
            self.invite_url,
            {
                "send_invitation_btn": "1",
                "invitee_email": self.invitee.email,
                "role": "manager",
                "wage_type": "salary",
                "wage": "2000",
            },
        )
        invitation = MembershipInvitation.objects.get(invitee_email=self.invitee.email)
        self.assertEqual(invitation.role, "manager")
        self.assertTrue(invitation.requires_owner_approval)
        self.assertFalse(invitation.owner_approved)
        self.assertIsNone(invitation.invitee)
        self.assertFalse(
            self.owner_notifications(recipient=self.owner)
            .filter(message__contains="Owner approval is required")
            .exists()
            is False
        )
        self.assertTrue(
            self.owner_notifications(recipient=self.owner)
            .filter(message__contains="Owner approval is required")
            .exists()
        )
        self.assertTrue(
            self.owner_notifications(recipient=self.other_owner)
            .filter(message__contains="Owner approval is required")
            .exists()
        )

        # Invitee cannot see or accept it before owner approval.
        EmailAddress.objects.create(
            user=self.invitee, email=self.invitee.email, verified=True, primary=True
        )
        self.client.force_login(self.invitee)
        response = self.client.get(reverse("my_job_invitations"))
        self.assertNotContains(response, "Pay Limit Shop")
        self.client.post(
            reverse("my_job_invitations"),
            {"item_type": "invitation", "invitation_id": invitation.pk, "action": "accept"},
        )
        self.assertFalse(Membership.objects.filter(user=self.invitee, store=self.store).exists())

        # Owner approves -> invitee is notified and can accept.
        self.client.force_login(self.owner)
        self.client.post(
            self.invite_url,
            {"approve_invitation_btn": "1", "invitation_id": invitation.pk},
        )
        invitation.refresh_from_db()
        self.assertTrue(invitation.owner_approved)
        self.assertEqual(invitation.invitee_id, self.invitee.pk)
        self.assertTrue(
            Notification.objects.filter(recipient=self.invitee, sender=self.owner).exists()
        )
        self.client.force_login(self.invitee)
        self.client.post(
            reverse("my_job_invitations"),
            {"item_type": "invitation", "invitation_id": invitation.pk, "action": "accept"},
        )
        self.assertTrue(
            Membership.objects.filter(
                user=self.invitee, store=self.store, role="manager"
            ).exists()
        )
        self.assertTrue(
            self.owner_notifications(recipient=self.other_owner)
            .filter(message__contains="accepted an invitation")
            .exists()
        )

    def test_manager_proposed_raise_needs_owner_approval_and_notifies_owners(self):
        helper_m = Membership.objects.get(user=self.helper, store=self.store)
        self.client.force_login(self.manager)
        self.client.post(
            reverse("edit_membership", args=[helper_m.pk]),
            {"role": "helper", "wage_type": "salary", "wage": "4000"},
        )
        cr = MembershipChangeRequest.objects.get(membership=helper_m)
        self.assertTrue(cr.requires_owner_approval)
        self.assertFalse(cr.owner_approved)
        self.assertTrue(
            self.owner_notifications(recipient=self.owner)
            .filter(message__contains="Owner approval is required")
            .exists()
        )
        self.assertTrue(
            self.owner_notifications(recipient=self.other_owner)
            .filter(message__contains="Owner approval is required")
            .exists()
        )

        # Employee cannot accept until an owner approves.
        self.client.force_login(self.helper)
        self.client.post(
            reverse("my_job_invitations"),
            {"item_type": "change_request", "change_request_id": cr.pk, "action": "accept"},
        )
        helper_m.refresh_from_db()
        self.assertEqual(helper_m.wage, D("1000.00"))

        self.client.force_login(self.owner)
        self.client.post(
            self.invite_url,
            {"approve_change_request_btn": "1", "change_request_id": cr.pk},
        )
        cr.refresh_from_db()
        self.assertTrue(cr.owner_approved)

        self.client.force_login(self.helper)
        self.client.post(
            reverse("my_job_invitations"),
            {"item_type": "change_request", "change_request_id": cr.pk, "action": "accept"},
        )
        helper_m.refresh_from_db()
        self.assertEqual(helper_m.wage, D("4000.00"))
        self.assertTrue(
            self.owner_notifications(recipient=self.other_owner)
            .filter(message__contains="accepted the helper / salary 4000.00")
            .exists()
        )

    def test_manager_cannot_propose_promotion_to_manager_above_cap(self):
        helper_m = Membership.objects.get(user=self.helper, store=self.store)
        self.client.force_login(self.manager)
        self.client.post(
            reverse("edit_membership", args=[helper_m.pk]),
            {"role": "manager", "wage_type": "salary", "wage": "999999"},
        )
        self.assertFalse(
            MembershipChangeRequest.objects.filter(membership=helper_m).exists()
        )

    def test_owner_invitations_notify_the_other_owners(self):
        self.client.force_login(self.owner)
        self.client.post(
            self.invite_url,
            {
                "send_invitation_btn": "1",
                "invitee_email": "ownerhired@example.com",
                "role": "helper",
                "wage_type": "salary",
                "wage": "1500",
            },
        )
        self.assertTrue(
            self.owner_notifications(recipient=self.other_owner)
            .filter(message__contains="ownerhired@example.com")
            .exists()
        )
