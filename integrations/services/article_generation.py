import logging
from typing import Optional
from django.conf import settings
from content_factory.models import ContentFactoryJob
from content_factory.billing import (
    CONTENT_FACTORY_ACTION_ARTICLE_GENERATION,
    CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION,
    build_research_minimum_balance_payload,
    build_roo_points_payload,
    company_points_refusal,
    get_content_factory_article_cost_points,
    get_content_factory_research_cost_points,
    research_needs_minimum_balance,
)
from organizations.models import Organization
from integrations.utils import normalize_domain
from integrations import http_client as http_requests

logger = logging.getLogger(__name__)

CONTENT_FACTORY_LEDGER_SOURCE = "CONTENT_FACTORY"
CONTENT_FACTORY_BILLING_STATUS_CHARGED = "charged"
CONTENT_FACTORY_BILLING_STATUS_REUSED = "reused"
CONTENT_FACTORY_BILLING_STATUS_REFUNDED = "refunded"
CONTENT_FACTORY_FAST_QUEUE_CONNECT_TIMEOUT_SECONDS = 3
CONTENT_FACTORY_FAST_QUEUE_READ_TIMEOUT_SECONDS = 8
CONTENT_FACTORY_FAST_QUEUE_RETRY_COUNT = 1
CONTENT_FACTORY_FAST_QUEUE_RETRYABLE_STATUSES = {502, 503, 504}
CONTENT_FACTORY_BACKEND_UNAVAILABLE_ERROR_CODE = "CONTENT_FACTORY_UNAVAILABLE"


class ArticleGenerationError(Exception):
    """Exception raised when article generation fails."""
    pass


class InsufficientRooPointsError(ArticleGenerationError):
    """Raised when a Content Factory AI action is blocked by Roo point balance."""

    def __init__(self, payload: dict):
        self.payload = dict(payload or {})
        super().__init__(
            self.payload.get("message")
            or self.payload.get("error")
            or "Insufficient Roo points."
        )


class ContentFactoryBackendUnavailableError(ArticleGenerationError):
    """Raised when mlai-backend cannot reliably reach Content Factory."""

    def __init__(self, payload: dict):
        self.payload = dict(payload or {})
        super().__init__(
            self.payload.get("message") or "Content Factory is unavailable right now."
        )


def _get_client_request_id(article_request: dict) -> str:
    client_request_id = str(article_request.get("client_request_id") or "").strip()
    if not client_request_id:
        raise ArticleGenerationError("client_request_id is required for Content Factory article requests.")
    return client_request_id


# roo.Ledger.reference_id is CharField(max_length=100). A content-island topic
# request's client_request_id embeds the (long) island slug, so it can exceed 100 and
# blow the INSERT with StringDataRightTruncation (arb-gen.com POST /discovery 500,
# 2026-07-09). reference_id is trace/display only — nothing queries Ledger by it
# (idempotency uses idempotency_key, max_length=255) — so a long id is compacted to a
# readable prefix + stable sha1 tail. Deterministic: the same id always maps to the
# same reference, so a charge and its later refund stay linked.
_LEDGER_REFERENCE_ID_MAX = 100


def _ledger_reference_id(client_request_id: str) -> str:
    cid = str(client_request_id or "")
    if len(cid) <= _LEDGER_REFERENCE_ID_MAX:
        return cid
    import hashlib

    digest = hashlib.sha1(cid.encode("utf-8")).hexdigest()[:40]
    return f"{cid[: _LEDGER_REFERENCE_ID_MAX - 41]}:{digest}"


def _resolve_requested_by_slack_user_id(
    slack_user_id: Optional[str],
    article_request: Optional[dict],
) -> str:
    if isinstance(article_request, dict):
        requested_by = str(article_request.get("requested_by_slack_user_id") or "").strip()
        if requested_by:
            return requested_by
    return str(slack_user_id or "").strip()


