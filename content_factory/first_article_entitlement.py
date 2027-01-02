"""One free first article per startup, kept as zero-point ledger rows (P0.2).

In the 30 days to 29 Oct 2026, 0 of 80 new users reached an article and 45 of
them had 0 points. Each startup now gets one free first article.

Storage needs no schema change. Every state is a roo ``Ledger`` row (kind
ADJUST, source CONTENT_FACTORY, delta 0, reference_type FIRST_ARTICLE_FREE)
whose globally unique idempotency key names the organisation and the step::

    content_factory:first_article:org:{org}:attempt:{n}           reserved, n is 1 or 2
    content_factory:first_article:org:{org}:attempt:{n}:released  released (terminal)
    content_factory:first_article:org:{org}:consumed              consumed (terminal, one per org)
    content_factory:first_article:org:{org}:consumed:again        delivered once more, after the first was given back
    content_factory:first_article:org:{org}:topics                the free first search for article ideas
    content_factory:first_article:org:{org}:topics:retry          its second try, then topics:3, topics:4 and so on
    content_factory:first_article:org:{org}:{search}:released     that try found nothing new, or never ran

An attempt's reference_id is the ledger reference of its original request id,
so a replay or transport retry finds the same row, and a consumed or released
row carries the reference of the attempt it settles. The state is derived from
these rows only: each attempt is reserved, then exactly one of consumed or
released, and both are terminal. One that has both rows was given back
(return_entitlement), and the startup may have one more.

An attempt's lineage is every article run stamped with its row id: the
original run, and for an article from before also the restarts and revisions
that ran on its grant. A delivery anywhere in the lineage consumes the attempt (a
restart that delivers after its original failed is the free article). A stop
without delivery releases it only when no run of the lineage has delivered and
no other run of it is still going, so a failed original whose restart is
running, or whose restart already delivered, never gives the attempt back.
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Optional

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

REFERENCE_TYPE = "FIRST_ARTICLE_FREE"
ENTITLEMENT = "first_article"
BILLING_STATUS = "entitled"
DESCRIPTION = "Free first article"
ATTEMPTS_ALLOWED = 2
# Per account email, across startups: one live (reserved or consumed) free
# article and three reservations in any outcome per rolling 30 days. The same
# holds for the free search: one that found something, and three tries.
ACCOUNT_WINDOW = timedelta(days=30)
ACCOUNT_ACTIVE_LIMIT = 1
ACCOUNT_RESERVATION_LIMIT = 3
FREE_TOPIC_BATCH_MAX = 4
TOPIC_ACTIONS = frozenset({"content_island_topic_generation", "topic_discovery"})

# Content Factory article steps from planning onwards (content-factory 91d4efa,
# backend/harness/runner.py BASE_PUBLISH_STEPS, REVIEW_DRAFT_STEPS,
# CONTENT_ONLY_STEPS and the *_TAIL_STEPS lists; the "write" phase starts at
# plan_article in backend/harness/artifacts.py _STEP_DURATION_PHASE_RULES).
# A stop after one of these used model spend on writing, so an owner cancel
# consumes the free article instead of releasing it.
# The article kit, directory and repair steps (ARTICLE_STEP_LABELS) and the
# revision steps (ARTICLE_REVISION_STEPS) spend on writing too.
WRITING_STEPS = frozenset({
    "plan_article", "assemble_article", "compose_article_kit", "generate_directory_sources",
    "integrate_directory_sources", "audit_directory_sources", "repair_directory_source_slots",
    "refresh_directory_source_quality", "prepare_seed_article_sources", "plan_resource_asset", "generate_resource_pdf",
    "generate_content_images", "package_content_delivery", "render_article", "validate_render_dependencies",
    "prepare_bootstrap_publish_target", "prove_publish_surface", "verify_static", "verify_build",
    "package_publish_bundle", "publish_preview_draft", "acquire_preview_artifact", "verify_browser",
    "review_visual_style", "repair_build_failure", "repair_browser_failure", "repair_visual_style",
    "load_revision_context", "apply_component_feedback", "validate_component_boundaries", "await_publish_approval",
    "await_review", "finalize",
})
WRITING_STEP_PREFIXES = ("draft_section:", "ground_section:")
NOT_STARTED_STATUSES = frozenset({"queued", "pending"})
# A run in one of these has stopped. Anything else (queued, running, awaiting
# a confirmation or approval) may still write or deliver.
STOPPED_STATUSES = frozenset({"completed", "failed", "cancelled", "denied", "blocked"})
# Failure stops: an owner cancel of such a run settles like its failure would.
FAILED_STATUSES = frozenset({"failed", "cancelled", "denied"})

_KEY_PREFIX = "content_factory:first_article:org:"
_KEY = re.compile(r"^content_factory:first_article:org:(\d+):(attempt:(\d+)(:released)?|consumed(?::again)?"
                  r"|(topics(?::retry|:[1-9]\d*)?)(:released)?)$")
_SEARCH_KEY = re.compile(r":topics(?::retry|:[1-9]\d*)?$")


def _key(organization_id, suffix: str) -> str:
    return f"{_KEY_PREFIX}{int(organization_id)}:{suffix}"


def _search_suffix(number: int) -> str:
    """The name of a startup's n-th try of the free search. The first two are from when there were only two."""
    return {1: "topics", 2: "topics:retry"}.get(number) or f"topics:{number}"


