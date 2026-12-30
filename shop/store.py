"""Member catalogue and server-priced carts. Never expose a draft or client-supplied price."""
import hashlib
import json

from django.conf import settings
from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from core.models import User
from roo.services import InsufficientBalanceError, PointsService
from .catalogue import Conflict, current_pack, pickup_data
from .models import Cart, Order, OrderLine, Product, ProductImage, ProductVariant, ShopSettings
from .pricing import unit_points

OFFICE = "MLAI office at Stone & Chalk, 121 King Street, Melbourne VIC 3000"


def stripe_enabled():
    prefix = ("sk_live_", "rk_live_") if settings.SHOP_STRIPE_LIVE else ("sk_test_", "rk_test_")
    return bool(settings.SHOP_STRIPE_WEBHOOK_SECRET and settings.SHOP_STRIPE_KEY.startswith(prefix))


def pickup(config):
    return {**pickup_data(config), "office": OFFICE}


def price(revision, pack):
    return revision.override_points or unit_points(revision.price_cents, pack)


def products(pack):
    result = []
    for product in Product.objects.filter(archived=False, published__isnull=False).select_related(
        "published"
    ).prefetch_related("variants", Prefetch("published__photos", queryset=ProductImage.objects.only("id", "revision_id", "alt"))).order_by("published__name"):
        r = product.published
        result.append({
            "slug": product.slug, "name": r.name, "description": r.description, "fit": r.fit,
            "price_cents": r.price_cents, "points": price(r, pack),
            "photos": [{"id": p.pk, "alt": p.alt} for p in r.photos.all()],
            "options": [{"sku": v.sku, "size": v.size, "colour": v.colour,
                         "available": v.available} for v in product.variants.all()],
        })
    return result


def inventory(skus, *, lock=False):
    """Lock parents before variants, in stable order like the editor."""
    if lock:
        owners = ProductVariant.objects.filter(sku__in=skus).values("product_id")
        list(Product.objects.filter(pk__in=owners).order_by("pk").select_for_update())
    rows = ProductVariant.objects.filter(sku__in=skus).select_related("product__published").order_by("sku")
    if lock:
        rows = rows.select_for_update(of=("self",))
    return {row.sku: row for row in rows}


def quote(cart, variants, config, pack):
    lines, errors = [], []
    for sku, quantity in sorted(cart.quantities.items()):
        variant = variants.get(sku)
        revision = variant and not variant.product.archived and variant.product.published
        if not revision:
            errors.append(f"{sku} is no longer available. Remove it to continue.")
            lines.append({"sku": sku, "name": sku, "quantity": quantity, "available": 0,
                          "size": "", "colour": "", "cents": 0, "points": None})
            continue
        if quantity > variant.available:
            errors.append(f"{sku} has {variant.available} available. Update its quantity.")
        lines.append({
            "sku": sku, "name": revision.name, "size": variant.size, "colour": variant.colour,
            "quantity": quantity, "available": variant.available, "revision": revision.pk,
            "cents": revision.price_cents, "points": price(revision, pack),
            "source": "promotion" if revision.override_points else pack,
        })
    cents = sum(line["cents"] * line["quantity"] for line in lines)
    points = (sum(line["points"] * line["quantity"] for line in lines)
              if all(line["points"] for line in lines) else None)
    basis = [cart.version, pickup(config), [{k: v for k, v in line.items() if k != "available"}
                                             for line in lines]]
    return {"version": cart.version, "lines": lines, "cents": cents, "points": points,
            "errors": errors, "quote": hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()}


def reserved_cart(order):
    # Preserve the submitted quote even if a product is now archived or the held units sold out.
    return {"version": order.cart_version, "quote": order.quote, "errors": [],
            "cents": order.total_cents, "points": order.total_points,
            "lines": [{**line.snapshot, "available": line.quantity} for line in order.lines.all()]}


def store_data(user):
    config = ShopSettings.objects.filter(pk=1).first() or ShopSettings()
    pending = Order.objects.filter(buyer=user, payment="pending").first()
    cart = Cart.objects.filter(buyer=user).first() or Cart(buyer=user)
    pack = current_pack()
    return {
        "products": products(pack), "pickup": pending.pickup if pending else pickup(config),
        "open": config.sales_enabled,
        "stripe": stripe_enabled(), "cart": reserved_cart(pending) if pending else quote(
            cart, inventory(cart.quantities), config, pack),
        "balance": PointsService.microroo_to_legacy_whole(PointsService.get_available_microroo(user)),
        "pending": pending.pk if pending else None,
    }