def _build_content_factory_charge_description(resolved_domain: str, article_request: dict) -> str:
    topic = str(article_request.get("topic") or article_request.get("target_keyword") or "").strip()
    if topic:
        return f"Content Factory article run for {resolved_domain}: {topic}"
    return f"Content Factory article research for {resolved_domain}"


def _build_content_factory_topic_generation_charge_description(resolved_domain: str, article_request: dict) -> str:
    if article_request.get("island_research_brief"):
        subject = str(article_request["island_research_brief"].get("subject") or "a new topic").strip()
        return f"Content island research for {resolved_domain}: {subject[:180]}"
    island = str(
        article_request.get("content_island_name")
        or article_request.get("contentIslandName")
        or article_request.get("content_island_slug")
        or article_request.get("contentIslandSlug")
        or ""
    ).strip()
    if island:
        return f"Content Factory topic ideas for {resolved_domain}: {island}"
    return f"Content Factory content-island topic ideas for {resolved_domain}"


def _content_factory_balance_for_user(user) -> int:
    from roo.services import PointsService

    balance_data = PointsService.get_balance(user)
    try:
        return int(balance_data.get("digital_service_balance_microroo") or 0) // 1_000_000
    except (TypeError, ValueError):
        return 0


def _article_billing_user(requester, domain):
    from content_factory.company_billing import resolve_content_billing_user
    from content_factory.website_contract import WebsiteAuthorityError
    try:
        return resolve_content_billing_user(requester, domain)
    except WebsiteAuthorityError as exc:
        error = ArticleGenerationError(str(exc))
        error.code = exc.code
        error.payload = exc.as_dict()
        raise error from exc


def _original_article_admission_points(user, key, *, domain, article_request=None, organization_id=None):
    """A debit supplies consent only with its original unrefunded company proof."""
    from content_factory.billing_lineage import ARTICLE_CHARGE_PREFIX, _matches_charge, _same_company_charge
    from roo.models import Ledger
    charge = Ledger.objects.filter(idempotency_key=ARTICLE_CHARGE_PREFIX + key, kind="SPEND").first()
    if charge is None:
        return 0
    domain = normalize_domain(domain)
    valid = charge.user_id == user.pk and _matches_charge(charge, article_request or {}, prefix=ARTICLE_CHARGE_PREFIX, key=key)
    if valid and organization_id is None:
        organization = Organization.objects.filter(domain=domain).only("pk").first()
        organization_id = organization.pk if organization else None
    if (not valid or not organization_id or not _same_company_charge(charge,
            organization_id=organization_id, domain=domain, key=key)
            or Ledger.objects.filter(idempotency_key="content_factory:refund:" + key, kind="REFUND").exists()):
        error = ArticleGenerationError("The original article payment is unavailable for this company and request.")
        error.code = "content_factory_billing_key_conflict"
        raise error
    return -charge.delta_microroo // 1_000_000


def _get_existing_billed_source_job(client_request_id: str):
    return (
        ContentFactoryJob.objects.filter(
            client_request_id=client_request_id,
            billing_status=CONTENT_FACTORY_BILLING_STATUS_CHARGED,
        )
        .order_by("-updated_at", "-created_at")
        .first()
    )


def require_article_activation(*, domain, actor_id, user=None, article_request=None, started=False):
    """Who may have an article written, for every way of asking for one. It is always written without the website.

    ``started``: the press for this article was let in and paid for, and it only has to get to the writer. Whoever
    pressed must still be allowed to write for the startup.
    """
    from integrations.services.github_installations import resolve_user_for_actor_id
    from content_factory.activation import founder_context_for_domain
    from content_factory.portable_drafts import explicit_portable_request
    from content_factory.vibe_marketing_views import _get_config
    actor, domain, request = str(actor_id or "").strip(), normalize_domain(domain), article_request or {}
    user = user or resolve_user_for_actor_id(actor)
    if user is None:
        raise ArticleGenerationError("An authenticated founder is required to generate articles.")
    _validate_authenticated_content_factory_actor(user=user, actor_id=actor)
    if not explicit_portable_request(request):
        raise ArticleGenerationError("Open MLAI Chat to write this article.")
    try:
        context = founder_context_for_domain(user, domain)
    except PermissionError as exc:
        from content_factory.paid_article_commands import portable_member_context
        from founder_tools.startup_team import member_context_for_domain
        context = portable_member_context(user=user, actor_id=actor, domain=domain, article_request=request)
        if context is None and started:
            context = member_context_for_domain(user, domain, need="write_articles")
        if context is None:
            raise ArticleGenerationError(str(exc)) from exc
    return _get_config(context.organization)


