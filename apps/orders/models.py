from django.db import models
from django.utils.crypto import get_random_string
from django.conf import settings
from apps.products.models import Product, ProductVariant


class ShippingRate(models.Model):
    AREA_CHOICES = [
        ("inside_dhaka", "Inside Dhaka"),
        ("outside_dhaka", "Outside Dhaka"),
    ]

    area_type = models.CharField(max_length=20, choices=AREA_CHOICES, unique=True)
    charge = models.DecimalField(max_digits=10, decimal_places=2)
    free_shipping_minimum = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = "Shipping Rate"
        verbose_name_plural = "Shipping Rates"

    def __str__(self):
        return f"{self.get_area_type_display()} - {self.charge}"


class Cart(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="cart"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Cart ({self.user.email})"


class CartItem(models.Model):
    cart = models.ForeignKey(Cart, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    variant = models.ForeignKey(
        ProductVariant, on_delete=models.SET_NULL, null=True, blank=True
    )
    quantity = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("cart", "product", "variant")

    def __str__(self):
        return f"{self.product.name} x {self.quantity}"


# No 0/O or 1/I, so numbers read out over the phone are not misheard.
ORDER_NUMBER_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class Order(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("confirmed", "Confirmed"),
        ("processing", "Processing"),
        ("shipped", "Shipped"),
        ("delivered", "Delivered"),
        ("cancelled", "Cancelled"),
    ]

    PAYMENT_CHOICES = [
        ("cash", "Cash on Delivery"),
        ("bkash", "bKash"),
        ("bank", "Bank"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="orders",
        null=True,
        blank=True,
    )
    order_number = models.CharField(max_length=30, unique=True, editable=False)
    shipping_rate = models.ForeignKey(
        ShippingRate, on_delete=models.SET_NULL, null=True, blank=True
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    payment_method = models.CharField(
        max_length=20, choices=PAYMENT_CHOICES, default="cash"
    )
    payment_details = models.JSONField(default=dict, blank=True)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2)
    shipping_cost = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=10, decimal_places=2)
    notes = models.TextField(blank=True)
    # Browser context from checkout (IP, user agent, Meta cookies) for the
    # Conversions API events sent when the order is placed and confirmed.
    tracking = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    @classmethod
    def status_steps(cls):
        """The statuses an order moves through, in order (cancelled is a dead end)."""
        return [{"key": k, "label": label} for k, label in cls.STATUS_CHOICES if k != "cancelled"]

    def __str__(self):
        return self.order_number

    def save(self, *args, **kwargs):
        if not self.order_number:
            from django.utils import timezone
            now = timezone.localtime(timezone.now())
            date_part = now.strftime("%Y%m%d")
            # Random rather than a daily counter: not guessable, and two orders
            # placed at the same moment cannot get the same number.
            while True:
                suffix = get_random_string(6, ORDER_NUMBER_CHARS)
                number = f"ORD-{date_part}-{suffix}"
                if not Order.objects.filter(order_number=number).exists():
                    break
            self.order_number = number

        was_cancelled = False
        was_confirmed = False
        if self.pk and not kwargs.get("force_insert"):
            previous = Order.objects.filter(pk=self.pk).first()
            if previous and previous.status != "cancelled" and self.status == "cancelled":
                was_cancelled = True
            # First move out of "pending" to a live status: staff reached a real buyer.
            if previous and previous.status == "pending" and self.status not in ("pending", "cancelled"):
                was_confirmed = True

        super().save(*args, **kwargs)

        if was_cancelled:
            self.restock_items()
        if was_confirmed:
            from . import meta_capi

            meta_capi.send_order_confirmed(self)

    def restock_items(self):
        """Return reserved stock to products/variants when an order is cancelled."""
        from django.db import transaction
        from django.db.models import F

        with transaction.atomic():
            for item in self.items.all():
                if item.variant_name:
                    variants = ProductVariant.objects.filter(
                        product__slug=item.product_slug,
                        name=item.variant_name,
                    )
                    variants.update(stock=F("stock") + item.quantity)
                else:
                    Product.objects.filter(slug=item.product_slug).update(
                        stock=F("stock") + item.quantity
                    )


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product_name = models.CharField(max_length=255)
    product_slug = models.SlugField(max_length=255)
    product_image = models.URLField(blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.PositiveIntegerField()
    variant_name = models.CharField(max_length=255, blank=True)
    # Product feed / pixel item id: variant SKU, else P<product id>.
    catalog_id = models.CharField(max_length=100, blank=True)

    def __str__(self):
        return f"{self.product_name} x {self.quantity}"


class ShippingAddress(models.Model):
    order = models.OneToOneField(
        Order, on_delete=models.CASCADE, related_name="shipping_address"
    )
    full_name = models.CharField(max_length=255)
    phone = models.CharField(max_length=20)
    address_line1 = models.CharField(max_length=255)
    address_line2 = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100)
    state = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, default="Bangladesh")

    def __str__(self):
        return f"{self.full_name} - {self.city}"
