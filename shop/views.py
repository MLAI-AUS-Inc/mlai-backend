"""Chat account APIs for the guarded catalogue editor."""
import base64
import json

from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from community_chat.admin_access import AdminError
from community_chat.admin_views import MlaiAdminView

from .access import can_manage_shop
from .catalogue import (
    ChangeInput, Conflict, PickupInput, ProductInput, catalogue_data,
    change_product, prepare_photos, save_product,
)
from .models import ProductImage, ShopAuditEvent, ShopSettings


class ShopAdminView(MlaiAdminView):
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not can_manage_shop(request.user):
            raise AdminError()

    def handle_exception(self, exc):
        if isinstance(exc, ValidationError):
            def first(detail):
                if isinstance(detail, dict):
                    return next((first(v) for v in detail.values() if v), "Check the form.")
                if isinstance(detail, list):
                    return next((first(v) for v in detail if v), "Check the form.")
                return str(detail)

            return Response({"detail": first(exc.detail)}, status=400)
        return super().handle_exception(exc)


class CatalogueView(ShopAdminView):
    def get(self, request):
        return Response(catalogue_data())


class ProductView(ShopAdminView):
    def put(self, request, product_id):
        try:
            payload = json.loads(request.data["product"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError("Check the product fields.") from exc
        form = ProductInput(data=payload)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        prepare_photos(data["photos"], request.FILES)
        try:
            save_product(request.user, product_id, data)
        except IntegrityError as exc:
            # Two initial saves or concurrent first use of the same stock code.
            raise Conflict("Reopen the catalogue and check for a duplicate stock code.") from exc
        return Response(catalogue_data())

    def patch(self, request, product_id):
        form = ChangeInput(data=request.data)
        form.is_valid(raise_exception=True)
        change_product(request.user, product_id, form.validated_data)
        return Response(catalogue_data())


class SettingsView(ShopAdminView):
    def put(self, request):
        form = PickupInput(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        with transaction.atomic():
            settings, _ = ShopSettings.objects.select_for_update().get_or_create(pk=1)
            if settings.version != data.pop("version"):
                raise Conflict()
            for field, value in data.items():
                setattr(settings, field, value)
            settings.version += 1
            settings.save()
            ShopAuditEvent.objects.create(
                actor=request.user, action="pickup_settings", details={"version": settings.version},
            )
        return Response(catalogue_data())


class PhotoView(ShopAdminView):
    def get(self, request, photo_id, size):
        if size not in ("detail", "thumbnail"):
            raise Http404
        photo = get_object_or_404(ProductImage.objects.only(size), pk=photo_id)
        return HttpResponse(base64.b64decode(getattr(photo, size)), content_type="image/webp")
