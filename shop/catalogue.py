"""Shop editor validation, draft revisions and stock reconciliation."""
from uuid import UUID

from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone
from django.utils.text import slugify
from rest_framework import serializers
from rest_framework.exceptions import APIException, ValidationError

from roo.services import PointsPurchaseService

from .images import derivatives
from .models import Product, ProductImage, ProductRevision, ProductVariant, ShopAuditEvent, ShopSettings
from .pricing import best_pack, unit_points


class Conflict(APIException):
    status_code = 409
    default_detail = "This changed in another session. Reopen it before saving again."


class PickupInput(serializers.Serializer):
    sales_enabled = serializers.BooleanField(read_only=True)
    version = serializers.IntegerField(min_value=0)
    hours = serializers.CharField(max_length=240)
    arrival = serializers.CharField(max_length=1000)
    contact = serializers.EmailField(max_length=254)


class OptionInput(serializers.Serializer):
    sku = serializers.RegexField(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}$")
    size = serializers.CharField(max_length=32, allow_blank=True)
    colour = serializers.CharField(max_length=48, allow_blank=True)
    opening = serializers.IntegerField(min_value=0, max_value=1000000)

    def validate_sku(self, value):
        return value.upper()


class PhotoInput(serializers.Serializer):
    id = serializers.UUIDField(required=False)
    alt = serializers.CharField(max_length=180, allow_blank=True)


class ProductInput(serializers.Serializer):
    version = serializers.IntegerField(min_value=0)
    name = serializers.CharField(max_length=120)
    description = serializers.CharField(max_length=5000, allow_blank=True)
    fit = serializers.CharField(max_length=2000, allow_blank=True)
    price_cents = serializers.IntegerField(min_value=1, max_value=99999999, allow_null=True)
    override_points = serializers.IntegerField(min_value=1, max_value=1000000, allow_null=True)
    override_reason = serializers.CharField(max_length=240, allow_blank=True)
    options = OptionInput(many=True, max_length=100)
    photos = PhotoInput(many=True, max_length=10)
    publish = serializers.BooleanField(default=False)
    confirm_discount = serializers.BooleanField(default=False)

    def validate_options(self, options):
        seen, codes = set(), set()
        for option in options:
            key = (option["size"].casefold(), option["colour"].casefold())
            if key in seen or option["sku"] in codes:
                raise ValidationError("Each option needs a distinct size, colour combination and SKU.")
            seen.add(key)
            codes.add(option["sku"])
        return options

    def validate(self, data):
        suggested = unit_points(data["price_cents"], current_pack())
        manual = data["override_points"]
        if manual is not None:
            if not data["override_reason"]:
                raise ValidationError("Add a reason for the promotional price.")
            if suggested and manual < suggested and not data["confirm_discount"]:
                raise ValidationError("Confirm the reduced points price before saving.")
        else:
            data["override_reason"] = ""
        if data["publish"]:
            if not data["description"] or not data["price_cents"] or not data["options"]:
                raise ValidationError("Add a description, AUD price and inventory before publishing.")
            if not data["photos"] or any(not p["alt"] for p in data["photos"]):
                raise ValidationError("Add a cover photo and describe each photo before publishing.")
            if not (manual or suggested):
                raise ValidationError("Automatic pricing is unavailable. Check the top-up packs.")
        return data


def current_pack():
    return best_pack(PointsPurchaseService.ROO_TOPUP_PACKS)


def pickup_data(settings):
    return PickupInput(settings).data


def catalogue_data():
    pack = current_pack()
    rows = []
    latest = ProductRevision.objects.order_by("-number").prefetch_related(
        Prefetch("photos", queryset=ProductImage.objects.only("id", "revision_id", "alt")),
    )[:1]
    products = Product.objects.order_by("-updated_at").prefetch_related(
        "variants", Prefetch("revisions", queryset=latest, to_attr="latest"),
    )
    for product in products:
        if not product.latest:
            continue
        revision = product.latest[0]
        options = [
            {"sku": v.sku, "size": v.size, "colour": v.colour, "on_hand": v.on_hand,
             "committed": v.committed, "held": v.held, "available": v.available}
            for v in product.variants.all()
        ]
        rows.append({
            "id": product.id, "slug": product.slug, "version": product.version,
            "published": bool(product.published_id), "archived": product.archived,
            "draft": revision.published_at is None, "name": revision.name,
            "description": revision.description, "fit": revision.fit,
            "price_cents": revision.price_cents, "override_points": revision.override_points,
            "override_reason": revision.override_reason, "options": revision.options,
            "stock": options,
            "photos": [{"id": p.id, "alt": p.alt} for p in revision.photos.all()],
        })
    return {
        "products": rows, "pack": pack,
        "pickup": pickup_data(ShopSettings.objects.filter(pk=1).first() or ShopSettings()),
    }


