"""Shop contracts that run with database connections and network disabled."""
import base64
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from PIL import Image
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from shop.catalogue import ProductInput, current_pack, prepare_photos, replace_photos
from shop.images import MAX_BYTES, derivatives
from shop.models import ProductVariant
from shop.pricing import best_pack, unit_points
from shop.views import CatalogueView, PhotoView, ProductView, SettingsView


def product_fields(**fields):
    return {
        "name": "Tee", "version": 0, "description": "Cotton tee", "fit": "",
        "price_cents": 4500, "override_points": None, "override_reason": "",
        "options": [{"sku": "tee-m", "size": "M", "colour": "Black", "opening": 4}],
        "photos": [{"alt": "Front"}], "publish": True, **fields,
    }


def upload(size=(40, 20), *, more=False, format="PNG", orientation=1):
    target = BytesIO()
    exif = Image.Exif()
    exif[274] = orientation
    exif[270] = "private"
    options = {"save_all": True, "append_images": [Image.new("RGB", size, "red")]} if more else {}
    Image.new("RGB", size).save(target, format=format, exif=exif, **options)
    return SimpleUploadedFile("untrusted.jpg", target.getvalue(), "image/jpeg")


class ProductTests(SimpleTestCase):
    def test_exact_rate_and_per_item_rounding(self):
        pack = current_pack()
        self.assertEqual((pack["points"], pack["amount_cents"]), (50, 6399))
        self.assertEqual([unit_points(n, pack) for n in [1, 2500, 4500, 6399, 8500]],
                         [1, 20, 36, 50, 67])
        self.assertIsNone(unit_points(0, pack))
        self.assertIsNone(unit_points(100, None))

    def test_rate_uses_pack_values_only(self):
        packs = {
            "topup_999": dict(currency="usd", points=999, amount_cents=1),
            "zero": dict(currency="aud", points=50, amount_cents=0),
            "bad": dict(currency="aud", points=True, amount_cents=1),
        }
        self.assertIsNone(best_pack(packs))
        packs.update({
            "a": dict(currency="aud", points=7, amount_cents=100),
            "b": dict(currency="aud", points=20, amount_cents=285),
        })
        self.assertEqual(best_pack(packs)["pack_id"], "b")

    def test_publish_requires_complete_fields_but_draft_does_not(self):
        for field, missing in [("description", ""), ("options", []), ("photos", []),
                               ("price_cents", None), ("photos", [{"alt": "  "}])]:
            with self.subTest(field=field):
                data = product_fields(**{field: missing})
                self.assertFalse(ProductInput(data=data).is_valid())
                self.assertTrue(ProductInput(data={**data, "publish": False}).is_valid())
        with patch("shop.catalogue.current_pack", return_value=None):
            self.assertFalse(ProductInput(data=product_fields()).is_valid())

    def test_discount_requires_reason_and_confirmation(self):
        for fields in [{"override_points": 0}, {"override_points": 0.5},
                       {"override_points": 42, "override_reason": " "},
                       {"override_points": 35, "override_reason": "Launch"}]:
            self.assertFalse(ProductInput(data=product_fields(**fields)).is_valid())
        form = ProductInput(data=product_fields(override_points=35, override_reason="Launch",
                                                confirm_discount=True))
        self.assertTrue(form.is_valid(), form.errors)

    def test_normalise_options_and_ignore_client_stock_and_points(self):
        form = ProductInput(data=product_fields(stock=[{"available": 100}], suggested=1))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn("stock", form.validated_data)
        self.assertNotIn("suggested", form.validated_data)
        self.assertEqual(form.validated_data["options"][0]["sku"], "TEE-M")
        original = product_fields()["options"][0]
        for edit in [{"sku": "OTHER", "colour": " black "}, {"sku": "TEE-M", "size": "L"},
                     {"sku": "OTHER", "size": "L", "opening": -1}]:
            data = product_fields(options=[original, {**original, **edit}])
            self.assertFalse(ProductInput(data=data).is_valid())

    def test_availability_excludes_held_and_committed(self):
        self.assertEqual(ProductVariant(on_hand=10, held=4, committed=3).available, 3)