def _search_number(suffix: str) -> int:
    return {"topics": 1, "topics:retry": 2}.get(suffix) or int(suffix.rpartition(":")[2])


def _reference(client_request_id) -> str:
    from integrations.services.article_generation import _ledger_reference_id
    return _ledger_reference_id(str(client_request_id or "").strip())


def _organization_id(organization, run=None) -> Optional[int]:
    value = getattr(organization, "pk", organization) if organization is not None else getattr(run, "organization_id", None)
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def free_first_article_enabled() -> bool:
    """Whether a startup's first article is free at all."""
    return bool(getattr(settings, "ARTICLES_FREE_FIRST_ARTICLE_ENABLED", False))


@dataclass
class _Rows:
    attempts: dict = field(default_factory=dict)
    released: set = field(default_factory=set)
    consumed: object = None
    returned: object = None         # The attempt that was used and given back: its website takes no articles.
    searches: dict = field(default_factory=dict)            # Each try of the free search, by its number.
    searches_released: set = field(default_factory=set)

    def search_for(self, *, reference: str = "", ledger_id=None):
        """Return (number, row) for the free search of this request or ledger row, else (None, None)."""
        return next(((number, row) for number, row in sorted(self.searches.items())
                     if (ledger_id is None or str(row.pk) == str(ledger_id))
                     and (not reference or row.reference_id == reference)), (None, None))

    @property
    def search_open(self) -> bool:
        """Whether a try of the free search is under way or found something. One that was given back is neither."""
        return any(number not in self.searches_released for number in self.searches)

    @property
    def tries(self) -> int:
        """How many attempts count towards ``ATTEMPTS_ALLOWED``. One that was given back doesn't."""
        return len(self.attempts) - (self.returned is not None)

    def attempt_state(self, number: int) -> str:
        if number in self.released:
            return "released"
        if self.consumed is not None and self.consumed.reference_id == self.attempts[number].reference_id:
            return "consumed"
        return "reserved"

    def attempt_for_reference(self, reference: str):
        return next(((number, row) for number, row in sorted(self.attempts.items()) if row.reference_id == reference), (None, None))


def _rows(organization_id) -> _Rows:
    from roo.models import Ledger
    rows, used = _Rows(), {}
    for row in Ledger.objects.filter(reference_type=REFERENCE_TYPE, idempotency_key__startswith=_key(organization_id, "")):
        match = _KEY.match(row.idempotency_key or "")
        if not match or int(match.group(1)) != int(organization_id):
            continue
        step = match.group(2)
        if match.group(3):
            number = int(match.group(3))
            if match.group(4):
                rows.released.add(number)
            else:
                rows.attempts[number] = row
        elif step.startswith("consumed"):
            used[step] = row
        elif match.group(6):
            rows.searches_released.add(_search_number(match.group(5)))
        else:
            rows.searches[_search_number(match.group(5))] = row
    rows.consumed = used.get("consumed")
    if rows.consumed is not None:
        number, attempt = rows.attempt_for_reference(rows.consumed.reference_id)
        if number in rows.released:          # Only return_entitlement releases what was used.
            rows.returned, rows.consumed = attempt, used.get("consumed:again")
    return rows


def _write(*, organization_id, suffix, user, reference_id):
    """Create one marker row idempotently; a concurrent writer keeps its own row."""
    from roo.models import Ledger
    row, _created = Ledger.objects.get_or_create(idempotency_key=_key(organization_id, suffix), defaults={
        "user": user, "kind": "ADJUST", "source": "CONTENT_FACTORY", "delta": 0, "delta_microroo": 0,
        "digital_delta_microroo": 0, "reference_type": REFERENCE_TYPE, "reference_id": reference_id,
        "description": DESCRIPTION})
    return row


def _lock(organization_id, user=None) -> None:
    from django.contrib.auth import get_user_model
    from organizations.models import Organization
    Organization.objects.select_for_update().filter(pk=organization_id).first()
    if user is not None and getattr(user, "pk", None):
        # Account caps span startups; one account's presses queue behind each other.
        get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        _lock_normalised_email(organization_id, user)


EMAIL_LOCK_SCOPE = "first-article-account"


def _email_lock_key(normalised: str) -> int:
    digest = hashlib.blake2b(f"{EMAIL_LOCK_SCOPE}:{normalised}".encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


def _lock_normalised_email(organization_id, user) -> None:
    """Serialise every account sharing a normalised email (P1.9) on PostgreSQL.

    The normalised cap reads rows written by other accounts (``jo+a@`` and
    ``jo+b@``), which the per-user row lock does not cover, so two of them
    could otherwise reserve at once. A transaction-scoped advisory lock keyed
    on the normalised email, taken after the organisation and user row locks,
    queues them. The flag-off path takes no extra lock.
    """
    if connection.vendor != "postgresql":
        return
    from organizations.models import Organization
    organization = Organization.objects.filter(pk=organization_id).first()
    normalised = normalised_email(getattr(user, "email", "")) if _normalises_email(organization) else ""
    if not normalised:
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_email_lock_key(normalised)])


