"""
Meta Conversions API: order events sent from the server.

The browser pixel misses visitors with ad blockers, iOS privacy settings or
in-app browsers. These events go straight from Django to Meta, so they always
arrive, and carry the customer's hashed phone number so Meta can match them
to a Facebook/Instagram account.

- `Purchase` when an order is placed. Its event_id (`order-<number>`) is the
  same one the browser pixel sends, so Meta counts the order once.
- `OrderConfirmed` (custom event) when staff move an order past "pending",
  i.e. a real buyer, not a fake cash-on-delivery order.

Turned off unless META_PIXEL_ID and META_CAPI_TOKEN are set. Sending happens in
a background thread after the database commit, so checkout never waits on
Meta and never fails because of it.
"""
import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request

from django.conf import settings
from django.db import transaction

logger = logging.getLogger(__name__)

CURRENCY = "BDT"
# Meta rejects website events older than this.
MAX_EVENT_AGE_SECONDS = 7 * 24 * 3600


def enabled() -> bool:
    return bool(settings.META_PIXEL_ID and settings.META_CAPI_TOKEN)


def catalog_id(product, variant=None) -> str:
    """Same item id as the product feed and the browser pixel: variant SKU, else P<product id>."""
    if variant is not None and variant.sku:
        return variant.sku
    return f"P{product.id}"


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_phone(raw: str) -> str:
    """Bangladesh numbers to international digits: 01712-345678 -> 8801712345678."""
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("0") and len(digits) == 11:
        digits = "88" + digits
    elif digits.startswith("1") and len(digits) == 10:
        digits = "880" + digits
    return digits


def _clean_name(value: str) -> str:
    # Meta wants lowercase without spaces, digits or punctuation. Only ASCII
    # symbols are removed, so Bangla names keep their vowel signs.
    return re.sub(r"[\s0-9!-/:-@\[-`{-~]+", "", (value or "").lower())


def tracking_from_request(request, data: dict | None) -> dict:
    """Browser context saved on the order, so later server events can still be matched."""
    from apps.accounts.lockout import client_ip

    data = data or {}
    out = {
        "client_ip_address": client_ip(request) or "",
        "client_user_agent": request.META.get("HTTP_USER_AGENT", "")[:500],
        "fbp": str(data.get("fbp") or "")[:200],
        "fbc": str(data.get("fbc") or "")[:300],
        "event_source_url": str(data.get("event_source_url") or "")[:500],
    }
    return {k: v for k, v in out.items() if v}


def _user_data(order) -> dict:
    tracking = order.tracking or {}
    address = getattr(order, "shipping_address", None)
    hashed: dict[str, list[str]] = {}

    def add(key, value):
        if value:
            hashed[key] = [_sha256(value)]

    if address is not None:
        phone = normalize_phone(address.phone)
        add("ph", phone)
        # The same customer gets the same id on every order (and from the browser later).
        add("external_id", phone)
        first, _, last = (address.full_name or "").strip().partition(" ")
        add("fn", _clean_name(first))
        add("ln", _clean_name(last))
        # Checkout stores "<area>, <city>"; Meta wants the city alone.
        add("ct", _clean_name(address.city.split(",")[-1]))
    add("country", "bd")
    if order.user_id and order.user.email:
        add("em", order.user.email.strip().lower())

    user_data = dict(hashed)
    for key in ("client_ip_address", "client_user_agent", "fbp", "fbc"):
        if tracking.get(key):
            user_data[key] = tracking[key]
    return user_data


def _custom_data(order) -> dict:
    items = list(order.items.all())
    return {
        "currency": CURRENCY,
        "value": float(order.total),
        "order_id": order.order_number,
        "content_type": "product",
        "content_ids": [i.catalog_id for i in items if i.catalog_id],
        "contents": [
            {"id": i.catalog_id, "quantity": i.quantity, "item_price": float(i.price)}
            for i in items
            if i.catalog_id
        ],
        "num_items": sum(i.quantity for i in items),
    }


def build_event(order, event_name: str, event_id: str, event_time: int) -> dict:
    tracking = order.tracking or {}
    event = {
        "event_name": event_name,
        "event_time": event_time,
        "event_id": event_id,
        "action_source": "website",
        "user_data": _user_data(order),
        "custom_data": _custom_data(order),
    }
    if tracking.get("event_source_url"):
        event["event_source_url"] = tracking["event_source_url"]
    return event


def _post(events: list[dict]) -> None:
    url = f"https://graph.facebook.com/{settings.META_GRAPH_VERSION}/{settings.META_PIXEL_ID}/events"
    payload = {"data": events, "access_token": settings.META_CAPI_TOKEN}
    if settings.META_CAPI_TEST_EVENT_CODE:
        payload["test_event_code"] = settings.META_CAPI_TEST_EVENT_CODE
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    names = ", ".join(f"{e['event_name']} {e['event_id']}" for e in events)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            logger.info("Meta CAPI sent %s: %s", names, response.read(300).decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        # The body explains what Meta rejected (bad token, wrong pixel id, ...).
        body = exc.read(1000).decode("utf-8", "replace")
        logger.error("Meta CAPI rejected %s (HTTP %s): %s", names, exc.code, body)
    except Exception:
        logger.exception("Meta CAPI request failed for %s", names)


def _send(order_id: int, event_name: str, event_id: str, event_time: int) -> None:
    from .models import Order

    try:
        order = (
            Order.objects.select_related("user", "shipping_address")
            .prefetch_related("items")
            .get(pk=order_id)
        )
        _post([build_event(order, event_name, event_id, event_time)])
    except Exception:
        logger.exception("Meta CAPI: could not build %s for order %s", event_name, order_id)


def _send_in_background(order_id: int, event_name: str, event_id: str, event_time: int) -> None:
    def run():
        try:
            _send(order_id, event_name, event_id, event_time)
        finally:
            # This thread opened its own database connection; don't leak it.
            from django.db import connection

            connection.close()

    threading.Thread(target=run, name=f"meta-capi-{event_name}", daemon=True).start()


def send_purchase(order) -> None:
    if not enabled():
        return
    event_time = int(order.created_at.timestamp())
    transaction.on_commit(
        lambda: _send_in_background(order.pk, "Purchase", f"order-{order.order_number}", event_time)
    )


def send_order_confirmed(order) -> None:
    if not enabled():
        return
    if time.time() - order.created_at.timestamp() > MAX_EVENT_AGE_SECONDS:
        # Meta would reject it, and a late confirmation says little about the ad anyway.
        logger.info("Meta CAPI: skipping OrderConfirmed for old order %s", order.order_number)
        return
    event_time = int(time.time())
    transaction.on_commit(
        lambda: _send_in_background(order.pk, "OrderConfirmed", f"confirmed-{order.order_number}", event_time)
    )