def _require_expected_cost(article_request, cost_points, *, require_quote=False):
    """Reject changed client quotes before any ledger write."""
    expected = article_request.get("expected_cost_points", article_request.get("expectedCostPoints"))
    if (expected is None and require_quote) or (expected is not None and (
            isinstance(expected, bool) or not isinstance(expected, int) or expected != cost_points)):
        error = ArticleGenerationError("The Roo point price changed. Review the updated price before continuing.")
        error.payload = {"detail": str(error), "code": "roo_points_quote_changed", "costPoints": cost_points}
        error.code = "roo_points_quote_changed"
        raise error


def _charge_content_factory_user(
    *,
    user,
    created_by_slack_id: str,
    article_request: dict,
    resolved_domain: str,
    prevalidated_admission: bool = False,
):
    from content_factory.service_capabilities import require_writable
    require_writable()
    from content_factory.models import ContentFactoryJob
    from roo.permissions import IdempotencyConflictError, InsufficientBalanceError
    from roo.services import PointsService

    if not prevalidated_admission:
        require_article_activation(domain=resolved_domain, actor_id=created_by_slack_id, user=user, article_request=article_request)
    requester = user
    user = _article_billing_user(requester, resolved_domain)
    article_request.update(roo_points_requested_by_user_id=requester.pk, roo_points_billing_user_id=user.pk)
    client_request_id = _get_client_request_id(article_request)
    try:
        original_cost = _original_article_admission_points(user, client_request_id,
            domain=resolved_domain, article_request=article_request)
    except ArticleGenerationError as exc:
        exc.code = "content_factory_billing_key_conflict"
        raise
    cost_points = original_cost or get_content_factory_article_cost_points(resolved_domain, user=requester)
    _require_expected_cost(article_request, cost_points, require_quote=not bool(original_cost))
    if ContentFactoryJob.objects.filter(client_request_id=client_request_id,
                                        billing_status=CONTENT_FACTORY_BILLING_STATUS_REFUNDED).exists():
        raise ArticleGenerationError(
            "This Content Factory run was already refunded after a failed start. Please start a new article request."
        )

    if cost_points == 0:
        return user, None, 0

    try:
        ledger, created = PointsService.spend(
            user=user,
            delta=cost_points,
            source=CONTENT_FACTORY_LEDGER_SOURCE,
            description=_build_content_factory_charge_description(resolved_domain, article_request) + f" (requested by account {requester.pk})",
            created_by_slack_id=created_by_slack_id,
            idempotency_key=f"content_factory:charge:{client_request_id}",
            reference_type="CONTENT_FACTORY",
            reference_id=_ledger_reference_id(client_request_id),
        )
        if not created and _original_article_admission_points(user, client_request_id,
                domain=resolved_domain, article_request=article_request) != cost_points:
            error = ArticleGenerationError("The original article payment changed during admission.")
            error.code = "content_factory_billing_key_conflict"
            raise error
    except InsufficientBalanceError:
        if requester.pk != user.pk:
            # No balance lookup or payer email on an exception that can
            # reach a different founder, their agent or a diagnostic.
            raise InsufficientRooPointsError(company_points_refusal()) from None
        raise InsufficientRooPointsError(
            build_roo_points_payload(
                domain=resolved_domain,
                action=CONTENT_FACTORY_ACTION_ARTICLE_GENERATION,
                current_balance=_content_factory_balance_for_user(user),
                required_points=cost_points,
                cost_points=cost_points,
                account_email=requester.email,
            )
        )
    except IdempotencyConflictError as exc:
        # A retry cannot move an existing spend to a newly selected company
        # wallet. Its original outbox and payer remain the delivery lineage.
        error = ArticleGenerationError(
            "This article request was charged to a different billing account or price. "
            "Refresh the existing article before starting a new request."
        )
        error.code = "content_factory_billing_key_conflict"
        raise error from exc

    return user, ledger, cost_points