def locked_cart(user):
    User.objects.select_for_update().get(pk=user.pk)
    return Cart.objects.select_for_update().get_or_create(buyer=user)[0]


@transaction.atomic
def edit_cart(user, version, sku, quantity):
    cart = locked_cart(user)
    if cart.version != version or Order.objects.filter(buyer=user, payment="pending").exists():
        raise Conflict("Your cart changed or has an outstanding payment. Review it again.")
    if quantity:
        variant = inventory([sku]).get(sku)
        if not variant or variant.product.archived or not variant.product.published_id:
            raise Conflict("This option is no longer available.")
        if quantity > variant.available:
            raise Conflict(f"Only {variant.available} of {sku} left.")
        cart.quantities[sku] = quantity
        if len(cart.quantities) > 50:
            raise ValidationError("Choose up to 50 different options per order.")
    else:
        cart.quantities.pop(sku, None)
    cart.version += 1
    cart.save()


def move(variant, quantity, action):
    """All callers hold the variant lock. Database constraints also protect all three counts."""
    on_hand, held, committed = {
        "hold": (0, 1, 0), "release": (0, -1, 0), "capture": (0, -1, 1),
        "commit": (0, 0, 1), "collect": (-1, 0, -1), "uncommit": (0, 0, -1),
        "remove": (-1, 0, 0), "return": (1, 0, 0),
    }[action]
    variant.on_hand += quantity * on_hand
    variant.held += quantity * held
    variant.committed += quantity * committed
    if min(variant.available, variant.held, variant.committed) < 0:
        raise Conflict(f"Stock changed for {variant.sku}. Review the order.")
    variant.save(update_fields=["on_hand", "held", "committed"])


def settle(order, cart, paid):
    from .mail import enqueue

    if cart.version != order.cart_version:
        raise Conflict("Cart version does not match the reserved order.")
    if paid:
        order.paid_at = timezone.now()
        order.payment = "paid"
        cart.quantities = {}
        enqueue(order, "shop_receipt")
    else:
        order.payment = "expired"
    cart.version += 1
    cart.save()
    order.save()


@transaction.atomic
def checkout(user, version, fingerprint, method):
    if method not in ("stripe", "points"):
        raise ValidationError("Choose one payment method for the full order.")
    cart = locked_cart(user)
    existing = Order.objects.filter(buyer=user, cart_version=version).first()
    if existing:
        if existing.quote != fingerprint or existing.method != method:
            raise Conflict("This order has already been submitted. Check My orders.")
        return existing
    if version != cart.version or not cart.quantities:
        raise Conflict("Your cart has changed. Review it before paying.")
    config = ShopSettings.objects.select_for_update().filter(pk=1).first()
    if not config or not config.sales_enabled or not settings.SHOP_ENABLED:
        raise Conflict("Sales are paused.")
    variants = inventory(cart.quantities, lock=True)
    summary = quote(cart, variants, config, current_pack())
    if summary["errors"]:
        raise Conflict(" ".join(summary["errors"]))
    if summary["quote"] != fingerprint:
        raise Conflict("Product, price or pickup details changed. Review your updated cart.")
    if method == "stripe" and (not stripe_enabled() or not 50 <= summary["cents"] <= 99999999):
        raise ValidationError("Stripe is unavailable for this total.")
    if method == "points" and not summary["points"]:
        raise Conflict("Points pricing is unavailable.")
    if not user.email or summary["cents"] > 2147483647 or (summary["points"] or 0) > 2147483647:
        raise ValidationError("Check your email address and cart total.")
    order = Order.objects.create(
        buyer=user, email=user.email, cart_version=version, quote=fingerprint, method=method,
        pickup=pickup(config), total_cents=summary["cents"], total_points=summary["points"],
    )
    for line in summary["lines"]:
        variant = variants[line["sku"]]
        quantity = line["quantity"]
        move(variant, quantity, "hold" if method == "stripe" else "commit")
        OrderLine.objects.create(order=order, variant=variant, quantity=quantity,
                                 snapshot={k: v for k, v in line.items() if k != "available"})
    if method == "points":
        try:
            ledger, _ = PointsService.spend(
                user=user, delta=order.total_points, source="MERCH", description=f"MLAI shop {order.pk}",
                created_by_slack_id=None, idempotency_key=f"shop:{order.pk}:spend",
                reference_type="SHOP_ORDER", reference_id=str(order.pk),
            )
        except InsufficientBalanceError as exc:
            raise Conflict("Insufficient spendable Roo Points. Review your balance.") from exc
        order.ledger_id = str(ledger.pk)
        order.purchased_microroo = -ledger.purchased_delta_microroo
        settle(order, cart, True)
    return order
