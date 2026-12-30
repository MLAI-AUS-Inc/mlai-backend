"""Publication and inventory invariants for a migrated PostgreSQL test database."""
from uuid import uuid4

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import ValidationError

from core.models import User
from shop.catalogue import (
    Conflict, ProductInput, catalogue_data, change_product, prepare_photos, save_product,
)
from shop.models import Product, ProductVariant, ShopAuditEvent, ShopSettings
from shop.tests.test_catalogue_unit import product_fields, upload


class CatalogueDatabaseTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user("catalogue@example.test")
        self.product_id = uuid4()
        ShopSettings.objects.create(hours="Test hours", arrival="Reception", contact="team@example.test")

    def save(self, **fields):
        form = ProductInput(data=product_fields(**fields))
        form.is_valid(raise_exception=True)
        data = form.validated_data
        files = {f"photo_{i}": upload() for i, p in enumerate(data["photos"]) if "id" not in p}
        prepare_photos(data["photos"], files)
        save_product(self.actor, self.product_id, data)
        return catalogue_data()["products"][0]

    def test_draft_and_gallery_are_private_until_republish(self):
        draft = self.save(publish=False)
        self.assertFalse(ProductVariant.objects.exists())
        self.assertFalse(draft["published"])
        self.assertEqual(set(draft["photos"][0]), {"id", "alt"})
        published = self.save(version=1, photos=draft["photos"])
        original = Product.objects.get().published
        changes = self.save(version=2, publish=False, name="Edited", photos=published["photos"])
        self.assertTrue(changes["draft"] and changes["published"])
        self.assertNotEqual(changes["photos"], published["photos"])
        self.assertEqual(Product.objects.get().published.name, "Tee")
        self.save(version=3, name="Edited", photos=changes["photos"])
        self.assertEqual(Product.objects.get().published.name, "Edited")
        self.assertEqual(original.photos.get().pk, published["photos"][0]["id"])
        self.assertEqual(ShopAuditEvent.objects.filter(actor=self.actor).count(), 4)

    def test_catalogue_omits_encoded_fields_and_batches_products(self):
        for _ in range(10):
            self.product_id = uuid4()
            self.save(publish=False)
        with CaptureQueriesContext(connection) as queries:
            catalogue = catalogue_data()
        self.assertEqual(len(catalogue["products"]), 10)
        self.assertLessEqual(len(queries), 5)
        for query in queries:
            self.assertNotIn('"thumbnail"', query["sql"])
            self.assertNotIn('"detail"', query["sql"])

    def test_stale_or_unknown_photo_cannot_overwrite_saved_work(self):
        self.save(publish=False)
        with self.assertRaises(Conflict):
            self.save(version=2)
        with self.assertRaises(ValidationError):
            self.save(version=1, name="Changed", photos=[{"id": str(uuid4()), "alt": "Other"}])
        self.assertEqual(Product.objects.get().revisions.get().name, "Tee")
        self.assertEqual(ShopAuditEvent.objects.count(), 1)

    def test_sold_and_reserved_units_survive_republication(self):
        self.save()
        ProductVariant.objects.update(held=1, committed=2)
        change = {"action": "adjust", "sku": "TEE-M", "version": 1, "reason": "Recount"}
        with self.assertRaises(ValidationError):
            change_product(self.actor, self.product_id, dict(change, delta=-2))
        change_product(self.actor, self.product_id, dict(change, delta=-1))
        self.save(version=2, price_cents=5000)
        variant = ProductVariant.objects.get()
        self.assertEqual((variant.on_hand, variant.available), (3, 0))
        with self.assertRaises(ValidationError):
            self.save(version=3, publish=False, options=[])
        with self.assertRaises(ValidationError):
            self.save(version=3, options=[dict(product_fields()["options"][0], size="L")])
        change_product(self.actor, self.product_id, {"action": "archive", "version": 3})
        product = Product.objects.get()
        self.assertTrue(product.archived)
        self.assertIsNone(product.published)
        self.assertEqual(product.variants.get().committed, 2)

    def test_missing_pickup_settings_blocks_publication_without_creating_product(self):
        ShopSettings.objects.all().delete()
        with self.assertRaises(ValidationError):
            self.save()
        self.assertFalse(Product.objects.exists())
        self.assertEqual(catalogue_data()["pickup"]["version"], 0)