def charge_content_factory_request_for_user(
    *,
    user,
    actor_id: str,
    article_request: dict,
    resolved_domain: str,
    prevalidated_admission: bool = False,
):
    from content_factory.service_capabilities import require_writable
    require_writable()
    _validate_authenticated_content_factory_actor(user=user, actor_id=actor_id)
    return _charge_content_factory_user(
        user=user,
        created_by_slack_id=actor_id,
        article_request=article_request,
        resolved_domain=resolved_domain,
        prevalidated_admission=prevalidated_admission,
    )


def _validate_authenticated_content_factory_actor(*, user, actor_id: str) -> None:
    from core.actor_ids import actor_ids_for_user

    normalized_actor_id = str(actor_id or "").strip()
    if normalized_actor_id not in actor_ids_for_user(user):
        raise ArticleGenerationError(
            "The Content Factory actor does not belong to the authenticated user."
        )


def charge_content_factory_topic_generation_for_user(
    *,
    user,
    actor_id: str,
    article_request: dict,
    resolved_domain: str,
):
    from content_factory.service_capabilities import require_writable
    require_writable()
    _validate_authenticated_content_factory_actor(user=user, actor_id=actor_id)
    from roo.models import Ledger
    from roo.permissions import InsufficientBalanceError
    from roo.services import PointsService

    client_request_id = _get_client_request_id(article_request)
    cost_points = get_content_factory_research_cost_points(resolved_domain, article_request.get("requested_topic_count", 4))
    _require_expected_cost(article_request, cost_points)
    if cost_points == 0:
        return user, None, 0
    if Ledger.objects.filter(idempotency_key=f"content_factory:topic_generation:refund:{client_request_id}").exists():
        raise ArticleGenerationError(
            "This Content Factory topic generation request was already refunded after a failed start. Please generate topics again."
        )
    if research_needs_minimum_balance(article_request):
        # Content Factory refuses this research unless the balance left after
        # this charge still meets its floor. Refuse here, before the charge and
        # before any run row exists, instead of dispatching a blocked run.
        already_charged = Ledger.objects.filter(
            idempotency_key=f"content_factory:topic_generation:charge:{client_request_id}", kind="SPEND").exists()
        current_balance = _content_factory_balance_for_user(user)
        payload = build_research_minimum_balance_payload(domain=resolved_domain, current_balance=current_balance,
            cost_points=cost_points, already_charged=already_charged)
        if current_balance < payload["required_points"]:
            raise InsufficientRooPointsError(payload)

    try:
        ledger, _ = PointsService.spend(
            user=user,
            delta=cost_points,
            source=CONTENT_FACTORY_LEDGER_SOURCE,
            description=_build_content_factory_topic_generation_charge_description(resolved_domain, article_request),
            created_by_slack_id=actor_id,
            idempotency_key=f"content_factory:topic_generation:charge:{client_request_id}",
            reference_type="CONTENT_FACTORY",
            reference_id=_ledger_reference_id(client_request_id),
        )
    except InsufficientBalanceError:
        raise InsufficientRooPointsError(
            build_roo_points_payload(
                domain=resolved_domain,
                action=CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION,
                current_balance=_content_factory_balance_for_user(user),
                required_points=cost_points,
                cost_points=cost_points,
            )
        )

    return user, ledger, cost_points


