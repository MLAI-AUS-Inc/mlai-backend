"""Admit optional saved-content HTTP reads before any command/entitlement claim."""
from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin
import json
import os
import sys
from .service_capabilities import writable, refusal_payload

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# These preserve ordinary founder metadata/storage and saved-copy receipts. They
# do not dispatch model generation, preview, publication or remote draft edits.
LOCAL_WRITES = frozenset({"VibeMarketingSettingsView", "VibeMarketingCompanyAvatarView", "FounderDraftCopiedView", "CompanyBillingView",
                           "VibeMarketingRunCommentsView", "VibeMarketingRunCommentDetailView"})
PREVIEW_VIEWS = frozenset({"ArticlePreviewLeaseView", "ArticlePreviewLeaseProxyView", "VibeMarketingRunLivePreviewView",
                          "VibeMarketingRunLivePreviewProxyView", "VibeMarketingRunLivePreviewResourceView"})
INTEGRATION_VIEWS = frozenset({"GithubScanView", "GithubScaffoldView", "GithubScaffoldDecisionView"})
# Exact existing inbound observation receivers keep their own API-key/HMAC
# authentication and lifecycle validation. This grants no command admission.
LIFECYCLE_RECEIVERS = frozenset({
    ("content_factory.service_views", "ContentFactoryCallbackView"),
    ("content_factory.service_views", "ContentFactoryGitHubWebhookView"),
})
REMOTE_ADAPTERS = frozenset({"FirstArticleStartView", "FirstArticleSwitchTopicView", "WebsiteMutationView", "WebsiteConnectionActionView"})


def _external_author_photo(author):
    value = str(author.get("avatarUrl") or author.get("avatar") or "").strip()
    if not value.lower().startswith(("http://", "https://")):
        return False
    # Match author_photos.needs_copy without importing/initializing Firebase.
    loaded = sys.modules.get("core.firebase_utils")
    bucket = getattr(loaded, "FIREBASE_STORAGE_BUCKET", None) or os.getenv(
        "FIREBASE_STORAGE_BUCKET", "mlai-main-website.firebasestorage.app")
    prefix = f"https://firebasestorage.googleapis.com/v0/b/{bucket}/o/"
    return not value.startswith(prefix)


def blocked_view(view_func, method, payload=None):
    target = getattr(view_func, "view_class", getattr(view_func, "cls", None))
    lineage = list(getattr(target, "__mro__", ()))
    entries = [(getattr(cls, "__module__", ""), getattr(cls, "__name__", "")) for cls in lineage]
    lazy = getattr(view_func, "lazy_target", None)
    if isinstance(lazy, tuple) and len(lazy) == 2:
        entries.append(lazy)
    if method == "POST" and LIFECYCLE_RECEIVERS.intersection(entries):
        return False
    if any(module.startswith("content_factory.") and name in PREVIEW_VIEWS for module, name in entries):
        return True
    if method in SAFE_METHODS:
        return False
    if (method == "POST" and entries and entries[0] == ("community_chat.my_startup_views", "ArticleRecoveryView")
            and ("content_factory.article_recovery_views", "RecoveryView") in entries
            and isinstance(payload, dict)):
        # Advice and staff support are independent of Content Factory. Never
        # exempt the whole view: rechecks and continuation are service commands.
        fields = {"action", "caseId", "revision", "idempotencyKey"}
        if payload.get("action") == "support" and set(payload) == fields:
            return False
        if payload.get("action") == "send" and set(payload) == fields | {"token"}:
            return False
    names = {name for module, name in entries if module.startswith("content_factory.")}
    if method == "DELETE" and "VibeMarketingNotificationChannelDetailView" in names:
        return False
    if isinstance(payload, dict):
        disables = payload.get("enabled") is False
        if disables and "VibeMarketingNotificationChannelDeliveryView" in names and set(payload) <= {"enabled", "company_id", "companyId", "channelType", "channel_type"}:
            return False
        if disables and "VibeMarketingResearchAutomationView" in names and set(payload) <= {"enabled", "company_id", "companyId", "timezone", "defaultTimezone"}:
            return False
    if "VibeMarketingSettingsView" in names:
        if not isinstance(payload, dict):
            return True
        # Preserve local company/author edits; refuse automation enable and new
        # externally fetched author media before library command claims.
        if any(key in payload and payload[key] not in (False, None, "", "false", "0", "no", "off")
               for key in ("daily_discovery_enabled", "dailyDiscoveryEnabled")):
            return True
        for key in ("authors", "authorsData"):
            authors = payload.get(key, [])
            if isinstance(authors, str):
                try:
                    authors = json.loads(authors)
                except ValueError:
                    return True
            if not isinstance(authors, list):
                return True
            if any(isinstance(author, dict) and _external_author_photo(author) for author in authors):
                return True
        return False
    if names.intersection(LOCAL_WRITES):
        return False
    return any(module.startswith("content_factory.")
               or module == "integrations.api_views_content_factory_app"
               or module == "integrations.api_views" and name in INTEGRATION_VIEWS
               or name in REMOTE_ADAPTERS
               and module.startswith(("community_chat.", "founder_tools.")) for module, name in entries)


class ContentServiceCapabilityMiddleware(MiddlewareMixin):
    def process_view(self, request, view_func, view_args, view_kwargs):
        if writable() or not blocked_view(view_func, request.method.upper()):
            return None         # Its body is left unread: other views have their own limits for it.
        payload = None
        if request.method.upper() not in SAFE_METHODS:
            try:
                if request.content_type == "application/json":
                    payload = json.loads(request.body or b"{}")
                elif request.method.upper() == "POST":
                    payload = request.POST.dict()
                else:
                    payload = None
            except (ValueError, UnicodeError):
                payload = None
        if blocked_view(view_func, request.method.upper(), payload):
            response = JsonResponse(refusal_payload(), status=503)
            response["Cache-Control"] = "private, no-store"
            return response
        return None