def _lock_attempt(organization_id, request):
    """Lock the original attempt row and re-read the rows under that lock.

    Consume and release serialise on the attempt row itself, a leaf lock taken
    last. Callers may already hold a run lock (a worker's cancellation receipt
    locks the run first), so taking the organisation lock here could invert
    the organisation-then-run order the reconciliation sweeps use.
    """
    from roo.models import Ledger
    number, attempt = _matching_attempt(_rows(organization_id), request)
    if attempt is None:
        return _Rows(), None, None
    Ledger.objects.select_for_update().filter(pk=attempt.pk).first()
    rows = _rows(organization_id)
    number, attempt = _matching_attempt(rows, request)
    return rows, number, attempt


GMAIL_DOMAINS = ("gmail.com", "googlemail.com")


def normalised_email(email) -> str:
    """The account email the P1 free-article cap keys on.

    Lowercased; any ``+tag`` is dropped from the local part on every domain;
    for gmail.com and googlemail.com the local part's dots are removed and
    googlemail.com becomes gmail.com. Empty for an empty or malformed email.
    """
    text = str(email or "").strip().lower()
    local, at, domain = text.rpartition("@")
    if not at or not local or not domain:
        return ""
    local = local.split("+", 1)[0]
    if domain in GMAIL_DOMAINS:
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}" if local else ""


def _normalises_email(organization) -> bool:
    """P1.9: a startup normalises while ``MY_STARTUP_NO_WEBSITE_ARTICLES_ENABLED`` is on."""
    from django.conf import settings
    if organization is None or not getattr(organization, "pk", None):
        return False
    return bool(getattr(settings, "MY_STARTUP_NO_WEBSITE_ARTICLES_ENABLED", False))


def _account_rows(user, *, now, organization=None):
    """Entitlement rows of every account sharing this account's email in the window.

    Matches the normalised email, so ``jo+1@gmail.com`` and
    ``j.o@googlemail.com`` share one cap. While the P1 flag is off it matches
    the email case-insensitively, as before.
    """
    from django.db.models import Q
    from roo.models import Ledger
    email = str(getattr(user, "email", "") or "").strip()
    normalised = normalised_email(email) if email and _normalises_email(organization) else ""
    if normalised:
        domain = normalised.rpartition("@")[2]
        domains = GMAIL_DOMAINS if domain == "gmail.com" else (domain,)
        owner = Q(user_id=getattr(user, "pk", None))
        for item in domains:
            owner |= Q(user__email__iendswith=f"@{item}")
        rows = Ledger.objects.filter(owner, reference_type=REFERENCE_TYPE,
                                     created_at__gte=now - ACCOUNT_WINDOW).select_related("user")
        return [row for row in rows if row.user_id == getattr(user, "pk", None)
                or normalised_email(getattr(row.user, "email", "")) == normalised]
    owner = Q(user__email__iexact=email) if email else Q(user_id=getattr(user, "pk", None))
    return list(Ledger.objects.filter(owner, reference_type=REFERENCE_TYPE, created_at__gte=now - ACCOUNT_WINDOW))


def _account_limited(user, *, topics: bool, now, organization=None, assume_released=frozenset()) -> bool:
    """Apply the email-keyed cap: one live grant and three grants in any outcome.

    ``assume_released`` names grant keys to count as released (a topic switch
    asking whether its next attempt would be admitted once this one is let go).
    """
    if user is None:
        return True
    rows = _account_rows(user, now=now, organization=organization)
    keys = {row.idempotency_key for row in rows}
    if topics:
        grants = [row for row in rows if _SEARCH_KEY.search(row.idempotency_key or "")]
    else:
        grants = [row for row in rows if re.search(r":attempt:\d+$", row.idempotency_key or "")]
    from roo.models import Ledger
    released = keys | set(Ledger.objects.filter(
        idempotency_key__in=[f"{row.idempotency_key}:released" for row in grants]).values_list("idempotency_key", flat=True))
    live = [row for row in grants if f"{row.idempotency_key}:released" not in released
            and row.idempotency_key not in assume_released]
    return len(live) >= ACCOUNT_ACTIVE_LIMIT or len(grants) >= ACCOUNT_RESERVATION_LIMIT


def _recent_reservations(since) -> int:
    from roo.models import Ledger
    return Ledger.objects.filter(reference_type=REFERENCE_TYPE, created_at__gte=since,
        idempotency_key__contains=":attempt:").exclude(idempotency_key__endswith=":released").count()


def _daily_cap_reached(now) -> bool:
    cap = int(getattr(settings, "ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP", 0) or 0)
    return cap > 0 and _recent_reservations(now - timedelta(hours=24)) >= cap


def _mapping(value):
    return value if isinstance(value, dict) else {}


def entitled_request(request) -> bool:
    """A run request whose work the first-article entitlement covers."""
    request = _mapping(request)
    return request.get("roo_points_billing_status") == BILLING_STATUS and request.get("roo_points_entitlement") == ENTITLEMENT