def _original_content_charge_points(user, key):
    """Read the original points for billing retries and refunds across price changes."""
    from roo.models import Ledger
    charge = Ledger.objects.filter(idempotency_key=key, kind="SPEND").first()
    if charge is None:
        return 0
    if charge.user_id != user.pk or charge.source != CONTENT_FACTORY_LEDGER_SOURCE:
        raise ArticleGenerationError("The original charge does not belong to this request.")
    amount = -(charge.delta_microroo or 0)
    if amount <= 0 or amount % 1_000_000:
        raise ArticleGenerationError("The original article charge needs reconciliation.")
    return amount // 1_000_000


def _refund_content_factory_request(
    *,
    user,
    slack_user_id: str,
    article_request: dict,
    resolved_domain: str,
    reason: str,
):
    from content_factory.models import ContentFactoryJob
    from roo.services import PointsService
    from roo.models import Ledger

    client_request_id = _get_client_request_id(article_request)
    from content_factory.first_article_entitlement import entitled_request, release_entitlement_for_request
    if entitled_request(article_request):
        # A free first article that never started owes no credit: its original
        # attempt is released instead (a child run's request releases nothing).
        organization = Organization.objects.filter(domain=normalize_domain(resolved_domain)).only("pk").first()
        if organization is not None:
            release_entitlement_for_request(organization=organization.pk, request=article_request, reason=reason)
        return None
    original = Ledger.objects.filter(user=user, kind="SPEND", source=CONTENT_FACTORY_LEDGER_SOURCE,
        idempotency_key=f"content_factory:charge:{client_request_id}").first()
    amount = -int(getattr(original, "delta_microroo", 0) or 0) if original else 0
    if amount <= 0 or amount % 1_000_000:
        from content_factory.billing_lineage import paid_article_request
        if paid_article_request(article_request):
            error = ArticleGenerationError("The original article spend could not be verified. Its refund remains pending.")
            error.code = "content_factory_refund_pending"
            error.retryable = True
            raise error
        return None
    # Refund the recorded charge and its allocation, even if today's price is
    # different. A job's billing flag alone never authorizes a credit.
    cost_points = amount // 1_000_000

    requested_by_slack_user_id = _resolve_requested_by_slack_user_id(slack_user_id, article_request)
    ledger, _ = PointsService.refund(
        user=user,
        delta=cost_points,
        source=CONTENT_FACTORY_LEDGER_SOURCE,
        description=f"Automatic refund for failed Content Factory start for {resolved_domain}: {reason}",
        created_by_slack_id=requested_by_slack_user_id,
        idempotency_key=f"content_factory:refund:{client_request_id}",
        original_spend_key=f"content_factory:charge:{client_request_id}",
        reference_type="CONTENT_FACTORY",
        reference_id=_ledger_reference_id(client_request_id),
    )
    ContentFactoryJob.objects.filter(client_request_id=client_request_id).update(
        billing_status=CONTENT_FACTORY_BILLING_STATUS_REFUNDED,
        billing_amount=cost_points,
        billing_ledger_id=ledger.id,
    )
    # The source and every child share the key; mirror each family member's run.
    from content_factory.job_mirror import mirror_jobs_to_runs
    mirror_jobs_to_runs(ContentFactoryJob.objects.filter(client_request_id=client_request_id),
        fields=("billing_status", "billing_amount", "billing_ledger"))
    from django.db.models import Q
    from workflow_runs.models import ContentFactoryRun
    runs = ContentFactoryRun.objects.filter(domain=resolved_domain).filter(
        Q(run_request__client_request_id=client_request_id) | Q(run_request__roo_points_ledger_id=str(original.id)))
    for run in runs:
        run.run_request = {**(run.run_request or {}), "roo_points_billing_status": "refunded",
            "roo_points_authorized": False, "roo_points_refund_ledger_id": str(ledger.id)}
        run.save(update_fields=["run_request", "updated_at"])
    return ledger


def refund_content_factory_request_for_user(
    *,
    user,
    actor_id: str,
    article_request: dict,
    resolved_domain: str,
    reason: str,
):
    return _refund_content_factory_request(
        user=user,
        slack_user_id=actor_id,
        article_request=article_request,
        resolved_domain=resolved_domain,
        reason=reason,
    )


