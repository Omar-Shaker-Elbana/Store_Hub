from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render

from delivery.models import StorePickupLocation
from delivery.services import cod_block_message
from merchant_interface.models import Membership, Store
from notifications.models import Notification
from payments.rates import delivery_fee, free_delivery_gap
from products.models import Product
from shopper_interface.models import Cart, CartItem

from . import forms
from .forms import StoreOrderStatusForm
from .models import Order, OrderItem, StoreOrder
from .services import DELIVERY_FEE_REFUND_RULE, DELIVERY_FEE_RULE, WALLET_CHECKOUT_RULE


@login_required
def manage_store_orders(request, store_id):
    store = Store.objects.filter(id=store_id).first()
    if not store:
        messages.error(request, "Store not found.")
        return redirect("create_store")

    user_membership = Membership.objects.filter(user=request.user, store=store, is_active=True).first()
    if not user_membership:
        messages.error(request, "You do not have permission to view this store.")
        return redirect("create_store")

    can_manage = user_membership.role in ("owner", "manager")

    store_order_list = (
        StoreOrder.objects.filter(store=store)
        .select_related("order", "order__user", "delivery_person")
        .prefetch_related("items__product")
        .order_by("-order__created_at")
    )
    paginator = Paginator(store_order_list, 12)
    page_number = request.GET.get("page", 1)
    store_orders = paginator.get_page(page_number)

    if request.method == "POST":
        if not can_manage:
            messages.error(
                request, "You do not have permission to update orders for this store."
            )
            return redirect("manage_store_orders", store_id=store.id)

        store_order_id = request.POST.get("store_order_id")
        store_order = StoreOrder.objects.filter(id=store_order_id, store=store).first()
        if not store_order:
            messages.error(request, "Order not found.")
            return redirect("manage_store_orders", store_id=store.id)

        previous_status = store_order.status
        form = StoreOrderStatusForm(request.POST, instance=store_order)

        if form.is_valid():
            with transaction.atomic():
                # Cancellation restock, shopper notice, order-total recalculation
                # and delivery/packing task updates all run through orders.signals
                # (shared with Django admin), so pass the sender along.
                store_order._cancellation_sender = request.user
                updated_store_order = form.save()

                if (
                    updated_store_order.status != previous_status
                    and updated_store_order.status != "Cancelled"
                ):
                    Notification.objects.create(
                        recipient=updated_store_order.order.user,
                        sender=request.user,
                        message=(
                            f"Your order from {store.name} is now "
                            f"{updated_store_order.status}."
                        ),
                    )
                missing_pickup = (
                    updated_store_order.status == "Shipped"
                    and not StorePickupLocation.objects.filter(store=store)
                    .exclude(address="")
                    .exists()
                )
            if missing_pickup:
                messages.warning(
                    request,
                    "Order marked Shipped, but no pickup address is on file, so no "
                    "courier mission was dispatched. Add a pickup address and phone "
                    "in Edit Store before shipping orders.",
                )
            else:
                messages.success(request, "Order status updated!")
        else:
            for error in form.errors.values():
                messages.error(request, error.as_text())

        return redirect("manage_store_orders", store_id=store.id)

    context = {
        "store": store,
        "user_membership": user_membership,
        "can_manage": can_manage,
        "store_orders": store_orders,
        "delivery_fee_rule": DELIVERY_FEE_RULE,
    }
    return render(request, "merchant_interface/manage_store_orders.html", context)


@login_required
def checkout_view(request):
    """Review + shipping/payment form. Order creation itself happens in Place_Order_View on submit."""
    current_cart = Cart.objects.filter(user=request.user).first()
    items = list(
        CartItem.objects.select_related("product", "product__store").filter(
            cart=current_cart
        )
        if current_cart
        else CartItem.objects.none()
    )

    if not items:
        messages.error(request, "Your cart is empty!")
        return redirect("shopper_interface:cart")

    subtotal = Decimal("0.00")
    for item in items:
        price = item.product.effective_price if item.product else None
        if price is None or price < 0:
            messages.error(
                request,
                f"{getattr(item.product, 'name', 'An item')} has no valid price.",
            )
            return redirect("shopper_interface:cart")
        subtotal += (item.quantity or 0) * price

    order_form = forms.OrderForm()

    # Flat delivery fee, free above a minimum (see payments/rates.py).
    fee = delivery_fee(subtotal)
    from payments import services as payments_services

    wallet_balance = payments_services.wallet_balance(request.user)
    wallet_applied = min(wallet_balance, subtotal + fee)

    return render(
        request,
        "orders/checkout.html",
        {
            "items": items,
            "subtotal": subtotal,
            "shipping_fee": fee,
            "free_delivery_gap": free_delivery_gap(subtotal),
            "total": subtotal + fee,
            "order_form": order_form,
            "cod_blocked": cod_block_message(request.user),
            "wallet_balance": wallet_balance,
            "wallet_applied": wallet_applied,
            "cash_due": subtotal + fee - wallet_applied,
            "delivery_fee_refund_rule": DELIVERY_FEE_REFUND_RULE,
            "wallet_checkout_rule": WALLET_CHECKOUT_RULE,
        },
    )