def prepare_photos(photos, files):
    """Decode uploads outside the transaction. Existing IDs are checked under lock."""
    expected = {f"photo_{i}" for i, photo in enumerate(photos) if "id" not in photo}
    ids = [photo["id"] for photo in photos if "id" in photo]
    if (len(ids) != len(set(ids)) or set(files) != expected
            or any(len(files.getlist(k)) != 1 for k in expected if hasattr(files, "getlist"))):
        raise ValidationError("Check the gallery and reselect any missing photos.")
    for i, photo in enumerate(photos):
        if "id" not in photo:
            try:
                photo.update(derivatives(files[f"photo_{i}"]))
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc


def replace_photos(previous, revision, photos):
    stored = {p.id: p for p in previous.photos.all()} if previous else {}
    output = []
    for position, photo in enumerate(photos):
        if "id" in photo:
            old = stored.get(photo["id"])
            if old is None:
                raise ValidationError("This photo does not belong to the current product revision.")
            photo = {"alt": photo["alt"], "thumbnail": old.thumbnail, "detail": old.detail}
        output.append(ProductImage(revision=revision, position=position, **photo))
    revision.photos.all().delete()
    ProductImage.objects.bulk_create(output)


def check_skus(product, options, publish):
    existing = {v.sku: v for v in product.variants.select_for_update().order_by("sku")}
    codes = {o["sku"] for o in options}
    if ProductVariant.objects.filter(sku__in=codes).exclude(product=product).exists():
        raise ValidationError("A stock code is already in use on another product.")
    if existing.keys() - codes:
        raise ValidationError("Keep published stock codes. Adjust their count separately.")
    for option in options:
        variant = existing.get(option["sku"])
        if variant:
            if (variant.size, variant.colour) != (option["size"], option["colour"]):
                raise ValidationError("The size and colour of a published SKU cannot change.")
        elif publish:
            ProductVariant.objects.create(
                product=product, sku=option["sku"], size=option["size"],
                colour=option["colour"], on_hand=option["opening"],
            )


@transaction.atomic
def save_product(actor, product_id: UUID, data):
    """Serialise changes per product and publish the complete gallery atomically."""
    version = data.pop("version")
    publish = data.pop("publish")
    data.pop("confirm_discount")
    photos = data.pop("photos")
    if publish:
        settings = ShopSettings.objects.select_for_update().filter(pk=1).first()
        if not settings or not (settings.hours and settings.arrival and settings.contact):
            raise ValidationError("Save collection details in Shop settings before publishing.")
    if version == 0:
        slug = slugify(data["name"]) or "product"
        product = Product.objects.create(pk=product_id, slug=f"{slug}-{product_id.hex[:8]}")
    else:
        product = Product.objects.select_for_update().filter(pk=product_id).first()
        if not product or product.version != version:
            raise Conflict()
    previous = product.revisions.order_by("-number").first()
    check_skus(product, data["options"], publish)
    log = {
        "price_cents": data["price_cents"], "override_points": data["override_points"],
        "override_reason": data["override_reason"], "version": version + 1,
        "previous_override": previous.override_points if previous else None,
        "previous_price": previous.price_cents if previous else None,
        "pack": current_pack(), "options": data["options"],
        "photos": [str(p["id"]) if "id" in p else "upload" for p in photos],
    }
    if previous and not previous.published_at:
        revision = previous
        for name, value in data.items():
            setattr(revision, name, value)
    else:
        revision = ProductRevision(product=product, number=version + 1, **data)
    if publish:
        revision.published_at = timezone.now()
    revision.save()
    replace_photos(previous, revision, photos)
    if publish:
        product.published = revision
        product.archived = False
    product.version += 1
    product.save()
    ShopAuditEvent.objects.create(
        actor=actor, product=product, action="publish" if publish else "save_draft", details=log,
    )


class ChangeInput(serializers.Serializer):
    version = serializers.IntegerField(min_value=1)
    action = serializers.ChoiceField(choices=("unpublish", "archive", "adjust"))
    sku = serializers.CharField(max_length=48, required=False)
    delta = serializers.IntegerField(min_value=-1000000, max_value=1000000, required=False)
    reason = serializers.CharField(max_length=240, required=False)


@transaction.atomic
def change_product(actor, product_id, data):
    product = Product.objects.select_for_update().filter(pk=product_id).first()
    if not product or product.version != data["version"]:
        raise Conflict()
    if data["action"] == "adjust":
        if not all(data.get(k) for k in ("sku", "reason", "delta")):
            raise ValidationError("Include the stock code, change in units and reason.")
        variant = product.variants.select_for_update().filter(sku=data["sku"]).first()
        if not variant or variant.available + data["delta"] < 0:
            raise ValidationError("Check the stock code and leave enough units for current orders.")
        variant.on_hand += data["delta"]
        if variant.on_hand > 1000000:
            raise ValidationError("The stock count is too large.")
        variant.save(update_fields=["on_hand"])
    else:
        product.published = None
        product.archived = data["action"] == "archive"
    product.version += 1
    product.save()
    ShopAuditEvent.objects.create(actor=actor, product=product, action=data["action"], details=data)
