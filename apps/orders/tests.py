import hashlib
import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.categories.models import Category
from apps.products.models import Product, ProductVariant

from . import meta_capi
from .models import Cart, Order, OrderItem, ShippingRate

User = get_user_model()


class FreshThrottleTestCase(APITestCase):
    """Starts every test with empty throttle counters (they live in the cache)."""

    def setUp(self):
        super().setUp()
        cache.clear()


class CartApiTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="buyer", email="buyer@example.com", password="pass12345"
        )
        cls.category = Category.objects.create(name="Cables")
        cls.product = Product.objects.create(
            category=cls.category, name="USB Cable", price=Decimal("500"),
            sku="CAB-1", stock=5,
        )
        cls.other = Product.objects.create(
            category=cls.category, name="Charger", price=Decimal("900"),
            sku="CHG-1", stock=10,
        )
        # Sold only in variants.
        cls.braided = Product.objects.create(
            category=cls.category, name="Braided Cable", price=Decimal("500"),
            sku="BRD-1", stock=0,
        )
        cls.variant = ProductVariant.objects.create(
            product=cls.braided, name="2m", sku="BRD-1-2M",
            price_override=Decimal("450"), stock=3,
        )
        cls.other_variant = ProductVariant.objects.create(
            product=cls.braided, name="1m", sku="BRD-1-1M", stock=4
        )

    def setUp(self):
        self.client.force_authenticate(self.user)

    def add(self, product, quantity=1, variant=None):
        body = {"product_id": product.id, "quantity": quantity}
        if variant is not None:
            body["variant_id"] = variant.id
        return self.client.post("/api/cart/add/", body, format="json")

    def test_add_merges_same_line_and_reports_stock(self):
        self.add(self.product, 2)
        res = self.add(self.product, 1)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.data["items"]), 1)
        item = res.data["items"][0]
        self.assertEqual(item["quantity"], 3)
        self.assertEqual(item["stock"], 5)
        self.assertIsNone(item["variant_id"])

    def test_add_is_capped_at_stock_with_warning(self):
        res = self.add(self.product, 9)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["items"][0]["quantity"], 5)
        self.assertIn("Only 5 available", res.data["warning"])

    def test_add_out_of_stock_is_rejected(self):
        Product.objects.filter(pk=self.other.pk).update(stock=0)
        res = self.add(self.other)
        self.assertEqual(res.status_code, 400)
        self.assertIn("out of stock", res.data["detail"])
        self.assertFalse(Cart.objects.filter(user=self.user, items__isnull=False).exists())

    def test_inactive_and_soft_deleted_products_cannot_be_added(self):
        Product.objects.filter(pk=self.product.pk).update(is_active=False)
        self.assertEqual(self.add(self.product).status_code, 404)
        Product.objects.filter(pk=self.product.pk).update(is_active=True, soft_deleted=True)
        self.assertEqual(self.add(self.product).status_code, 404)

    def test_variant_must_belong_to_product(self):
        res = self.add(self.product, 1, variant=self.other_variant)
        self.assertEqual(res.status_code, 404)

    def test_product_sold_in_variants_needs_a_variant(self):
        res = self.add(self.braided, 1)
        self.assertEqual(res.status_code, 400)
        self.assertIn("Choose an option", res.data["detail"])

    def test_variant_override_price_is_used_in_cart(self):
        res = self.add(self.braided, 2, variant=self.variant)
        item = res.data["items"][0]
        self.assertEqual(item["price"], 450.0)
        self.assertEqual(item["total"], 900.0)
        self.assertEqual(item["variant_id"], self.variant.id)
        self.assertEqual(item["stock"], 3)
        self.assertEqual(res.data["total"], 900.0)

    def test_update_quantity_is_capped_and_validated(self):
        item_id = self.add(self.product, 1).data["items"][0]["id"]
        res = self.client.patch(f"/api/cart/items/{item_id}/", {"quantity": 50}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["items"][0]["quantity"], 5)
        res = self.client.patch(f"/api/cart/items/{item_id}/", {"quantity": 0}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_delete_and_remove_endpoints_both_delete_the_item(self):
        first = self.add(self.product, 1).data["items"][0]["id"]
        second = self.add(self.other, 1).data["items"][-1]["id"]
        res = self.client.delete(f"/api/cart/items/{first}/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual([i["id"] for i in res.data["items"]], [second])
        res = self.client.delete(f"/api/cart/items/{second}/remove/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["items"], [])
        self.assertEqual(self.client.get("/api/cart/").data["items"], [])

    def test_cannot_touch_another_users_cart_item(self):
        item_id = self.add(self.product, 1).data["items"][0]["id"]
        other_user = User.objects.create_user(
            username="x", email="x@example.com", password="pass12345"
        )
        self.client.force_authenticate(other_user)
        Cart.objects.get_or_create(user=other_user)
        self.assertEqual(self.client.delete(f"/api/cart/items/{item_id}/").status_code, 404)
        self.assertEqual(
            self.client.patch(f"/api/cart/items/{item_id}/", {"quantity": 2}, format="json").status_code, 404
        )


class OrderPricingTests(FreshThrottleTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.rate = ShippingRate.objects.create(
            area_type="inside_dhaka", charge=Decimal("60"),
            free_shipping_minimum=Decimal("3000"),
        )
        cls.product = Product.objects.create(
            name="Earbuds", price=Decimal("1000"), sku="EAR-1", stock=10
        )
        cls.variant = ProductVariant.objects.create(
            product=cls.product, name="White", sku="EAR-1-W",
            price_override=Decimal("800"), stock=5,
        )

    def order_body(self, items=None):
        body = {
            "shipping_rate_id": self.rate.id,
            "payment_method": "cash",
            "shipping_address": {
                "full_name": "Test Buyer", "phone": "01700000000",
                "address_line1": "House 1", "city": "Dhanmondi, Dhaka",
                "state": "Dhaka", "country": "Bangladesh",
            },
        }
        if items is not None:
            body["items"] = items
        return body

    def test_guest_order_uses_variant_override_price(self):
        res = self.client.post(
            "/api/orders/",
            self.order_body([{"product_id": self.product.id, "variant_id": self.variant.id, "quantity": 2}]),
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(pk=res.data["id"])
        self.assertEqual(order.subtotal, Decimal("1600"))
        self.assertEqual(order.total, Decimal("1660"))
        self.assertEqual(OrderItem.objects.get(order=order).price, Decimal("800"))
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 3)

    def test_user_order_matches_cart_total(self):
        user = User.objects.create_user(username="u", email="u@example.com", password="pass12345")
        self.client.force_authenticate(user)
        cart = self.client.post(
            "/api/cart/add/",
            {"product_id": self.product.id, "variant_id": self.variant.id, "quantity": 2},
            format="json",
        ).data
        res = self.client.post("/api/orders/", self.order_body(), format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(float(res.data["subtotal"]), cart["total"])
        self.assertEqual(self.client.get("/api/cart/").data["items"], [])

    def test_plain_product_still_uses_product_price(self):
        plain = Product.objects.create(name="Case", price=Decimal("300"), sku="CASE-1", stock=4)
        res = self.client.post(
            "/api/orders/",
            self.order_body([{"product_id": plain.id, "quantity": 1}]),
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Order.objects.get(pk=res.data["id"]).subtotal, Decimal("300"))

    def guest_order(self, items):
        return self.client.post("/api/orders/", self.order_body(items), format="json")

    def test_guest_order_needs_variant_when_product_has_variants(self):
        res = self.guest_order([{"product_id": self.product.id, "quantity": 1}])
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Order.objects.count(), 0)

    def test_hidden_products_and_options_cannot_be_ordered(self):
        ProductVariant.objects.filter(pk=self.variant.pk).update(is_active=False)
        res = self.guest_order([{"product_id": self.product.id, "variant_id": self.variant.id, "quantity": 1}])
        self.assertEqual(res.status_code, 400)
        gone = Product.objects.create(name="Old", price=Decimal("50"), sku="OLD-1", stock=4, soft_deleted=True)
        self.assertEqual(self.guest_order([{"product_id": gone.id, "quantity": 1}]).status_code, 400)
        self.assertEqual(Order.objects.count(), 0)

    def test_duplicate_lines_are_merged_before_the_stock_check(self):
        line = {"product_id": self.product.id, "variant_id": self.variant.id, "quantity": 3}
        res = self.guest_order([line, line])
        self.assertEqual(res.status_code, 400)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 5)

    def test_one_phone_cannot_hold_unlimited_pending_orders(self):
        line = [{"product_id": self.product.id, "variant_id": self.variant.id, "quantity": 1}]
        for _ in range(3):
            self.assertEqual(self.guest_order(line).status_code, 201)
        self.assertEqual(self.guest_order(line).status_code, 429)

    def test_order_numbers_are_not_sequential(self):
        line = [{"product_id": self.product.id, "variant_id": self.variant.id, "quantity": 1}]
        numbers = [self.guest_order(line).data["order_number"] for _ in range(2)]
        self.assertRegex(numbers[0], r"^ORD-\d{8}-[A-Z2-9]{6}$")
        self.assertNotEqual(numbers[0], numbers[1])


class CartImageTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        from apps.products.models import ProductImage

        cls.ProductImage = ProductImage
        cls.user = User.objects.create_user(
            username="imgbuyer", email="img@example.com", password="pass12345"
        )
        cls.category = Category.objects.create(name="Cases")
        cls.product = Product.objects.create(
            category=cls.category, name="Case", price=Decimal("300"), sku="CASE-1", stock=5,
        )
        cls.blue = ProductVariant.objects.create(
            product=cls.product, name="Blue", sku="CASE-1-B", stock=3, image="variants/blue.jpg",
        )
        cls.red = ProductVariant.objects.create(
            product=cls.product, name="Red", sku="CASE-1-R", stock=3,
        )

    def setUp(self):
        self.client.force_authenticate(self.user)

    def image_for(self, variant):
        self.client.delete("/api/cart/clear/")
        res = self.client.post(
            "/api/cart/add/",
            {"product_id": self.product.id, "variant_id": variant.id, "quantity": 1},
            format="json",
        )
        return res.data["items"][0]["product_image"]

    def test_variant_image_wins_over_product_image(self):
        self.ProductImage.objects.create(product=self.product, image="products/main.jpg", is_primary=True)
        self.assertTrue(self.image_for(self.blue).endswith("variants/blue.jpg"))

    def test_product_image_when_variant_has_none(self):
        self.ProductImage.objects.create(product=self.product, image="products/main.jpg", is_primary=True)
        self.assertTrue(self.image_for(self.red).endswith("products/main.jpg"))

    def test_other_variant_image_when_product_has_none(self):
        self.assertTrue(self.image_for(self.red).endswith("variants/blue.jpg"))

    def test_og_image_then_none(self):
        ProductVariant.objects.filter(pk=self.blue.pk).update(image="")
        self.assertIsNone(self.image_for(self.red))
        Product.objects.filter(pk=self.product.pk).update(og_image="og/case.jpg")
        self.assertTrue(self.image_for(self.red).endswith("og/case.jpg"))


class CartOrderTests(APITestCase):
    def test_lines_keep_their_order_when_quantity_changes(self):
        user = User.objects.create_user(username="ord", email="ord@example.com", password="pass12345")
        self.client.force_authenticate(user)
        products = [
            Product.objects.create(name=f"P{i}", price=Decimal("100"), sku=f"ORD-{i}", stock=9)
            for i in range(3)
        ]
        for p in products:
            self.client.post("/api/cart/add/", {"product_id": p.id, "quantity": 1}, format="json")
        before = [i["id"] for i in self.client.get("/api/cart/").data["items"]]
        for item_id in (before[0], before[-1], before[1]):
            res = self.client.patch(f"/api/cart/items/{item_id}/", {"quantity": 3}, format="json")
            self.assertEqual([i["id"] for i in res.data["items"]], before)
        self.assertEqual([i["id"] for i in self.client.get("/api/cart/").data["items"]], before)


class OrderTrackTests(FreshThrottleTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.rate = ShippingRate.objects.create(area_type="inside_dhaka", charge=Decimal("60"))
        cls.product = Product.objects.create(name="Track Item", price=Decimal("500"), sku="TRK-1", stock=9)

    def place(self):
        res = self.client.post(
            "/api/orders/",
            {
                "shipping_rate_id": self.rate.id,
                "payment_method": "cash",
                "shipping_address": {
                    "full_name": "Rahim Uddin", "phone": "01712345678",
                    "address_line1": "House 1", "city": "Dhanmondi, Dhaka",
                    "state": "Dhaka", "country": "Bangladesh",
                },
                "items": [{"product_id": self.product.id, "quantity": 2}],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def track(self, number, phone):
        return self.client.post("/api/orders/track/", {"order_number": number, "phone": phone}, format="json")

    def test_phone_formats_match_and_response_hides_private_data(self):
        order = self.place()
        self.assertEqual(order["payment_method"], "cash")
        for phone in ("01712345678", "+8801712345678", "880 1712-345678"):
            res = self.track(order["order_number"].lower(), phone)
            self.assertEqual(res.status_code, 200, phone)
        self.assertEqual(res.data["customer_name"], "Rahim")
        self.assertEqual(res.data["status"], "pending")
        self.assertEqual(len(res.data["items"]), 1)
        self.assertNotIn("phone", str(res.data))
        self.assertNotIn("address_line1", res.data)

    def test_wrong_phone_and_unknown_order_look_the_same(self):
        order = self.place()
        wrong = self.track(order["order_number"], "01799999999")
        unknown = self.track("ORD-19990101-0001", "01712345678")
        short = self.track(order["order_number"], "123")
        self.assertEqual((wrong.status_code, unknown.status_code, short.status_code), (404, 404, 404))
        self.assertEqual(wrong.data, unknown.data)

    def test_status_label_and_steps_follow_the_model(self):
        order = self.place()
        Order.objects.filter(order_number=order["order_number"]).update(status="shipped")
        res = self.track(order["order_number"], "01712345678")
        self.assertEqual(res.data["status_display"], "Shipped")
        self.assertEqual(
            [s["key"] for s in res.data["status_steps"]],
            ["pending", "confirmed", "processing", "shipped", "delivered"],
        )


class OrderReorderTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="re", email="re@example.com", password="pass12345")
        cls.other = User.objects.create_user(username="re2", email="re2@example.com", password="pass12345")
        cls.rate = ShippingRate.objects.create(area_type="inside_dhaka", charge=Decimal("60"))
        cls.plain = Product.objects.create(name="Plain", price=Decimal("100"), sku="RE-1", stock=3)
        cls.varied = Product.objects.create(name="Varied", price=Decimal("200"), sku="RE-2", stock=5)
        cls.blue = ProductVariant.objects.create(product=cls.varied, name="Blue", sku="RE-2-B", stock=2)
        cls.gone = Product.objects.create(name="Gone", price=Decimal("300"), sku="RE-3", stock=5)
        cls.order = Order.objects.create(
            user=cls.user, shipping_rate=cls.rate, subtotal=Decimal("1"), total=Decimal("1")
        )
        OrderItem.objects.create(order=cls.order, product_name="Plain", product_slug=cls.plain.slug, price=100, quantity=2)
        OrderItem.objects.create(order=cls.order, product_name="Varied", product_slug=cls.varied.slug, variant_name="Blue", price=200, quantity=5)
        OrderItem.objects.create(order=cls.order, product_name="Gone", product_slug=cls.gone.slug, price=300, quantity=1)

    def test_adds_available_items_caps_quantity_and_reports_skipped(self):
        Product.objects.filter(pk=self.gone.pk).update(stock=0)
        self.client.force_authenticate(self.user)
        res = self.client.post(f"/api/orders/{self.order.id}/reorder/")
        self.assertEqual(res.status_code, 200, res.data)
        by_name = {i["product_name"]: i for i in res.data["items"]}
        self.assertEqual(by_name["Plain"]["quantity"], 2)
        self.assertEqual(by_name["Varied"]["quantity"], 2)  # capped to variant stock
        self.assertEqual(by_name["Varied"]["variant_name"], "Blue")
        self.assertNotIn("Gone", by_name)
        self.assertEqual(res.data["added"], 2)
        reasons = {s["name"]: s["reason"] for s in res.data["skipped"]}
        self.assertEqual(reasons["Gone"], "out of stock")
        self.assertIn("Only 2 available", reasons["Varied"])

    def test_only_the_owner_can_reorder(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(f"/api/orders/{self.order.id}/reorder/").status_code, 404)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post(f"/api/orders/{self.order.id}/reorder/").status_code, 401)


@override_settings(META_PIXEL_ID="123", META_CAPI_TOKEN="token", META_CAPI_TEST_EVENT_CODE="")
class MetaConversionsApiTests(FreshThrottleTestCase):
    """Server-side Purchase / OrderConfirmed events (Meta's API is mocked)."""

    @classmethod
    def setUpTestData(cls):
        cls.rate = ShippingRate.objects.create(area_type="inside_dhaka", charge=Decimal("60"))
        cls.product = Product.objects.create(name="Earbuds", price=Decimal("1000"), sku="EAR-1", stock=10)
        cls.variant = ProductVariant.objects.create(
            product=cls.product, name="White", sku="EAR-1-W", price_override=Decimal("800"), stock=5,
        )
        cls.plain = Product.objects.create(name="Case", price=Decimal("300"), sku="CASE-1", stock=4)

    def setUp(self):
        super().setUp()
        # Run sends inline (no thread) and capture what would go to Meta.
        patcher = patch.object(meta_capi, "_send_in_background", side_effect=meta_capi._send)
        patcher.start()
        self.addCleanup(patcher.stop)
        post = patch.object(meta_capi, "_post")
        self.post = post.start()
        self.addCleanup(post.stop)

    def place_order(self):
        body = {
            "shipping_rate_id": self.rate.id,
            "payment_method": "cash",
            "shipping_address": {
                "full_name": "Rahim Uddin", "phone": "01712-345678",
                "address_line1": "House 1", "city": "Dhanmondi, Dhaka",
                "state": "Dhaka", "country": "Bangladesh",
            },
            "items": [
                {"product_id": self.product.id, "variant_id": self.variant.id, "quantity": 2},
                {"product_id": self.plain.id, "quantity": 1},
            ],
            "tracking": {"fbp": "fb.1.111.222", "fbc": "fb.1.111.abc", "event_source_url": "https://shop/checkout", "junk": "x"},
        }
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                "/api/orders/", body, format="json",
                HTTP_USER_AGENT="TestBrowser/1.0", REMOTE_ADDR="203.0.113.9",
            )
        self.assertEqual(res.status_code, 201, res.data)
        return Order.objects.get(pk=res.data["id"])

    def sent_event(self, call_index=-1):
        events = self.post.call_args_list[call_index].args[0]
        self.assertEqual(len(events), 1)
        return events[0]

    def test_purchase_sent_with_matching_ids_and_hashed_customer(self):
        order = self.place_order()
        event = self.sent_event()
        self.assertEqual(event["event_name"], "Purchase")
        self.assertEqual(event["event_id"], f"order-{order.order_number}")  # same as the browser pixel
        self.assertEqual(event["action_source"], "website")
        self.assertEqual(event["event_source_url"], "https://shop/checkout")

        user = event["user_data"]
        sha = lambda v: hashlib.sha256(v.encode()).hexdigest()
        self.assertEqual(user["ph"], [sha("8801712345678")])
        self.assertEqual(user["external_id"], [sha("8801712345678")])
        self.assertEqual(user["fn"], [sha("rahim")])
        self.assertEqual(user["ln"], [sha("uddin")])
        self.assertEqual(user["ct"], [sha("dhaka")])
        self.assertEqual(user["country"], [sha("bd")])
        self.assertEqual(user["fbp"], "fb.1.111.222")
        self.assertEqual(user["fbc"], "fb.1.111.abc")
        self.assertEqual(user["client_user_agent"], "TestBrowser/1.0")
        self.assertEqual(user["client_ip_address"], "203.0.113.9")
        self.assertNotIn("junk", order.tracking)

        data = event["custom_data"]
        self.assertEqual(data["currency"], "BDT")
        self.assertEqual(data["value"], float(order.total))
        self.assertEqual(sorted(data["content_ids"]), ["EAR-1-W", f"P{self.plain.id}"])
        self.assertEqual(data["num_items"], 3)

    def test_order_confirmed_sent_once_when_leaving_pending(self):
        order = self.place_order()
        self.post.reset_mock()

        order.status = "confirmed"
        with self.captureOnCommitCallbacks(execute=True):
            order.save()
        event = self.sent_event()
        self.assertEqual(event["event_name"], "OrderConfirmed")
        self.assertEqual(event["event_id"], f"confirmed-{order.order_number}")

        order.status = "shipped"
        with self.captureOnCommitCallbacks(execute=True):
            order.save()
        self.assertEqual(self.post.call_count, 1)

    def test_cancelling_a_pending_order_sends_nothing(self):
        order = self.place_order()
        self.post.reset_mock()
        order.status = "cancelled"
        with self.captureOnCommitCallbacks(execute=True):
            order.save()
        self.post.assert_not_called()

    @override_settings(META_CAPI_TOKEN="")
    def test_off_without_token(self):
        self.place_order()
        self.post.assert_not_called()

    def test_phone_normalization(self):
        self.assertEqual(meta_capi.normalize_phone("01712-345678"), "8801712345678")
        self.assertEqual(meta_capi.normalize_phone("+8801712345678"), "8801712345678")
        self.assertEqual(meta_capi.normalize_phone("008801712345678"), "8801712345678")
        self.assertEqual(meta_capi.normalize_phone("1712345678"), "8801712345678")


@override_settings(META_PIXEL_ID="123", META_CAPI_TOKEN="token", META_CAPI_TEST_EVENT_CODE="")
class MetaEventRelayTests(FreshThrottleTestCase):
    """POST /api/events/: browser ViewContent / AddToCart / InitiateCheckout relayed to Meta."""

    UA = "Mozilla/5.0 (Linux; Android 14) Chrome/130 Mobile"

    @classmethod
    def setUpTestData(cls):
        cls.product = Product.objects.create(name="Earbuds", price=Decimal("1000"), sku="EAR-1", stock=10)
        cls.variant = ProductVariant.objects.create(
            product=cls.product, name="White", sku="EAR-1-W", price_override=Decimal("800"), stock=5,
        )
        cls.plain = Product.objects.create(name="Case", price=Decimal("300"), sku="CASE-1", stock=4)
        cls.hidden = Product.objects.create(name="Old", price=Decimal("50"), sku="OLD-1", stock=4, is_active=False)

    def setUp(self):
        super().setUp()
        post = patch.object(meta_capi, "post_in_background")
        self.post = post.start()
        self.addCleanup(post.stop)

    def beacon(self, body, ua=UA):
        # sendBeacon sends text/plain, which is what the view must accept.
        return self.client.generic(
            "POST", "/api/events/", json.dumps(body), content_type="text/plain;charset=UTF-8",
            HTTP_USER_AGENT=ua, REMOTE_ADDR="203.0.113.9",
        )

    def body(self, **overrides):
        body = {
            "event_name": "AddToCart",
            "event_id": "ev-1234567890",
            "items": [{"product_id": self.product.id, "sku": "EAR-1-W", "quantity": 2}],
            "fbp": "fb.1.111.222",
            "event_source_url": "https://shop/shop/earbuds",
        }
        body.update(overrides)
        return body

    def test_add_to_cart_relayed_with_server_prices(self):
        res = self.beacon(self.body(items=[
            {"product_id": self.product.id, "sku": "EAR-1-W", "quantity": 2, "price": 1},  # client price ignored
            {"product_id": self.plain.id, "quantity": 1},
        ]))
        self.assertEqual(res.status_code, 204)
        event = self.post.call_args.args[0]
        self.assertEqual(event["event_name"], "AddToCart")
        self.assertEqual(event["event_id"], "ev-1234567890")
        self.assertEqual(event["custom_data"]["content_ids"], ["EAR-1-W", f"P{self.plain.id}"])
        self.assertEqual(event["custom_data"]["value"], 1900.0)
        self.assertEqual(event["user_data"]["fbp"], "fb.1.111.222")
        self.assertEqual(event["user_data"]["client_ip_address"], "203.0.113.9")
        self.assertEqual(event["event_source_url"], "https://shop/shop/earbuds")

    def test_view_content_and_initiate_checkout_accepted(self):
        for name in ("ViewContent", "InitiateCheckout"):
            self.assertEqual(self.beacon(self.body(event_name=name)).status_code, 204)
        self.assertEqual(self.post.call_count, 2)

    def test_other_events_and_bad_bodies_rejected(self):
        self.assertEqual(self.beacon(self.body(event_name="Purchase")).status_code, 400)
        self.assertEqual(self.beacon(self.body(event_id="x")).status_code, 400)
        self.assertEqual(self.beacon(self.body(items=[])).status_code, 400)
        self.assertEqual(self.beacon(self.body(items=[{"product_id": "abc"}])).status_code, 400)
        res = self.client.generic("POST", "/api/events/", "not json", content_type="text/plain", HTTP_USER_AGENT=self.UA)
        self.assertEqual(res.status_code, 400)
        self.post.assert_not_called()

    def test_bots_and_unknown_products_are_dropped_quietly(self):
        self.assertEqual(self.beacon(self.body(), ua="Googlebot/2.1").status_code, 204)
        self.assertEqual(self.beacon(self.body(items=[{"product_id": self.hidden.id}])).status_code, 204)
        self.post.assert_not_called()

    def test_sku_from_another_product_falls_back_to_product_id(self):
        self.beacon(self.body(items=[{"product_id": self.plain.id, "sku": "EAR-1-W"}]))
        event = self.post.call_args.args[0]
        self.assertEqual(event["custom_data"]["content_ids"], [f"P{self.plain.id}"])
        self.assertEqual(event["custom_data"]["value"], 300.0)

    @override_settings(META_CAPI_TOKEN="")
    def test_off_without_token(self):
        self.assertEqual(self.beacon(self.body()).status_code, 204)
        self.post.assert_not_called()
