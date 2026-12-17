"""Private recovery action surface. No writes on bootstrap, card reads or refresh."""
from datetime import timedelta, timezone as dt_timezone
import logging
import re
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, NotFound, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from core.auth_throttles import RateLimit, enforce_rate_limits

from . import article_recovery as recovery, article_recovery_agents as agents, article_recovery_checks as checks
from . import service_capabilities
from .website_staff_fixing import _stamp, record

logger = logging.getLogger(__name__)


def bootstrap(response, company, user):
    """Keep actor-specific data out of the shared bootstrap cache."""
    if not company or response.status_code != 200 or not isinstance(response.data, dict):
        return response
    if recovery.enabled(company.organization_id, shadow=True):
        try:
            case = recovery.selected(company, user, shadow=True)
            logger.info("articles_recovery_shadow outcome=%s", case["category"] if case else "withheld")
        except Exception:
            logger.warning("articles_recovery_shadow_unavailable")
    if recovery.enabled(company.organization_id) and company.profile.user_id == user.pk:
        response.data = {**response.data, "articleRecoveryEnabled": True}
    return response


def _validate(data):
    if not isinstance(data, dict) or data.get("action") not in ("support", "send", "check", "continue"):
        raise ValidationError("Choose an available Articles action.")
    keys = {"action", "caseId", "revision", "idempotencyKey"}
    if data["action"] == "send":
        keys.add("token")
    if (set(data) != keys or not all(isinstance(v, str) and 0 < len(v) <= 8192 for v in data.values())
            or not all(re.fullmatch("[0-9a-f]{64}", data[k]) for k in ("caseId", "revision"))):
        raise ValidationError("Refresh this issue and try again.")
    try:
        value = UUID(data["idempotencyKey"])
        if value.version != 4 or str(value) != data["idempotencyKey"].lower():
            raise ValueError
    except ValueError:
        raise ValidationError("Use a new request identifier.") from None


def _can_ask(case, check):
    return (case["category"] != "platform" and case["head"] in ("", case["sourceSha"])
            and check["state"] in ("idle", "unchanged", "unavailable"))


def _agent_key(request, *, revalidate=False):
    # Cookies already check this header. A native bearer authenticates an
    # account, but cannot nominate a different device for this private action.
    from community_chat.models import CommunityChatAccountSession
    key = request.headers.get("X-MLAI-Public-Key")
    if key is None and not revalidate:
        return ""  # Plain advice and support remain available without a device.
    session = getattr(request, "community_chat_account_session", None)
    if not session or not key or key != session.public_key or session.user_id != request.user.pk:
        raise AuthenticationFailed("Refresh your MLAI Chat sign-in.")
    if revalidate:
        # Recheck after live room qualification. A logout or access-token
        # rotation while waiting must invalidate the pending dispatch.
        now = timezone.now()
        if not CommunityChatAccountSession.objects.filter(
                pk=session.pk, user_id=request.user.pk, public_key=key, revoked_at__isnull=True,
                access_token_hash=session.access_token_hash, access_expires_at__gt=now, expires_at__gt=now,
                auth_version=session.auth_version, user__auth_version=session.auth_version, user__is_active=True).exists():
            raise AuthenticationFailed("Refresh your MLAI Chat sign-in.")
    return key


def _review_at(op):
    # No free-form receipt field can be echoed as a date. Keep the saved staff
    # deadline in UTC, or the original one-day review window for a new case.
    staff = recovery.mapping(record(op))
    raw = staff.get("founder_update_due_at")
    if staff.get("exit") is None and isinstance(raw, str) and len(raw) <= 64:
        try:
            due = _stamp(raw)
            if due:
                return due.astimezone(dt_timezone.utc).isoformat()
        except (OverflowError, ValueError):
            pass
    return (op.updated_at + timedelta(hours=24)).astimezone(dt_timezone.utc).isoformat()


def project(case, user, key, *, refresh=False):
    check = checks.status(case)
    if not service_capabilities.writable():
        check = {**check, "canCheck": False, "canContinue": False}
    title, body, detail = recovery.COPY[case["category"]]
    private = {"agents": [], "delivery": None, "brief": ""}
    if _can_ask(case, check):
        private = agents.options(user=user, case=case, public_key=key)
        if not settings.ARTICLES_RECOVERY_SEND_ENABLED:
            private["agents"] = []
        if refresh and private["delivery"] and private["delivery"]["state"] == "sent":
            # One explicit status refresh can entail several read-only room
            # checks. Switching devices or companies must not refill this cap.
            enforce_rate_limits([RateLimit("advice", "account", user.pk, 6, 60)],
                                namespace="articles-reply-refresh", detail="Wait before checking for another reply.")
            private["delivery"] = agents.status(user=user, case=case, public_key=key, refresh=True)
    elif case["category"] != "platform":
        title = "Let’s check the website again"
        body = "We need to verify the latest version before we can show a preview."
        detail = "A change or a reply from your agent still needs a website check."
    support = recovery.support(case)
    if case.get("support_reference"):
        detail += f" MLAI support reference {case['support_reference']}."
    return {**{k: case[k] for k in ("id", "revision", "category", "optional")},
            "title": title, "body": body, "detail": detail, **private,
            "support": support, "check": check, "reviewAt": _review_at(case["op"])}


class RecoveryView(APIView):
    """The Chat subclass supplies the existing owner-only startup authentication and read limits."""
    parser_classes = [JSONParser]
    startup_read_bucket = "bootstrap"

    def _current(self, *, lock=False):
        if (not self.company or not recovery.enabled(self.company.organization_id)
                or len(self.request.query_params.getlist("company_id")) != 1
                or set(self.request.query_params) - {"company_id", "refresh"}):
            raise NotFound()
        return recovery.selected(self.company, self.request.user, lock=lock)

    def _revalidate(self, *, lock=False):
        case = self._current(lock=lock)
        if not case or (case["id"], case["revision"]) != (self.request.data["caseId"], self.request.data["revision"]):
            raise agents.Changed()
        if self.request.data["action"] == "send":
            _agent_key(self.request, revalidate=True)
            if not settings.ARTICLES_RECOVERY_SEND_ENABLED or not _can_ask(case, checks.status(case)):
                raise agents.Changed()
        return case

    def get(self, request):
        key = _agent_key(request)
        case = self._current()
        refresh = request.method == "GET" and request.query_params.get("refresh") == "1"
        payload = project(case, request.user, key, refresh=refresh) if case else None
        if refresh and key and payload and payload["delivery"]:
            _agent_key(request, revalidate=True)
            current = self._current()
            if not current or (case["id"], case["revision"]) != (current["id"], current["revision"]):
                raise agents.Changed()
        return Response({"version": 1, "companyId": str(self.company.pk), "case": payload})

    def post(self, request):
        _validate(request.data)
        action, key = request.data["action"], request.data["idempotencyKey"]
        public_key = _agent_key(request)
        if action in ("check", "continue"):
            service_capabilities.require_writable()
        if action == "send":
            agents.send(user=request.user, case=self._revalidate(), public_key=public_key,
                        action_token=request.data["token"], idempotency_key=key, revalidate=self._revalidate)
        elif action == "support":
            with transaction.atomic():
                case = self._revalidate(lock=True)
                if not settings.ARTICLES_RECOVERY_SUPPORT_ENABLED or recovery.support(case, request=True) == "unavailable":
                    raise agents.Changed()
        elif action == "check":
            checks.request_check(self._revalidate, key)
        elif action == "continue":
            checks.consume(self.company, request.user, self._revalidate, request.data)
        return self.get(request)