def refund_content_factory_topic_generation_for_user(
    *,
    user,
    actor_id: str,
    article_request: dict,
    resolved_domain: str,
    reason: str,
):
    from roo.services import PointsService

    client_request_id = _get_client_request_id(article_request)
    from content_factory.first_article_entitlement import entitled_request, release_topic_batch
    if entitled_request(article_request):
        # The free first topic batch never started: no credit, one free re-run.
        release_topic_batch(client_request_id=client_request_id)
        return None
    cost_points = _original_content_charge_points(
        user, f"content_factory:topic_generation:charge:{client_request_id}")
    if cost_points == 0:
        return None

    ledger, _ = PointsService.refund(
        user=user,
        delta=cost_points,
        source=CONTENT_FACTORY_LEDGER_SOURCE,
        description=f"Automatic refund for failed Content Factory topic generation for {resolved_domain}: {reason}",
        created_by_slack_id=actor_id,
        idempotency_key=f"content_factory:topic_generation:refund:{client_request_id}",
        original_spend_key=f"content_factory:topic_generation:charge:{client_request_id}",
        reference_type="CONTENT_FACTORY",
        reference_id=_ledger_reference_id(client_request_id),
    )
    return ledger


def _get_content_factory_user_for_job(job):
    from django.contrib.auth import get_user_model
    from integrations.services.github_installations import resolve_user_for_actor_id

    UserModel = get_user_model()
    request_meta = getattr(job, "request_meta", {}) or {}
    if getattr(job, "billing_ledger_id", None) or request_meta.get("roo_points_ledger_id") or (
            getattr(job, "billing_status", "") in {CONTENT_FACTORY_BILLING_STATUS_CHARGED, CONTENT_FACTORY_BILLING_STATUS_REUSED}):
        from content_factory.billing_lineage import original_spend_for_job
        charge = original_spend_for_job(job)
        return charge.user if charge else None
    actor_ids = (
        request_meta.get("requested_by_slack_user_id"),
        getattr(job, "slack_user_id", ""),
    )
    for actor_id in actor_ids:
        user = resolve_user_for_actor_id(actor_id)
        if user:
            return user

    user_email = str(request_meta.get("user_email") or "").strip().lower()
    if user_email:
        return UserModel.objects.filter(email__iexact=user_email).first()

    return None


def _get_content_factory_base_url() -> str:
    base_url = str(getattr(settings, "CONTENT_FACTORY_URL", "") or "").strip()
    if base_url:
        return base_url.rstrip("/")
    if getattr(settings, "IS_LOCAL_ENV", False):
        return "http://localhost:8001"
    raise ArticleGenerationError("CONTENT_FACTORY_URL is not configured.")


def _build_content_factory_headers() -> dict:
    api_key = getattr(settings, "CONTENT_FACTORY_API_KEY", None)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-KEY"] = api_key
    return headers


def _build_content_factory_backend_unavailable_payload(
    *,
    operation: str,
    endpoint: str,
    domain: Optional[str],
    source_run_id: Optional[str] = None,
    job_id: Optional[str] = None,
    reason: Optional[str] = None,
    status_code: Optional[int] = None,
) -> dict:
    message = str(reason or "Content Factory is unavailable right now.").strip()
    payload = {
        "status": "backend_unavailable",
        "error_code": CONTENT_FACTORY_BACKEND_UNAVAILABLE_ERROR_CODE,
        "service": "content_factory",
        "operation": operation,
        "endpoint": endpoint,
        "domain": domain,
        "retryable": True,
        "message": message,
        "error": message,
    }
    if source_run_id:
        payload["source_run_id"] = source_run_id
    if job_id:
        payload["job_id"] = job_id
        payload["run_id"] = job_id
    if status_code is not None:
        payload["status_code"] = status_code
    return payload


