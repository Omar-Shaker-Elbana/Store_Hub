"""Issue 27: a missing warehouse must alert staff with the blocked orders and
self-heal as soon as an active warehouse exists."""

from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.urls import reverse

from notifications.models import Notification
from warehouse.models import Warehouse, WarehouseTask

from . import services
from .models import DeliveryMission
from .tests import DeliveryTestCase, make_user

User = get_user_model()


class MissingWarehouseAlertTests(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.staff_user = make_user("wh-staff-27")
        self.staff_user.is_superuser = True
        self.staff_user.is_staff = True
        self.staff_user.save()
        self.client.force_login(self.staff_user)

    def _ship_without_warehouse(self):
        Warehouse.objects.all().delete()
        order = self.new_order()
        so = self.add_store_order(order, status="Shipped", price=D("50.00"), qty=1)
        return order, so

    def test_missing_warehouse_notifies_staff_with_blocked_order_list(self):
        order, so = self._ship_without_warehouse()
        self.assertFalse(DeliveryMission.objects.filter(store_order=so).exists())
        notes = list(
            Notification.objects.filter(
                recipient=self.staff_user,
                message__startswith=services.WAREHOUSE_ALERT_PREFIX,
            ).values_list("message", "is_read")
        )
        self.assertEqual(len(notes), 1)
        message, is_read = notes[0]
        self.assertFalse(is_read)
        self.assertIn(f"#{order.pk}", message)
        self.assertIn(f"#{so.pk}", message)

        blocked = services.blocked_orders_without_warehouse()
        self.assertEqual([row["order"].pk for row in blocked], [order.pk])
        self.assertEqual(blocked[0]["stage"], "Store pickup to warehouse")

    def test_staff_dashboard_lists_blocked_orders(self):
        order, so = self._ship_without_warehouse()
        response = self.client.get(reverse("delivery:blocked_orders"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"#{order.pk}")
        self.assertContains(response, f"#{so.pk}")
        self.assertContains(response, services.WAREHOUSE_ALERT_PREFIX)
        self.assertContains(response, "Store pickup to warehouse")

        # Non-staff cannot see the staff alert page.
        self.client.force_login(self.shopper)
        self.assertEqual(
            self.client.get(reverse("delivery:blocked_orders")).status_code, 403
        )

    def test_adding_a_warehouse_creates_blocked_missions_and_clears_alert(self):
        order1, so1 = self._ship_without_warehouse()
        order2 = self.new_order()
        so2 = self.add_store_order(order2, status="Shipped", price=D("20.00"), qty=1)
        self.assertFalse(DeliveryMission.objects.exists())

        Warehouse.objects.create(
            name="Rescue Warehouse", address="New Industrial Zone",
            phone="0100009999", is_default=True, is_active=True,
        )
        self.assertEqual(DeliveryMission.objects.filter(kind="pickup").count(), 2)
        self.assertTrue(
            DeliveryMission.objects.filter(store_order=so1, kind="pickup").exists()
        )
        self.assertTrue(
            DeliveryMission.objects.filter(store_order=so2, kind="pickup").exists()
        )
        self.assertEqual(services.blocked_orders_without_warehouse(), [])
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.staff_user,
                message__startswith=services.WAREHOUSE_ALERT_PREFIX,
                is_read=False,
            ).exists()
        )

    def test_reactivating_a_warehouse_dispatches_and_clears_alert(self):
        self.warehouse.is_active = False
        self.warehouse.save()
        order = self.new_order()
        so = self.add_store_order(order, status="Shipped", price=D("50.00"), qty=1)
        self.assertIn(
            f"#{order.pk}", services.warehouse_blocked_alert_message() or ""
        )

        self.warehouse.is_active = True
        self.warehouse.save()
        self.assertTrue(
            DeliveryMission.objects.filter(store_order=so, kind="pickup").exists()
        )
        self.assertEqual(services.blocked_orders_without_warehouse(), [])
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.staff_user,
                message__startswith=services.WAREHOUSE_ALERT_PREFIX,
                is_read=False,
            ).exists()
        )

    def test_order_ready_for_packing_gets_task_when_warehouse_returns(self):
        Warehouse.objects.all().delete()
        order = self.new_order()
        self.add_store_order(order, status="At Warehouse", price=D("50.00"), qty=1)
        blocked = services.blocked_orders_without_warehouse()
        self.assertEqual([row["order"].pk for row in blocked], [order.pk])
        self.assertEqual(blocked[0]["stage"], "Warehouse packing / customer dropoff")
        self.assertFalse(WarehouseTask.objects.exists())

        Warehouse.objects.create(
            name="Packing Warehouse", address="Industrial Zone", is_default=True
        )
        self.assertTrue(WarehouseTask.objects.filter(order=order, status="open").exists())
        self.assertEqual(services.blocked_orders_without_warehouse(), [])
