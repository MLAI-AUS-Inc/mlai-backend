"""Team-only participant offers, supplied from protected runtime configuration.

No offer copy, coupon, redemption URL or vendor credentials belong in this module.
"""
import base64
import binascii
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


# Only schema-owned path segments and fixed messages may leave the validator.
# DRF error text can interpolate a coupon/unknown choice; never render it.
_FIELDS = frozenset({"title", "intro", "before_arrival", "offers", "footer", "id",
                     "description", "steps", "callouts", "help", "text", "links",
                     "code", "example", "label", "url", "non_field_errors"})
_MESSAGES = {
    "required": "Required field is missing.",
    "blank": "Must not be blank.",
    "null": "Must not be null.",
    "empty": "Must contain at least one item.",
    "max_length": "Exceeds the schema length limit.",
    "min_length": "Does not meet the schema length requirement.",
    "invalid_choice": "Use a canonical partner ID: autohand, exa or prune.",
    "not_a_list": "Must be a list.",
    "invalid": "Invalid value or type; check the documented schema.",
}


def _diagnostics(errors, path="content"):
    if isinstance(errors, dict):
        for field, children in errors.items():
            # ListField uses integer keys; other keys must belong to our schema.
            segment = f"[{field}]" if isinstance(field, int) else f".{field}" if field in _FIELDS else ".field"
            yield from _diagnostics(children, path + segment)
    elif isinstance(errors, list):
        for index, child in enumerate(errors):
            yield from _diagnostics(child, f"{path}[{index}]" if isinstance(child, (dict, list)) else path)
    else:
        message = _MESSAGES.get(getattr(errors, "code", "invalid"), _MESSAGES["invalid"])
        if path in {"content.offers", "content.offers.non_field_errors"}:
            message = "Require exactly three offers in order: autohand, exa, prune; no duplicates."
        yield f"{path}: {message}"


def validate_credits(raw):
    """Return (validated content, safe diagnostics), never raw input/error text."""
    if not raw:
        return None, ["content: KINDNESS_CREDITS_JSON is not configured."]
    if not isinstance(raw, str) or len(raw) > 100_000:
        return None, ["content: Expected a JSON string of at most 100000 characters."]
    try:
        payload = json.loads(raw)
        serializer = BuilderCreditsSerializer(data=payload)
        if not serializer.is_valid():
            return None, list(_diagnostics(serializer.errors))
        return serializer.validated_data, []
    except (ValueError, TypeError, RecursionError):
        return None, ["content: Invalid JSON or unsupported structure."]


def configured_raw():
    """The configured JSON text: the raw setting, else the base64 one deploys install."""
    raw = getattr(settings, "KINDNESS_CREDITS_JSON", "") or ""
    if raw:
        return raw
    encoded = (getattr(settings, "KINDNESS_CREDITS_ENCODED", "") or "").strip()
    if not encoded:
        return ""
    try:
        # URL-safe base64 (- and _), padding optional: safe in a Compose .env file.
        standard = encoded.replace("-", "+").replace("_", "/")
        return base64.b64decode(standard + "=" * (-len(standard) % 4), validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return ""


def configured_credits():
    """Participant API stays silent and fails closed on invalid configuration."""
    content, _ = validate_credits(configured_raw())
    return content
