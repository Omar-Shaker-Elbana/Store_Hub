"""Issues 22 and 23: ended relationships cannot send; chat access follows
store memberships and active invitations rather than the is_merchant flag."""

from datetime import timedelta

from asgiref.sync import sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from merchant_interface.models import Membership, MembershipInvitation, Niche, Store

from .models import DirectConversation, DirectMessage
from .permissions import can_chat_with, has_chat_access
from .routing import websocket_urlpatterns

User = get_user_model()
IN_MEMORY_LAYER = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}


def make_user(username, is_merchant=False):
    user = User.objects.create_user(
        username=username, email=f"{username}@example.com", password="pass12345"
    )
    user.profile.is_merchant = is_merchant
    user.profile.save()
    return user


class ChatAccessPolicyTests(TestCase):
    def setUp(self):
        self.niche = Niche.objects.create(name="General")
        self.store = Store.objects.create(name="Access Store", niche=self.niche)
        # Neither has the "become merchant" flag: membership alone is enough (23).
        self.owner = make_user("owner")
        self.helper = make_user("helper")
        self.invitee = make_user("invitee")
        self.merchant_without_store = make_user("lone_merchant", is_merchant=True)
        Membership.objects.create(
            user=self.owner,
            store=self.store,
            role="owner",
            wage_type="percentage",
            wage=50,
        )
        Membership.objects.create(user=self.helper, store=self.store, role="helper")
        self.client = Client()

    def test_members_can_use_chat_without_is_merchant_flag(self):
        self.assertFalse(self.owner.profile.is_merchant)
        self.assertFalse(self.helper.profile.is_merchant)
        self.assertTrue(has_chat_access(self.owner))
        self.assertTrue(has_chat_access(self.helper))

        self.client.force_login(self.helper)
        self.assertEqual(self.client.get(reverse("chat:inbox")).status_code, 200)
        response = self.client.post(
            reverse("chat:start_conversation", args=[self.owner.pk])
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            DirectConversation.objects.for_user(self.helper)
            .filter(pk__in=DirectConversation.objects.for_user(self.owner))
            .exists()
        )

    def test_is_merchant_flag_alone_grants_no_chat_access(self):
        self.assertFalse(has_chat_access(self.merchant_without_store))
        self.client.force_login(self.merchant_without_store)
        response = self.client.get(reverse("chat:inbox"))
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "active job invitation", status_code=403)
        response = self.client.post(
            reverse("chat:start_conversation", args=[self.owner.pk])
        )
        self.assertEqual(response.status_code, 403)

    def test_active_invitation_grants_access(self):
        invitation = MembershipInvitation.objects.create(
            inviter=self.owner,
            invitee=self.invitee,
            store=self.store,
            status="pending",
        )
        self.assertTrue(has_chat_access(self.invitee))
        self.assertTrue(can_chat_with(self.invitee, self.owner))
        self.client.force_login(self.invitee)
        self.assertEqual(self.client.get(reverse("chat:inbox")).status_code, 200)
        response = self.client.post(
            reverse("chat:start_conversation", args=[self.owner.pk])
        )
        self.assertEqual(response.status_code, 302)

        invitation.status = "rejected"
        invitation.save()
        self.assertFalse(has_chat_access(self.invitee))
        self.assertFalse(can_chat_with(self.invitee, self.owner))

    def test_expired_invitation_does_not_grant_access(self):
        MembershipInvitation.objects.create(
            inviter=self.owner,
            invitee=self.invitee,
            store=self.store,
            status="pending",
            expires_at=timezone.now() - timedelta(days=1),
        )
        self.assertFalse(has_chat_access(self.invitee))
        self.assertFalse(can_chat_with(self.invitee, self.owner))
        self.client.force_login(self.invitee)
        self.assertEqual(self.client.get(reverse("chat:inbox")).status_code, 403)

    def test_chat_link_is_hidden_from_users_without_access(self):
        self.client.force_login(self.merchant_without_store)
        response = self.client.get(reverse("create_store"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(
            response, f'href="{reverse("chat:inbox")}"'
        )

        self.client.force_login(self.helper)
        response = self.client.get(reverse("all_my_stores"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{reverse("chat:inbox")}"')
        self.assertContains(
            response, f'href="{reverse("chat:store_announcements", args=[self.store.pk])}"'
        )

    def test_user_without_access_cannot_send_even_with_an_existing_conversation(self):
        convo, _ = DirectConversation.objects.get_or_create_between(
            self.owner, self.merchant_without_store
        )
        self.client.force_login(self.merchant_without_store)
        response = self.client.post(
            reverse("chat:send_direct_attachment", args=[convo.pk]),
            {"content": "sneaky"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(DirectMessage.objects.count(), 0)


class EndedRelationshipHttpTests(TestCase):
    def setUp(self):
        self.niche = Niche.objects.create(name="General")
        self.store = Store.objects.create(name="Former Coworkers", niche=self.niche)
        self.owner = make_user("owner")
        self.helper = make_user("helper")
        Membership.objects.create(
            user=self.owner,
            store=self.store,
            role="owner",
            wage_type="percentage",
            wage=50,
        )
        self.membership = Membership.objects.create(
            user=self.helper, store=self.store, role="helper"
        )
        self.convo, _ = DirectConversation.objects.get_or_create_between(
            self.owner, self.helper
        )
        self.old = DirectMessage.objects.create(
            conversation=self.convo, sender=self.owner, content="old message"
        )
        self.client = Client()

    def test_send_after_membership_ends_returns_403_but_old_messages_stay_readable(self):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])

        self.client.force_login(self.helper)
        response = self.client.post(
            reverse("chat:send_direct_attachment", args=[self.convo.pk]),
            {"content": "should not send"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(DirectMessage.objects.count(), 1)

        response = self.client.get(
            reverse("chat:conversation_detail", args=[self.convo.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "old message")

    def test_send_returns_403_json_for_xhr_after_relationship_ends(self):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])
        self.client.force_login(self.helper)
        response = self.client.post(
            reverse("chat:send_direct_attachment", args=[self.convo.pk]),
            {"content": "should not send"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("error", response.json())
        self.assertEqual(DirectMessage.objects.count(), 1)

    def test_send_still_works_while_relationship_is_active(self):
        self.client.force_login(self.helper)
        response = self.client.post(
            reverse("chat:send_direct_attachment", args=[self.convo.pk]),
            {"content": "still here"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(DirectMessage.objects.count(), 2)


@override_settings(CHANNEL_LAYERS=IN_MEMORY_LAYER)
class EndedRelationshipWebsocketTests(TransactionTestCase):
    def setUp(self):
        self.niche = Niche.objects.create(name="General")
        self.store = Store.objects.create(name="Socket Store", niche=self.niche)
        self.owner = make_user("owner")
        self.helper = make_user("helper")
        Membership.objects.create(
            user=self.owner,
            store=self.store,
            role="owner",
            wage_type="percentage",
            wage=50,
        )
        self.membership = Membership.objects.create(
            user=self.helper, store=self.store, role="helper"
        )
        self.convo, _ = DirectConversation.objects.get_or_create_between(
            self.owner, self.helper
        )

    def _communicator(self, user):
        communicator = WebsocketCommunicator(
            URLRouter(websocket_urlpatterns), f"/ws/chat/{self.convo.id}/"
        )
        communicator.scope["user"] = user
        return communicator

    async def test_open_socket_gets_403_when_relationship_ends(self):
        communicator = self._communicator(self.helper)
        connected, _ = await communicator.connect()
        self.assertTrue(connected)

        await communicator.send_json_to({"type": "message", "content": "before"})
        response = await communicator.receive_json_from()
        self.assertEqual(response["type"], "message")
        self.assertEqual(response["message"]["content"], "before")

        await sync_to_async(Membership.objects.filter(pk=self.membership.pk).update)(
            is_active=False
        )
        await communicator.send_json_to({"type": "message", "content": "after"})
        error = await communicator.receive_json_from()
        self.assertEqual(error["type"], "error")
        self.assertEqual(error["code"], 403)
        close_event = await communicator.receive_output()
        self.assertEqual(close_event["type"], "websocket.close")
        self.assertEqual(close_event["code"], 4003)

        await communicator.disconnect()
        contents = await sync_to_async(
            lambda: list(DirectMessage.objects.values_list("content", flat=True))
        )()
        self.assertEqual(contents, ["before"])
