"""Play Billing for digital Roo Points. Prices and payment UI come from Play."""
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from roo.models import GooglePlayPurchase, PointsAccount
from roo.play_purchases import catalogue, grant
from roo.play_verification import PRODUCTS, InvalidPurchase, Unavailable, binding, consume, verify

from .authentication import CommunityChatAccountAuthentication
from .onboarding import has_community_access, require_community_access
from .privacy import locked_privacy_session
from .privacy_views import StrictSerializer
from .throttles import CommunityChatScopedThrottle


class PlayRequest(StrictSerializer):
    product_id = serializers.ChoiceField(choices=list(PRODUCTS))
    purchase_token = serializers.CharField(max_length=4096, trim_whitespace=False, write_only=True)


def balances(user):
    return PointsAccount.objects.filter(user=user).values(
        "digital_balance_microroo", "digital_refund_debt_microroo",
    ).first() or {"digital_balance_microroo": 0, "digital_refund_debt_microroo": 0}


class PlayBase(APIView):
    authentication_classes = (CommunityChatAccountAuthentication,)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (CommunityChatScopedThrottle,)
    community_chat_throttle_scope = "community_chat_session"


class PlayCatalogue(PlayBase):
    def get(self, request):
        user = request.user
        products = catalogue(user) if has_community_access(user) else []
        return Response({
            "available": bool(products), "app_account_token": binding(user),
            "products": products, **balances(user),
        }, headers={"Cache-Control": "no-store"})


class PlayTransaction(PlayBase):
    def post(self, request):
        body = PlayRequest(data=request.data)
        body.is_valid(raise_exception=True)
        token = body.validated_data["purchase_token"]
        product = body.validated_data["product_id"]
        try:
            receipt = verify(product, token)
            with locked_privacy_session(request.community_chat_account_session) as (user, _):
                require_community_access(user)
                row = grant(user, receipt)
            # Never hold database locks during a network call. If the response
            # is lost, the next delivery reuses the same grant.
            if not row.refunded_at and not row.consumed_at:
                if not receipt.consumed:
                    consume(product, token)
                GooglePlayPurchase.objects.filter(
                    pk=row.pk, consumed_at__isnull=True,
                ).update(consumed_at=timezone.now())
            row.refresh_from_db()
            return Response({
                "acknowledged": True, "transaction_id": row.fingerprint,
                "product_id": product, "status": "refunded" if row.refunded_at else "credited",
                "eligible_product_ids": [item["id"] for item in catalogue(user)], **balances(user),
            }, headers={"Cache-Control": "no-store"})
        except InvalidPurchase as exc:
            return Response({"code": str(exc)}, status=400)
        except Unavailable:
            return Response({"code": "play_verification_unavailable"}, status=503,
                            headers={"Retry-After": "2"})
