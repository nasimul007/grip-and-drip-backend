import json

from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404
from rest_framework import generics, serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.throttling import SimpleRateThrottle
from apps.products.models import Product, ProductVariant
from . import meta_capi
from .pricing import available_stock, cart_line_image, unit_price
from .models import (
    Cart, CartItem, Order, OrderItem, ShippingAddress, ShippingRate,
)
from .serializers import (
    CartSerializer, CartAddSerializer, CartItemUpdateSerializer,
    ShippingRateSerializer, OrderCreateSerializer,
    OrderListSerializer, OrderDetailSerializer,
    OrderTrackSerializer, OrderTrackRequestSerializer,
)


class GuestOrderThrottle(SimpleRateThrottle):
    scope = "guest_order"

    def get_cache_key(self, request, view):
        if request.user.is_authenticated:
            return None
        ip = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ip}


class CartView(generics.RetrieveAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = CartSerializer

    def get_object(self):
        cart, _ = Cart.objects.get_or_create(user=self.request.user)
        return cart


def _cart_response(cart, status_code=status.HTTP_200_OK, warning=None):
    data = dict(CartSerializer(cart).data)
    if warning:
        data["warning"] = warning
    return Response(data, status=status_code)


# Unconfirmed orders one phone number may have open at a time. Each one holds
# stock, so this stops a single person from emptying the shelves with fake
# cash-on-delivery orders.
MAX_PENDING_ORDERS_PER_PHONE = 3


def _variant_required(product, variant):
    """Error message when a product sold in variants is ordered without one."""
    if variant is None and product.variants.filter(is_active=True).exists():
        return f"Choose an option for '{product.name}'."
    return None


def _cap_to_stock(product, variant, wanted):
    """Return (quantity, warning); quantity is None when nothing is available."""
    available = available_stock(product, variant)
    if available <= 0:
        return None, f"'{product.name}' is out of stock."
    if wanted > available:
        return available, f"Only {available} available for '{product.name}'."
    return wanted, None


class CartAddItemView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        serializer = CartAddSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        product = get_object_or_404(
            Product,
            id=serializer.validated_data["product_id"],
            is_active=True,
            soft_deleted=False,
        )
        variant = None
        variant_id = serializer.validated_data.get("variant_id")
        if variant_id:
            variant = get_object_or_404(
                ProductVariant, id=variant_id, product=product, is_active=True
            )
        error = _variant_required(product, variant)
        if error:
            return Response({"detail": error}, status=status.HTTP_400_BAD_REQUEST)

        cart, _ = Cart.objects.get_or_create(user=request.user)
        with transaction.atomic():
            cart_item = CartItem.objects.filter(
                cart=cart, product=product, variant=variant
            ).first()
            existing = cart_item.quantity if cart_item else 0
            quantity, warning = _cap_to_stock(
                product, variant, existing + serializer.validated_data["quantity"]
            )
            if quantity is None:
                return Response({"detail": warning}, status=status.HTTP_400_BAD_REQUEST)
            if cart_item:
                cart_item.quantity = quantity
                cart_item.save()
            else:
                CartItem.objects.create(
                    cart=cart, product=product, variant=variant, quantity=quantity
                )

        return _cart_response(cart, warning=warning)


class CartItemUpdateView(APIView):
    permission_classes = (IsAuthenticated,)

    def patch(self, request, item_id):
        cart = get_object_or_404(Cart, user=request.user)
        cart_item = get_object_or_404(CartItem, id=item_id, cart=cart)

        serializer = CartItemUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        quantity, warning = _cap_to_stock(
            cart_item.product, cart_item.variant, serializer.validated_data["quantity"]
        )
        if quantity is None:
            return Response({"detail": warning}, status=status.HTTP_400_BAD_REQUEST)
        cart_item.quantity = quantity
        cart_item.save()

        return _cart_response(cart, warning=warning)

    def delete(self, request, item_id):
        cart = get_object_or_404(Cart, user=request.user)
        get_object_or_404(CartItem, id=item_id, cart=cart).delete()
        return _cart_response(cart)


class CartItemRemoveView(APIView):
    permission_classes = (IsAuthenticated,)

    def delete(self, request, item_id):
        cart = get_object_or_404(Cart, user=request.user)
        get_object_or_404(CartItem, id=item_id, cart=cart).delete()
        return _cart_response(cart)


class CartClearView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        cart = get_object_or_404(Cart, user=request.user)
        cart.items.all().delete()
        return Response(CartSerializer(cart).data, status=status.HTTP_200_OK)


class ShippingRateListView(generics.ListAPIView):
    permission_classes = (AllowAny,)
    queryset = ShippingRate.objects.filter(is_active=True)
    serializer_class = ShippingRateSerializer


class OrderCreateView(APIView):
    permission_classes = (AllowAny,)
    throttle_classes = [GuestOrderThrottle]

    def post(self, request):
        serializer = OrderCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        valid = serializer.validated_data
        shipping_rate = get_object_or_404(
            ShippingRate, id=valid["shipping_rate_id"], is_active=True
        )

        phone = _phone_digits(valid["shipping_address"]["phone"])
        pending = Order.objects.filter(
            status="pending", shipping_address__phone__endswith=phone
        ).count() if len(phone) >= 10 else 0
        if pending >= MAX_PENDING_ORDERS_PER_PHONE:
            return Response(
                {
                    "error": (
                        "You already have orders waiting for confirmation. "
                        "Please wait for our call or contact us to place more."
                    )
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        # Anonymous/guest checkout: items come from the request body and are
        # validated + priced server-side (never trust client prices).
        if not request.user or not request.user.is_authenticated:
            items_data = valid.get("items")
            if not items_data:
                return Response(
                    {"error": "Cart is empty."}, status=status.HTTP_400_BAD_REQUEST
                )

            # Same product/variant listed twice counts as one line.
            merged = {}
            for item in items_data:
                key = (item["product_id"], item.get("variant_id") or None)
                merged[key] = merged.get(key, 0) + item["quantity"]

            line_items = []
            for (product_id, variant_id), quantity in merged.items():
                product = get_object_or_404(Product, id=product_id)
                variant = None
                if variant_id:
                    variant = get_object_or_404(
                        ProductVariant, id=variant_id, product=product
                    )
                line_items.append(
                    {"product": product, "variant": variant, "quantity": quantity}
                )

            if not line_items:
                return Response(
                    {"error": "No valid cart items."}, status=status.HTTP_400_BAD_REQUEST
                )

            return self._create_order(
                request,
                valid,
                shipping_rate,
                line_items,
                user=None,
            )

        # Authenticated: fall back to the user's server-side cart.
        cart_items = get_object_or_404(Cart, user=request.user).items.all()
        if not cart_items.exists():
            return Response(
                {"error": "Cart is empty."}, status=status.HTTP_400_BAD_REQUEST
            )

        line_items = [
            {
                "product": item.product,
                "variant": item.variant,
                "quantity": item.quantity,
            }
            for item in cart_items
        ]
        return self._create_order(
            request,
            valid,
            shipping_rate,
            line_items,
            user=request.user,
        )

    def _create_order(self, request, valid, shipping_rate, line_items, user):
        subtotal = sum(
            float(unit_price(item["product"], item["variant"])) * item["quantity"]
            for item in line_items
        )

        shipping_cost = float(shipping_rate.charge)
        if (
            shipping_rate.free_shipping_minimum
            and subtotal >= float(shipping_rate.free_shipping_minimum)
        ):
            shipping_cost = 0

        total = subtotal + shipping_cost
        address_data = valid["shipping_address"]

        # Lock product/variant rows, validate availability, then create the
        # order and decrement stock atomically (race-safe, no overselling).
        with transaction.atomic():
            locked_lines = []
            for line in line_items:
                locked_product = Product.objects.select_for_update().get(
                    id=line["product"].id
                )
                variant = line["variant"]
                locked_variant = None
                if variant is not None:
                    locked_variant = ProductVariant.objects.select_for_update().get(
                        id=variant.id
                    )
                    available = locked_variant.stock
                else:
                    available = locked_product.stock

                # Re-checked here so hidden products/options cannot be bought by id,
                # including ones sitting in a cart since before they were hidden.
                if (
                    not locked_product.is_active
                    or locked_product.soft_deleted
                    or (locked_variant is not None and not locked_variant.is_active)
                ):
                    raise serializers.ValidationError(
                        {"items": f"'{locked_product.name}' is no longer available."}
                    )
                missing_option = _variant_required(locked_product, locked_variant)
                if missing_option:
                    raise serializers.ValidationError({"items": missing_option})

                quantity = line["quantity"]
                if quantity > available:
                    raise serializers.ValidationError(
                        {
                            "items": (
                                f"Insufficient stock for '{locked_product.name}'. "
                                f"Available: {available}, requested: {quantity}."
                            )
                        }
                    )
                locked_lines.append(
                    {
                        "product": locked_product,
                        "variant": locked_variant,
                        "quantity": quantity,
                    }
                )

            order = Order.objects.create(
                user=user,
                shipping_rate=shipping_rate,
                subtotal=subtotal,
                shipping_cost=shipping_cost,
                total=total,
                notes=valid.get("notes", ""),
                payment_method=valid.get("payment_method", "cash"),
                payment_details=valid.get("payment_details", {}),
                tracking=meta_capi.tracking_from_request(request, valid.get("tracking")),
            )

            for line in locked_lines:
                product = line["product"]
                quantity = line["quantity"]
                variant = line["variant"]

                image_url = cart_line_image(product, variant)

                OrderItem.objects.create(
                    order=order,
                    product_name=product.name,
                    product_slug=product.slug,
                    product_image=(
                        request.build_absolute_uri(image_url) if image_url else ""
                    ),
                    price=float(unit_price(product, variant)),
                    quantity=quantity,
                    variant_name=variant.name if variant else "",
                    catalog_id=meta_capi.catalog_id(product, variant),
                )

                # Decrement stock atomically (rows are locked + validated above,
                # so this cannot go negative).
                if variant is not None:
                    ProductVariant.objects.filter(pk=variant.pk).update(
                        stock=F("stock") - quantity
                    )
                else:
                    Product.objects.filter(pk=product.pk).update(
                        stock=F("stock") - quantity
                    )

            ShippingAddress.objects.create(
                order=order,
                full_name=address_data["full_name"],
                phone=address_data["phone"],
                address_line1=address_data["address_line1"],
                address_line2=address_data.get("address_line2", ""),
                city=address_data["city"],
                state=address_data.get("state", ""),
                country=address_data.get("country", "Bangladesh"),
            )

            if user is not None:
                user.cart.items.all().delete()

            meta_capi.send_purchase(order)

        return Response(
            OrderDetailSerializer(order).data, status=status.HTTP_201_CREATED
        )


class OrderListView(generics.ListAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = OrderListSerializer

    def get_queryset(self):
        return Order.objects.filter(user=self.request.user)


class OrderDetailView(generics.RetrieveAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = OrderDetailSerializer

    def get_queryset(self):
        return Order.objects.filter(user=self.request.user)


class OrderTrackThrottle(SimpleRateThrottle):
    """Slows down guessing of order numbers and phone numbers."""

    scope = "order_track"
    rate = "20/hour"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


def _phone_digits(value: str) -> str:
    """Last 10 digits, so 017..., +88017... and 88017... all compare equal."""
    digits = "".join(ch for ch in value if ch.isdigit())
    return digits[-10:]


class OrderTrackView(APIView):
    """Public order lookup: the order number plus the phone used at checkout."""

    permission_classes = (AllowAny,)
    throttle_classes = [OrderTrackThrottle]

    def post(self, request):
        body = OrderTrackRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        number = body.validated_data["order_number"].strip().upper()
        phone = _phone_digits(body.validated_data["phone"])

        order = (
            Order.objects.filter(order_number=number)
            .select_related("shipping_address", "shipping_rate")
            .prefetch_related("items")
            .first()
        )
        address = getattr(order, "shipping_address", None) if order else None
        # One answer for "no such order" and "wrong phone" so numbers cannot be probed.
        if not order or not address or len(phone) < 10 or _phone_digits(address.phone) != phone:
            return Response(
                {"error": "We could not find an order with that number and phone."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(OrderTrackSerializer(order).data)


class OrderReorderView(APIView):
    """Put the available items of a past order back into the customer's cart."""

    permission_classes = (IsAuthenticated,)

    def post(self, request, pk):
        order = get_object_or_404(Order, pk=pk, user=request.user)
        cart, _ = Cart.objects.get_or_create(user=request.user)
        skipped, added = [], 0

        with transaction.atomic():
            for line in order.items.all():
                product = Product.objects.filter(
                    slug=line.product_slug, is_active=True, soft_deleted=False
                ).first()
                variant = None
                if product and line.variant_name:
                    variant = ProductVariant.objects.filter(
                        product=product, name=line.variant_name, is_active=True
                    ).first()
                if not product or (line.variant_name and variant is None):
                    skipped.append(
                        {"name": line.product_name, "reason": "no longer available"}
                    )
                    continue

                item = CartItem.objects.filter(
                    cart=cart, product=product, variant=variant
                ).first()
                existing = item.quantity if item else 0
                quantity, warning = _cap_to_stock(product, variant, existing + line.quantity)
                if quantity is None:
                    skipped.append({"name": line.product_name, "reason": "out of stock"})
                    continue
                if item:
                    item.quantity = quantity
                    item.save()
                else:
                    CartItem.objects.create(
                        cart=cart, product=product, variant=variant, quantity=quantity
                    )
                added += 1
                if warning:
                    skipped.append({"name": line.product_name, "reason": warning})

        data = dict(CartSerializer(cart).data)
        data.update({"added": added, "skipped": skipped})
        return Response(data)


class MetaEventThrottle(SimpleRateThrottle):
    """Per client IP, signed in or not; a shopper browsing quickly stays far below it."""

    scope = "meta_events"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class MetaEventView(APIView):
    """
    Relays ViewContent / AddToCart / InitiateCheckout from the browser to Meta's
    Conversions API. Sent with navigator.sendBeacon as text/plain JSON (no CORS
    preflight, no auth), so the body is parsed here. Always answers 204 for
    valid input; sending happens in the background.
    """

    permission_classes = (AllowAny,)
    authentication_classes = ()
    throttle_classes = [MetaEventThrottle]
    MAX_BODY = 16 * 1024

    def post(self, request):
        if not meta_capi.enabled():
            return Response(status=status.HTTP_204_NO_CONTENT)
        body = request.body
        if len(body) > self.MAX_BODY:
            return Response({"detail": "Too large."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            payload = json.loads(body or b"{}")
            event = meta_capi.build_browser_event(request, payload)
        except (ValueError, meta_capi.RelayError) as exc:
            return Response({"detail": str(exc) or "Invalid body."}, status=status.HTTP_400_BAD_REQUEST)
        if event is not None:
            meta_capi.post_in_background(event)
        return Response(status=status.HTTP_204_NO_CONTENT)