@login_required
@transaction.atomic
def Place_Order_View(request):
    current_cart = Cart.objects.filter(user=request.user).first()
    items = list(
        CartItem.objects.select_related("product", "product__store").filter(
            cart=current_cart
        )
        if current_cart
        else CartItem.objects.none()
    )

    if not items:
        messages.error(request, "Your cart is empty!")
        return redirect("shopper_interface:cart")

    order_form = forms.OrderForm(request.POST)
    if not order_form.is_valid():
        for error in order_form.errors.values():
            messages.error(request, error.as_text())
        return redirect("shopper_interface:cart")

    if order_form.cleaned_data["payment_type"] == "cash":
        blocked = cod_block_message(request.user)
        if blocked:
            messages.error(request, blocked)
            return redirect("checkout")

    # Lock every involved product row up front. Two concurrent checkouts on
    # the last unit will now serialize here instead of both passing the
    # stock check (bug #2).
    product_ids = sorted({item.product_id for item in items})
    locked_products = Product.objects.select_for_update().in_bulk(product_ids)

    for item in items:
        quantity = item.quantity or 0
        if quantity < 1:
            messages.error(request, "Your cart contains an invalid quantity. Please review your cart.")
            return redirect("shopper_interface:cart")
        product = locked_products.get(item.product_id)
        if product is None or not product.is_active or not product.store.enabled:
            name = getattr(product, "name", "An item")
            messages.error(request, f"{name} is no longer available.")
            return redirect("shopper_interface:cart")
        if (product.current_stock or 0) <= 0:
            messages.error(request, f"{product.name} is out of stock.")
            return redirect("shopper_interface:cart")
        if product.current_stock < quantity:
            messages.error(
                request, f"{product.name} has only {product.current_stock} in stock!"
            )
            return redirect("shopper_interface:cart")

    # Priced from the same current prices the order lines are saved with (not
    # the cart's cached total), so the fee and the cash collected always agree.
    # A product with no usable price must never reach arithmetic here (25).
    subtotal = Decimal("0.00")
    for item in items:
        price = locked_products[item.product_id].effective_price
        if price is None or price < 0:
            messages.error(
                request, f"{locked_products[item.product_id].name} has no valid price."
            )
            return redirect("shopper_interface:cart")
        subtotal += price * (item.quantity or 0)
    if not items:
        messages.error(request, "Your cart is empty or contains unavailable items.")
        return redirect("shopper_interface:cart")
    fee = delivery_fee(subtotal)

    order_data = {
        key: value
        for key, value in order_form.cleaned_data.items()
        if key != "use_wallet"
    }
    current_order = Order.objects.create(
        user=request.user,
        total_price=subtotal + fee,
        delivery_fee=fee,
        **order_data,
    )
    if order_form.cleaned_data.get("use_wallet"):
        from payments import services as payments_services

        payments_services.apply_wallet_to_order(request.user, current_order)
        current_order.refresh_from_db()

    # Fan the cart out into one StoreOrder per merchant, so each store can
    # later update its own fulfillment status independently.
    store_orders = {}
    for item in items:
        product = locked_products[item.product_id]
        store_order = store_orders.get(product.store_id)
        if store_order is None:
            store_order = StoreOrder.objects.create(
                order=current_order, store=product.store
            )
            store_orders[product.store_id] = store_order

        price = product.effective_price
        quantity = item.quantity
        OrderItem.objects.create(
            store_order=store_order,
            product=product,
            quantity=quantity,
            price_at_purchase=price,
        )
        product.current_stock -= quantity
        product.sold = (product.sold or 0) + quantity
        product.save()

    for store_order in store_orders.values():
        store_order.subtotal = sum(
            oi.price_at_purchase * oi.quantity for oi in store_order.items.all()
        )
        store_order.save()

    CartItem.objects.filter(cart=current_cart).delete()
    current_cart.total_price = 0
    current_cart.save()

    messages.success(request, "Order placed successfully!")
    return redirect("shopper_interface:cart")


@login_required
def orders_history(request):
    """List all past orders for the logged-in user, most recent first."""
    orders = Order.objects.filter(user=request.user).prefetch_related(
        "store_orders__items__product", "store_orders__store"
    )

    paginator = Paginator(orders, 10)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    return render(
        request,
        "orders/orders_history.html",
        {
            "page_obj": page_obj,
        },
    )


@login_required
def past_order(request, order_id):
    """Show a single past order, scoped to the requesting user so nobody
    can view another user's order by guessing an id."""
    order = get_object_or_404(
        Order.objects.prefetch_related(
            "store_orders__items__product",
            "store_orders__store",
            "store_orders__delivery_person",
        ),
        pk=order_id,
        user=request.user,
    )

    from payments.rates import RETURN_PICKUP_CHARGE, RETURN_REDELIVERY_FEE
    from returns import services as returns_services
    from returns.models import APPEAL_WINDOW, ReturnRequest

    window_closed = returns_services.window_closed(order)
    store_orders = list(order.store_orders.all())
    for store_order in store_orders:
        store_order.lines = list(store_order.items.all())
        for item in store_order.lines:
            item.returnable = (
                returns_services.returnable_quantity(item)
                if store_order.status == "Delivered" and not window_closed
                else 0
            )
            item.filed = list(item.returns.exclude(status="cancelled"))

    return render(
        request,
        "orders/past_order.html",
        {
            "order": order,
            "store_orders": store_orders,
            "window_closed": window_closed,
            "pickup_charge": RETURN_PICKUP_CHARGE,
            "redelivery_fee": RETURN_REDELIVERY_FEE,
            "both_trips": RETURN_PICKUP_CHARGE + RETURN_REDELIVERY_FEE,
            "appeal_days": APPEAL_WINDOW.days,
            "return_reasons": ReturnRequest.REASON_CHOICES,
            "fault_reasons": ReturnRequest.SELLER_FAULT_REASONS,
        },
    )
