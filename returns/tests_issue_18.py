from datetime import timedelta
from decimal import Decimal as D

from django.utils import timezone

from delivery.models import DeliveryClaim, DeliveryMission
from delivery import services as delivery_services
from payments.models import LedgerEntry
from returns.models import ReturnDeliveryFailure

from .tests import ReturnsTestCase


class Issue18ReturnFailureTests(ReturnsTestCase):
    def test_failed_return_pickup_reschedules_then_cancels(self):
        order, so, item = self.delivered()
        ret = self.file(item, 1)
        claim = self.claim(self.pickup_mission(ret), self.courier)
        self.pick_up(claim, self.courier)

        # first failure -> reschedule
        DeliveryClaim.objects.filter(pk=claim.pk).update(
            picked_up_at=timezone.now() - timedelta(hours=1)
        )
        failed, err = delivery_services.report_return_failure(
            claim_id=claim.pk, user=self.courier, reason="unreachable"
        )
        self.assertIsNone(err)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "requested")
        self.assertEqual(ret.pickup_reschedules, 1)
        failure = ReturnDeliveryFailure.objects.get(return_request=ret)
        self.assertTrue(failure.rescheduled)
        new_mission = DeliveryMission.objects.get(
            kind="return_pickup", return_request=ret, status="open"
        )
        self.assertIsNotNone(new_mission.available_at)
        self.assertTrue(
            LedgerEntry.objects.filter(
                account__user=self.courier,
                ref=f"delivery_claim:{claim.pk}",
                kind="delivery_trip",
            ).exists()
        )

        # second failure -> reschedule (after the delay window)
        DeliveryMission.objects.filter(pk=new_mission.pk).update(available_at=None)
        claim2 = self.claim(new_mission, self.courier2)
        self.pick_up(claim2, self.courier2)
        result2, err = delivery_services.report_return_failure(
            claim_id=claim2.pk, user=self.courier2, reason="unreachable"
        )
        self.assertIsNone(err)
        ret.refresh_from_db()
        self.assertEqual(ret.pickup_reschedules, 2)
        missions2 = list(DeliveryMission.objects.filter(return_request=ret, kind='return_pickup').values('id','status'))
        self.assertEqual([m['status'] for m in missions2], ['failed','failed','open'], missions2)
        new_mission2 = DeliveryMission.objects.get(
            kind="return_pickup", return_request=ret, status="open"
        )

        # third failure -> cancelled (limit reached, after delay window)
        DeliveryMission.objects.filter(pk=new_mission2.pk).update(available_at=None)
        claim3 = self.claim(new_mission2, self.courier)
        self.pick_up(claim3, self.courier)
        _, err = delivery_services.report_return_failure(
            claim_id=claim3.pk, user=self.courier, reason="refused_handover"
        )
        self.assertIsNone(err)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "cancelled")
        self.assertIsNotNone(ret.completed_at)
        self.assertEqual(ReturnDeliveryFailure.objects.filter(return_request=ret).count(), 3)
        self.assertFalse(
            DeliveryMission.objects.filter(
                kind="return_pickup", return_request=ret, status="open"
            ).exists()
        )

    def test_failed_redelivery_goes_back_to_store_and_waives_fee(self):
        ret, item, so = self.received()
        user = self.make_staff(ret.store)
        inspection_claim = self.claim_inspection(ret, user)
        result, error = delivery_services.services if False else (None, None)
        # reject + waive appeal opens dropoff
        from returns import services as return_services

        result, error = return_services.finish_inspection(
            claim_id=inspection_claim.pk, user=user, accepted=False, note="Damaged"
        )
        self.assertIsNone(error)
        _, error = return_services.waive_appeal(return_id=ret.pk, user=ret.customer)
        self.assertIsNone(error)
        ret.refresh_from_db()
        dropoff = self.dropoff_mission(ret)
        claim = self.claim(dropoff, self.courier)
        self.pick_up(claim, self.courier)

        # give the redelivery a fee to prove it is waived
        ret.redelivery_fee = D("15.00")
        ret.save(update_fields=["redelivery_fee"])
        claim.mission.cod_amount = D("15.00")
        claim.mission.save(update_fields=["cod_amount"])

        _, err = delivery_services.report_return_failure(
            claim_id=claim.pk, user=self.courier, reason="unreachable"
        )
        self.assertIsNone(err)
        ret.refresh_from_db()
        self.assertEqual(ret.redelivery_fee, D("0.00"))
        failure = ReturnDeliveryFailure.objects.get(return_request=ret, kind="return_dropoff")
        self.assertEqual(failure.fee_waived, D("15.00"))

        back_mission = DeliveryMission.objects.get(kind="return_to_store", return_request=ret)
        back_claim = DeliveryClaim.objects.get(mission=back_mission)
        self.assertEqual(back_claim.status, "picked_up")
        self.assertEqual(back_claim.courier_id, self.courier.id)
        self.assertTrue(
            LedgerEntry.objects.filter(
                account__user=self.courier,
                ref=f"delivery_claim:{claim.pk}",
                kind="delivery_trip",
            ).exists()
        )

        self.complete(back_claim, self.courier)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "returned_to_store")
        self.assertIsNotNone(ret.completed_at)
        self.assertFalse(
            LedgerEntry.objects.filter(ref=f"return:{ret.pk}", kind="refund").exists()
        )

    def dropoff_mission(self, ret):
        return DeliveryMission.objects.exclude(status="cancelled").get(
            return_request=ret, kind="return_dropoff"
        )
