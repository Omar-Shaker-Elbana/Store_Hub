from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from orders.models import Order
from shopper_interface.models import Cart, CartItem

from . import services
from .models import (
    DeliveryClaim,
    DeliveryContactAttempt,
    DeliveryFailure,
)
from .tests import DeliveryTestCase, make_product, make_store, make_user, notes_for


class Issue16FailedDeliveryProofTests(DeliveryTestCase):
    def out_for_delivery(self):
        order, sos, dropoff = self.order_at_warehouse(1)
        claim = self.claim(dropoff, self.courier2)
        self.pick_up(claim, self.courier2)
        return order, sos, claim, dropoff

    def test_fail_delivery_requires_proof(self):
        order, sos, claim, dropoff = self.out_for_delivery()
        result, error = services.fail_delivery(
            claim_id=claim.pk, user=self.courier2, reason="refused", evidence="time"
        )
        self.assertIsNone(result)
        self.assertIn("proof", error.lower())
        claim.refresh_from_db()
        self.assertEqual(claim.status, "picked_up")
        self.assertFalse(DeliveryFailure.objects.exists())

    def test_time_proof_after_minimum_minutes(self):
        order, sos, claim, dropoff = self.out_for_delivery()
        DeliveryClaim.objects.filter(pk=claim.pk).update(
            picked_up_at=timezone.now() - timedelta(minutes=20)
        )
        result, error = services.fail_delivery(
            claim_id=claim.pk, user=self.courier2, reason="refused", evidence="time"
        )
        self.assertIsNone(error)
        failure = DeliveryFailure.objects.get(order=order)
        self.assertEqual(failure.evidence, "time")
        self.assertEqual(failure.dispute_status, "none")

    def test_contact_attempts_proof(self):
        order, sos, claim, dropoff = self.out_for_delivery()
        for method in ("call", "sms"):
            attempt, err = services.log_contact_attempt(
                claim_id=claim.pk, user=self.courier2, method=method, note="no answer"
            )
            self.assertIsNone(err)
        self.assertEqual(DeliveryContactAttempt.objects.filter(claim=claim).count(), 2)
        result, error = services.fail_delivery(
            claim_id=claim.pk,
            user=self.courier2,
            reason="unreachable",
            evidence="contact_attempts",
        )
        self.assertIsNone(error)
        failure = DeliveryFailure.objects.get(order=order)
        self.assertEqual(failure.evidence, "contact_attempts")
        self.assertEqual(DeliveryContactAttempt.objects.filter(failure=failure).count(), 2)

    def test_customer_confirmation_proof(self):
        order, sos, claim, dropoff = self.out_for_delivery()
        conf, err = services.confirm_failure(order_id=order.pk, user=self.shopper, note="I refused")
        self.assertIsNone(err)
        self.assertIsNotNone(conf)
        result, error = services.fail_delivery(
            claim_id=claim.pk,
            user=self.courier2,
            reason="refused",
            evidence="customer_confirmation",
        )
        self.assertIsNone(error)
        self.assertEqual(DeliveryFailure.objects.get(order=order).evidence, "customer_confirmation")

    def test_disputed_refusal_does_not_count_until_decided(self):
        order, sos, claim, dropoff = self.out_for_delivery()
        DeliveryClaim.objects.filter(pk=claim.pk).update(
            picked_up_at=timezone.now() - timedelta(minutes=20)
        )
        services.fail_delivery(claim_id=claim.pk, user=self.courier2, reason="refused")
        failure = DeliveryFailure.objects.get(order=order)
        self.assertEqual(services.recent_refusals(self.shopper), 1)
        disp, err = services.dispute_failure(order_id=order.pk, user=self.shopper, note="I was home")
        self.assertIsNone(err)
        failure.refresh_from_db()
        self.assertEqual(failure.dispute_status, "disputed")
        self.assertEqual(services.recent_refusals(self.shopper), 0)
        admin = make_user("admin1")
        admin.is_superuser = True
        admin.is_staff = True
        admin.save(update_fields=["is_superuser", "is_staff"])
        decided, err = services.decide_failure_dispute(
            failure_id=failure.pk, staff_user=admin, ruling="upheld", response="Courier proof is valid."
        )
        self.assertIsNone(err)
        self.assertEqual(services.recent_refusals(self.shopper), 1)
        self.assertTrue(any("upheld" in n.lower() for n in notes_for(self.shopper)))

    def test_overturned_dispute_does_not_count(self):
        order, sos, claim, dropoff = self.out_for_delivery()
        DeliveryClaim.objects.filter(pk=claim.pk).update(
            picked_up_at=timezone.now() - timedelta(minutes=20)
        )
        services.fail_delivery(claim_id=claim.pk, user=self.courier2, reason="refused")
        failure = DeliveryFailure.objects.get(order=order)
        services.dispute_failure(order_id=order.pk, user=self.shopper, note="Wrong person")
        admin = make_user("admin2")
        admin.is_superuser = True
        admin.is_staff = True
        admin.save(update_fields=["is_superuser", "is_staff"])
        services.decide_failure_dispute(
            failure_id=failure.pk, staff_user=admin, ruling="overturned", response="Courier evidence was insufficient."
        )
        self.assertEqual(services.recent_refusals(self.shopper), 0)

    def test_courier_failure_rate_flags_unusual(self):
        for i in range(4):
            order, sos, dropoff = self.order_at_warehouse(1)
            claim = self.claim(dropoff, self.courier2)
            self.pick_up(claim, self.courier2)
            if i < 2:
                DeliveryClaim.objects.filter(pk=claim.pk).update(
                    picked_up_at=timezone.now() - timedelta(minutes=20)
                )
                services.fail_delivery(claim_id=claim.pk, user=self.courier2, reason="unreachable")
            else:
                self.complete(claim, self.courier2)
        rows = services.courier_failure_rates()
        row = next(r for r in rows if r["courier"].pk == self.courier2.pk)
        self.assertEqual(row["attempted"], 4)
        self.assertEqual(row["failed"], 2)
        self.assertTrue(row["unusual"])