def original_entitled_request(request) -> bool:
    """The original attempt's request: entitled, and not a child of another run."""
    request = _mapping(request)
    return entitled_request(request) and not request.get("original_billing_source_run_id")


def _matching_attempt(rows: _Rows, request):
    """Return (number, row) for the attempt covering this request, else (None, None).

    A stamped request (the original run or any run of its lineage) names its
    attempt row. A request without a stamp (a start-failure refund's
    article_request) can only be the original, matched by its request id.
    """
    request = _mapping(request)
    stamp = str(request.get("roo_points_ledger_id") or "").strip()
    if stamp:
        if not entitled_request(request):
            return None, None
        return next(((number, row) for number, row in sorted(rows.attempts.items()) if str(row.pk) == stamp),
            (None, None))
    if request.get("original_billing_source_run_id"):
        return None, None
    key = str(request.get("client_request_id") or "").strip()
    if not key:
        return None, None
    return rows.attempt_for_reference(_reference(key))


def _delivered(run) -> bool:
    from .article_publication_evidence import useful_delivery
    return getattr(run, "status", None) == "completed" or useful_delivery(run)


def _given_back(rows: _Rows, run) -> bool:
    return rows.returned is not None and str(_mapping(run.run_request).get("roo_points_ledger_id") or "") == str(rows.returned.pk)


def _entitled_runs(organization_id, attempt=None):
    """Article runs on the free grant (oldest first), optionally one attempt's lineage."""
    from workflow_runs.models import ContentFactoryRun
    from .run_state import ARTICLE_WORKFLOWS
    runs = ContentFactoryRun.objects.filter(organization_id=organization_id, workflow__in=ARTICLE_WORKFLOWS,
        run_request__roo_points_entitlement=ENTITLEMENT)
    if attempt is not None:
        runs = runs.filter(run_request__roo_points_ledger_id=str(attempt.pk))
    return [run for run in runs.order_by("created_at", "id") if entitled_request(run.run_request)]


def _run_for_attempt(runs, row):
    """The newest run of this attempt's lineage (a restart after its failed original)."""
    lineage = [run for run in runs if str(_mapping(run.run_request).get("roo_points_ledger_id") or "") == str(row.pk)]
    return lineage[-1] if lineage else None


def _release_blocked(organization_id, attempt, *, run=None, client_request_id="") -> bool:
    """Whether the attempt's lineage forbids a release.

    Any delivered run keeps the free article used. Another run still going
    (a restart of a failed original) may yet deliver, so the attempt stays
    reserved until the last run of the lineage stops.
    """
    for other in _entitled_runs(organization_id, attempt):
        if _delivered(other):
            return True
        same = (run is not None and other.pk == getattr(run, "pk", None)) or (client_request_id
            and str(_mapping(other.run_request).get("client_request_id") or "").strip() == client_request_id)
        if not same and str(other.status or "") not in STOPPED_STATUSES:
            return True
    return False


def is_established_publisher(organization, config=None) -> bool:
    """True for a startup that is past its first article (and so is not a new founder).

    It has a verified (connected or paused) website, a written or completed
    article that was not the free one, or a paid article charge.
    """
    return _established(organization, config, count_website=True)


def verified_site_keeps_free_article(organization, config=None) -> bool:
    """P1 (IF-P1-03 fixture 7): a verified website alone does not use up a new founder's free article.

    Only with ``ARTICLES_FIRST_ARTICLE_CARD_ENABLED``. A founder may verify the
    site before writing; a written, charged or non-free completed article still
    makes them established.
    """
    if organization is None or not getattr(organization, "pk", None):
        return False
    return bool(getattr(settings, "ARTICLES_FIRST_ARTICLE_CARD_ENABLED", False))


def _established_for_entitlement(organization, config=None) -> bool:
    """The established rule the free first article applies to this startup."""
    return _established(organization, config,
                        count_website=not verified_site_keeps_free_article(organization, config))


def _established(organization, config, *, count_website: bool) -> bool:
    from content_factory.models import ContentFactoryJob, OrganizationContentConfig, WrittenArticle
    from workflow_runs.models import ContentFactoryRun
    from .portable_drafts import has_connected_website
    from .run_state import ARTICLE_WORKFLOWS
    if config is None:
        config = OrganizationContentConfig.objects.filter(organization=organization).select_related("website_connection").first()
    if count_website and has_connected_website(config):
        return True
    if WrittenArticle.objects.filter(organization=organization).exists():
        return True
    runs = ContentFactoryRun.objects.filter(organization=organization, workflow__in=ARTICLE_WORKFLOWS)
    if runs.filter(run_request__roo_points_billing_status__in=["charged", "reused"]).exists():
        return True
    if any(not entitled_request(run.run_request) and _delivered(run) for run in runs.filter(status="completed")[:50]):
        return True
    paid_jobs = ContentFactoryJob.objects.filter(domain__iexact=organization.domain, billing_status__in=["charged", "reused"])
    return any(_mapping(meta).get("roo_points_action") not in TOPIC_ACTIONS
        for meta in paid_jobs.values_list("request_meta", flat=True)[:50])


