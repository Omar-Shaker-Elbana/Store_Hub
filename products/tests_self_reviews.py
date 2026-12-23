"""Store members can't review their own store's products."""

from decimal import Decimal

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from merchant_interface.models import Membership, Niche, Store
from orders.models import Order, OrderItem, StoreOrder
from shopper_interface.models import CartItem
from shopper_interface.recommendations import get_popular_products

from .models import SELF_REVIEW_ERROR, Category, Product, Review


class SelfReviewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.store = Store.objects.create(
            name="Mugs", niche=Niche.objects.create(name="Home")
        )
        self.product = Product.objects.create(
            name="Mug",
            store=self.store,
            category=Category.objects.create(name="Kitchen"),
            selling_price=Decimal("12.00"),
            current_stock=10,
        )
        self.shopper = User.objects.create_user("shopper", password="pass12345")
        self.url = reverse("view_product", args=[self.product.id])

    def member(self, role="owner"):
        user = User.objects.create_user(role, password="pass12345")
        self.join(user, self.store, role)
        return user

    def join(self, user, store, role):
        # Owners must be paid in profit percentage.
        wage_type = "percentage" if role == "owner" else "salary"
        Membership.objects.create(
            user=user, store=store, role=role, wage_type=wage_type
        )

    def buy(self, user):
        order = Order.objects.create(user=user)
        store_order = StoreOrder.objects.create(
            order=order, store=self.store, status="Delivered"
        )
        OrderItem.objects.create(
            store_order=store_order,
            product=self.product,
            quantity=1,
            price_at_purchase=Decimal("12.00"),
        )

    def post_review(self, user, stars=5):
        self.client.force_login(user)
        return self.client.post(
            self.url, {"submit_review_btn": "1", "stars": stars, "comment": "Nice"}
        )

    def test_no_member_of_any_role_can_review(self):
        for role in ("owner", "manager", "helper"):
            with self.subTest(role=role):
                user = self.member(role)
                self.buy(user)
                response = self.post_review(user)
                self.assertIn(
                    SELF_REVIEW_ERROR,
                    [str(m) for m in get_messages(response.wsgi_request)],
                )
                self.assertFalse(Review.objects.filter(user=user).exists())

    def test_member_sees_the_reason_instead_of_the_form(self):
        user = self.member()
        self.buy(user)
        self.client.force_login(user)
        response = self.client.get(self.url)
        self.assertContains(response, "You're a member of Mugs")
        self.assertNotContains(response, 'name="submit_review_btn"')

    def test_member_can_still_buy(self):
        self.client.force_login(self.member())
        self.client.post(self.url, {"add_to_cart_btn": "1"})
        self.assertEqual(CartItem.objects.get().product, self.product)

    def test_shopper_can_still_review_and_date_is_shown(self):
        self.buy(self.shopper)
        self.post_review(self.shopper, stars=4)
        review = Review.objects.get(user=self.shopper)
        response = self.client.get(self.url)
        self.assertContains(response, "1 review")
        self.assertContains(response, review.creation_date.strftime("%b %d, %Y"))

    def test_existing_review_is_hidden_once_the_author_joins(self):
        Review.objects.create(
            user=self.shopper, product=self.product, stars=5, comment="Before I joined"
        )
        self.assertContains(self.client.get(self.url), "Before I joined")
        self.join(self.shopper, self.store, "helper")
        response = self.client.get(self.url)
        self.assertNotContains(response, "Before I joined")
        self.assertContains(response, "0 reviews")
        self.assertEqual(Review.objects.count(), 1)  # hidden, not deleted

    def test_membership_elsewhere_does_not_matter(self):
        other = Store.objects.create(name="Other", niche=self.store.niche)
        self.join(self.shopper, other, "owner")
        self.buy(self.shopper)
        self.post_review(self.shopper)
        self.assertEqual(Review.objects.independent().count(), 1)

    def test_member_stars_do_not_count_towards_ranking(self):
        # One honest 1-star keeps the product out; a member's 5 must not lift it.
        Review.objects.create(user=self.shopper, product=self.product, stars=1)
        Review.objects.create(user=self.member(), product=self.product, stars=5)
        self.assertNotIn(self.product, get_popular_products())

    def test_only_member_reviews_counts_as_unrated(self):
        Review.objects.create(user=self.member(), product=self.product, stars=1)
        self.assertIn(self.product, get_popular_products())

    def test_model_validation_blocks_it_for_the_admin(self):
        review = Review(user=self.member(), product=self.product, stars=5)
        with self.assertRaises(ValidationError):
            review.full_clean()