class Issue17OverduePickedUpTests(DeliveryTestCase):
    def test_reassign_picked_up_requires_parcel_location_and_staff(self):
        order, sos, dropoff = self.order_at_warehouse(1)
        claim = self.claim(dropoff, self.courier2)
        self.pick_up(claim, self.courier2)
        self.expire(claim)
        services.release_expired_claims()
        claim_obj, err = services.reassign_picked_up_claim(
            claim_id=claim.pk, staff_user=self.courier, parcel_location="warehouse shelf"
        )
        self.assertIsNone(claim_obj)
        self.assertIn("staff", err.lower())
        admin = make_user("admin_reassign")
        admin.is_staff = True
        admin.save(update_fields=["is_staff"])
        claim_obj, err = services.reassign_picked_up_claim(
            claim_id=claim.pk, staff_user=admin, parcel_location="x"
        )
        self.assertIsNone(claim_obj)
        self.assertIn("parcel", err.lower())

    def test_reassign_overdue_picked_up_to_pool(self):
        order, sos, dropoff = self.order_at_warehouse(1)
        claim = self.claim(dropoff, self.courier2)
        self.pick_up(claim, self.courier2)
        self.expire(claim)
        services.release_expired_claims()
        admin = make_user("admin_pool")
        admin.is_staff = True
        admin.save(update_fields=["is_staff"])
        old, err = services.reassign_picked_up_claim(
            claim_id=claim.pk, staff_user=admin, parcel_location="At Cairo warehouse desk"
        )
        self.assertIsNone(err)
        old.refresh_from_db()
        dropoff.refresh_from_db()
        self.assertEqual(old.status, "released")
        self.assertEqual(old.parcel_location, "At Cairo warehouse desk")
        self.assertEqual(dropoff.status, "open")
        self.assertEqual(dropoff.parcel_location, "At Cairo warehouse desk")
        self.assertTrue(any("reassigned" in n.lower() for n in notes_for(self.courier2)))

    def test_reassign_overdue_picked_up_directly_to_another_courier(self):
        order, sos, dropoff = self.order_at_warehouse(1)
        claim = self.claim(dropoff, self.courier2)
        self.pick_up(claim, self.courier2)
        self.expire(claim)
        services.release_expired_claims()
        admin = make_user("admin_assign")
        admin.is_staff = True
        admin.save(update_fields=["is_staff"])
        old, err = services.reassign_picked_up_claim(
            claim_id=claim.pk,
            staff_user=admin,
            parcel_location="With staff at hub",
            new_courier=self.courier,
        )
        self.assertIsNone(err)
        self.assertEqual(
            DeliveryClaim.objects.filter(mission=dropoff, status="claimed", courier=self.courier).count(),
            1,
        )
        self.assertTrue(any("assigned mission" in n.lower() for n in notes_for(self.courier)))


class Issue19PhonePrivacyTests(DeliveryTestCase):
    def test_checkout_requires_valid_phone_and_stores_it(self):
        self.client.force_login(self.shopper)
        store = make_store()
        product = make_product(store)
        product.current_stock = 5
        product.save(update_fields=["current_stock"])
        cart = Cart.objects.get(user=self.shopper)
        CartItem.objects.create(cart=cart, product=product, quantity=1)
        self.client.post(reverse("place_order"), {
            "shipping_address": "1 Nile St, Cairo",
            "customer_phone": "not-a-phone",
            "payment_type": "cash",
        })
        self.assertEqual(Order.objects.count(), 0)

        self.client.post(reverse("place_order"), {
            "shipping_address": "1 Nile St, Cairo",
            "customer_phone": "+201012345678",
            "payment_type": "cash",
        })
        order = Order.objects.get()
        self.assertEqual(order.customer_phone, "01012345678")

    def test_only_holding_courier_sees_phone(self):
        order, [so], dropoff = self.order_at_warehouse(1)
        order.customer_phone = "01099998888"
        order.save(update_fields=["customer_phone"])
        dropoff.customer_phone = "01099998888"
        dropoff.save(update_fields=["customer_phone"])

        claim = self.claim(dropoff, self.courier)
        self.client.force_login(self.courier)
        resp = self.client.get(reverse("delivery:claim_detail", args=[claim.pk]))
        self.assertContains(resp, "01099998888")
        self.assertContains(resp, "visible only to you")

        self.client.force_login(self.courier2)
        resp = self.client.get(reverse("delivery:claim_detail", args=[claim.pk]))
        self.assertEqual(resp.status_code, 302)

        staff = make_user("staff_viewer")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        self.client.force_login(staff)
        resp = self.client.get(reverse("delivery:claim_detail", args=[claim.pk]))
        self.assertNotContains(resp, "01099998888")
        self.assertNotContains(resp, "Customer phone (visible only to you")

    def test_work_pool_does_not_expose_phone(self):
        order, [so], dropoff = self.order_at_warehouse(1)
        dropoff.customer_phone = "01099998888"
        dropoff.save(update_fields=["customer_phone"])
        self.client.force_login(self.courier)
        resp = self.client.get(reverse("delivery:work_pool"))
        self.assertNotContains(resp, "01099998888")