def _topic_batch_free(organization, user, rows: _Rows, *, now, established: bool) -> bool:
    if established or rows.search_open:
        return False
    return not _account_limited(user, topics=True, now=now, organization=organization)


def entitlement_state(organization, user, *, config=None, now=None) -> dict:
    """Describe this startup's free first article for the requesting account.

    Returns the snake_case source of ``articleCapabilities.firstArticle``:
    status available|in_progress|used|unavailable, and ``limit`` naming why it
    is unavailable (disabled, established, attempts, account or daily_cap).

    With the free article off, an established publisher still reports
    ``established`` and only a new founder reports ``disabled``: the client
    offers the paid copy-ready primary for ``disabled`` and keeps the review
    path for ``established``, so the flag must not blur the two.
    """
    state = {"version": 1, "status": "unavailable", "free": False, "attempts_used": 0,
        "attempts_allowed": ATTEMPTS_ALLOWED, "topic_batch_free": False, "run_id": None, "limit": None}
    if organization is None or not getattr(organization, "pk", None):
        return {**state, "limit": "disabled"}
    if not free_first_article_enabled():
        established = _established_for_entitlement(organization, config)
        return {**state, "limit": "established" if established else "disabled"}
    now = now or timezone.now()
    rows = _rows(organization.pk)
    state["attempts_used"] = rows.tries
    runs = _entitled_runs(organization.pk)
    # Any run on the grant counts: a restart that delivered after its failed
    # original, or a late delivery after a release.
    delivered = next((run for run in runs if _delivered(run) and not _given_back(rows, run)), None)
    if rows.consumed is not None or delivered is not None:
        # A late delivery of a released attempt still counts as the free article.
        run = delivered or _run_for_attempt(runs, next((row for row in rows.attempts.values()
            if row.reference_id == rows.consumed.reference_id), rows.consumed))
        return {**state, "status": "used", "run_id": getattr(run, "run_id", None)}
    established = _established_for_entitlement(organization, config)
    state["topic_batch_free"] = _topic_batch_free(organization, user, rows, now=now, established=established)
    live = [row for number, row in sorted(rows.attempts.items()) if rows.attempt_state(number) == "reserved"]
    if live:
        run = _run_for_attempt(runs, live[-1])
        return {**state, "status": "in_progress", "run_id": getattr(run, "run_id", None)}
    if established:
        return {**state, "limit": "established"}
    if rows.tries >= ATTEMPTS_ALLOWED:
        return {**state, "limit": "attempts"}
    if _account_limited(user, topics=False, now=now, organization=organization):
        return {**state, "limit": "account"}
    from founder_tools.startup_team import only_invited
    if only_invited(user, organization, config):
        # They write from the startup's points, if its founder lets them. The free article stays the founder's.
        return {**state, "limit": "account"}
    if _daily_cap_reached(now):
        return {**state, "limit": "daily_cap"}
    return {**state, "status": "available", "free": True}


def next_attempt_admissible(organization, user, run, *, config=None, now=None) -> bool:
    """Whether releasing ``run``'s live free attempt would admit the next one (P1.9 switch-topic).

    The answer reserve_entitlement would give once this attempt is released:
    the run's attempt is live and reserved, nothing on the grant has
    delivered, a further attempt is allowed, the startup is not established,
    the account cap holds with this attempt counted as released, and the
    global daily cap has room (a released attempt still counts toward it, so
    the cap is read as it stands). Reads only.
    """
    if not free_first_article_enabled() or organization is None or not getattr(organization, "pk", None):
        return False
    now = now or timezone.now()
    rows = _rows(organization.pk)
    number, attempt = _matching_attempt(rows, getattr(run, "run_request", None))
    if attempt is None or rows.attempt_state(number) != "reserved" or rows.consumed is not None:
        return False
    if rows.tries >= ATTEMPTS_ALLOWED:
        return False
    if any(_delivered(other) and not _given_back(rows, other) for other in _entitled_runs(organization.pk)):
        return False
    if _established_for_entitlement(organization, config):
        return False
    if _account_limited(user, topics=False, now=now, organization=organization,
                        assume_released=frozenset({attempt.idempotency_key})):
        return False
    return not _daily_cap_reached(now)


def tries_left(run) -> bool:
    """Whether this run's startup may start one more free first article. A released attempt still counts."""
    return _rows(run.organization_id).tries < ATTEMPTS_ALLOWED


def reserve_allowed(data, config) -> bool:
    """Reserve only for a 0 quote on a confirmed copy-ready draft (or a verified site).

    Older desktops default to review_draft; their 0 quote must not spend an attempt.
    A verified site makes a startup established, so today only a confirmed
    content_only request reserves. The site branch keeps this guard as IF-07
    states it, so narrowing the established rule later cannot open review_draft.
    """
    from .portable_drafts import has_connected_website
    data = _mapping(data)
    expected = data.get("expected_cost_points", data.get("expectedCostPoints"))
    if isinstance(expected, bool) or expected != 0:
        return False
    content_only = data.get("delivery_mode") == "content_only" and data.get("delivery_mode_confirmed") is True
    return content_only or has_connected_website(config)