def _raise_content_factory_backend_unavailable(
    *,
    operation: str,
    endpoint: str,
    domain: Optional[str],
    source_run_id: Optional[str] = None,
    job_id: Optional[str] = None,
    reason: Optional[str] = None,
    status_code: Optional[int] = None,
) -> None:
    raise ContentFactoryBackendUnavailableError(
        _build_content_factory_backend_unavailable_payload(
            operation=operation,
            endpoint=endpoint,
            domain=domain,
            source_run_id=source_run_id,
            job_id=job_id,
            reason=reason,
            status_code=status_code,
        )
    )


def _post_content_factory_queue_request(
    endpoint: str,
    *,
    payload: dict,
    headers: dict,
    operation: str,
    domain: Optional[str],
    source_run_id: Optional[str] = None,
) -> object:
    from content_factory.run_queue_position import with_interactive_queue_class
    from integrations.http_client import require_unlocked_remote_call
    require_unlocked_remote_call()
    attempts = CONTENT_FACTORY_FAST_QUEUE_RETRY_COUNT + 1
    timeout = (
        CONTENT_FACTORY_FAST_QUEUE_CONNECT_TIMEOUT_SECONDS,
        CONTENT_FACTORY_FAST_QUEUE_READ_TIMEOUT_SECONDS,
    )

    for attempt in range(1, attempts + 1):
        try:
            response = http_requests.post(
                endpoint,
                json=with_interactive_queue_class(payload),
                headers=headers,
                timeout=timeout,
            )
        except http_requests.exceptions.RequestException as exc:
            logger.warning(
                "Content Factory queue request failed attempt %s/%s operation=%s endpoint=%s exc=%r",
                attempt,
                attempts,
                operation,
                endpoint,
                exc,
            )
            if attempt < attempts:
                continue
            _raise_content_factory_backend_unavailable(
                operation=operation,
                endpoint=endpoint,
                domain=domain,
                source_run_id=source_run_id,
                reason=str(exc),
            )

        if response.status_code in CONTENT_FACTORY_FAST_QUEUE_RETRYABLE_STATUSES:
            logger.warning(
                "Content Factory queue request returned retryable status attempt %s/%s operation=%s endpoint=%s status=%s body=%s",
                attempt,
                attempts,
                operation,
                endpoint,
                response.status_code,
                response.text,
            )
            if attempt < attempts:
                continue
            _raise_content_factory_backend_unavailable(
                operation=operation,
                endpoint=endpoint,
                domain=domain,
                source_run_id=source_run_id,
                reason=response.text,
                status_code=response.status_code,
            )

        return response

    _raise_content_factory_backend_unavailable(
        operation=operation,
        endpoint=endpoint,
        domain=domain,
        source_run_id=source_run_id,
    )


