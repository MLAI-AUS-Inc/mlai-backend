"""Apparel catalogue, private working copies and inventory."""
from uuid import uuid4

from django.conf import settings
from django.db import models
from django.db.models import F, Q


class ShopSettings(models.Model):
    """Shared instructions. The sales switch is deliberately not editable here."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    version = models.PositiveIntegerField(default=0)
    hours = models.CharField(max_length=240, blank=True)
    arrival = models.TextField(blank=True)
    contact = models.EmailField(blank=True)
    sales_enabled = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(pk=1), name="shop_singleton_settings"),
        ]


class Product(models.Model):
    """Stable product identity and optimistic concurrency token."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    slug = models.SlugField(max_length=150, unique=True)
    version = models.PositiveIntegerField(default=0)
    published = models.ForeignKey(
        "ProductRevision", on_delete=models.SET_NULL, null=True, related_name="+",
    )
    archived = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)


class ProductRevision(models.Model):
    """Editable draft until published. Inventory is reconciled only on publication."""

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="revisions")
    number = models.PositiveIntegerField()
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    fit = models.TextField(blank=True)
    price_cents = models.PositiveIntegerField(null=True)
    override_points = models.PositiveIntegerField(null=True)
    override_reason = models.CharField(max_length=240, blank=True)
    options = models.JSONField(default=list)
    published_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["product", "number"], name="shop_unique_revision"),
            models.UniqueConstraint(fields=["product"], condition=Q(published_at__isnull=True),
                                    name="shop_one_draft"),
            models.CheckConstraint(condition=Q(price_cents__gt=0) | Q(price_cents__isnull=True),
                                   name="shop_positive_price"),
            models.CheckConstraint(
                condition=Q(override_points__isnull=True) |
                (Q(override_points__gt=0) & ~Q(override_reason="")), name="shop_valid_override",
            ),
        ]


class ProductVariant(models.Model):
    """Each sellable combination has its own stable SKU and counts."""

    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="variants")
    sku = models.CharField(max_length=48, unique=True)
    size = models.CharField(max_length=32, blank=True)
    colour = models.CharField(max_length=48, blank=True)
    on_hand = models.PositiveIntegerField(default=0)
    held = models.PositiveIntegerField(default=0)
    committed = models.PositiveIntegerField(default=0)

    @property
    def available(self):
        return self.on_hand - self.held - self.committed

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["product", "size", "colour"], name="shop_unique_option"),
            models.CheckConstraint(condition=Q(on_hand__gte=F("held") + F("committed")),
                                   name="shop_stock_covers_orders"),
        ]


class ProductImage(models.Model):
    """The first photo is the cover. Defer both payloads on catalogue reads."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    revision = models.ForeignKey(ProductRevision, on_delete=models.CASCADE, related_name="photos")
    position = models.PositiveSmallIntegerField()
    alt = models.CharField(max_length=180, blank=True)
    thumbnail = models.TextField()
    detail = models.TextField()

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["revision", "position"], name="shop_gallery_position"),
        ]


class ShopAuditEvent(models.Model):
    """Staff actions and inventory changes, never photo data."""

    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    product = models.ForeignKey(Product, on_delete=models.PROTECT, null=True)
    action = models.CharField(max_length=32)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class Cart(models.Model):
    """A pending Stripe order freezes the cart until paid or released."""

    buyer = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    version = models.PositiveIntegerField(default=0)
    quantities = models.JSONField(default=dict)


class Order(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    buyer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    email = models.EmailField()
    cart_version = models.PositiveIntegerField()
    quote = models.CharField(max_length=64)
    method = models.CharField(max_length=10)
    payment = models.CharField(max_length=24, default="pending", db_index=True)
    fulfilment = models.CharField(max_length=20, default="preparing")
    total_cents = models.PositiveIntegerField()
    total_points = models.PositiveIntegerField(null=True)
    pickup = models.JSONField()
    session_id = models.CharField(max_length=255, null=True, unique=True)
    intent_id = models.CharField(max_length=255, null=True, unique=True)
    refund_id = models.CharField(max_length=255, null=True, unique=True)
    ledger_id = models.CharField(max_length=64, blank=True)
    purchased_microroo = models.PositiveBigIntegerField(default=0)
    refund_plan = models.JSONField(default=dict)
    review = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    paid_at = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["buyer", "cart_version"], name="shop_cart_once"),
            models.UniqueConstraint(fields=["buyer"], condition=Q(payment="pending"),
                                    name="shop_single_pending"),
            models.CheckConstraint(condition=Q(total_cents__gt=0), name="shop_positive_total"),
            models.CheckConstraint(condition=Q(method="stripe") | Q(method="points", total_points__gt=0,
                                                                      total_points__isnull=False),
                                   name="shop_one_payment_method"),
        ]


class OrderLine(models.Model):
    """Original pricing and description are immutable even on exchange."""

    order = models.ForeignKey(Order, related_name="lines", on_delete=models.CASCADE)
    variant = models.ForeignKey(ProductVariant, on_delete=models.PROTECT)
    snapshot = models.JSONField()
    quantity = models.PositiveIntegerField()
    exchanges = models.JSONField(default=list)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "variant"], name="shop_one_line_per_sku"),
            models.CheckConstraint(condition=Q(quantity__gt=0), name="shop_quantity_positive"),
        ]


class PaymentEvent(models.Model):
    order = models.ForeignKey(Order, on_delete=models.PROTECT)
    event_id = models.CharField(max_length=255, unique=True)
    kind = models.CharField(max_length=80)
    created_at = models.DateTimeField(auto_now_add=True)


class OrderEmail(models.Model):
    order = models.ForeignKey(Order, related_name="emails", on_delete=models.CASCADE)
    kind = models.CharField(max_length=32)
    status = models.CharField(max_length=16, default="queued")
    attempts = models.PositiveIntegerField(default=0)
    next_attempt = models.DateTimeField(db_index=True)
    first_attempt = models.DateTimeField(null=True)
    payload = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "kind"], name="shop_one_email_per_kind"),
        ]