class PhotoTests(SimpleTestCase):
    def test_webp_bounds_orientation_no_metadata_and_no_upscale(self):
        for file, expected in [(upload((2000, 1000), format="JPEG", orientation=6),
                                [(200, 400), (800, 1600)]),
                               (upload(), [(40, 20)] * 2),
                               (upload(format="WEBP"), [(40, 20)] * 2),
                               (upload(format="MPO", more=True), [(40, 20)] * 2)]:  # A JPG as phones write it.
            result = derivatives(file)
            self.assertEqual(set(result), {"thumbnail", "detail"})
            for key, size in zip(("thumbnail", "detail"), expected):
                with Image.open(BytesIO(base64.b64decode(result[key], validate=True))) as image:
                    self.assertEqual(image.format, "WEBP")
                    self.assertEqual(image.size, size)
                    self.assertFalse(image.getexif())

    def test_reject_oversize_corrupt_disguised_animated_and_excessive_pixels(self):
        for file in [SimpleNamespace(size=MAX_BYTES + 1), SimpleUploadedFile("tee.png", b""),
                     SimpleUploadedFile("tee.jpg", b"<svg/>", "image/jpeg"), upload(more=True)]:
            with self.assertRaises(ValueError):
                derivatives(file)
        with patch("shop.images.MAX_PIXELS", 20), self.assertRaises(ValueError):
            derivatives(upload())

    def test_gallery_files_are_bound_to_position(self):
        photo = {"id": uuid4(), "alt": "Front"}
        for photos, files in [([photo, photo], {}), ([photo], {"photo_0": upload()}),
                              ([photo, {"alt": "Back"}], {})]:
            with self.assertRaises(ValidationError):
                prepare_photos(photos, files)
        photos = [photo, {"alt": "Back"}]
        prepare_photos(photos, {"photo_1": upload()})
        self.assertIn("thumbnail", photos[1])
        with self.assertRaises(ValidationError):
            replace_photos(None, None, photos)


class ShopAccessTests(SimpleTestCase):
    def test_admin_routes(self):
        for path, view in (
            ("products/", CatalogueView), (f"products/{uuid4()}/", ProductView),
            (f"photos/{uuid4()}/thumbnail/", PhotoView), ("settings/", SettingsView),
        ):
            match = resolve("/api/v1/community-chat/admin/shop/" + path)
            self.assertIs(match.func.view_class, view)

    def catalogue_response(self, role):
        request = APIRequestFactory().get("/")
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True, is_active=True, pk=1))
        with (
            patch.object(CatalogueView, "throttle_classes", ()),
            patch("community_chat.admin_access.has_verified_installation", return_value=True),
            patch("roo.permissions.mlai_admin_role", return_value=role),
            patch("shop.views.catalogue_data", return_value={}) as read,
        ):
            response = CatalogueView.as_view()(request)
        self.assertEqual(read.called, response.status_code == 200)
        return response

    @override_settings(SHOP_ADMIN_ENABLED=False)
    def test_disabled_even_for_admin(self):
        self.assertEqual(self.catalogue_response("superuser").status_code, 403)

    def test_catalogue_follows_verified_admin_access_by_default(self):
        for role in ("committee", "admin", "superuser", None):
            with self.subTest(role=role):
                self.assertEqual(self.catalogue_response(role).status_code, 200 if role else 403)

    def test_unverified_device_cannot_read_catalogue(self):
        request = APIRequestFactory().get("/")
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True, is_active=True, pk=1))
        with patch.object(CatalogueView, "throttle_classes", ()), patch(
            "community_chat.admin_access.has_verified_installation", return_value=False,
        ):
            response = CatalogueView.as_view()(request)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response["Cache-Control"], "no-store")

    @override_settings(SHOP_ADMIN_ENABLED=True)
    def test_actual_multipart_parser_and_validation_before_write(self):
        for valid in [False, True]:
            request = APIRequestFactory().put("/", {
                "product": json.dumps(product_fields()),
                "photo_0": upload() if valid else SimpleUploadedFile("bad.png", b"corrupt"),
            }, format="multipart")
            force_authenticate(request, user=SimpleNamespace(is_authenticated=True, is_active=True, pk=1))
            with (
                patch.object(ProductView, "throttle_classes", ()),
                patch("community_chat.admin_access.has_verified_installation", return_value=True),
                patch("roo.permissions.mlai_admin_role", return_value="committee"),
                patch("shop.views.save_product") as save,
                patch("shop.views.catalogue_data", return_value={}),
            ):
                response = ProductView.as_view()(request, product_id=uuid4())
            self.assertEqual(response.status_code, 200 if valid else 400, response.data)
            if valid:
                self.assertIn("detail", save.call_args.args[2]["photos"][0])
            else:
                save.assert_not_called()
