"""Explicit transport capabilities; a configured read service is not a generator.

Default false preserves existing production behavior. HTTP admission and domain
billing/claim seams share this guard; a remote405/refund is never admission.
"""
from django.conf import settings
from rest_framework.exceptions import APIException

CODE = "content_service_read_only"
DETAIL = "Saved article reading and downloads are available. Generation, preview and publication are unavailable."


def read_only():
    return getattr(settings, "CONTENT_FACTORY_READ_ONLY", False) is True


def configured():
    return bool(str(getattr(settings, "CONTENT_FACTORY_URL", "") or "").strip()
                and (getattr(settings, "CONTENT_FACTORY_API_KEY", None)
                     or not getattr(settings, "IS_LOCAL_ENV", False)))


def writable():
    return configured() and not read_only()


def reviewed_start_enabled(operation):
    """Allow a subset of reviewed starts while keeping prior orders recoverable."""
    if not getattr(settings, "MY_STARTUP_REVIEWED_ORDERS_ENABLED", False):
        return False
    enabled = {name.strip() for name in settings.MY_STARTUP_REVIEWED_OPERATIONS.split(",")}
    if operation == "switch":
        # Do not stop a working original if its replacement cannot be started.
        return {"switch", "article"} <= enabled
    return operation in ("article", "research") and operation in enabled


def refusal_payload():
    code = CODE if read_only() else "content_service_unavailable"
    detail = DETAIL if read_only() else "Article generation is unavailable. Your saved work remains available."
    return {"code": code, "reasonCode": code, "detail": detail, "retryable": False,
            "contentService": {"readOnly": read_only(), "savedContentRead": configured(), "generation": False,
                               "research": False, "preview": False, "publication": False}}


class ContentServiceReadOnly(APIException):
    status_code = 503
    default_code = CODE

    def __init__(self):
        super().__init__(refusal_payload()["detail"])
        # Preserve capability booleans; APIException otherwise coerces every
        # nested value into an ErrorDetail string.
        self.detail = refusal_payload()


def require_writable():
    if not writable():
        raise ContentServiceReadOnly()


def project_capabilities(capabilities):
    if writable():
        return capabilities
    return {**capabilities, "canResearch": False, "canGenerateArticle": False,
            "canGeneratePortableDraft": False, "canPublishArticle": False,
            "stage": "unavailable", "nextStep": "articles", "reasonCode": refusal_payload()["code"],
            "reason": refusal_payload()["detail"], "publishingReasonCode": refusal_payload()["code"], "publishingReason": refusal_payload()["detail"],
            "contentService": refusal_payload()["contentService"]}


def project_first_article(card):
    if writable():
        return card
    return {**card, "available": False, "access": {**card.get("access", {}), "canStart": False},
            "reasonCode": refusal_payload()["code"], "detail": refusal_payload()["detail"], "contentService": refusal_payload()["contentService"]}
