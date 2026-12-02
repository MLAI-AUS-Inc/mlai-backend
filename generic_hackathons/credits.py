"""Team-only participant offers, supplied from protected runtime configuration.

No offer copy, coupon, redemption URL or vendor credentials belong in this module.
"""
import json
from urllib.parse import urlsplit

from django.conf import settings
from rest_framework import serializers


class CreditLinkSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=200)
    url = serializers.URLField(max_length=2000)

    def validate_url(self, value):
        parsed = urlsplit(value)
        if parsed.scheme != "https" or parsed.username or parsed.password:
            raise serializers.ValidationError("Expected an HTTPS link without credentials.")
        return value


class CreditStepSerializer(serializers.Serializer):
    text = serializers.CharField(max_length=8000)
    links = CreditLinkSerializer(many=True, default=list)
    code = serializers.CharField(max_length=500, required=False)
    example = serializers.CharField(max_length=8000, required=False)


class CreditOfferSerializer(serializers.Serializer):
    id = serializers.ChoiceField(choices=["autohand", "exa", "prune"])
    title = serializers.CharField(max_length=300)
    description = serializers.CharField(max_length=8000)
    steps = CreditStepSerializer(many=True, allow_empty=False)
    callouts = serializers.ListField(child=serializers.CharField(max_length=8000), default=list)
    help = serializers.ListField(child=serializers.CharField(max_length=2000), default=list)


class BuilderCreditsSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=300)
    intro = serializers.CharField(max_length=8000)
    before_arrival = serializers.ListField(child=serializers.CharField(max_length=2000), allow_empty=False)
    offers = CreditOfferSerializer(many=True, min_length=3, max_length=3)
    footer = serializers.ListField(child=serializers.CharField(max_length=2000), allow_empty=False)

    def validate_offers(self, offers):
        if [offer["id"] for offer in offers] != ["autohand", "exa", "prune"]:
            raise serializers.ValidationError("All three partners are required, in display order.")
        return offers


def configured_credits():
    """Missing/malformed configuration fails closed; never log its value or errors."""
    raw = getattr(settings, "KINDNESS_CREDITS_JSON", "")
    if not raw or len(raw) > 100_000:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return None
    serializer = BuilderCreditsSerializer(data=payload)
    if not serializer.is_valid():
        return None
    return serializer.validated_data
