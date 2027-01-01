"""Money is conserved and active owner shares always total 100%."""

from decimal import Decimal as D

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from delivery import services as delivery_services
from delivery.models import Warehouse
from merchant_interface.models import Membership, MembershipInvitation, Niche, Store
from orders.models import Order, OrderItem, StoreOrder
from payments import services
from payments.models import Account, OrderSettlement
from products.models import Category, Product


def make_user(name):
    user = User.objects.create_user(name, f"{name}@x.com", "pw")
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    return user


def total_money():
    return Account.objects.aggregate(total=Sum("balance"))["total"]


class ReviewFixTests(TestCase):
    def setUp(self):
        self.store = Store.objects.create(name="S", niche=Niche.objects.create(name="n"))
        self.category = Category.objects.create(name="c")

    def owner(self, user, share):
        return Membership.objects.create(
            user=user, store=self.store, role="owner", wage_type="percentage", wage=share
        )

    def active_shares(self):
        owners = Membership.objects.filter(store=self.store, role="owner", is_active=True)
        return owners.aggregate(total=Sum("wage"))["total"]

    def wallet_order(self, shopper):
        """A 130 order (100 goods + 30 delivery) paid fully from the wallet."""
        Account.objects.filter(pk=services.user_account(shopper).pk).update(balance=D("130"))
        order = Order.objects.create(
            user=shopper,
            total_price=D("130"),
            delivery_fee=D("30"),
            payment_type="cash",
            shipping_address="a",
        )
        store_order = StoreOrder.objects.create(order=order, store=self.store, subtotal=D("100"))
        product = Product.objects.create(
            name="p",
            category=self.category,
            store=self.store,
            selling_price=D("100"),
            current_stock=5,
        )
        OrderItem.objects.create(
            store_order=store_order, product=product, quantity=1, price_at_purchase=D("100")
        )
        services.apply_wallet_to_order(shopper, order)
        order.refresh_from_db()
        return order, store_order

    def test_wallet_money_is_conserved(self):
        order, store_order = self.wallet_order(make_user("shopper"))
        store_order.status = "Delivered"
        store_order.save()
        services.settle_order(order.pk)
        services.settle_order(order.pk)
        self.assertEqual(total_money(), D("130"))

    def test_failed_delivery_refunds_the_wallet(self):
        shopper = make_user("shopper")
        order, store_order = self.wallet_order(shopper)
        store_order.status = "At Warehouse"
        store_order.save()
        Warehouse.objects.create(name="w", address="a")
        courier = make_user("courier")
        courier.profile.is_delivery_person = True
        courier.profile.save()
        mission, _ = delivery_services.create_dropoff_mission(order)
        claim, _ = delivery_services.claim_mission(mission_id=mission.pk, user=courier)
        delivery_services.mark_picked_up(claim_id=claim.pk, user=courier)
        for _ in range(2):
            delivery_services.log_contact_attempt(claim_id=claim.pk, user=courier, method="call")
        _, error = delivery_services.fail_delivery(
            claim_id=claim.pk, user=courier, reason="unreachable"
        )
        self.assertIsNone(error)
        self.assertEqual(services.wallet_balance(shopper), D("130"))

    def test_shares_stay_at_100_after_two_removals(self):
        founder, second, third = make_user("a"), make_user("b"), make_user("c")
        self.owner(founder, 60)
        memberships = [self.owner(second, 20), self.owner(third, 20)]
        self.client.force_login(founder)
        for membership in memberships:
            self.client.post(reverse("remove_membership", args=[membership.pk]))
        self.assertEqual(self.active_shares(), D("100"))

    def test_removed_owner_invitation_is_dead(self):
        founder, partner, invitee = make_user("a"), make_user("b"), make_user("c")
        self.owner(founder, 60)
        membership = self.owner(partner, 40)
        invitation = MembershipInvitation.objects.create(
            inviter=partner,
            invitee_email=invitee.email,
            invitee=invitee,
            store=self.store,
            role="owner",
            wage_type="percentage",
            wage=D("30"),
        )
        self.client.force_login(founder)
        self.client.post(reverse("remove_membership", args=[membership.pk]))
        self.client.force_login(invitee)
        self.client.post(reverse("accept_invitation", args=[invitation.token]))
        self.assertEqual(self.active_shares(), D("100"))

    def test_repair_command_is_safe_to_run_twice(self):
        order, _ = self.wallet_order(make_user("shopper"))
        OrderSettlement.objects.create(
            order=order, gross_sales=D("100"), platform_fee=D("10"), shipping_fee=D("30")
        )
        shopper = make_user("shopper2")
        failed, _ = self.wallet_order(shopper)
        Order.objects.filter(pk=failed.pk).update(status="Delivery Failed")
        before = total_money()
        call_command("repair_wallet_orders", verbosity=0)
        call_command("repair_wallet_orders", verbosity=0)
        self.assertEqual(before - total_money(), D("130"))
        self.assertEqual(services.wallet_balance(shopper), D("130"))
