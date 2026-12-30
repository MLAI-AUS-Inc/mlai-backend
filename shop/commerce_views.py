"""Chat account, operator and signed webhook entry points for the apparel shop."""
import base64

import stripe
from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from community_chat.admin_views import MlaiAdminView
from community_chat.authentication import CommunityChatAccountAuthentication
from system_email.models import SystemEmail

from . import mail, operations, payments, store
from .catalogue import Conflict
from .models import Order, ProductImage, ShopAuditEvent, ShopSettings
from .views import ShopAdminView


def parse(form, request):
    if not isinstance(request.data, dict) or request.data.keys() - form.fields.keys():
        raise ValidationError("Unexpected fields. Choose one action.")
    form.is_valid(raise_exception=True)
    return form.validated_data


class MemberView(MlaiAdminView):
    authentication_classes = (CommunityChatAccountAuthentication,)
    admin_only = False

    def handle_exception(self, exc):
        if isinstance(exc, ValidationError) and isinstance(exc.detail, list) and exc.detail:
            return Response({"detail": str(exc.detail[0])}, status=400)
        return super().handle_exception(exc)

    community_chat_throttle_scope = "community_chat_shop"

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not settings.SHOP_ENABLED or not request.user.is_active:
            raise Http404


class StoreView(MemberView):
    def get(self, request):
        return Response(store.store_data(request.user))


class PhotoView(MemberView):
    def get(self, request, photo_id, size):
        if size not in {"thumbnail", "detail"}:
            raise Http404
        photo = get_object_or_404(
            ProductImage.objects.only(size), pk=photo_id, revision__product__archived=False,
            revision__product__published_id=F("revision_id"),
        )
        return HttpResponse(base64.b64decode(getattr(photo, size)), content_type="image/webp")


class CartInput(serializers.Serializer):
    version = serializers.IntegerField(min_value=0)
    sku = serializers.CharField(max_length=48)
    quantity = serializers.IntegerField(min_value=0, max_value=99)


class CartView(MemberView):
    def put(self, request):
        store.edit_cart(request.user, **parse(CartInput(data=request.data), request))
        return Response(store.store_data(request.user))


class CheckoutInput(serializers.Serializer):
    version = serializers.IntegerField(min_value=0)
    quote = serializers.RegexField(r"^[0-9a-f]{64}$", source="fingerprint")
    method = serializers.ChoiceField(choices=["points", "stripe"])


def checkout_response(order, cancel=False):
    try:
        order, url = payments.sync_session(order, cancel)
    except (stripe.StripeError, ValueError):
        return Response({"detail": "Payment is unconfirmed. Open My orders to check or resume."}, status=503)
    return Response({"id": order.pk, "payment": order.payment, "url": url})


class CheckoutView(MemberView):
    def post(self, request):
        data = parse(CheckoutInput(data=request.data), request)
        return checkout_response(store.checkout(request.user, **data))


class ResumeView(MemberView):
    def post(self, request, pk, action):
        if action not in {"resume", "cancel", "check"}:
            raise Http404
        order = get_object_or_404(Order, pk=pk, buyer=request.user, method="stripe")
        return checkout_response(order, cancel=action == "cancel")


def orders(rows, staff=False):
    rows = list(rows.prefetch_related("lines", "emails").order_by("-created_at"))
    deliveries, history = {}, {}
    if staff:
        keys = [f"shop/{o.pk}/{m.kind}" for o in rows for m in o.emails.all()]
        deliveries = dict(SystemEmail.objects.filter(idempotency_key__in=keys).values_list(
            "idempotency_key", "status"))
        for order_id, action, when, actor, details in ShopAuditEvent.objects.filter(
            details__order__in=[str(o.pk) for o in rows],
        ).order_by("created_at").values_list("details__order", "action", "created_at", "actor_id", "details"):
            history.setdefault(order_id, []).append({
                "action": action, "when": when, "actor": actor, "reason": details.get("reason", ""),
            })
    output = []
    for order in rows:
        lines = list(order.lines.all())
        record = {
            "id": order.pk, "created": order.created_at, "paid": order.paid_at,
            "payment": order.payment, "method": order.method, "fulfilment": order.fulfilment,
            "pickup": order.pickup, "cents": order.total_cents, "points": order.total_points,
            "review": bool(order.review),
            "lines": [{**line.snapshot, "exchanges": line.exchanges} for line in lines],
        }
        if staff:
            record.update({
                "email": order.email, "reference": order.ledger_id or order.intent_id or order.session_id,
                "review_reason": order.review, "updated": order.updated_at.isoformat(),
                "stock": operations.quantities(lines), "history": history.get(str(order.pk), []),
                "emails": [{
                    "kind": m.kind, "status": m.status,
                    "retryable": mail.retryable(order, m),
                    "delivery": deliveries.get(f"shop/{order.pk}/{m.kind}"),
                } for m in order.emails.all()],
            })
        output.append(record)
    return output


class OrdersView(MemberView):
    def get(self, request):
        return Response({"orders": orders(Order.objects.filter(buyer=request.user))})


class OperationInput(serializers.Serializer):
    action = serializers.ChoiceField(choices=["ready", "collect", "refund", "exchange", "retry_email"])
    reason = serializers.CharField(max_length=240, required=False)
    sellable = serializers.DictField(child=serializers.IntegerField(min_value=0, max_value=9900), required=False)
    sku = serializers.CharField(max_length=48, required=False)
    to = serializers.CharField(max_length=48, required=False)
    quantity = serializers.IntegerField(min_value=1, max_value=99, required=False)
    sellable_return = serializers.BooleanField(required=False)
    expected = serializers.CharField(max_length=64, required=False)


class AdminOrdersView(ShopAdminView):
    def get(self, request):
        permissions = operations.capabilities(request.user)
        if not any(permissions.values()):
            raise PermissionDenied()
        return Response({"orders": orders(Order.objects.all(), staff=True), **permissions})

    def post(self, request, pk):
        data = parse(OperationInput(data=request.data), request)
        try:
            operations.operate(request.user, pk, data)
        except Order.DoesNotExist as exc:
            raise Http404 from exc
        return self.get(request)


class SalesView(ShopAdminView):
    @transaction.atomic
    def post(self, request):
        if not isinstance(request.data, dict):
            raise ValidationError("Check the sales settings.")
        enabled = request.data.get("enabled")
        config = get_object_or_404(ShopSettings.objects.select_for_update(), pk=1)
        if type(enabled) is not bool or config.version != request.data.get("version"):
            raise Conflict("Pickup settings changed. Refresh before changing sales.")
        if enabled and (not settings.SHOP_ENABLED or not store.stripe_enabled()
                        or not settings.SYSTEM_EMAIL_RESEND_API_KEY or not settings.MLAI_SYSTEM_FROM_EMAIL
                        or not (config.arrival and config.hours and config.contact)):
            raise ValidationError("Configure the member shop, Stripe, Resend and pickup details before opening.")
        config.sales_enabled = enabled
        config.version += 1
        config.save()
        ShopAuditEvent.objects.create(actor=request.user, action="open_sales" if enabled else "pause_sales")
        from .catalogue import catalogue_data
        return Response(catalogue_data())


class WebhookView(APIView):
    authentication_classes = ()
    permission_classes = ()
    throttle_classes = ()

    def post(self, request):
        try:
            payments.process_event(request.body, request.headers.get("Stripe-Signature", ""))
        except (ValueError, KeyError, TypeError, stripe.SignatureVerificationError):
            return Response(status=400)
        except Order.DoesNotExist:
            return Response(status=404)
        except stripe.StripeError:
            return Response(status=503)
        return Response(status=200)
