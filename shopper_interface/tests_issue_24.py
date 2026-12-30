"""Issue 24: inactive products and products of disabled stores must never be
shown or added by shoppers — including results served from cache."""

from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from merchant_interface.models import Niche, Store
from orders.models import Order, OrderItem, StoreOrder
from products.models import Category, Product
from shopper_interface import recommendations as recs
from shopper_interface import search
from shopper_interface.models import (Cart, CartItem, Interaction, Wishlist,
                                       WishlistItem)

User = get_user_model()


class Issue24ShopperVisibilityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="shopper24", email="shopper24@example.com", password="pass12345"
        )
        self.niche = Niche.objects.create(name="Gadgets")
        self.store = Store.objects.create(name="Open Store", niche=self.niche)
        self.closed = Store.objects.create(
            name="Closed Store", niche=self.niche, enabled=False
        )
        self.category = Category.objects.create(name="Issue24 Category")
        self.good = Product.objects.create(
            name="Lamp", category=self.category, store=self.store,
            selling_price=D("10.00"), current_stock=10, sold=5,
        )
        self.inactive = Product.objects.create(
            name="Lamp Inactive", category=self.category, store=self.store,
            selling_price=D("10.00"), current_stock=10, sold=100, is_active=False,
        )
        self.closed_store_product = Product.objects.create(
            name="Lamp Closed", category=self.category, store=self.closed,
            selling_price=D("10.00"), current_stock=10, sold=99,
        )
        self.client.force_login(self.user)
        self.cart = Cart.objects.get(user=self.user)
        self.wishlist = Wishlist.objects.create(user=self.user)

    def tearDown(self):
        cache.clear()

    def test_product_available_manager_excludes_inactive_and_closed_stores(self):
        ids = set(Product.available.values_list("id", flat=True))
        self.assertEqual(ids, {self.good.pk})
        self.assertNotIn(self.inactive.pk, ids)
        self.assertNotIn(self.closed_store_product.pk, ids)

    def test_search_and_cached_search_exclude_unavailable_products(self):
        first = search.search_catalog("lamp", page=1)
        names = [r["object"].name for r in first["results"] if r["type"] == "product"]
        self.assertEqual(names, ["Lamp"])
        # Even if a stale cache still holds the unavailable product ids,
        # _reorder_mixed filters them out on read.
        cache.set("search_lamp", [("product", self.inactive.pk), ("product", self.good.pk),
                                  ("product", self.closed_store_product.pk)], 60)
        cached = search.search_catalog("lamp", page=1)
        names = [r["object"].name for r in cached["results"] if r["type"] == "product"]
        self.assertEqual(names, ["Lamp"])

    def test_popular_and_all_recommendation_queries_exclude_unavailable(self):
        # Give the unavailable products high sales/ratings so they would rank first.
        hidden = {self.inactive.pk, self.closed_store_product.pk}
        self.assertEqual([p.pk for p in recs.get_popular_products()], [self.good.pk])
        self.assertEqual(
            [p.pk for p in recs.get_popular_products(category=self.category)],
            [self.good.pk],
        )
        self.assertTrue(
            hidden.isdisjoint(p.pk for p in recs.get_related_products(self.good))
        )
        self.assertTrue(
            hidden.isdisjoint(p.pk for p in recs.get_frequently_bought_together(self.good))
        )
        feed = recs.get_home_feed_page(self.user, page=1)
        self.assertEqual([p.pk for p in feed["products"]], [self.good.pk])
        self.assertEqual([s.pk for s in recs.get_recommended_stores(self.user)], [self.store.pk])

        # Stale cached ids must still be filtered on read.
        cache.set(
            f"popular_{self.category.id}_10",
            [self.inactive.pk, self.closed_store_product.pk, self.good.pk], 60,
        )
        self.assertEqual(
            [p.pk for p in recs.get_popular_products(limit=10, category=self.category)],
            [self.good.pk],
        )
        cache.set(
            f"home_feed_ids_{self.user.id}",
            [self.inactive.pk, self.closed_store_product.pk, self.good.pk], 60,
        )
        self.assertEqual(
            [p.pk for p in recs.get_home_feed_page(self.user, page=1)["products"]],
            [self.good.pk],
        )
        cache.set(
            f"recommended_stores_{self.user.id}_5",
            [self.closed.pk, self.store.pk], 60,
        )
        self.assertEqual(
            [s.pk for s in recs.get_recommended_stores(self.user, limit=5)],
            [self.store.pk],
        )

    def test_personalized_recommendations_exclude_unavailable_candidates(self):
        extra = Product.objects.create(
            name="Lamp Plus", category=self.category, store=self.store,
            selling_price=D("12.00"), current_stock=10, sold=2,
        )
        unseen = Product.objects.create(
            name="Lamp Unseen", category=self.category, store=self.store,
            selling_price=D("14.00"), current_stock=10, sold=1,
        )
        Interaction.objects.create(
            user=self.user, product=self.good, action="view", weight=1
        )
        Interaction.objects.create(
            user=self.user, product=self.inactive, action="view", weight=1
        )
        Interaction.objects.create(
            user=self.user, product=extra, action="view", weight=1
        )
        rec_ids = [p.pk for p in recs.get_recommendations_for_user(self.user, limit=10)]
        self.assertIn(unseen.pk, rec_ids)
        self.assertNotIn(self.inactive.pk, rec_ids)
        self.assertNotIn(self.closed_store_product.pk, rec_ids)

    def test_product_page_refuses_inactive_and_closed_store_products(self):
        for product in (self.inactive, self.closed_store_product):
            response = self.client.get(
                reverse("view_product", args=[product.pk]), follow=True
            )
            self.assertEqual(response.redirect_chain[0][0], "/")
            messages = [str(m) for m in response.context["messages"]]
            self.assertTrue(any("no longer available" in m for m in messages))

    def test_quick_add_to_cart_and_wishlist_refuse_unavailable_products(self):
        for product in (self.inactive, self.closed_store_product):
            response = self.client.post(
                reverse("shopper_interface:quick_add_to_cart", args=[product.pk])
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn("no longer available", response.json()["error"])
            self.assertFalse(CartItem.objects.filter(product=product).exists())

            response = self.client.post(
                reverse("shopper_interface:quick_add_to_wishlist", args=[product.pk])
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn("no longer available", response.json()["error"])
            self.assertFalse(WishlistItem.objects.filter(product=product).exists())

    def test_update_cart_item_refuses_unavailable_product(self):
        item = CartItem.objects.create(cart=self.cart, product=self.closed_store_product)
        response = self.client.post(
            reverse("shopper_interface:update_cart_item", args=[item.pk]),
            {"quantity": 1},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("no longer available", response.json()["error"])
        item.refresh_from_db()
        self.assertEqual(item.quantity, 1)

    def test_cart_and_wishlist_pages_remove_unavailable_items_with_message(self):
        CartItem.objects.create(cart=self.cart, product=self.closed_store_product)
        WishlistItem.objects.create(wishlist=self.wishlist, product=self.inactive)
        response = self.client.get(reverse("shopper_interface:cart"))
        messages = [str(m) for m in response.context["messages"]]
        self.assertTrue(any("no longer available" in m for m in messages))
        self.assertFalse(CartItem.objects.filter(cart=self.cart).exists())

        response = self.client.get(reverse("shopper_interface:wishlist"))
        messages = [str(m) for m in response.context["messages"]]
        self.assertTrue(any("no longer available" in m for m in messages))
        self.assertFalse(WishlistItem.objects.filter(wishlist=self.wishlist).exists())

    def test_frequently_bought_together_suggestions_are_available_only(self):
        extra = Product.objects.create(
            name="Lamp Bundle", category=self.category, store=self.store,
            selling_price=D("12.00"), current_stock=10,
        )
        order = Order.objects.create(user=self.user, total_price=D("30.00"))
        so = StoreOrder.objects.create(order=order, store=self.store)
        OrderItem.objects.create(
            store_order=so, product=self.good, quantity=1, price_at_purchase=D("10.00")
        )
        for product in (self.inactive, self.closed_store_product, extra):
            OrderItem.objects.create(
                store_order=so, product=product, quantity=1,
                price_at_purchase=D("10.00"),
            )
        self.assertEqual(
            [p.pk for p in recs.get_frequently_bought_together(self.good)],
            [extra.pk],
        )
        # Stale cached ids must also be filtered on read.
        cache.set(
            f"fbt_{self.good.pk}_5",
            [self.inactive.pk, self.closed_store_product.pk, extra.pk], 60,
        )
        self.assertEqual(
            [p.pk for p in recs.get_frequently_bought_together(self.good)],
            [extra.pk],
        )