def quote_is_free(*, organization, user, client_request_id="", data=None, config=None) -> bool:
    """Whether this article start is quoted at 0: a replay of a live attempt, or a fresh free one."""
    if not free_first_article_enabled() or not reserve_allowed({**_mapping(data), "expected_cost_points": 0}, config):
        return False
    if client_request_id:
        rows = _rows(organization.pk)
        number, _row = rows.attempt_for_reference(_reference(client_request_id))
        if number is not None:
            return rows.attempt_state(number) != "released"
    return entitlement_state(organization, user, config=config)["free"]


def reserve_entitlement(*, organization, user, client_request_id, data, config):
    """Reserve the next free attempt for this request, or return None to quote the price.

    Runs under the organisation (and account) lock inside the caller's charge
    transaction, so the row rolls back with the dispatch reservation. A replay
    or transport retry of the same request id returns its existing row.
    """
    from content_factory.service_capabilities import require_writable
    require_writable()
    if not free_first_article_enabled() or not reserve_allowed(data, config):
        return None
    reference = _reference(client_request_id)
    with transaction.atomic():
        _lock(organization.pk, user)
        rows = _rows(organization.pk)
        number, existing = rows.attempt_for_reference(reference)
        if existing is not None:
            return None if rows.attempt_state(number) == "released" else existing
        if not entitlement_state(organization, user, config=config)["free"]:
            return None
        number = len(rows.attempts) + 1
        row = _write(organization_id=organization.pk, suffix=f"attempt:{number}", user=user, reference_id=reference)
    logger.info("first_article_entitlement_reserved org_id=%s attempt=%s ledger_id=%s", organization.pk, number, row.pk)
    transaction.on_commit(lambda: _check_spike(organization), robust=True)
    return row


def consume_entitlement(*, organization, run) -> bool:
    """Consume the attempt covering this run's lineage; idempotent and never after a release."""
    organization_id = _organization_id(organization, run)
    request = _mapping(getattr(run, "run_request", None))
    if organization_id is None or not entitled_request(request):
        return False
    with transaction.atomic():
        rows, number, attempt = _lock_attempt(organization_id, request)
        if attempt is None:
            return False
        state = rows.attempt_state(number)
        if state != "reserved":
            # A delivery after release writes nothing: the state still reports
            # "used" from the delivered run, so no further free attempt is offered.
            return state == "consumed"
        if rows.consumed is not None:
            return False
        _write(organization_id=organization_id, suffix="consumed:again" if rows.returned else "consumed", user=attempt.user,
            reference_id=attempt.reference_id)
    logger.info("first_article_entitlement_consumed org_id=%s attempt=%s run_id=%s", organization_id, number,
        getattr(run, "run_id", ""))
    return True


def release_entitlement(*, organization, run, reason) -> bool:
    """Release the attempt after this run stopped without delivery; True only the first time.

    Any run of the lineage may release it, but only once none of them has
    delivered and no other one is still going.
    """
    organization_id = _organization_id(organization, run)
    request = _mapping(getattr(run, "run_request", None))
    if organization_id is None or not entitled_request(request):
        return False
    return _release(organization_id, request, reason=reason, run=run, run_id=getattr(run, "run_id", ""))


def release_entitlement_for_request(*, organization, request, reason, run_id="") -> bool:
    """Release by the original request (refund paths that hold no run)."""
    organization_id = _organization_id(organization)
    request = _mapping(request)
    if organization_id is None or request.get("original_billing_source_run_id"):
        return False
    if request.get("roo_points_ledger_id") and not original_entitled_request(request):
        return False
    return _release(organization_id, request, reason=reason, run_id=run_id,
        client_request_id=str(request.get("client_request_id") or "").strip())


def _release(organization_id, request, *, reason, run=None, run_id="", client_request_id="") -> bool:
    with transaction.atomic():
        rows, number, attempt = _lock_attempt(organization_id, request)
        if attempt is None or rows.attempt_state(number) != "reserved":
            return False
        if _release_blocked(organization_id, attempt, run=run, client_request_id=client_request_id):
            logger.info("first_article_entitlement_release_held org_id=%s attempt=%s run_id=%s", organization_id,
                number, run_id)
            return False
        _write(organization_id=organization_id, suffix=f"attempt:{number}:released", user=attempt.user,
            reference_id=attempt.reference_id)
    logger.info("first_article_entitlement_released org_id=%s attempt=%s run_id=%s reason=%s", organization_id,
        number, run_id, str(reason or "")[:120])
    return True


def return_entitlement(run) -> bool:
    """Give a used free article back, though its draft is there; True only the first time.

    For an article that was written while we got its website ready, when that website then takes no articles.
    """
    organization_id, request = _organization_id(None, run), _mapping(getattr(run, "run_request", None))
    if organization_id is None or not entitled_request(request):
        return False
    settle_entitlement_for_run(run)
    with transaction.atomic():
        rows, number, attempt = _lock_attempt(organization_id, request)
        if attempt is None or rows.returned is not None or rows.attempt_state(number) != "consumed":
            return False
        _write(organization_id=organization_id, suffix=f"attempt:{number}:released", user=attempt.user,
            reference_id=attempt.reference_id)
    logger.info("first_article_entitlement_returned org_id=%s attempt=%s run_id=%s", organization_id, number,
        getattr(run, "run_id", ""))
    return True