def maybe_auto_refund_terminal_failure(
    job,
    *,
    error_code: Optional[str],
    error_message: Optional[str],
) -> tuple[bool, int]:
    """Give back what a research cost that failed. The points of an article go back as soon as it is certain that it will
    not be written (``founder_articles.unwritten``)."""
    if not job:
        return False, 0

    from content_factory.first_article_entitlement import TOPIC_ACTIONS, entitled_request, release_topic_batch
    from content_factory.island_research import refund_failed_topic_research
    from content_factory.run_state import ARTICLE_WORKFLOWS
    from workflow_runs.models import ContentFactoryRun
    # Research a founder started in the app: its run knows what was paid for it, the job's copy does not.
    own_research = ContentFactoryRun.objects.filter(run_id=job.job_id, workflow="auto_discovery").first() if getattr(
        job, "job_id", None) else None
    points_back = refund_failed_topic_research(own_research) if own_research else 0
    if points_back:
        job.billing_status = CONTENT_FACTORY_BILLING_STATUS_REFUNDED
        job.save(update_fields=["billing_status", "updated_at"])
        return True, points_back
    topic_request = dict(getattr(job, "request_meta", {}) or {})
    # This batch has its own frozen delivery and original ledger binding. A late failure
    # notification cannot release a consumed grant or reverse a qualifying delivery.
    from content_factory.research_delivery import POLICY
    if (own_research and (own_research.run_request or {}).get("settlement_policy") == POLICY
            or topic_request.get("settlement_policy") == POLICY):
        return False, 0
    if not topic_request.get("roo_points_billing_status") and getattr(job, "job_id", None):
        # The research run keeps the billing stamp even when the job's copy lacks it.
        research_run = ContentFactoryRun.objects.filter(run_id=job.job_id).exclude(
            workflow__in=ARTICLE_WORKFLOWS).only("run_request").first()
        topic_request = dict(getattr(research_run, "run_request", None) or {})
    if entitled_request(topic_request) and topic_request.get("roo_points_action") in TOPIC_ACTIONS:
        # The free first topic batch has no spend to credit (billing_amount 0).
        # A failed batch gives its one free re-run back instead.
        release_topic_batch(client_request_id=str(getattr(job, "client_request_id", "") or "").strip()
            or topic_request.get("client_request_id"))
        return False, 0

    # Research is no article, also where only its run says that it is research.
    if CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION not in {
            (getattr(job, "request_meta", {}) or {}).get("roo_points_action"), topic_request.get("roo_points_action")}:
        return False, 0
    client_request_id = str(getattr(job, "client_request_id", "") or "").strip()
    if not client_request_id:
        return False, 0

    billed_job = job
    if getattr(job, "billing_status", "") != CONTENT_FACTORY_BILLING_STATUS_CHARGED:
        billed_job = _get_existing_billed_source_job(client_request_id)
        if not billed_job:
            return False, 0

    user = _get_content_factory_user_for_job(billed_job)
    if not user:
        logger.warning(
            "Unable to auto-refund Content Factory failure for %s: no user resolved",
            client_request_id,
        )
        return False, 0

    request_meta = dict(getattr(billed_job, "request_meta", {}) or {})
    request_meta.setdefault("client_request_id", client_request_id)
    refund_points = int(getattr(billed_job, "billing_amount", 0) or 0)
    if refund_points <= 0:
        return False, 0
    refund_ledger = refund_content_factory_topic_generation_for_user(user=user,
        actor_id=request_meta.get("requested_by_slack_user_id") or billed_job.slack_user_id,
        article_request=request_meta, resolved_domain=getattr(billed_job, "domain", "") or request_meta.get("domain"),
        reason=str(error_message or str(error_code or "").strip().upper() or "Research could not complete."))
    if refund_ledger is None:
        return False, 0
    billed_job.billing_status = CONTENT_FACTORY_BILLING_STATUS_REFUNDED
    billed_job.save(update_fields=["billing_status", "updated_at"])
    return True, refund_points


def _store_job_tracking_record(
    job_id: str,
    *,
    domain: str,
    slack_user_id: str,
    request_meta: dict,
    client_request_id: str,
    billing_source_job_id: str,
    billing_amount: int,
    billing_status: str,
    billing_ledger_id: Optional[int],
    default_status: str = "queued",
):
    """What a research run was started with, and what was paid for it."""
    values = {
        "domain": domain,
        "slack_user_id": slack_user_id,
        "client_request_id": client_request_id,
        "billing_source_job_id": billing_source_job_id,
        "billing_amount": billing_amount,
        "billing_status": billing_status,
        "billing_ledger_id": billing_ledger_id,
    }
    # What is known already stays where this start has nothing to say about it.
    values = {name: value for name, value in values.items() if value not in (None, "")}
    job, created = ContentFactoryJob.objects.get_or_create(
        job_id=job_id, defaults={**values, "status": default_status, "request_meta": request_meta or {}})
    if created:
        return job
    values = {name: value for name, value in values.items() if getattr(job, name) != value}
    merged = {**(job.request_meta or {}), **(request_meta or {})}
    if merged != (job.request_meta or {}):
        values["request_meta"] = merged
    for name, value in values.items():
        setattr(job, name, value)
    if values:
        job.save(update_fields=[*values, "updated_at"])
    return job
