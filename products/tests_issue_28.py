"""Issue 28: editing a product must never undo sales made while the edit form
was open. Stock edits are applied as adjustments on the live row, and stale
forms with no baseline are rejected."""

from django.urls import reverse

from products.models import Product

from .tests import ProductsTestBase


class UpdateProductStockSafetyTests(ProductsTestBase):
    def setUp(self):
        self.url = reverse("update_product", args=[self.product.pk])
        self.login_owner()
        self.product.refresh_from_db()

    def _post(self, *, baseline=None, stock=None, name="Updated Name"):
        data = {
            "Update_Product_btn": "1",
            "name": name,
            "description": "A solid business laptop",
            "category": self.category.pk,
            "manufacturing_price": "500.00",
            "selling_price": "899.99",
        }
        if baseline is not None:
            data["original_current_stock"] = baseline
        if stock is not None:
            data["current_stock"] = stock
        return self.client.post(self.url, data=data, follow=True)

    def test_update_form_carries_the_stock_baseline(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'name="original_current_stock" value="{self.product.current_stock}"',
        )

    def test_sale_while_form_is_open_is_not_undone_by_unchanged_stock(self):
        baseline = self.product.current_stock  # 10, as shown on the edit page
        Product.objects.filter(pk=self.product.pk).update(current_stock=7)  # 3 sold

        response = self._post(baseline=baseline, stock=baseline)
        self.assertRedirects(
            response, f"/products/view_product/{self.product.pk}/"
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 7)
        self.assertEqual(self.product.name, "Updated Name")

    def test_stock_increase_is_applied_as_an_adjustment_over_sales(self):
        baseline = self.product.current_stock  # 10
        Product.objects.filter(pk=self.product.pk).update(current_stock=7)  # 3 sold

        self._post(baseline=baseline, stock=12)  # merchant wanted +2 units
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 9)  # 7 + (12 - 10)

    def test_stock_decrease_is_applied_as_an_adjustment_over_sales(self):
        baseline = self.product.current_stock  # 10
        Product.objects.filter(pk=self.product.pk).update(current_stock=7)  # 3 sold

        self._post(baseline=baseline, stock=8)  # merchant wanted -2 units
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 5)  # 7 + (8 - 10)

    def test_stale_form_without_baseline_is_rejected_instead_of_clobbering(self):
        Product.objects.filter(pk=self.product.pk).update(current_stock=7)
        response = self._post(stock=10)  # stale absolute value, no baseline
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Stock changed while you were editing")
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 7)
        self.assertEqual(self.product.name, "ThinkPad X1")

    def test_omitting_stock_keeps_live_stock(self):
        Product.objects.filter(pk=self.product.pk).update(current_stock=4)
        self._post(stock=None)
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 4)

    def test_adjustment_cannot_make_stock_negative(self):
        baseline = self.product.current_stock  # 10
        Product.objects.filter(pk=self.product.pk).update(current_stock=2)

        response = self._post(baseline=baseline, stock=5)  # delta -5 -> -3
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "fewer than 0 units")
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 2)