def was_returned(run) -> bool:
    """Whether the free article that this run used was given back."""
    return bool(run.organization_id) and _given_back(_rows(run.organization_id), run)


def settle_entitlement_for_run(run) -> None:
    """Consume the free article once any run of its lineage has delivered a draft (idempotent)."""
    if run is None or not entitled_request(getattr(run, "run_request", None)) or not _delivered(run):
        return
    consume_entitlement(organization=None, run=run)


def writing_started(run) -> bool:
    """True once the run has left queueing and research for a writing step."""
    step = str(getattr(run, "current_step", "") or "")
    return (str(getattr(run, "status", "") or "") not in NOT_STARTED_STATUSES
        and (step in WRITING_STEPS or step.startswith(WRITING_STEP_PREFIXES)))


def settle_owner_cancel(run, remote_data=None) -> Optional[str]:
    """Settle the free article for an owner cancel, from the run's pre-cancel state.

    A delivered run, or a run still going after writing started, consumes the
    attempt: the writing spend is the free article. Otherwise the attempt is
    released only on Content Factory's bound no-effect stop receipt, which the
    caller's cancellation_result applies. A failed run that stopped at a
    writing step settles like its failure did and is never consumed here.
    Without a valid receipt (a transport error, an older worker) the worker
    may still be writing, so this returns "stop_required": the caller keeps
    the attempt reserved and leaves it to the sweep for stopped articles to obtain the stop.
    Call before the local cancel overwrites the run's status and current step.
    """
    if run is None or not entitled_request(getattr(run, "run_request", None)):
        return None
    if _delivered(run):
        consume_entitlement(organization=None, run=run)
        return None
    from .article_publication_evidence import cancellation_receipt
    try:
        receipt = cancellation_receipt(run, remote_data if isinstance(remote_data, dict) else {})
    except (ValueError, TypeError):
        receipt = None
    if receipt is not None and receipt.get("delivered_value") is True:
        consume_entitlement(organization=None, run=run)
        return None
    if writing_started(run) and str(getattr(run, "status", "") or "") not in FAILED_STATUSES:
        consume_entitlement(organization=None, run=run)
        return None
    if receipt is not None or lineage_entitlement(run) is None:
        return None
    rows = _rows(run.organization_id)
    number, _attempt = _matching_attempt(rows, run.run_request)
    return "stop_required" if number is not None and rows.attempt_state(number) == "reserved" else None


def entitlement_payload(run) -> dict:
    """Client fields for a run: the state of the entitlement covering it, if any."""
    request = _mapping(getattr(run, "run_request", None))
    organization_id = getattr(run, "organization_id", None)
    stamp = str(request.get("roo_points_ledger_id") or "").strip()
    if not entitled_request(request) or not organization_id or not stamp.isdecimal():
        return {"entitlementStatus": None, "entitlementRetryAvailable": False}
    rows = _rows(organization_id)
    attempt = next(((number, row) for number, row in rows.attempts.items() if str(row.pk) == stamp), None)
    if attempt is None:
        return {"entitlementStatus": None, "entitlementRetryAvailable": False}
    # A draft whose free article was given back is still a finished draft: nothing there is to be tried again.
    status = "consumed" if _given_back(rows, run) and _delivered(run) else rows.attempt_state(attempt[0])
    retry = False
    if status == "released":
        from organizations.models import Organization
        organization = Organization.objects.filter(pk=organization_id).first()
        retry = bool(organization and entitlement_state(organization, attempt[1].user)["free"])
    return {"entitlementStatus": status, "entitlementRetryAvailable": retry}


def topic_batch_free(organization, user) -> bool:
    """Whether this startup's next topic batch is the free first one."""
    if not free_first_article_enabled() or organization is None:
        return False
    return entitlement_state(organization, user)["topic_batch_free"]


def topic_batch_quote_free(organization, user, client_request_id) -> bool:
    """Whether a research start is quoted at 0: a replay of its live grant, or the free first batch."""
    if not free_first_article_enabled() or organization is None or not getattr(organization, "pk", None):
        return False
    rows = _rows(organization.pk)
    number, _row = rows.search_for(reference=_reference(client_request_id))
    if number is not None:
        return number not in rows.searches_released
    return entitlement_state(organization, user)["topic_batch_free"]


def grant_topic_batch(*, organization, user, client_request_id, requested_topic_count):
    """Grant the free first search for article ideas (up to four of them).

    It is free until a search found something new: one that found nothing, or failed, is given back and the next one is
    free too, within the account's limits. Call inside the topic charge transaction so the row rolls back with it.
    Returns the grant row, or None when the search is not free.
    """
    try:
        count = int(requested_topic_count)
    except (TypeError, ValueError):
        count = FREE_TOPIC_BATCH_MAX
    if not free_first_article_enabled() or count > FREE_TOPIC_BATCH_MAX:
        return None
    reference = _reference(client_request_id)
    with transaction.atomic():
        _lock(organization.pk, user)
        rows = _rows(organization.pk)
        number, existing = rows.search_for(reference=reference)
        if existing is not None:
            # A replay keeps its grant; one that was given back is re-run under a new request.
            return None if number in rows.searches_released else existing
        if not entitlement_state(organization, user)["topic_batch_free"]:
            return None
        suffix = _search_suffix(max(rows.searches, default=0) + 1)
        row = _write(organization_id=organization.pk, suffix=suffix, user=user, reference_id=reference)
    logger.info("first_article_topic_batch_granted org_id=%s grant=%s ledger_id=%s", organization.pk, suffix, row.pk)
    return row


def release_topic_batch(*, client_request_id, organization=None) -> bool:
    """Give back a free search that found nothing new or never ran: the next one is free again."""
    from roo.models import Ledger
    reference = _reference(client_request_id)
    grants = Ledger.objects.filter(reference_type=REFERENCE_TYPE, reference_id=reference,
                                   idempotency_key__contains=":topics")
    organization_id = _organization_id(organization)
    if organization_id is not None:
        grants = grants.filter(idempotency_key__startswith=_key(organization_id, "topics"))
    grant = next((row for row in grants if _SEARCH_KEY.search(row.idempotency_key or "")), None)
    match = _KEY.match(getattr(grant, "idempotency_key", "") or "")
    if grant is None or match is None:
        return False
    organization_id = int(match.group(1))
    with transaction.atomic():
        Ledger.objects.select_for_update().filter(pk=grant.pk).first()
        rows = _rows(organization_id)
        number, _row = rows.search_for(ledger_id=grant.pk)
        if number is None or number in rows.searches_released:
            return False
        _write(organization_id=organization_id, suffix=f"{_search_suffix(number)}:released", user=grant.user,
               reference_id=reference)
    logger.info("first_article_topic_batch_released org_id=%s number=%s", organization_id, number)
    return True


def entitled_authorization(*, domain, action, ledger) -> dict:
    """The run_request billing stamp for work the entitlement covers (cost 0)."""
    from .billing import build_roo_points_authorization_payload
    return build_roo_points_authorization_payload(domain=domain, action=action, cost_points=0, required_points=0,
        billing_status=BILLING_STATUS, ledger_id=getattr(ledger, "pk", ledger), entitlement=ENTITLEMENT)


def topic_batch_stamp(organization) -> Optional[dict]:
    """The billing stamp for another try of the free first batch that never ran, or None without a first try.

    It stands on the grant of the first try. The founder's own free search stays theirs.
    """
    grant = _rows(organization.pk).searches.get(1)
    return entitled_authorization(domain=organization.domain, action="topic_discovery", ledger=grant) if grant else None


def lineage_entitlement(run):
    """The live (reserved or consumed) attempt that covers this run's article, else None.

    Child runs carry their parent's stamp, so the stamped row identifies the
    lineage. A released attempt covers nothing more.
    """
    request = _mapping(getattr(run, "run_request", None))
    organization_id = getattr(run, "organization_id", None)
    stamp = str(request.get("roo_points_ledger_id") or "").strip()
    if not entitled_request(request) or not organization_id or not stamp.isdecimal():
        return None
    rows = _rows(organization_id)
    attempt = next(((number, row) for number, row in rows.attempts.items() if str(row.pk) == stamp), None)
    if attempt is None or rows.attempt_state(attempt[0]) == "released":
        return None
    return attempt[1]


def _queue_alert(*, organization, alert_reason) -> Optional[str]:
    """Hand an ops alert to the founder-journey sweep (IF-15) and return its alert id.

    The sweep delivers the pending receipt. A failure to store the receipt is
    logged and never changes the founder's response.
    """
    from .founder_journey_alerts import queue_founder_journey_alert
    try:
        return queue_founder_journey_alert(organization=organization, alert_reason=alert_reason)
    except Exception:
        logger.exception("founder_journey_alert_queue_failed alert_reason=%s org_id=%s", alert_reason,
            getattr(organization, "pk", organization))
        return None


def note_attempts_exhausted(organization) -> None:
    """A start after both free attempts were used: quote the price and tell ops once."""
    _queue_alert(organization=organization, alert_reason="first_article_attempts_exhausted")


def _check_spike(organization) -> None:
    """Tell ops once an hour when free reservations pass the threshold."""
    threshold = int(getattr(settings, "ARTICLES_FREE_FIRST_ARTICLE_SPIKE_THRESHOLD", 0) or 0)
    if threshold <= 0:
        return
    now = timezone.now()
    count = _recent_reservations(now - timedelta(hours=1))
    if count < threshold:
        return
    from django.core.cache import cache
    if not cache.add(f"first_article_entitlement_spike:{now:%Y%m%d%H}", 1, timeout=3600):
        return
    logger.warning("first_article_entitlement_spike work_last_hour=%s threshold=%s", count, threshold)
    _queue_alert(organization=organization, alert_reason="free_cap_spike")
